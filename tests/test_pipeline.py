import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from bandobuddy import extract
from bandobuddy.config import DB_NAME
from bandobuddy.geo import grid_boxes, grid_ref, nation
from bandobuddy.scoring import category_for, condition_for, describe_osm, describe_wikidata, strength_for
from bandobuddy.sites import build_sites
from bandobuddy.store import Store
from bandobuddy.updater import Updater

from tests.fakes import EXTRACT_URL, OSM_XML, FakeSession

try:
    import osmium  # noqa: F401
    HAVE_OSMIUM = True
except ModuleNotFoundError:
    HAVE_OSMIUM = False

AREA = (51.3, -0.4, 51.8, 0.1)  # a small "UK" for the tests: one 0.5 degree box, too big for one query


def make_updater(tmp: Path, session: FakeSession | None = None) -> Updater:
    session = session or FakeSession()
    store = Store(tmp / DB_NAME)
    up = Updater(store, tmp, session_factory=lambda: session, log=lambda m: None, extract_url=EXTRACT_URL,
                 uk_bbox=AREA, sources=("osm", "wikidata"))  # the open registers are tested on their own
    up.polite_delay = up.intro_delay = 0
    return up


class GeoTests(unittest.TestCase):
    def test_grid_boxes_cover_area(self):
        boxes = grid_boxes((49.8, -8.7, 60.95, 1.9), 0.5)
        self.assertEqual(len(boxes), 23 * 22)
        self.assertEqual(boxes[0][:2], (49.8, -8.7))
        self.assertEqual(max(b[2] for b in boxes), 60.95)
        self.assertEqual(max(b[3] for b in boxes), 1.9)

    def test_grid_ref(self):
        self.assertEqual(grid_ref(56.79685, -5.00360), "NN 1667 7128")             # Ben Nevis: NN 16667 71283
        self.assertEqual(grid_ref(51.069824, -1.797089), "SU 1431 3007")           # 414313, 130075
        self.assertEqual(grid_ref(56.79685, -5.00360, digits=6), "NN 166 712")
        self.assertIsNone(grid_ref(40.0, -20.0))                                   # off the grid

    def test_nation(self):
        places = {"england": [(50.77922, -1.14228), (53.1934, -2.8931), (55.7704, -2.0047), (52.2040, -3.0300),
                              (49.9150, -6.3150), (53.39, -3.18)],          # Gosport, Chester, Berwick, Kington, Scilly, Hoylake
                  "scotland": [(55.9533, -3.1883), (55.6487, -2.2510), (54.9946, -3.0656), (55.29, -5.798),
                               (60.153, -1.145), (57.815, -8.57)],          # Edinburgh, Coldstream, Gretna, Kintyre, Lerwick, St Kilda
                  "wales": [(51.4816, -3.1791), (53.0460, -2.9925), (52.074, -3.125), (53.309, -4.633),
                            (51.882, -5.269)],                               # Cardiff, Wrexham, Hay, Holyhead, St Davids
                  "northern_ireland": [(54.5973, -5.9301), (55.29, -6.2)],  # Belfast, Rathlin
                  None: [(54.15, -4.48), (49.214, -2.131), (48.85, 2.35)]}  # Isle of Man, Jersey, Paris
        for want, points in places.items():
            for lat, lng in points:
                self.assertEqual(nation(lat, lng), want, (lat, lng))


