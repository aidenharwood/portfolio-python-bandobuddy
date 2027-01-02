"""Looking at every source every day: what's asked for when nothing, or not much, has changed."""
import gzip
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from bandobuddy import extract, geograph, opendata, osm, registers, seen
from bandobuddy.scoring import _condition_from
from bandobuddy.sites import build_sites
from bandobuddy.store import Store
from bandobuddy.updater import Updater
from tests.fakes import EXTRACT_URL, FakeSession, wd_item, write_osm
from tests.test_registers import xlsx

try:
    import osmium  # noqa: F401
    HAVE_OSMIUM = True
except ImportError:
    HAVE_OSMIUM = False

TODAY = date.today()


class Resp:
    def __init__(self, status=200, data=None, content=b"", text="", headers=None):
        self.status_code, self._data, self.content, self.headers = status, data, content, headers or {}
        self.text = text or content.decode("utf-8", "replace")

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, size):
        for i in range(0, len(self.content), 999):      # awkward chunks
            yield self.content[i:i + 999]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Web:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def get(self, url, params=None, headers=None, timeout=None, stream=False):
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        return self.answer(url, params or {}, headers or {})

    def post(self, url, data=None, headers=None, timeout=None, stream=False):
        self.calls.append((url, dict(data or {}), dict(headers or {})))
        return self.answer(url, data or {}, headers or {})


def nothing(*_args):
    pass


def days_ago(n):
    return (TODAY - timedelta(days=n)).isoformat()


class SeenTests(unittest.TestCase):
    def test_the_same_version_stops_until_the_whole_is_due(self):
        state = {}
        seen.check(state, "v1")
        with self.assertRaises(seen.Unchanged):
            seen.check(state, "v1")
        seen.check(state, "v2")
        self.assertEqual(state["version"], "v2")
        state["whole_on"] = days_ago(seen.REREAD_DAYS)          # leads fade with time: judged again once a month
        self.assertEqual(seen.conditional(state), {})
        seen.check(state, "v2")
        seen.check({"version": None}, None)                      # a source that doesn't say is read

    def test_changes_are_asked_for_from_before_the_last_look(self):
        state = {}
        self.assertIsNone(seen.changed_since(state))             # the whole, the first time
        self.assertNotIn("partial", state)
        state["looked_on"] = days_ago(1)
        self.assertEqual(seen.changed_since(state), TODAY - timedelta(days=1 + seen.OVERLAP_DAYS))
        self.assertTrue(state.pop("partial"))
        state["whole_on"] = days_ago(seen.REREAD_DAYS)
        self.assertIsNone(seen.changed_since(state))
        self.assertNotIn("partial", state)


