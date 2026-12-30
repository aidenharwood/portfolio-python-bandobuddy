import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from bandobuddy import osm, wikidata
from bandobuddy.config import BEST
from bandobuddy.sites import build_sites
from bandobuddy.store import INDEX_COLUMNS, Store
from bandobuddy.vacancy import vacancy_reason
from bandobuddy.webapp import parse_filters


class VacancyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "test.db")
        self.filters = parse_filters({"best": ["1"], "vacancy": ["1"]})

    def add(self, n, **tags):
        self.store.upsert_osm([{"osm_id": f"way/{n}", "lat": 51 + n / 100, "lng": -1,
                                "tags": {"name": f"Mill {n}", **tags}}], "2026-01-01")

    def matches(self):
        return {s["name"] for s in self.store.full_sites(**self.filters)}

    def test_stream_and_rebuild(self):
        for n, tags in enumerate([{"building:condition": "derelict"}, {"building:use": "unoccupied"},
                                  {"vacant": "yes"}, {"description": "Boarded-up"},
                                  {"disused:building": "factory"}, {"building": "vacant"}]):
            self.assertTrue(osm.is_candidate([SimpleNamespace(k=k, v=v) for k, v in tags.items()]))
            self.add(n, **{"building": "factory", **tags})
        self.add(6, **{"disused:amenity": "pub", "building": "pub"})
        self.add(7, building="factory", name="Derelict Mill")
        self.add(8, building="factory", abandoned="yes", **{"survey:date": "2005-05-05"})
        self.add(9, building="factory", abandoned="yes", occupied="yes")
        self.add(10, building="factory", **{"disused:building": "factory", "shop": "bakery"})
        self.add(11, building="factory", description="Derelict mill, now occupied")
        build_sites(self.store)
        self.assertEqual(self.matches(), {f"Mill {i}" for i in range(6)})
        self.assertGreater(len(self.store.full_sites(best=True)), 6)

    def test_false_positive_tags(self):
        for text in ("not derelict", "no longer disused", "temporarily vacant", "vacant land",
                     "formerly abandoned", "was once derelict"):
            self.assertIsNone(osm.classify({"building": "yes", "description": text}), text)
        for tags in ({"abandoned:building": "no"}, {"vacant": "yes", "landuse": "grass"},
                     {"building": "demolished", "abandoned": "yes"}):
            self.assertIsNone(osm.classify(tags))

    def test_closure_and_land_do_not_confirm_vacancy(self):
        rows = [
            ("schools", "Closed in 2024"), ("scotland_vdl", "Scotland's land survey lists it as derelict"),
            ("nhs_estates", "500 of its 600 m² stand empty"), ("committees", "No longer derelict"),
            ("committees", "The mill stands empty"), ("nhs_estates", "The whole site is unoccupied"),
            ("scotland_vdl", "Scotland's land survey lists its buildings as vacant"),
        ]
        self.store.upsert_od([dict(dataset=src, ref=str(i), name=f"Mill {i}", kind="factory",
                                   lat=51 + i / 100, lng=-1, weight=25, evidence=text)
                              for i, (src, text) in enumerate(rows)], "2026-01-01")
        build_sites(self.store)
        self.assertEqual(self.matches(), {"Mill 4", "Mill 5", "Mill 6"})

    def test_freshness_belongs_to_the_direct_source(self):
        item = dict(source="committees", weight=22, reported="2010-01-01", evidence="The mill stands empty")
        site = {"open": [item, dict(item, evidence="Closed in 2026", reported="2026-01-01")],
                "osm": [], "wikidata": []}
        today = date(2026, 12, 30)
        self.assertIsNone(vacancy_reason(site, today))
        item["reported"] = "2025-01-01"
        self.assertEqual(vacancy_reason(site, today), item["evidence"])

    def test_wikidata_state_and_negative_evidence(self):
        self.assertIsNone(wikidata.classify("House", ["house"], [], None))
        self.assertIsNotNone(wikidata.classify("House", ["house"], ["not in use"], None))
        self.assertIsNone(wikidata.classify("House", ["house"], ["in use", "vacant"], None))
        for n in range(3):
            self.add(n, building="factory", abandoned="yes")
        self.store.upsert_wd([dict(qid=f"Q{i}", label=f"Mill {i}", types=["factory"], states=["disused"],
                                   ended=None, wiki=f"https://en.wikipedia.org/wiki/Mill_{i}",
                                   lat=51 + i / 100, lng=-1) for i in range(2)], "2026-01-01")
        self.store.save_intros({"Mill 0": "It was demolished in 2022.",
                                "Mill 1": "The disused factory was converted into flats."})
        build_sites(self.store)
        self.assertEqual(self.matches(), {"Mill 2"})

    def test_live_reports_and_withdrawal(self):
        self.add(1, building="factory", vacant="yes")
        build_sites(self.store)
        for tag in BEST["exclude_reports"]:
            built = self.store.sites_built()
            self.store.set_site_report("osm:way/1", {"tags": {tag: 1}})
            self.assertNotEqual(built, self.store.sites_built())
            self.assertFalse(self.matches())
            self.assertFalse(self.store.full_sites(best=True))
            self.store.set_site_report("osm:way/1", None)
            self.assertEqual(self.matches(), {"Mill 1"})

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_offline_parity(self):
        self.add(0, building="factory", vacant="yes")
        self.add(1, building="factory", vacant="yes")
        self.add(2, building="factory", **{"disused:amenity": "pub"})
        build_sites(self.store)
        self.store.set_site_report("osm:way/1", {"tags": {"lived-in": 1}})
        meta = dict(columns=INDEX_COLUMNS, rows=self.store.index_rows(), best=BEST, weak_below=20)
        js = (Path(__file__).parents[1] / "bandobuddy/static/localdb.js").read_text()
        js = "const self = {};\n" + js.replace("return { putIndex,", "return { filterOf, putIndex,")
        js += """
        const meta = JSON.parse(require('fs').readFileSync(0, 'utf8'));
        const {test,c} = self.LocalDB.filterOf(meta, new URLSearchParams('best=1&vacancy=1'));
        console.log(JSON.stringify(meta.rows.filter(test).map(r => r[c.name])));
        """
        names = subprocess.check_output(["node", "-e", js], input=json.dumps(meta), text=True)
        self.assertEqual(set(json.loads(names)), self.matches())
        self.assertEqual(self.matches(), {"Mill 0"})