class SitesBuiltTests(unittest.TestCase):
    def site(self, key, score=30):
        return {"key": key, "name": key, "lat": 51.0, "lng": -1.0, "score": score, "strength": "strong",
                "category": "military", "condition": "Disused", "kind": "bunker", "sources": "osm", "reasons": ["x"],
                "detail": {"osm": [], "wikidata": [], "open": []}, "first_seen": "2026-01-01", "added": None}

    def test_only_a_change_moves_it(self):
        # Phones answer from their copy while it matches; a rebuild that changes nothing keeps it matching.
        store = Store(Path(tempfile.mkdtemp()) / DB_NAME)
        store.replace_sites([self.site("a"), self.site("b")])
        built = store.sites_built()
        with mock.patch("bandobuddy.store.now_iso", return_value="2030-01-01T00:00:00+00:00"):
            store.replace_sites([self.site("a"), self.site("b")])      # a restart, or an update that found nothing
            self.assertEqual(store.sites_built(), built)
            store.replace_sites([self.site("a"), self.site("b", score=31)])
            self.assertEqual(store.sites_built(), "2030-01-01T00:00:00+00:00")
        self.assertEqual([r[4] for r in store.index_rows()], [30, 31])

    def test_the_latest_date_is_on_the_map(self):
        # Markers say it on hover, so it's in the brief rows the map and the phone's copy use, not just the detail.
        from bandobuddy.store import INDEX_COLUMNS
        store = Store(Path(tempfile.mkdtemp()) / DB_NAME)
        store.replace_sites([{**self.site("a"), "reported": "2019-01-02", "reported_as": "decided",
                              "reported_by": "planit"}, self.site("b")])
        row = dict(zip(INDEX_COLUMNS, store.index_rows()[0]))
        self.assertEqual((row["reported"], row["reported_as"], row["reported_by"]), ("2019-01-02", "decided", "planit"))
        _, rows = store.list_sites(min_score=0)
        listed = {s["key"]: s for s in rows}
        self.assertEqual(listed["a"]["reported"], "2019-01-02")
        self.assertIsNone(listed["b"]["reported"])

    def test_written_beside_and_swapped_in(self):
        # In batches, so no one write holds the database for long; the map in use is whole until the swap.
        store = Store(Path(tempfile.mkdtemp()) / DB_NAME)
        with mock.patch("bandobuddy.store.WRITE_BATCH", 2):
            store.replace_sites([self.site(k) for k in "abcde"])
        self.assertEqual(len(store.full_sites(min_score=0)), 5)
        with store.connect() as db:
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
        self.assertFalse([n for n in names if n.startswith("sites_next")])
        self.assertTrue({"sites_lat", "sites_score"} <= names)

    def test_a_busy_database_is_waited_for(self):
        # Every source refreshing at once: a write waits its turn rather than failing with "database is locked".
        import sqlite3
        import threading
        import time
        store = Store(Path(tempfile.mkdtemp()) / DB_NAME)
        held = threading.Event()

        def hold():
            db = sqlite3.connect(str(store.path))
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO settings VALUES ('busy', '1')")
            held.set()
            time.sleep(1.5)
            db.commit()
            db.close()
        other = threading.Thread(target=hold)
        other.start()
        held.wait()
        started = time.monotonic()
        store.upsert_od([{"dataset": "x", "ref": "1", "name": "n", "lat": 51, "lng": -1, "kind": "k", "evidence": "e",
                          "weight": 5}], "2026-01-01")
        other.join()
        self.assertGreater(time.monotonic() - started, 1)
        self.assertEqual(len(store.active_od("x")), 1)


class DownloadTests(unittest.TestCase):
    def test_download_resumes_and_checks_md5(self):
        tmp = Path(tempfile.mkdtemp())
        dest = tmp / "test-area.osm"
        session = FakeSession()
        part = tmp / "test-area.osm.part"
        part.write_bytes(OSM_XML.encode()[:100])  # a previous, interrupted download
        (tmp / "test-area.osm.part.json").write_text('{"last_modified": "Mon, 21 Sep 2026 23:00:00 GMT"}')
        extract.download(EXTRACT_URL, dest, session)
        self.assertEqual(dest.read_text(encoding="utf-8"), OSM_XML)
        self.assertFalse(part.exists())

    def test_corrupt_download_is_thrown_away(self):
        tmp = Path(tempfile.mkdtemp())
        session = FakeSession()
        part = tmp / "test-area.osm.part"
        part.write_bytes(b"garbage garbage garbage")
        (tmp / "test-area.osm.part.json").write_text('{"last_modified": "x"}')
        with self.assertRaises(RuntimeError):
            extract.download(EXTRACT_URL, tmp / "test-area.osm", session)
        self.assertFalse(part.exists())