class RegisterTests(unittest.TestCase):
    def run_twice(self, fetch, web):
        """Its rows, and how many requests the second look took to say there's nothing new."""
        state = {}
        rows = list(fetch(web, nothing, state=state))
        web.calls.clear()
        with self.assertRaises(seen.Unchanged):
            list(fetch(web, nothing, state=state))
        return rows, len(web.calls)

    def test_heritage_at_risk_reads_the_newest_register_there_is(self):
        newest = TODAY.year - 1

        def answer(url, params, _headers):
            if f"HAR_{newest}_" not in url:
                return Resp(data={"error": {"code": 400, "message": "Invalid URL"}})
            if "returnCountOnly" in params:
                return Resp(data={"count": 1})
            if url.endswith("/query"):
                self.assertEqual((params["returnCentroid"], params["returnGeometry"]), ("true", "false"))
                return Resp(data={"features": [{"attributes": {"HeritageCa": "Listed Building", "List_Entry": 1,
                                                               "EntryName": "Mill"}, "centroid": {"x": -1.5, "y": 51.5}}]})
            return Resp(data={"editingInfo": {"dataLastEditDate": 1795103225772}})
        rows, requests = self.run_twice(opendata.HeritageAtRisk(first=newest - 1), Web(answer))
        self.assertEqual([(r["lat"], r["lng"], r["year"]) for r in rows], [(51.5, -1.5, newest)])
        self.assertEqual(opendata._har(rows[0])["dates"], [("on the register in", str(newest))])
        self.assertEqual(requests, 2)                             # this year's (not out yet), and last year's date
        broken = Web(lambda *a: Resp(data={"error": {"code": 500, "message": "Service down"}}))
        with self.assertRaises(RuntimeError):                     # not a reason to go back to an older register
            list(opendata.HeritageAtRisk()(broken, nothing))

    def test_canmore_gives_what_was_edited(self):
        web = Web(lambda url, params, _h: Resp(data={"objectIds": [7]} if "returnIdsOnly" in params else {
            "features": [{"attributes": {"CANMOREID": 7}, "geometry": {"x": -3.0, "y": 56.0}}]}))
        layer = opendata.ArcGISByIds("https://x/0", ["T LIKE '%A%'", "T LIKE '%B%'"], edited="LASTUPDATE")
        state = {}
        list(layer(web, nothing, state=state))
        self.assertEqual([c[1].get("where") for c in web.calls[:2]], ["T LIKE '%A%'", "T LIKE '%B%'"])
        web.calls.clear()
        self.assertEqual(len(list(layer(web, nothing, state=state))), 1)
        self.assertEqual(web.calls[0][1]["where"], f"LASTUPDATE >= DATE '{days_ago(seen.OVERLAP_DAYS)}'")
        self.assertEqual(len(web.calls), 2)
        self.assertTrue(state["partial"])

    def test_coflein_by_the_months_it_was_edited_in(self):
        wfs = opendata.DATASETS["coflein"].fetch
        with mock.patch.object(opendata, "date") as when:
            when.today.return_value = date(2027, 1, 2)
            self.assertEqual(wfs._edited_since(date(2026, 12, 29)),
                             "lastupdate LIKE '%/01/2027' OR lastupdate LIKE '%/12/2026'")
            self.assertEqual(wfs._edited_since(date(2027, 1, 1)), "lastupdate LIKE '%/01/2027'")

    def test_files_that_havent_changed_arent_downloaded(self):
        csv = b"entity,site-address,point\n7,Rosemary Avenue,POINT (-3.6 50.5)\n"

        def answer(url, _params, headers):
            if headers.get("If-None-Match") == '"abc"':
                return Resp(304)
            return Resp(content=csv, headers={"ETag": '"abc"'})
        rows, requests = self.run_twice(opendata.PlanningData("brownfield-land"), Web(answer))
        self.assertEqual((len(rows), requests), (1, 1))

        estate = xlsx([["EPIMRef", "StructureType", "OSReference", "Name", "ELR"], ["E1", "Tunnel", "ST656727", "T", "X"]])
        rows, requests = self.run_twice(registers.RailwayEstate(), Web(
            lambda url, _p, h: Resp(304) if "If-None-Match" in h else Resp(content=estate, headers={"ETag": '"x"'})))
        self.assertEqual((len(rows), requests), (1, 1))

    def test_schools_are_read_once_a_day(self):
        yesterday = (TODAY - timedelta(days=1)).strftime("%Y%m%d")
        csv = ("URN,EstablishmentName,EstablishmentStatus (name),Easting,Northing,CloseDate\n"
               "1,Hill School,Closed,400000,300000,31-08-2024\n").encode()
        web = Web(lambda url, _p, _h: Resp(content=csv) if yesterday in url else Resp(404))
        rows, requests = self.run_twice(opendata.SchoolsRegister(), web)
        self.assertEqual((len(rows), requests), (1, 1))           # today's isn't out yet, and yesterday's has been read

    def test_scotlands_buildings_at_risk(self):
        head = ["Event Id", "Event Date", "Category Text", "Condition Text", "Category Of Risk Text", "Occupancy Text",
                "Name Of Building", "Other Name", "House Number", "Street", "Town", "Classification Broad Text",
                "Classification Narrow Text", "X Coord", "Y Coord", "Latest Dev History Event Date",
                "Latest Dev History Notes"]
        excel = str((TODAY - date(1899, 12, 30)).days - 400)
        rows = [["904642", excel, "AT RISK", "Poor", "High", "Vacant", "Whiteinch Burgh Hall", "Whiteinch Police Station (Former)",
                 "35", "Inchlee Street", "Glasgow", "Administration", "Civic", "254053", "667064", excel,
                 "City Property notes it will soon be put up to market."],
                ["2", "41000", "AT RISK", "Ruinous", "Low", "Vacant", "Dura House Doocot", "", "", "", "Kemback", "Farming", "",
                 "341000", "714000", "41000", ""],
                ["3", excel, "RESTORATION IN PROGRESS", "Fair", "Low", "Vacant", "", "", "4", "High Street", "Peterhead",
                 "Residential", "", "413000", "846000", excel, ""],
                ["4", excel, "AT RISK", "Fair", "Low", "Vacant", "No position", "", "", "", "", "", "", "", "", "", ""]]
        page = ('<form action="wwv_flow.accept?p_context=1505:400:99" method="post" name="wwv_flow" id="wwvFlowForm">'
                '<input type="hidden" name="p_flow_id" value="1505" id="pFlowId" /><input type="hidden" value="salty" id="pSalt" />'
                '<input type="hidden" name="DATASET" id="DATASET" value="BARR">'
                '<input type="hidden" data-for="DATASET" value="djVo&#x2F;Aw"></form>')
        book = xlsx([head, *rows])

        def answer(url, data, _headers):
            if url.endswith("/downloads/barr"):
                return Resp(text=page)
            self.assertEqual(url, "https://portal.historicenvironment.scot/apex/wwv_flow.accept?p_context=1505:400:99")
            sent = json.loads(data["p_json"])
            self.assertEqual(sent["pageItems"]["itemsToSubmit"], [{"n": "DATASET", "v": "BARR", "ck": "djVo/Aw"}])
            self.assertEqual((sent["salt"], data["p_flow_id"]), ("salty", "1505"))
            return Resp(content=book, headers={"Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                               "Content-Length": str(len(book))})
        found, requests = self.run_twice(registers.BuildingsAtRisk(), Web(answer))
        self.assertEqual(requests, 2)
        hall, doocot, house = (opendata._barr(r) for r in found)
        year = days_ago(400)[:4]
        self.assertEqual((hall["ref"], hall["name"], hall["weight"]), ("904642", "Whiteinch Burgh Hall, Glasgow", 24))
        self.assertEqual(hall["evidence"], f"Scotland's Buildings at Risk Register has it as vacant, in poor condition, at high "
                                           f"risk ({year}): \"City Property notes it will soon be put up to market.\"")
        self.assertEqual(hall["aliases"], ["Whiteinch Police Station (Former)"])
        self.assertEqual(hall["url"], "https://www.buildingsatrisk.org.uk/details/904642")
        self.assertEqual(_condition_from(hall["evidence"]), "At risk")
        self.assertEqual((doocot["kind"], doocot["weight"]), ("monument", 4))     # a dovecote, last heard of in 2012
        self.assertEqual((house["name"], house["weight"]), ("4 High Street, Peterhead", 6))
        self.assertEqual(_condition_from(house["evidence"]), "Being restored")
        cottage = opendata._barr({**found[0], "Name Of Building": "Bridge Keeper's Cottage"})
        self.assertEqual(cottage["kind"], "house")


    def test_closed_sports_centres(self):
        ended = int(datetime(TODAY.year - 2, 3, 1, tzinfo=timezone.utc).timestamp() * 1000)
        point = lambda lat, lng, **a: {"attributes": a, "geometry": {"x": lng, "y": lat}}      # noqa: E731
        closed = [point(51.0, -1.0, siteid=1, sitename="SOUTH MARSTON HOTEL (CLOSED)", posttown="SWINDON", recenddate=ended),
                  point(51.1, -1.0, siteid=2, sitename="21ST CENTURY LEISURE (CLOSED)", posttown="STOKE-ON-TRENT", recenddate=ended),
                  point(51.2, -1.0, siteid=3, sitename="OLD BATHS (CLOSED)", posttown="BATH", recenddate=ended),
                  point(51.3, -1.0, siteid=4, sitename="CURVES (CLOSED)", posttown="MELKSHAM", recenddate=ended),
                  point(51.4, -1.0, siteid=5, sitename="TOWN POOL (CLOSED)", posttown="TOWN", recenddate=ended)]
        gone = lambda site, kind, why="": point(0, 0, siteid=site, facilitytype=kind, closurereason=why, recenddate=ended)   # noqa: E731
        facilities = [gone(1, "Swimming Pool"), gone(1, "Squash Courts", "Financial - insolvency, facilities uneconomic etc"),
                      gone(2, "Sports Hall", "Unrepairable - fire damage"), gone(3, "Swimming Pool"),
                      gone(5, "Swimming Pool", "Strategic Review - facility/site to be replaced at existing site"),
                      gone(9, "Sports Hall")]                          # a hall closed at a school that's open
        opened = [point(51.2003, -1.0, siteid=30)]                     # the baths, under new management

        def answer(url, params, _headers):
            if "outStatistics" in params:
                return Resp(data={"features": [{"attributes": {"n": 5, "latest": ended}}]})
            if "returnCountOnly" in params:
                return Resp(data={"count": 1})
            rows = facilities if "Facility" in url else opened if params["where"].endswith("IS NULL") else closed
            return Resp(data={"features": rows})
        rows, requests = self.run_twice(opendata.ActivePlaces(), Web(answer))
        self.assertEqual(requests, 1)
        self.assertEqual([r["siteid"] for r in rows], [1, 2, 5])        # Curves had no more than a gym
        hotel, leisure, pool = (opendata._active_place(r) for r in rows)
        year = TODAY.year - 2
        # A hotel's leisure club, which says nothing of the hotel.
        self.assertEqual((hotel["name"], hotel["kind"], hotel["weight"]), ("South Marston Hotel, Swindon", "hotel", 12))
        self.assertEqual(hotel["evidence"], f"Sport England records this hotel's leisure club as shut in {year}, its owners had run out "
                                            "of money (it had squash courts and a pool; the hotel itself may be open)")
        self.assertNotIn("Closed", _condition_from(hotel["evidence"]) or "")
        club, baths = ({**rows[0], "sitename": n, "types": {"Swimming Pool"}, "reasons": {""}}
                       for n in ("BANNATYNE HEALTH CLUB (TOWER 42) (CLOSED)", "THE POOLS SWIMMING & HEALTH CENTRE (CLOSED)"))
        self.assertEqual([opendata._active_place(r)["weight"] for r in (club, baths)], [12, 22])
        self.assertEqual(_condition_from(opendata._active_place(baths)["evidence"]), f"Closed {year}")
        self.assertEqual((leisure["name"], leisure["kind"], leisure["weight"]),
                         ("21st Century Leisure, Stoke-on-Trent", "leisure centre", 24))
        self.assertEqual(_condition_from(leisure["evidence"]), "Fire damaged")
        self.assertIsNone(pool)                                          # knocked down for a new one
        old = opendata._active_place({**rows[0], "ended": int(datetime(2009, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)})
        self.assertEqual(old["weight"], 6)
        self.assertEqual(opendata._ni_defence({"DHR_Number": "9", "Site_Type": "pillbox", "Condition": "substantial_remains",
                                               "Site_Name": "Shane'S Castle Park"})["name"], "Pillbox, Shane's Castle Park")

    def test_northern_irelands_defences(self):
        def spot(ref, kind, lat, name=" ", left="substantial_remains", **kw):
            return {"geometry": {"type": "Point", "coordinates": [-6.0, lat]}, "properties": {
                "DHR_Number": ref, "Site_Name": name, "Townland": "the_creagh_etre", "Site_Type": kind, "Condition": left,
                "Land_Use_A": "pasture", "Date_Visit": 1634601600000, **kw}}
        record = {"features": [
            spot("1:1", "barracks", 54.5000, "Bishops Court Airfield"), spot("1:2", "operations_block", 54.5010, "Bishops Court Airfield"),
            spot("1:3", "runway", 54.5005, "Bishops Court Airfield"), spot("1:4", "pillbox", 54.5100, "Bishops Court Airfield"),
            spot("2", "roc_monitoring_post", 54.6), spot("3", "pillbox", 54.7, left="some_remains"),
            spot("4", "pillbox", 54.8, left="traces_only"), spot("5", "t2_hangar", 54.9, Land_Use_A="industrial_estate"),
            spot("6", "barracks", 54.95, Land_Use_A="army_barracks"),
            {"geometry": {"type": "Point", "coordinates": []}, "properties": {"Condition": "substantial_remains"}}]}

        def answer(url, _params, _headers):
            if "package_show" in url:
                return Resp(data={"result": {"resources": [{"format": "ZIP", "url": "https://x/a.zip"},
                                                           {"format": "GeoJSON", "url": "https://x/dhr_2026.geojson"}]}})
            return Resp(content=json.dumps(record).encode())
        rows, requests = self.run_twice(registers.DefenceHeritage(), Web(answer))
        self.assertEqual(requests, 1)
        leads = {i["ref"]: i for i in map(opendata._ni_defence, rows)}
        self.assertEqual(set(leads), {"1:2", "1:4", "2", "3", "5", "6"})    # the barracks go with the operations block
        block = leads["1:2"]
        self.assertEqual((block["name"], block["kind"], block["weight"]), ("Operations block, Bishops Court Airfield", "bunker", 26))
        self.assertEqual(block["evidence"], "Northern Ireland's Defence Heritage Record has an operations block here with substantial "
                                            "remains, and 1 more structure near it (surveyed 2021)")
        self.assertEqual(_condition_from(block["evidence"]), "Old military")
        self.assertEqual((leads["2"]["name"], leads["2"]["kind"]), ("ROC monitoring post, The Creagh Etre", "observation post"))
        self.assertEqual([leads[k]["weight"] for k in ("3", "5", "6")], [16, 14, 10])      # a ruin; a unit; the army's still


class GeographTests(unittest.TestCase):
    def test_which_captions_count(self):
        for title in ("Derelict farmhouse, Kyre Green", "Ruined old weaving shed and barn", "Seafield House, Abandoned",
                      "Fire Damaged Queens Head Public House, Surrex", "The Cedars hotel, now boarded up", "Empty pumping station",
                      "Derelict building at Byton"):
            self.assertEqual(geograph.matches(title), ("title", ""), title)
        for title in ("Disused railway near Shap", "Chapel Lane (disused), Bingham", "Derelict coaches at Wittersham Road station",
                      "Kyre Green farmhouse", "Site of derelict mill", "Former derelict barn, now restored", "Empty road",
                      "Abandoned farm equipment on Wickridge Hill", "Ruined castle, Roslin",
                      "Bridleway by disused mill race, Scotland Wood"):
            self.assertIsNone(geograph.matches(title), title)
        broad = "top:Derelict, Disused?top:Housing, Dwellings"
        self.assertEqual(geograph.matches("Pen-y-ddoyga Farm", f"{broad}?house (derelict)"), ("tag", "house (derelict)"))
        self.assertIsNone(geograph.matches("OS benchmark, 90 Coton Mount", broad))             # the broad tag alone
        self.assertEqual(geograph.matches("The Queensferry Hotel", broad, "Disused public house.")[0], "words")

    def test_wartime_structures(self):
        for title, kind, name in (
                ("Discovering RAF Ibsley: Battle Command Headquarters (5)", "bunker", "RAF Ibsley: Battle Command Headquarters"),
                ("WWII Hampshire - RAF Chilbolton Battle HQ  (1)", "bunker", "RAF Chilbolton Battle HQ"),
                ("Mid Wales WWII defences: RAF Morfa (Tywyn) - Battle HQ (1)", "bunker", "RAF Morfa (Tywyn) - Battle HQ"),
                ("ROC Monitoring Post, off Long Lane, Craven Arms", "observation post", "ROC Monitoring Post, off Long Lane, Craven Arms"),
                ("Pillbox beside the Gloucester and Sharpness Canal", "pillbox", "Pillbox beside the Gloucester and Sharpness Canal"),
                ("Flooded WW2 air raid shelter", "air raid shelter", "Flooded WW2 air raid shelter"),
                ("Former nuclear bunker, Town", "bunker", "Former nuclear bunker, Town")):
            self.assertEqual(geograph.matches(title), ("wartime", ""), title)
            lead = geograph.judge({"ref": "1", "photo": "2", "title": title, "on": days_ago(300), "by": "A", "why": "wartime", "photos": 1})
            self.assertEqual((lead["kind"], lead["name"]), (kind, name))
            self.assertGreaterEqual(lead["weight"], 20)
            self.assertEqual(_condition_from(lead["evidence"]), "Old military", title)
        for title in ("View from the pillbox", "Path past an air raid shelter", "Bunker on the 7th, Town Golf Club", "Pillbox museum, Town",
                      "Site of wartime pillbox", "Coal bunker", "Turquoise Nissen hut", "Blockhouse Cottages", "Pillbox Hill",
                      "Bunkers Hill", "Notice at the Secret Nuclear Bunker", "Radar station, Town"):
            self.assertIsNone(geograph.matches(title), title)
        old = geograph.judge({"ref": "1", "photo": "2", "title": "Pillbox, Town", "on": "2006-01-01", "by": "A", "why": "wartime", "photos": 1})
        self.assertEqual(old["weight"], 16)
        photo = {"by": "A", "why": "wartime", "on": "2015-10-08", "lng": -1.7687}
        places = geograph.spots({
            "1": {**photo, "title": "Discovering RAF Ibsley: Battle Command Headquarters (1)", "lat": 50.87856},
            "2": {**photo, "title": "Discovering RAF Ibsley: Battle Command Headquarters (11)", "lat": 50.88008},
            "3": {**photo, "title": "Pillbox", "lat": 50.89}, "4": {**photo, "title": "Pillbox", "lat": 50.8915}})
        self.assertEqual([(p["ref"], p["photos"]) for p in places], [("1", 2), ("3", 1), ("4", 1)])

    def test_a_bunker_in_the_national_trusts_woods(self):
        """RAF Ibsley's battle headquarters: mapped without a name, and a walk goes by it."""
        store, now = Store(Path(tempfile.mkdtemp()) / "t.db"), "2026-01-01T00:00:00+00:00"
        store.upsert_osm([
            {"osm_id": "node/1", "lat": 50.8785963, "lng": -1.7687832, "tags": {"military": "bunker"}, "edited": "2019-06-18"},
            {"osm_id": "relation/2", "lat": 50.88294, "lng": -1.76046, "extent_m": 1284.0, "edited": "2025-08-20",
             "tags": {"type": "route", "route": "foot", "operator": "National Trust", "name": "A Walk to the Huff Duff", "tourism": "yes"}}], now)
        lead = geograph.judge({"ref": "1", "photo": "2", "title": "Discovering RAF Ibsley: Battle Command Headquarters (5)",
                               "on": "2015-10-08", "by": "Mike Searle", "why": "wartime", "photos": 11})
        store.upsert_od([{"aliases": [], "reported": "2015-10-08", "reported_as": "photographed", **lead, "dataset": "geograph",
                          "lat": 50.878556, "lng": -1.768692}], now)
        build_sites(store)
        site, = store.query_sites(best=True)[1]
        self.assertEqual((site["name"], site["condition"], site["sources"]),
                         ("RAF Ibsley: Battle Command Headquarters", "Old military", "osm+geograph"))

    def table(self, *rows):
        return gzip.compress("".join("\t".join(r) + "\n" for r in rows).encode("cp1252"))

    def setUp(self):
        self.made = int((datetime.now(timezone.utc) - timedelta(days=1)).timestamp())
        base = self.table(
            ("gridimage_id", "user_id", "realname", "title", "moderation_status", "imagetaken", "grid_reference", "x", "y",
             "wgs84_lat", "wgs84_long", "reference_index"),
            ("10", "5", "Ann Walker", "Derelict farmhouse, Kyre Green", "geograph", days_ago(300), "SO6263", "1", "1",
             "52.271234", "-2.543210", "1"),
            ("11", "5", "Ann Walker", "Pen-y-ddoyga Farm", "geograph", "2012-05-00", "SO2510", "1", "1", "51.781234", "-3.083210", "1"),
            ("12", "6", "Bob Café", "View of Kyre Green", "geograph", days_ago(10), "SO6263", "1", "1", "52.271300", "-2.543300", "1"),
            ("13", "6", "Bob Café", "Derelict cottage, Kerry", "geograph", days_ago(10), "Q5060", "1", "1", "52.1", "-9.9", "2"))
        text = self.table(("gridimage_id", "imageclass", "comment", "tags"),
                          ("11", "", "Hillside farm.\\r\\nAbove the wall", "top:Derelict, Disused?farmhouse (derelict)"),
                          ("12", "", "", "top:Derelict, Disused"))
        # A day on: the house photographed again, ten metres off; a new one; and two taken back or renamed.
        row = ("({id},81352,'geograph','{title}','2026-12-30 09:15:20','','{taken}','2026-12-31 07:50:36',467,315,'SO6263',0,"
               "'{who}',1,'{words}',{lat},{lng},0,1148,0x00,0x00,'{tags}','cc-by-sa/2.0','',52.7,-4.0,3323553,16,NULL)").format
        self.day = gzip.compress(("LOCK TABLES `gridimage_search` WRITE;\nREPLACE INTO `gridimage_search` VALUES\n" + ",\n".join([
            row(id=20, title="Kyre Green\\'s derelict farmhouse, burnt out", taken=days_ago(1), who="Cy O''Neill", words="", lat=52.271320,
                lng=-2.543210, tags=""),
            row(id=21, title="Abandoned chapel, Town", taken=days_ago(1), who="Cy", words="It\\'s (sadly) going, fast", lat=52.5,
                lng=-2.5, tags="type:Geograph"),
            row(id=11, title="Pen-y-ddoyga Farm, restored", taken="2012-05-00", who="Ann Walker", words="", lat=51.781234,
                lng=-3.083210, tags="")]) + ";\nDELETE FROM gridimage_search WHERE gridimage_id IN (999,13);\n").encode())
        self.days = []

        def answer(url, _params, _headers):
            if url.endswith("files.json"):
                return Resp(data=[{"filename": "gridimage_search.x.full.mysql.gz", "size": 1, "time": self.made - 9 * 86400},
                                  {"filename": "gridimage_search.0.incremental.mysql.gz", "size": 1, "time": self.made - 86400},
                                  *self.days])
            if "incremental" in url:
                return Resp(content=self.day)
            made = datetime.fromtimestamp(self.made, timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
            return Resp(content=base if "base" in url else text, headers={"Last-Modified": made})
        self.web = Web(answer)
        self.tmp = Path(tempfile.mkdtemp())
        self.look = lambda: list(geograph.Geograph()(self.web, nothing, data_dir=self.tmp))

    def test_everything_once_then_each_days_changes(self):
        places = {p["ref"]: p for p in self.look()}
        self.assertEqual(set(places), {"10", "11"})                # not the view, nor the one in Kerry
        self.assertEqual(len(self.web.calls), 3)
        self.web.calls.clear()
        self.look()
        self.assertEqual(len(self.web.calls), 1)                   # nothing new: one request
        self.days.append({"filename": "gridimage_search.1.incremental.mysql.gz", "size": 1, "time": self.made + 86400})
        self.web.calls.clear()
        places = {p["ref"]: p for p in self.look()}
        self.assertEqual(len(self.web.calls), 2)
        self.assertEqual(set(places), {"10", "21"})                # the farm's been restored
        house = places["10"]                                        # the same place, by its latest photo
        self.assertEqual((house["photo"], house["photos"], house["by"]), ("20", 2, "Cy O'Neill"))
        lead = geograph.judge(house)
        self.assertEqual((lead["ref"], lead["kind"], lead["weight"]), ("10", "house", 20))
        self.assertEqual(lead["evidence"], f"A photo on Geograph by Cy O'Neill, {days_ago(1)}, one of 2 here: "
                                           "\"Kyre Green's derelict farmhouse, burnt out\"")
        self.assertEqual(lead["url"], "https://www.geograph.org.uk/photo/20")
        self.assertEqual(_condition_from(lead["evidence"]), "Fire damaged")

    def test_older_photos_say_less(self):
        photo = {"ref": "1", "photo": "1", "photos": 1, "title": "Derelict house", "by": "A", "why": "title", "on": days_ago(100)}
        weigh = lambda **kw: geograph.judge({**photo, **kw})["weight"]      # noqa: E731
        self.assertEqual([weigh(), weigh(on=days_ago(3000)), weigh(on="2009-01-01")], [20, 14, 6])
        self.assertEqual(weigh(title="Derelict barn"), 12)
        self.assertEqual(weigh(title="Ruined cottage"), 12)
        self.assertEqual(weigh(why="tag", said="house (derelict)"), 16)

    def test_a_photo_is_evidence_about_a_place_not_its_name(self):
        store, now = Store(self.tmp / "t.db"), "2026-01-01T00:00:00+00:00"
        photo = geograph.judge({"ref": "1", "photo": "1", "photos": 1, "title": "Derelict mill by the river", "by": "A",
                                "why": "title", "on": days_ago(100)})
        store.upsert_osm([{"osm_id": "way/1", "lat": 51.5, "lng": -0.12, "tags": {"building": "ruins", "name": "Old Mill"}}], now)
        store.upsert_od([{**photo, "dataset": "geograph", "lat": 51.5004, "lng": -0.12, "reported": photo["dates"][0][1]},
                         {**photo, "dataset": "geograph", "ref": "2", "lat": 51.6, "lng": -0.12,
                          "reported": photo["dates"][0][1]}], now)
        build_sites(store)
        sites = {s["key"]: s for s in store.full_sites(min_score=0)}
        self.assertEqual((sites["osm:way/1"]["name"], sites["osm:way/1"]["aliases"], sites["osm:way/1"]["sources"]),
                         ("Old Mill", [], "osm+geograph"))
        alone = sites["geograph:2"]
        self.assertEqual((alone["name"], alone["strength"], alone["vacancy"]), ("Derelict mill by the river", "good", 1))


class UpdaterTests(unittest.TestCase):
    def updater(self, key, fetch, **kw):
        tmp = Path(tempfile.mkdtemp())
        dataset = opendata.Dataset(key=key, label=key, licence="x", attribution="x", home="https://x", fetch=fetch,
                                   judge=lambda row: {"ref": row["ref"], "name": row["ref"], "kind": "mill", "evidence": "e",
                                                      "weight": 20, "url": None}, checks=True, **kw)
        patch = mock.patch.dict(opendata.DATASETS, {key: dataset})
        patch.start()
        self.addCleanup(patch.stop)
        log = []
        return Updater(Store(tmp / "t.db"), tmp, session_factory=lambda: None, log=log.append, sources=(key,)), log

    def test_nothing_new_leaves_everything_as_it_was(self):
        answers = [["a", "b"], None, ["a"]]

        def fetch(_session, _progress, cancel=None, state=None):
            rows = answers.pop(0)
            seen.check(state, "same" if rows is None or "b" in rows else "new")
            yield from ({"ref": r, "lat": 51.0, "lng": -1.0 + i} for i, r in enumerate(rows or []))
        up, log = self.updater("canmore", fetch)
        up.run("canmore")
        first = up.sites_version
        up.run("canmore")
        self.assertEqual(len(up.store.active_od()), 2)
        self.assertEqual(up.store.last_finished("canmore")["status"], "done")
        self.assertIsNone(up.state["canmore"]["error"])
        self.assertEqual(up.sites_version, first)                  # no need to rebuild the map for that
        self.assertTrue(log[-1].endswith("nothing new"))
        up.run("canmore")
        self.assertEqual([r["ref"] for r in up.store.active_od()], ["a"])      # a whole reading: b has gone
        with mock.patch.object(seen, "rules", lambda *a: "new rules"):
            answers.append(["a", "b"])                              # the same version, but it's judged differently now
            up.run("canmore")
        self.assertEqual(len(up.store.active_od()), 2)

    def test_only_whats_changed_takes_nothing_as_gone(self):
        answers = [["a", "b"], ["c"], []]

        def fetch(_session, _progress, cancel=None, state=None):
            seen.changed_since(state)
            yield from ({"ref": r, "lat": 51.0, "lng": -1.0 + ord(r)} for r in answers.pop(0))
        up, _ = self.updater("canmore", fetch)
        for refs in ("ab", "abc", "abc"):
            up.run("canmore")
            self.assertEqual("".join(r["ref"] for r in up.store.active_od()), refs)
            self.assertEqual(up.store.last_finished("canmore")["status"], "done")
        self.assertNotIn("partial", up.store.get_setting("seen_canmore"))

    def test_daily_from_when_it_started(self):
        up, _ = self.updater("canmore", lambda *a, **k: iter(()))
        crawl = up.store.start_crawl("canmore")
        up.store.set_crawl_status(crawl["id"], "done")
        self.assertEqual(up.status()["update_days"], 1)

        def times(started, finished):
            at = lambda hours: (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()     # noqa: E731
            with up.store.connect() as db:
                db.execute("UPDATE crawls SET started_at = ?, finished_at = ?", (at(started), at(finished)))
            return up.due_sources()
        self.assertEqual(times(23, 22), [])
        self.assertEqual(times(24.1, 20), ["canmore"])             # a day from its start, however long it took
        self.assertEqual(times(40, 6), [])                          # but a breather after one that took all day

    def test_one_heavy_job_at_a_time(self):
        import threading
        up, _ = self.updater("canmore", lambda *a, **k: iter(()))
        up._heavy.acquire()                                          # OpenStreetMap's being read...
        done = []
        t = threading.Thread(target=lambda: (up.rebuild(), done.append(up.sites_version)))
        t.start()
        t.join(5)
        self.assertEqual(done, [0])                                  # ...so a source's rebuild along the way is skipped
        t = threading.Thread(target=lambda: (up.rebuild(force=True), done.append(up.sites_version)))
        t.start()
        t.join(0.2)
        self.assertTrue(t.is_alive())                                # and one that's wanted waits its turn
        up._heavy.release()
        t.join(10)
        self.assertEqual(done, [0, 1])


class WikidataTests(unittest.TestCase):
    def test_only_whats_been_edited(self):
        tmp, session = Path(tempfile.mkdtemp()), FakeSession()
        up = Updater(Store(tmp / "t.db"), tmp, session_factory=lambda: session, log=lambda m: None, extract_url=EXTRACT_URL,
                     uk_bbox=(51.3, -0.35, 51.7, 0.1), sources=("wikidata",))
        up.polite_delay = up.intro_delay = 0
        up.run("wikidata")
        before = {r["qid"] for r in up.store.active_wd()}
        self.assertIn("Q1", before)
        lately = (datetime.now(timezone.utc) + timedelta(seconds=-1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        session.wikidata.append(wd_item("Q9", "Lost Colliery", -900, -900, "colliery", edited=lately))
        quarry = next(i for i in session.wikidata if i["qid"] == "Q1")
        quarry.update(label="Hillside Quarry (reopened)", edited=lately)
        mill = next(i for i in session.wikidata if i["qid"] == "Q4")
        session.wikidata.remove(mill)
        session.calls.clear()
        up.run("wikidata")
        now = {r["qid"]: r["label"] for r in up.store.active_wd()}
        self.assertEqual(set(now), before | {"Q9"})                 # the mill, gone but not "edited", waits for the month's end
        self.assertEqual(now["Q1"], "Hillside Quarry (reopened)")
        self.assertLessEqual(sum(1 for _, url in session.calls if "sparql" in url), 3)
        # Edited so that it's no longer our sort of thing.
        session.busy_next = 1
        original = session._wikidata
        session._wikidata = lambda q: original(q) if "VALUES" not in q else type(original(q))(200, {"results": {"bindings": []}})
        quarry["edited"] = (datetime.now(timezone.utc) + timedelta(seconds=-1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        up.run("wikidata")
        self.assertNotIn("Q1", {r["qid"] for r in up.store.active_wd()})
        self.assertIsNone(up.state["wikidata"]["error"])


OSC = """<?xml version='1.0' encoding='UTF-8'?>
<osmChange version="0.6" generator="tests">
  <create><node id="5" version="1" timestamp="2026-12-31T10:00:00Z" lat="51.45" lon="-0.15">
    <tag k="historic" v="pillbox"/><tag k="name" v="New Pillbox"/></node>
    <node id="6" version="1" timestamp="2026-12-31T10:00:00Z" lat="51.46" lon="-0.15"/></create>
  <modify><way id="100" version="2" timestamp="2026-12-31T10:00:00Z"><nd ref="10"/><nd ref="11"/>
      <tag k="building" v="yes"/><tag k="name" v="Mill Apartments"/></way>
    <way id="300" version="2" timestamp="2026-12-31T10:00:00Z"><nd ref="10"/><nd ref="11"/>
      <tag k="building" v="house"/><tag k="abandoned" v="yes"/></way>
    <way id="301" version="2" timestamp="2026-12-31T10:00:00Z"><nd ref="10"/><nd ref="11"/>
      <tag k="building" v="house"/><tag k="abandoned" v="yes"/></way></modify>
  <delete><node id="1" version="2" timestamp="2026-12-31T11:00:00Z" lat="51.5" lon="-0.12"/></delete>
</osmChange>"""


@unittest.skipUnless(HAVE_OSMIUM, "pyosmium not installed")
class OsmTests(unittest.TestCase):
    def test_the_whole_once_then_each_days_changes(self):
        tmp, session = Path(tempfile.mkdtemp()), FakeSession()
        boxes = {"way/300": {"minlat": 51.4, "minlon": -0.2, "maxlat": 51.401, "maxlon": -0.199}}       # 301's gone since
        asked = []

        def overpass(url, data=None, headers=None, timeout=None):
            asked.append(data["data"])
            return Resp(data={"elements": [{"type": k.split("/")[0], "id": int(k.split("/")[1]), "bounds": b}
                                           for k, b in boxes.items()]})
        session.post = overpass
        up = Updater(Store(tmp / "t.db"), tmp, session_factory=lambda: session, log=lambda m: None, extract_url=EXTRACT_URL,
                     sources=("osm",))
        files = []       # (number, what's in it)

        def changes_since(url, sequence, cancel=None):
            self.assertEqual(url, "https://updates.example")
            for number, xml in files:
                if number > sequence:
                    yield number, files[-1][0], "2026-12-31T21:00:00+00:00", gzip.compress(xml.encode()), "osc.gz"
        with mock.patch.object(extract, "replication", return_value=("https://updates.example", 40)), \
                mock.patch.object(extract, "changes_since", changes_since):
            up.run("osm")
            self.assertIsNone(up.state["osm"]["error"])
            self.assertIn("way/100", up.store.osm_ids())
            self.assertEqual(up.store.get_setting("seen_osm")["sequence"], 40)
            downloads = [u for _, u in session.calls if u == EXTRACT_URL]

            files.append((41, OSC))
            with mock.patch.object(osm, "extract_candidates", side_effect=AssertionError("the extract read again")):
                up.run("osm")
            self.assertIsNone(up.state["osm"]["error"])
            items = {i["osm_id"]: i for i in up.store.active_osm()}
            self.assertEqual(items["node/5"]["tags"]["name"], "New Pillbox")
            self.assertAlmostEqual(items["way/300"]["lat"], 51.4005)
            self.assertGreater(items["way/300"]["extent_m"], 50)
            self.assertEqual(items["way/300"]["edited"], "2026-12-31")
            for gone in ("way/100", "node/1", "way/301", "node/6"):     # converted, deleted, deleted since, never of interest
                self.assertNotIn(gone, items)
            self.assertIn("relation/200", items)                       # and what wasn't mentioned stands
            self.assertEqual(asked, ["[out:json][timeout:60];(way(id:300,301););out ids bb;"])
            self.assertEqual([u for _, u in session.calls if u == EXTRACT_URL], downloads)
            self.assertEqual(up.store.get_setting("seen_osm")["sequence"], 41)
            self.assertEqual(up.status()["sources"]["osm"]["data_as_of"], "2026-12-31T21:00:00+00:00")

            # Overpass down: tried again from the same place, not skipped.
            files.append((42, OSC.replace("51.45", "51.47")))
            session.post = mock.Mock(side_effect=RuntimeError("Overpass is busy"))
            for broken in (session.post, lambda *a, **k: Resp(data={"elements": [], "remark": "runtime error: timed out"})):
                session.post = broken
                with self.assertRaises(RuntimeError):
                    up.run("osm")
                self.assertEqual(up.store.get_setting("seen_osm")["sequence"], 41)
                self.assertIn("way/300", up.store.osm_ids())        # no answer isn't "it's gone"
            session.post = overpass
            up.run("osm")
            self.assertEqual(up.store.get_setting("seen_osm")["sequence"], 42)

    def test_too_far_behind_starts_again(self):
        tmp, session = Path(tempfile.mkdtemp()), FakeSession()
        up = Updater(Store(tmp / "t.db"), tmp, session_factory=lambda: session, log=lambda m: None, extract_url=EXTRACT_URL,
                     sources=("osm",))
        behind = [True]

        def changes_since(url, sequence, cancel=None):
            if sequence == 1:
                raise extract.TooOld("90 change files behind")
            return iter(())
        with mock.patch.object(extract, "changes_since", changes_since), \
                mock.patch.object(extract, "replication", side_effect=lambda pbf: ("https://u", 1 if behind[0] else 91)):
            up.store.set_setting("seen_osm", {"rules": seen.rules("osm.py"), "whole_on": days_ago(5), "url": "https://u",
                                              "sequence": 1})
            write_osm(tmp / "test-area.osm")
            behind[0] = False
            up.run("osm")
        self.assertIsNone(up.state["osm"]["error"])
        self.assertEqual(sum(1 for _, u in session.calls if u == EXTRACT_URL), 1)      # a fresh one
        self.assertEqual(up.store.get_setting("seen_osm")["sequence"], 91)

    def test_ids_are_looked_for_a_range_at_a_time(self):
        import osmium
        from array import array
        path = write_osm(Path(tempfile.mkdtemp()) / "a.osm")
        asked = []
        real = osmium.filter.IdFilter
        with mock.patch.object(osm, "ID_SPAN", 15), \
                mock.patch.object(osmium.filter, "IdFilter", lambda ids: asked.append(list(ids)) or real(ids)):
            found = [n.id for n in osm._by_id(str(path), osmium.osm.NODE, array("q", [1, 10, 20, 31, 999]))]
        self.assertEqual(found, [1, 10, 20, 31])
        self.assertEqual(asked, [[1, 10], [20], [31], [999]])


if __name__ == "__main__":
    unittest.main()