@unittest.skipUnless(HAVE_OSMIUM, "pyosmium not installed")
class UpdaterTests(unittest.TestCase):
    def test_full_build(self):
        tmp = Path(tempfile.mkdtemp())
        session = FakeSession()
        up = make_updater(tmp, session)
        self.assertEqual(up.due_sources(), ["osm", "wikidata"])
        up.run("osm")
        up.run("wikidata")
        self.assertEqual(up.due_sources(), [])

        store = up.store
        sites = {s["name"]: s for s in store.full_sites(min_score=0)}
        # OSM places, including the multipolygon hospital and the abandoned tunnel.
        self.assertIn("St Agnes Hospital", sites)
        self.assertEqual(sites["Hill Tunnel"]["category"], "tunnels")
        self.assertEqual(sites["Unnamed bunker"]["category"], "bunkers")
        self.assertEqual(sites["Derelict Barn"]["score"], 40)  # name says derelict: 25 + 15
        self.assertEqual(sites["Derelict Barn"]["reasons"], ["Its name says 'derelict'"])  # said once
        # What state each place is in, in words rather than a number.
        conditions = {name: s["condition"] for name, s in sites.items()}
        self.assertEqual(conditions["Old Mill"], "Ruin")
        self.assertEqual(conditions["St Agnes Hospital"], "Abandoned")
        self.assertEqual(conditions["Hillside Quarry"], "Disused")
        self.assertEqual(conditions["Parkside Tunnel"], "Reused")  # Wikipedia: now a cycle path
        self.assertEqual(conditions["Corner Bakery"], "Closed")
        self.assertEqual(sites["Old Mill"]["category"], "industrial")
        self.assertEqual(sites["St Agnes Hospital"]["category"], "institutional")
        self.assertEqual(sites["Corner Bakery"]["strength"], "weak")  # a single shop unit
        self.assertEqual(sites["Old Mill"]["strength"], "strong")
        self.assertNotIn("Busy Cafe", sites)
        # Wikidata: joins the OSM mill rather than duplicating it; stands alone for the quarry.
        mill = sites["Old Mill"]
        self.assertEqual(mill["sources"], "osm+wikidata")
        self.assertEqual(mill["key"], "osm:way/100")
        self.assertEqual(sites["Hillside Quarry"]["sources"], "wikidata")
        self.assertTrue(any("disused limestone mine" in r for r in sites["Hillside Quarry"]["reasons"]))
        for gone in ("Garden Wall At Foo House", "Old Town railway station", "Knocked Down Mill"):
            self.assertNotIn(gone, sites)
        # The Wikidata box was too big for one query, so it was split (and remembered).
        tiles = store.tile_counts("wikidata")
        self.assertEqual(tiles, {"split": 1, "done": 4})
        # Nothing is "new" on the first build.
        self.assertTrue(all(s["added"] is None for s in sites.values()))

    def test_new_and_gone_on_the_next_update(self):
        tmp = Path(tempfile.mkdtemp())
        session = FakeSession()
        up = make_updater(tmp, session)
        up.run("osm")
        up.run("wikidata")

        # A week later: the mill has been removed from OSM, a new pillbox mapped, a new Wikidata item added.
        session.osm_bytes = OSM_XML.replace('<tag k="building" v="ruins"/><tag k="name" v="Old Mill"/>', "").replace(
            "</osm>", '<node id="5" version="1" timestamp="2024-01-01T00:00:00Z" lat="51.45" lon="-0.15">'
                      '<tag k="historic" v="pillbox"/><tag k="name" v="New Pillbox"/></node></osm>').encode()
        from tests.fakes import wd_item
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        session.wikidata.append(wd_item("Q9", "Lost Colliery", -900, -900, "colliery", edited=now))
        up.store.set_setting("seen_wikidata", None)   # a month later: the whole of Wikidata again
        (tmp / "test-area.osm").unlink()  # no update information in a test file: forces a fresh download
        up.run("osm")
        up.run("wikidata")

        sites = {s["name"]: s for s in up.store.full_sites(min_score=0)}
        self.assertIsNotNone(sites["New Pillbox"]["added"])
        self.assertIsNotNone(sites["Lost Colliery"]["added"])
        self.assertIsNone(sites["Hillside Quarry"]["added"])
        # The OSM mill outline is gone; the Wikidata entry for it remains as its own (weaker) site.
        self.assertEqual(sites["Old Mill"]["sources"], "wikidata")
        # Reused the split boxes from last time: no timeouts, no re-splitting.
        self.assertEqual(up.store.tile_counts("wikidata"), {"done": 4})

    def test_two_rebuilds_at_once_in_one_process(self):
        # The map rebuilt at start-up while a source asked for one: each wrote "sites_next_<pid>" and one dropped
        # the other's ("no such table: sites_next_12884"), and the source failed with it.
        import threading
        tmp = Path(tempfile.mkdtemp())
        up = make_updater(tmp)
        up.run("osm")
        site = up.store.full_sites(min_score=0)[0]
        errors = []

        def swap():
            try:
                for _ in range(5):
                    up.store.replace_sites([site])
            except Exception as exc:   # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=swap) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        # A rebuild a source asks for along the way that fails anyway: logged, and the source carries on.
        logged = []
        up.log = logged.append
        with mock.patch("bandobuddy.updater.build_sites", side_effect=RuntimeError("disk full")):
            up._last_rebuild = 0
            up.rebuild()
            up._last_rebuild = 0
            with self.assertRaises(RuntimeError):
                up.rebuild(force=True)          # ...but one asked for outright says so
        self.assertEqual(logged, ["map rebuild failed - RuntimeError: disk full"])

    def test_a_crawl_that_stopped_before_queuing_its_boxes(self):
        # Wikidata, 7 October 2026: an update stopped before it queued its boxes (the database busy, perhaps); the
        # next one resumed it, found only the last crawl's boxes, all done, fetched nothing and took all 49,675
        # items as gone. Now it queues its own boxes and fetches them.
        tmp = Path(tempfile.mkdtemp())
        up = make_updater(tmp)
        up.run("wikidata")
        before = len(up.store.active_wd())
        up.store.set_setting("seen_wikidata", None)
        crawl = up.store.start_crawl("wikidata")         # ...and stopped there
        up.store.set_crawl_status(crawl["id"], "running")
        up.run("wikidata")
        self.assertEqual(len(up.store.active_wd()), before)
        self.assertEqual(up.store.last_finished("wikidata")["status"], "done")
        self.assertEqual(up.store.tiles_of("wikidata", crawl["id"]), up.store.tile_counts("wikidata")["done"])

    def test_a_crawl_that_found_nothing_takes_nothing_as_gone(self):
        tmp = Path(tempfile.mkdtemp())
        session = FakeSession()
        up = make_updater(tmp, session)
        up.run("wikidata")
        before = len(up.store.active_wd())
        session.wikidata.clear()                         # it answers, with nothing at all
        up.store.set_setting("seen_wikidata", None)
        up.run("wikidata")
        self.assertEqual(len(up.store.active_wd()), before)
        self.assertEqual(up.store.last_finished("wikidata")["status"], "failed")
        self.assertIsNone(up.store.get_setting("seen_wikidata"))      # so the next one reads the whole again

    def test_wikidata_resumes_after_pause(self):
        tmp = Path(tempfile.mkdtemp())
        session = FakeSession()
        up = make_updater(tmp, session)
        calls = {"n": 0}
        original = up.store.finish_tile

        def pause_after_two(*a, **kw):
            original(*a, **kw)
            calls["n"] += 1
            if calls["n"] == 2:
                up.pause("wikidata")

        up.store.finish_tile = pause_after_two
        up.run("wikidata")  # returns quietly when paused
        self.assertIsNotNone(up.store.unfinished_crawl("wikidata"))
        self.assertEqual(up.store.tile_counts("wikidata").get("pending"), 2)
        self.assertEqual(up.due_sources(), ["osm"])  # paused by the user: not auto-restarted

        up.store.finish_tile = original
        up.start("wikidata", by_user=True)
        up.join(10)
        self.assertIsNone(up.store.unfinished_crawl("wikidata"))
        self.assertEqual(up.store.tile_counts("wikidata"), {"split": 1, "done": 4})

    def test_busy_service_backs_off_and_retries(self):
        tmp = Path(tempfile.mkdtemp())
        session = FakeSession()
        session.busy_next = 2
        up = make_updater(tmp, session)
        up.run("wikidata")
        self.assertEqual(up.store.tile_counts("wikidata"), {"split": 1, "done": 4})

    def test_schedule(self):
        tmp = Path(tempfile.mkdtemp())
        up = make_updater(tmp)
        up.run("osm")
        up.run("wikidata")
        self.assertEqual(up.due_sources(), [])
        old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds")
        with up.store.connect() as db:
            db.execute("UPDATE crawls SET started_at = ?, finished_at = ? WHERE source = 'osm'", (old, old))
        self.assertEqual(up.due_sources(), ["osm"])
        up.store.set_setting("update_days", 10)
        self.assertEqual(up.due_sources(), [])
        up.store.set_setting("auto_update", False)
        up.store.set_setting("update_days", 1)
        self.assertEqual(up.due_sources(), [])


class SitesTests(unittest.TestCase):
    def test_osm_twins_merge_but_differently_named_neighbours_dont(self):
        store = Store(Path(tempfile.mkdtemp()) / "t.db")
        now = "2026-01-01T00:00:00+00:00"
        store.upsert_osm([
            {"osm_id": "way/1", "lat": 51.5, "lng": -0.12, "tags": {"building": "ruins", "name": "Chapel"}},
            {"osm_id": "node/2", "lat": 51.50005, "lng": -0.12, "tags": {"historic": "ruins"}},  # ~6 m, unnamed
            {"osm_id": "node/3", "lat": 51.50010, "lng": -0.12, "tags": {"disused:shop": "x", "name": "Shop"}},
        ], now)
        build_sites(store)
        sites = {s["name"]: s for s in store.full_sites(min_score=0)}
        self.assertEqual(len(sites["Chapel"]["detail"]["osm"]), 2)
        self.assertIn("Shop", sites)


    def test_map_clusters_when_crowded_and_list_sorts_by_distance(self):
        store = Store(Path(tempfile.mkdtemp()) / "t.db")
        now = "2026-01-01T00:00:00+00:00"
        store.upsert_osm([
            {"osm_id": f"node/{i}", "lat": 51.5 + i * 0.001, "lng": -0.12,
             "tags": {"building": "ruins", "name": f"Ruin {i}"}}
            for i in range(6)
        ] + [{"osm_id": "node/99", "lat": 52.5, "lng": 1.0, "tags": {"building": "ruins", "name": "Far Ruin"}}], now)
        build_sites(store)
        bbox = (-1.0, 51.0, 1.5, 53.0)
        with mock.patch("bandobuddy.store.MAP_SITE_LIMIT", 3):
            view = store.map_view(bbox, 9, min_score=0)
            self.assertEqual(view["mode"], "clusters")
            self.assertEqual(view["total"], 7)
            self.assertEqual([c["count"] for c in view["clusters"]], [6])
            self.assertEqual(view["clusters"][0]["category"], "historic")
            self.assertEqual([s["name"] for s in view["sites"]], ["Far Ruin"])  # alone, so drawn as itself
            w, s, e, n = view["clusters"][0]["bounds"]
            self.assertTrue(s <= 51.5 and n >= 51.505 and w <= -0.12 <= e)
            self.assertEqual(store.map_view(bbox, 15, min_score=0)["mode"], "sites")  # close in: always sites
        total, rows = store.list_sites(near=(52.5, 1.0), bbox=bbox, limit=3)
        self.assertEqual(total, 7)
        self.assertEqual([r["name"] for r in rows], ["Far Ruin", "Ruin 5", "Ruin 4"])
        self.assertEqual(rows[0]["summary"], "OpenStreetMap maps it as a ruined building")

    def test_old_sites_table_is_rebuilt(self):
        path = Path(tempfile.mkdtemp()) / "t.db"
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE sites (key TEXT PRIMARY KEY, name TEXT, score INTEGER, tier TEXT)")
        db.execute("INSERT INTO sites VALUES ('k', 'n', 50, 'prime')")
        db.commit()
        db.close()
        store = Store(path)
        with store.connect() as conn:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(sites)")}
        self.assertIn("condition", cols)
        self.assertNotIn("tier", cols)


class ScoringTests(unittest.TestCase):
    def test_osm_evidence_in_plain_english(self):
        self.assertEqual(describe_osm("OSM: disused:amenity=hospital"), "OpenStreetMap lists it as a disused hospital")
        self.assertEqual(describe_osm("OSM: abandoned:shop=bakery (a single shop unit)"),
                         "OpenStreetMap lists it as an abandoned bakery shop (a single shop unit)")
        self.assertEqual(describe_osm("OSM: disused:railway=yes"), "OpenStreetMap lists it as a disused railway")
        self.assertEqual(describe_osm("OSM: building=ruins (heritage site open to visitors)"),
                         "OpenStreetMap maps it as a ruined building (heritage site open to visitors)")
        self.assertEqual(describe_osm("OSM: description says 'derelict'"),
                         "Its OpenStreetMap description says 'derelict'")
        self.assertEqual(describe_osm("OSM: military bunker (pillbox)"),
                         "OpenStreetMap maps a military bunker here (pillbox)")
        self.assertEqual(describe_osm("OSM: something=odd"), "OpenStreetMap: something=odd")

    def test_wikidata_evidence_in_plain_english(self):
        self.assertEqual(describe_wikidata("Wikidata: old quarry; Wikipedia describes it as disused"),
                         ["Wikidata lists it as an old quarry", "Wikipedia describes it as disused"])
        self.assertEqual(describe_wikidata("Wikidata: closed in 1980"), ["Wikidata says it closed in 1980"])
        self.assertEqual(describe_wikidata("Wikidata: state of use is 'disused'"),
                         ["Wikidata records its state of use as 'disused'"])
        self.assertEqual(describe_wikidata("Wikidata: listed as a former building"),
                         ["Wikidata lists it as a former building"])
        self.assertEqual(describe_wikidata("Wikidata: tunnel"), ["Wikidata lists it as a tunnel"])

    def test_condition_comes_from_the_strongest_evidence(self):
        def site(*evidence):
            return {"osm": [{"evidence": e, "weight": w} for e, w in evidence]}
        self.assertEqual(condition_for(site(("OSM: landuse=brownfield", 5), ("OSM: building=ruins", 25))), "Ruin")
        self.assertEqual(condition_for(site(("OSM: building=ruins (heritage site open to visitors)", 5))),
                         "Heritage site")
        # Mapped ruins are ruins: "often a heritage site" is a hedge, not a fact.
        self.assertEqual(condition_for(site(("OSM: historic=ruins (often a heritage site)", 10))), "Ruin")
        self.assertEqual(condition_for(site(("Wikidata: closed in 1950", 20))), "Closed 1950")
        self.assertEqual(condition_for(site(("OSM: military bunker (pillbox)", 15))), "Old military")
        self.assertEqual(condition_for(site(("OSM: cave entrance", 5))), "Cave")
        self.assertEqual(condition_for(site(("Wikidata: listed building", 5))), "Historic")
        self.assertEqual(condition_for({}), "Historic")
        # A register may say only what a place is; then the name decides.
        self.assertEqual(condition_for({"name": "Disused Quarry, Cwm Llwyd",
                                        "open": [{"evidence": "Coflein records a quarry here", "weight": 22}]}),
                         "Disused")

    def test_strength_and_category(self):
        self.assertEqual([strength_for(n) for n in (0, 19, 20, 34, 35, 100)],
                         ["weak", "weak", "good", "good", "strong", "strong"])
        self.assertEqual(category_for({"name": "Old Chapel", "osm": [{"kind": "ruins", "evidence": "OSM: building=ruins"}]}),
                         "religious")
        self.assertEqual(category_for({"name": "Box Tunnel", "osm": [{"kind": "railway", "evidence": ""}]}), "tunnels")
        self.assertEqual(category_for({"name": "Gripwood Quarry", "wikidata": [{"kind": "quarry", "evidence": ""}]}),
                         "mines")
        self.assertEqual(category_for({"name": "Alderbury ROC Post"}), "bunkers")
        self.assertEqual(category_for({"name": "RAF Zeals", "wikidata": [{"kind": "airfield", "evidence": ""}]}),
                         "military")
        self.assertEqual(category_for({"name": "Mystery"}), "other")


if __name__ == "__main__":
    unittest.main()
