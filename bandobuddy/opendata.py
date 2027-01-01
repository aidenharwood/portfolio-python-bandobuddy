"""Open national registers: places OpenStreetMap and Wikidata miss.

Every dataset here is free to reuse with attribution, and each one says where to fetch it, which
records are worth keeping and how strong that evidence is. The updater treats them all the same,
so adding a register is a matter of describing it here.

A record in a national register means "this exists (or existed)", not "this is abandoned", so most
of them are weak leads. Military and underground records are the exception: an observation post or
a colliery shaft is disused by definition.
"""
from __future__ import annotations

import codecs
import csv
import io
import json
import math
import os
import re
import threading
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import urljoin

import requests

from . import committees, gazette, geograph, registers, seen
from .config import USER_AGENT
from .geo import bng_to_wgs84, haversine_m
from .osm import Cancelled

PAGE = 1000
TIMEOUT = 120
Progress = Callable[[str, int, "int | None"], None]
Records = Iterator[dict]


def _get(session: requests.Session, url: str, params: dict, post: bool = False) -> dict:
    headers = {"User-Agent": USER_AGENT}
    # POST for ArcGIS: a batch of object ids makes for a URL longer than servers accept.
    resp = (session.post(url, data=params, headers=headers, timeout=TIMEOUT) if post
            else session.get(url, params=params, headers=headers, timeout=TIMEOUT))
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError(f"{url} returned something that isn't JSON")
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"{url}: {data['error'].get('message', data['error'])}")
    return data


def _stop(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def _features(session: requests.Session, url: str, params: dict) -> list[dict]:
    return _get(session, f"{url}/query", {"outSR": "4326", "f": "json", **params}, post=True).get("features") or []


def _points(features: list[dict]) -> Records:
    """Where each record is. Layers hand this over as a point, (Canmore) a multipoint, or the middle of an outline."""
    for feature in features:
        geometry = feature.get("geometry") or {}
        centre = geometry if geometry.get("x") is not None else feature.get("centroid") or {}
        if centre.get("x") is not None:
            lng, lat = centre["x"], centre["y"]
        elif geometry.get("points"):
            lng, lat = geometry["points"][0][:2]
        else:
            continue
        yield {**feature.get("attributes", {}), "lat": lat, "lng": lng}


@dataclass
class ArcGIS:
    """A feature layer that pages through its results (Historic England and most others)."""

    url: str
    where: str = "1=1"
    fields: str = "*"
    batch: int = PAGE
    outlines: bool = False         # the layer has outlines, not points: ask for the middle of each

    def __call__(self, session: requests.Session, progress: Progress, cancel=None) -> Records:
        placed = {"returnGeometry": "false", "returnCentroid": "true"} if self.outlines else {}
        total = _get(session, f"{self.url}/query",
                     {"where": self.where, "returnCountOnly": "true", "f": "json"}).get("count")
        progress("downloading", 0, total)
        done, offset = 0, 0
        while True:
            _stop(cancel)
            features = _features(session, self.url, {"where": self.where, "outFields": self.fields,
                                                     "resultOffset": offset, "resultRecordCount": self.batch, **placed})
            for row in _points(features):
                yield row
                done += 1
            progress("downloading", done, total)
            if len(features) < self.batch:
                return
            offset += self.batch


@dataclass
class HeritageAtRisk:
    """Historic England's Heritage at Risk register: a layer of its own each year, named for it. The newest there is
    is read, so next year's is picked up when it comes out (each November)."""

    url: str = "https://services-eu1.arcgis.com/ZOdPfBS3aqqDYPUQ/arcgis/rest/services/HAR_{year}_OTHR_WGS84/FeatureServer/0"
    first: int = 2025

    def __call__(self, session: requests.Session, progress: Progress, cancel=None, state: dict | None = None) -> Records:
        for year in range(date.today().year, self.first - 1, -1):
            url = self.url.format(year=year)
            try:
                about = _get(session, url, {"f": "json"})
                break
            except RuntimeError as exc:      # not out yet; anything else going wrong isn't an older register's cue
                if "Invalid URL" not in str(exc) or year == self.first:
                    raise
        seen.check(state, f"{year} {(about.get('editingInfo') or {}).get('dataLastEditDate')}")
        layer = ArcGIS(url, where="HeritageCa IN ('Listed Building','Scheduled Monument')",
                       fields="List_Entry,HeritageCa,EntryName,URL,uid", outlines=True)
        for row in layer(session, progress, cancel):
            yield {**row, "year": year}


@dataclass
class ActivePlaces:
    """Sport England's Active Places: every sports facility in England, and those that have closed, when, and often why.
    Kept: sites where everything's closed, if there was a building worth the trip (a pool, a sports hall, a rink, courts;
    a closed gym is mostly a shop unit), unless it was to be rebuilt there, or another site's open on the same spot."""

    url: str = "https://services-eu1.arcgis.com/s9MgJChYyPlPX2Nk/arcgis/rest/services/GIS_Active_Places_Power_"
    sites: str = "Sites/FeatureServer/0"
    facilities: str = "Facility/FeatureServer/1"
    types: tuple = ("Swimming Pool", "Sports Hall", "Ice Rinks", "Squash Courts", "Indoor Bowls", "Indoor Tennis Centre",
                    "Ski Slopes")
    still_open_m: float = 60
    batch: int = 2000

    def __call__(self, session: requests.Session, progress: Progress, cancel=None, state: dict | None = None) -> Records:
        sites, facilities = self.url + self.sites, self.url + self.facilities
        closed = "closurereason IS NOT NULL"
        # The layers are made afresh every night, so their own dates say nothing: how many are closed, and the latest, do.
        latest = _get(session, f"{sites}/query", {"where": closed, "f": "json", "outStatistics": json.dumps([
            {"statisticType": "count", "onStatisticField": "siteid", "outStatisticFieldName": "n"},
            {"statisticType": "max", "onStatisticField": "recenddate", "outStatisticFieldName": "latest"}])})
        said = ((latest.get("features") or [{}])[0].get("attributes")) or {}
        seen.check(state, f"{said.get('n')} {said.get('latest')}" if said.get("n") else None)
        had: dict = {}
        kinds = ",".join(f"'{t}'" for t in self.types)
        for f in ArcGIS(facilities, where=f"facstatus='Closed' AND facilitytype IN ({kinds})", batch=self.batch,
                        fields="siteid,facilitytype,closurereason,recenddate")(session, progress, cancel):
            site = had.setdefault(f["siteid"], {"types": set(), "reasons": set(), "ended": 0})
            site["types"].add(f["facilitytype"])
            site["reasons"].add((f.get("closurereason") or "").strip())
            site["ended"] = max(site["ended"], f.get("recenddate") or 0)
        rows = [{**r, **had[r["siteid"]], "ended": had[r["siteid"]]["ended"] or r.get("recenddate")} for r in
                ArcGIS(sites, where=closed, fields="siteid,sitename,posttown,recenddate", batch=self.batch)(
                    session, progress, cancel) if r["siteid"] in had]
        # What's open now: a leisure centre that changed hands has a new record, and the old one's closed.
        cells: dict[tuple[int, int], list[tuple[float, float]]] = {}
        for r in ArcGIS(sites, where="closurereason IS NULL", fields="siteid", batch=self.batch)(session, progress, cancel):
            cells.setdefault((round(r["lat"], 2), round(r["lng"], 2)), []).append((r["lat"], r["lng"]))
        for row in rows:
            la, ln = round(row["lat"], 2), round(row["lng"], 2)
            if not any(haversine_m(row["lat"], row["lng"], *at) <= self.still_open_m
                       for dla in (-0.01, 0, 0.01) for dln in (-0.01, 0, 0.01)
                       for at in cells.get((round(la + dla, 2), round(ln + dln, 2)), ())):
                yield row


@dataclass
class ArcGISByIds:
    """A layer that won't page (Canmore). One query per search term to collect object ids - the
    server takes too long over a single query with every term in it - then fetch them in batches. Between
    whole readings, one query for what's been edited since the last look."""

    url: str
    wheres: list[str]
    fields: str = "*"
    batch: int = 400
    at_once: int = 4
    edited: str = ""               # the field saying when a record was last edited

    def __call__(self, session: requests.Session, progress: Progress, cancel=None, state: dict | None = None) -> Records:
        since = seen.changed_since(state) if self.edited else None
        wheres = [f"{self.edited} >= DATE '{since}'"] if since else self.wheres
        found: set[int] = set()
        for i, where in enumerate(wheres, 1):
            _stop(cancel)
            progress(f"looking up records ({i}/{len(wheres)})", 0, None)
            found.update(_get(session, f"{self.url}/query",
                              {"where": where, "returnIdsOnly": "true", "f": "json"}).get("objectIds") or [])
        ids = sorted(found)
        progress("downloading", 0, len(ids))
        done = 0
        batches = [ids[start:start + self.batch] for start in range(0, len(ids), self.batch)]
        fetch = lambda batch: _features(session, self.url, {"objectIds": ",".join(str(i) for i in batch),  # noqa: E731
                                                            "outFields": self.fields})
        with ThreadPoolExecutor(max_workers=self.at_once) as pool:      # in order, a few in flight at a time
            for features in pool.map(fetch, batches):
                _stop(cancel)
                for row in _points(features):
                    yield row
                    done += 1
                progress("downloading", done, len(ids))


@dataclass
class WFS:
    """A GeoServer WFS layer (DataMap Wales). Only the columns read, in big pages: the whole record with its
    geometry is several times the size, for 113,000 sites."""

    url: str
    layer: str
    batch: int = 5000
    fields: str = ""
    sort_by: str = "nprn"          # pages need a steady order
    where: str = ""                # a CQL filter, to ask for only what's wanted
    lat_field: str = "lat"
    lng_field: str = "long"
    edited: str = ""               # the field saying when a record was last edited, as text: "15/09/2025"

    def _edited_since(self, since: date) -> str:
        """Text dates can't be compared, but the months since can be looked for."""
        months, day = [], date.today().replace(day=1)
        while day >= since.replace(day=1):
            months.append(f"{self.edited} LIKE '%/{day:%m/%Y}'")
            day = (day - timedelta(days=1)).replace(day=1)
        return " OR ".join(months)

    def __call__(self, session: requests.Session, progress: Progress, cancel=None, state: dict | None = None) -> Records:
        since = seen.changed_since(state) if self.edited else None
        where = self._edited_since(since) if since else self.where
        params = {"service": "WFS", "version": "2.0.0", "request": "GetFeature", "typeName": self.layer,
                  "outputFormat": "application/json", "count": self.batch, "sortBy": self.sort_by}
        if self.fields:
            params["propertyName"] = self.fields
        if where:
            params["CQL_FILTER"] = where
        total, done, start = None, 0, 0
        while True:
            _stop(cancel)
            page = _get(session, self.url, {**params, "startIndex": start})
            total = total or page.get("totalFeatures") or page.get("numberMatched")
            features = page.get("features") or []
            for feature in features:
                props = feature.get("properties") or {}
                try:  # a few rows carry spreadsheet leftovers ("#VALUE!") instead of a position
                    lat, lng = float(props.get(self.lat_field)), float(props.get(self.lng_field))
                except (TypeError, ValueError):
                    continue
                yield {**props, "lat": lat, "lng": lng}
                done += 1
            progress("downloading", done, total if isinstance(total, int) else None)
            # On to the total it says it has: a server may give fewer to a page than asked for.
            done_all = start + len(features) >= total if isinstance(total, int) else len(features) < self.batch
            if not features or done_all:
                return
            start += len(features)


@dataclass
class PlanningData:
    """planning.data.gov.uk, which collects the registers English councils publish: the whole dataset as one
    file (20 MB for brownfield land), read as it arrives, rather than page after page of its API. Entries a
    council has taken off its register (an end date) are left out."""

    dataset: str
    url: str = "https://files.planning.data.gov.uk/dataset/{dataset}.csv"

    def __call__(self, session: requests.Session, progress: Progress, cancel=None, state: dict | None = None) -> Records:
        progress("downloading", 0, None)
        resp = session.get(self.url.format(dataset=self.dataset), timeout=TIMEOUT, stream=True,
                           headers={"User-Agent": USER_AGENT, **seen.conditional(state)})
        if resp.status_code == 304:
            raise seen.Unchanged()
        resp.raise_for_status()
        seen.check(state, resp.headers.get("ETag"))
        done = 0
        for i, row in enumerate(csv.DictReader(_lines(resp, "utf-8-sig"))):
            if i % 2000 == 0:
                _stop(cancel)
                progress("downloading", done, None)
            if row.get("end-date"):
                continue
            point = _point(row.get("point"))
            if point:
                yield {**row, "lat": point[0], "lng": point[1]}
                done += 1
        progress("downloading", done, done)


def _lines(resp, encoding: str) -> Iterator[str]:
    """A big text download, a line at a time, without holding it all."""
    pending = ""
    for chunk in codecs.iterdecode(resp.iter_content(1 << 16), encoding):
        pending += chunk
        *done, pending = pending.split("\n")
        for line in done:
            yield line + "\n"
    if pending:
        yield pending


def _grid_cell(e: float, n: float, size: float) -> tuple[int, int]:
    return int(e // size), int(n // size)


@dataclass
class SchoolsRegister:
    """Get Information about Schools (DfE): every school in England, open or closed, as one daily CSV
    of about 65 MB, read as it arrives. A closed school is only kept when no open school stands on the
    same spot (an academy carrying on in the same building), and one record per site: the latest."""

    url: str = "https://ea-edubase-api-prod.azurewebsites.net/edubase/downloads/public/edubasealldata{day}.csv"
    still_open_m: float = 100
    same_site_m: float = 60

    def __call__(self, session: requests.Session, progress: Progress, cancel=None, state: dict | None = None) -> Records:
        resp = None
        for back in range(8):          # published every morning; fall back a few days if it isn't out yet
            day = (date.today() - timedelta(days=back)).strftime("%Y%m%d")
            if state and state.get("version") == day:
                seen.check(state, day)           # nothing newer than the one last read
            r = session.get(self.url.format(day=day), headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT,
                            stream=True)
            if r.status_code == 200:
                resp = r
                break
        if resp is None:
            raise RuntimeError("Get Information about Schools hasn't published a download in the last week")
        seen.check(state, day)
        open_cells: dict[tuple[int, int], list[tuple[float, float]]] = {}
        closed: list[dict] = []
        for i, row in enumerate(csv.DictReader(_lines(resp, "cp1252"))):
            if i % 5000 == 0:
                _stop(cancel)
                progress("reading the register", i, None)
            try:
                e, n = float(row.get("Easting") or 0), float(row.get("Northing") or 0)
            except ValueError:
                continue
            if not e or not n:
                continue
            if row.get("EstablishmentStatus (name)") != "Closed":
                open_cells.setdefault(_grid_cell(e, n, self.still_open_m), []).append((e, n))
                continue
            closed.append({k: row.get(k) or "" for k in SCHOOL_FIELDS} | {"e": e, "n": n})

        def near(cells, e, n, metres):
            ci, cj = _grid_cell(e, n, metres)
            return any((e - x) ** 2 + (n - y) ** 2 <= metres ** 2
                       for di in (-1, 0, 1) for dj in (-1, 0, 1) for x, y in cells.get((ci + di, cj + dj), ()))

        closed = [c for c in closed if not near(open_cells, c["e"], c["n"], self.still_open_m)]
        closed.sort(key=lambda c: _school_closed(c) or date.min, reverse=True)
        kept: dict[tuple[int, int], list[tuple[float, float]]] = {}
        latest: list[dict] = []
        for c in closed:   # infant and junior schools that closed on one site are one place
            if near(kept, c["e"], c["n"], self.same_site_m):
                continue
            kept.setdefault(_grid_cell(c["e"], c["n"], self.same_site_m), []).append((c["e"], c["n"]))
            latest.append(c)
        for c in latest:
            lat, lng = bng_to_wgs84(c["e"], c["n"])
            yield {**c, "lat": lat, "lng": lng}
        progress("reading the register", len(latest), len(latest))


_ODS = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
_ODS_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}p"


def ods_rows(data: bytes, sheet: str) -> list[list[str]]:
    """The cells of one sheet of an OpenDocument spreadsheet, as text."""
    root = ET.fromstring(zipfile.ZipFile(io.BytesIO(data)).read("content.xml"))
    table = next((t for t in root.iter(f"{_ODS}table") if t.get(f"{_ODS}name") == sheet), None)
    if table is None:
        raise RuntimeError(f"The spreadsheet has no '{sheet}' sheet any more")
    rows = []
    for row in table.iter(f"{_ODS}table-row"):
        cells: list[str] = []
        blanks = 0      # held back: a row ends with blank cells "repeated" thousands of times
        for cell in row:
            if not cell.tag.endswith("table-cell"):
                continue
            text = "\n".join("".join(p.itertext()) for p in cell.iter(_ODS_TEXT))
            repeat = int(cell.get(f"{_ODS}number-columns-repeated", "1"))
            if not text:
                blanks += repeat
                continue
            cells.extend([""] * blanks + [text] * repeat)
            blanks = 0
        rows.append(cells)
    return rows


@dataclass
class ScotlandDerelictLand:
    """The Scottish Vacant and Derelict Land Survey's site register: one spreadsheet a year, linked
    from its publication page (the file name changes with the year)."""

    page: str = "https://www.gov.scot/publications/the-scottish-vacant-and-derelict-land-survey-site-register/"
    sheet: str = "Site_Register"

    def __call__(self, session: requests.Session, progress: Progress, cancel=None, state: dict | None = None) -> Records:
        headers = {"User-Agent": USER_AGENT}
        resp = session.get(self.page, headers=headers, timeout=TIMEOUT)
        resp.raise_for_status()
        link = re.search(r'href="([^"]+\.ods)"', resp.text)
        if not link:
            raise RuntimeError("The site register's spreadsheet isn't linked from its page any more")
        seen.check(state, link.group(1))         # one a year, under a name of its own
        _stop(cancel)
        survey = re.search(r"(20\d\d)", link.group(1))
        resp = session.get(urljoin(self.page, link.group(1)), headers=headers, timeout=TIMEOUT)
        resp.raise_for_status()
        rows = ods_rows(resp.content, self.sheet)
        at = next((i for i, r in enumerate(rows) if "Site Code" in r), None)
        if at is None:
            raise RuntimeError("The site register's columns have changed")
        header = rows[at]
        done = 0
        for cells in rows[at + 1:]:
            row = dict(zip(header, cells))
            try:
                lat, lng = bng_to_wgs84(float(row.get("East") or 0), float(row.get("North") or 0))
            except ValueError:
                continue
            if not row.get("Site Code"):
                continue
            yield {**row, "lat": lat, "lng": lng, "survey": survey.group(1) if survey else None}
            done += 1
        progress("reading the register", done, done)


# Words that make a demolition worth knowing about: the building's falling down, or empty.
RUNDOWN_WORDS = ("derelict", "dilapidated", "disused", "vacant", "redundant", "fire damaged", "abandoned", "ruinous",
                 "unsafe", "dangerous structure", "empty", "former")


# ...and words that make any application worth knowing about, demolition or not: a derelict chapel up for
# conversion is still standing, and falling down.
STATE_WORDS = ("derelict", "dilapidated", "ruinous", "fire damaged", "abandoned")
# A house begun and never finished, or finished and never lived in. Golden Hill, near Romsey: a replacement
# mansion approved in 2004, never occupied, and applied for as flats four times since. Few enough (about
# 120 since 2000) to ask for all of them each time.
STALLED_PHRASES = ("unfinished dwelling", "unfinished house", "unfinished building", "partially constructed dwelling",
                   "partially constructed house", "partially constructed building", "partially built dwelling",
                   "partially built house", "part built dwelling", "partly built dwelling", "partially completed dwelling",
                   "incomplete dwelling", "never been occupied", "never occupied",
                   # ...or one that can't be lived in, in so many words: "demolish existing uninhabitable house",
                   # "condemned as unfit for habitation". About 120 more since 2000.
                   "uninhabitable", "unfit for habitation", "unfit for human habitation")
# Living in a caravan on the plot while the house is done up: it couldn't be lived in then. Most are finished in a
# year or two, but not all: 3 Segensworth Road, Titchfield had a caravan "whilst the property is being renovated"
# in 2018, stood empty after, and was approved for demolition in 2024. About 500 since 2000, holiday parks and
# Traveller pitches among them (the judge drops those): two pages.
CARAVAN_SEARCH = " or ".join(f"{home} {work}" for home in ("caravan", '"mobile home"')
                             for work in ("renovated", "renovation", "renovating", "refurbishment", "refurbished"))

# A house approved for conversion into flats, and applied for again a year and a half later: the conversion was
# never done, and the house may well stand empty meanwhile. Golden Hill, Belbins, near Romsey: a mansion built in
# 2004 and never lived in, approved for conversion into flats in 2019 and 2022, and applied for again in 2025. About
# 12,000 since 2000, asked for in full the first time (date by date, under PlanIt's 5,000 a search), then only
# what's new each week. People revise their plans for houses they still live in, so it's a weak lead on its own.
CONVERSION_SEARCH = ('"conversion of existing house" flats or "conversion of house" flats or "conversion of existing '
                     'dwelling" flats or "conversion of existing house" dwellings or "conversion of house" dwellings')


# A building that's burned, in the words people use besides "fire damaged" (which STATE_WORDS has): about 900
# applications in five years. Most are to rebuild, but until then a burnt-out house stands empty.
FIRE_PHRASES = ('"destroyed by fire"', '"burnt out"', '"burnt down"', '"burned down"', '"gutted by fire"', '"extensive fire"',
                '"fire damage" house', '"fire damage" dwelling', '"fire damage" building')
FIRES_SINCE_DAYS = 5 * 365
# Knocking a building down needs no more than notice to the council, and the notice seldom says what state it's in: only
# that it's going, so most likely nobody's in it. A hundred or so a month, once the house extensions are left out.
NOTICE_SEARCH = ('"prior approval" demolition -extension or "prior notification" demolition -extension or '
                 '"notification of demolition"')
NOTICES_SINCE_DAYS = 180


def _quoted(words) -> list[str]:
    return [f'"{w}"' if " " in w else w for w in words]


def _planit_search(words=RUNDOWN_WORDS, states=STATE_WORDS) -> str:
    """PlanIt reads "a b or c d" as (a and b) or (c and d): demolition next to one of the words, in
    either form ("demolition" and "demolish" don't share a stem), or one of the state words alone."""
    pairs = [f"{verb} {w}" for w in _quoted(words) for verb in ("demolition", "demolish")]
    return " or ".join(pairs + _quoted(states))


@dataclass
class PlanIt:
    """UK PlanIt: planning applications scraped from council websites by one person, who asks that the
    API isn't hit more than about once a minute and isn't used to hoover up its data. So each look asks only for what
    was made, and what was decided, in the last fortnight (councils' are often a week or two reaching PlanIt): one
    search for the demolition of something described as derelict, empty or redundant, and one for houses unfinished,
    unlivable, being done up or burned. A page each, a minute apart. It builds up a picture as it goes.

    (Asking instead for every demolition application whose details changed lately found 4,756 in two
    days, mostly council sites being re-read: hours of pages a week, and past PlanIt's 5,000 limit.)

    The houses are few enough to ask for in full, back to 2000, which it does the first time and once a month.

    A house being done up, or one that couldn't be lived in or was never finished, should have been sorted out a
    year and a half on, and most have. So each of those is looked up again, by where it is, for anything applied
    for at the same house since: knocking it down, replacing it, or doing it up all over again says the work never
    got done. (3 Segensworth Road, Titchfield: a caravan on the plot while it was renovated in 2018, then an
    application to demolish the house in 2023.) A few hundred of them, a minute apart, a share each run; then each
    again only every six months. What's found is kept in the data folder."""

    url: str = "https://www.planit.org.uk/api/applics/json"
    search: str = _planit_search()
    days: int = 14                 # how far back each look goes
    windows: tuple = ("recent", "decided")   # made lately, and decided lately
    stalled: str = " or ".join(_quoted(STALLED_PHRASES))
    caravans: str = CARAVAN_SEARCH
    fires: str = " or ".join(FIRE_PHRASES)
    notices: str = NOTICE_SEARCH
    conversions: str = CONVERSION_SEARCH                     # all of them once: forty-odd pages
    since: str = "2000-01-01"
    slice_max: int = 4500          # PlanIt answers up to 5,000 a search: more, and the dates are split in two
    batch: int = 300
    gap_s: float = 61
    follow_ups: int = 90           # houses looked up again each week, at most: a dozen or so if it runs every day
    recheck_days: int = 182
    krad: float = 0.1              # how far around a house to look, in km: councils place one house differently

    FIELDS = ("name,uid,description,address,postcode,app_state,app_size,start_date,decided_date,"
              "location_x,location_y,link,url,area_name")

    def _wait(self, cancel, seconds: float) -> None:
        if (cancel or threading.Event()).wait(seconds):
            raise Cancelled()

    def _ask(self, session: requests.Session, params: dict, cancel, paced: dict) -> dict:
        """One request, a minute after the last."""
        for attempt in range(3):
            _stop(cancel)
            if paced["asked"]:
                self._wait(cancel, paced.pop("wait", self.gap_s))
            paced["asked"] = True
            resp = session.get(self.url, params={"pg_sz": self.batch, "select": self.FIELDS, "compress": "on", **params},
                               headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
            if resp.status_code != 429:
                resp.raise_for_status()
                return resp.json()
            try:   # too soon: wait as long as it says, and no less than our own gap
                paced["wait"] = max(self.gap_s, float(resp.headers.get("Retry-After") or 0))
            except ValueError:
                paced["wait"] = self.gap_s
        raise RuntimeError("PlanIt kept asking us to slow down; trying again next time")

    def _pages(self, session: requests.Session, params: dict, what: str, progress: Progress, cancel, paced: dict) -> Records:
        """Every application a search finds, placed."""
        page, done = 1, 0
        while True:
            data = self._ask(session, {"sort": "-start_date", "page": page, **params}, cancel, paced)
            records, total = data.get("records") or [], data.get("total")
            for row in records:
                if row.get("location_x") is not None and row.get("location_y") is not None:
                    yield {**row, "lat": float(row["location_y"]), "lng": float(row["location_x"])}
            done += len(records)
            progress(f"{what}, a minute between pages", done, total if isinstance(total, int) else None)
            if len(records) < self.batch or (isinstance(total, int) and done >= total):
                return
            page += 1

    def __call__(self, session: requests.Session, progress: Progress, cancel=None,
                 data_dir: Path | None = None) -> Records:
        path = Path(data_dir) / "planit_later.json" if data_dir else None
        memory = _load(path, {"checked": {}, "later": {}, "houses": {}, "whole_on": None, "ran_on": None, "searches": []})
        today, paced = date.today(), {"asked": False}
        whole = not memory["whole_on"] or date.fromisoformat(memory["whole_on"]) <= today - timedelta(days=seen.REREAD_DAYS)
        due: dict[str, tuple[str, dict]] = {}        # houses to look up again, and when they last were

        def due_again(key: str, row: dict) -> None:
            checked = memory["checked"].get(key) or ""
            if checked < (today - timedelta(days=self.recheck_days)).isoformat():
                due[key] = (checked, row)

        asks = [({"search": self.search, window: self.days}, {"recent": "new applications", "decided": "decisions"}[window])
                for window in self.windows]
        houses = [(self.stalled, {}, "unfinished and unlivable buildings"), (self.caravans, {}, "houses being done up"),
                  (self.fires, {"start_date": (today - timedelta(days=FIRES_SINCE_DAYS)).isoformat()}, "buildings that burned"),
                  (self.notices, {"start_date": (today - timedelta(days=NOTICES_SINCE_DAYS)).isoformat()},
                   "notices of demolition")]
        houses = [(search, dates, what) for search, dates, what in houses if search]
        # In full once a month, and the first time for a search that's new: then only what's new to it.
        in_full = [h for h in houses if whole or h[0] not in memory["searches"]]
        asks += [({"search": search, **dates}, what) for search, dates, what in in_full]
        if len(in_full) < len(houses):
            lately = " or ".join(h[0] for h in houses if h not in in_full)
            asks += [({"search": lately, window: self.days}, "houses unfinished, unlivable or burned, and notices")
                     for window in self.windows]
        for params, what in asks:
            for row in self._pages(session, params, what, progress, cancel, paced):
                key = str(row.get("name") or "")
                if memory["later"].get(key):
                    row["later"] = memory["later"][key]
                if key and (any(_house_state(_said(row))) or _burned(_said(row))):       # kept, to look up again in its time
                    memory["houses"][key] = {k: row.get(k) for k in (
                        "name", "address", "description", "app_state", "start_date", "decided_date", "url", "link", "lat", "lng")}
                yield row
        memory["searches"] = [h[0] for h in houses]
        if whole:
            memory["whole_on"] = today.isoformat()
        for key, row in memory["houses"].items():
            if _worth_a_second_look(row, today):
                due_again(key, {**row, **({"later": memory["later"][key]} if memory["later"].get(key) else {})})
        # Then houses approved for conversion into flats and applied for again since.
        if self.conversions:
            for row in self._conversions(session, progress, cancel, data_dir, paced):
                # ...each looked up again too: Golden Hill's next application was to knock it down and build 57
                # homes, which says nothing of flats, or of a building standing empty, for the searches to find.
                key = f"conversions/{row['house']}"
                if memory["later"].get(key):
                    row["later"] = memory["later"][key]
                due_again(key, row)
                yield row
        # Then the houses that should have been sorted out by now: those never looked up first, then the longest
        # since, and the newest applications before the oldest. A week's worth, or the share of it since the last run.
        gap = (today - date.fromisoformat(memory["ran_on"])).days if memory["ran_on"] else 7
        share = min(self.follow_ups, math.ceil(self.follow_ups * max(gap, 1) / 7))
        queue = sorted(due.items(), key=lambda kv: kv[1][1].get("start_date") or "", reverse=True)
        queue = sorted(queue, key=lambda kv: kv[1][0])[:share]
        for n, (key, (_, row)) in enumerate(queue, 1):
            later = self._since(session, row, cancel, paced)
            memory["checked"][key] = today.isoformat()
            if later:
                memory["later"][key] = later
            else:
                memory["later"].pop(key, None)
            _save(path, memory)
            progress("houses looked up again for anything since, a minute apart", n, len(queue))
            if later != (row.get("later") or []):
                yield {**row, "later": later}
        memory["ran_on"] = today.isoformat()
        _save(path, memory)

    def _conversions(self, session: requests.Session, progress: Progress, cancel, data_dir, paced: dict) -> Records:
        """Every application to convert a house into flats, kept in the data folder: all of them the first time,
        a slice of dates at a time (a stopped run carries on where it was), then the last fortnight's each run.
        Yields each house approved for conversion and applied for again since."""
        path = Path(data_dir) / "planit_conversions.json" if data_dir else None
        memory = _load(path, {"apps": {}, "pending": None, "backfilled": False})
        if memory["pending"] is None and not memory["backfilled"]:
            memory["pending"] = [[self.since, date.today().isoformat()]]

        def ask(params: dict) -> dict:
            return self._ask(session, {"search": self.conversions, "sort": "start_date", **params}, cancel, paced)

        def keep(records: list) -> None:
            for row in records:
                if row.get("location_x") is not None and row.get("location_y") is not None and row.get("name"):
                    memory["apps"][str(row["name"])] = {k: row.get(k) for k in (
                        "name", "address", "description", "app_state", "start_date", "decided_date", "url", "link",
                        "location_x", "location_y")}

        while memory["pending"]:           # the first time: every one, a slice of dates at a time
            start, end = memory["pending"][0]
            page = 1
            while True:
                data = ask({"start_date": start, "end_date": end, "page": page})
                total = data.get("total")
                if page == 1 and isinstance(total, int) and total > self.slice_max:
                    middle = (date.fromisoformat(start) + (date.fromisoformat(end) - date.fromisoformat(start)) / 2)
                    memory["pending"][:1] = [[start, middle.isoformat()],
                                             [(middle + timedelta(days=1)).isoformat(), end]]
                    break
                records = data.get("records") or []
                keep(records)
                progress("applications to convert houses into flats, a minute between pages", len(memory["apps"]),
                         None)
                if len(records) < self.batch or (isinstance(total, int) and page * self.batch >= total):
                    memory["pending"].pop(0)
                    break
                page += 1
            _save(path, memory)
        if not memory["backfilled"]:
            memory["backfilled"] = True
        else:                              # since: what's been applied for, and decided, lately
            for window in self.windows:
                page = 1
                while True:
                    records = ask({window: self.days, "page": page}).get("records") or []
                    keep(records)
                    if len(records) < self.batch:
                        break
                    page += 1
        _save(path, memory)
        yield from _converted_again(memory["apps"].values())

    def _since(self, session: requests.Session, row: dict, cancel, paced: dict) -> list[dict]:
        """What's been applied for at the same house since that says the work never got done."""
        data = self._ask(session, {"lat": row["lat"], "lng": row["lng"], "krad": self.krad,
                                   "start_date": (row.get("start_date") or "")[:10], "sort": "-start_date"},
                         cancel, paced)
        return [{k: r.get(k) for k in ("name", "description", "app_state", "start_date", "decided_date", "url")}
                for r in data.get("records") or []
                if r.get("name") != row.get("name") and (r.get("start_date") or "") > (row.get("start_date") or "")
                and _same_house(row.get("address"), r.get("address")) and _gave_up_on(r, row.get("start_date"))]


def _load(path: Path | None, empty: dict) -> dict:
    if path and path.exists():
        try:
            return {**empty, **json.loads(path.read_text(encoding="utf-8"))}
        except (OSError, ValueError):
            pass
    return empty


def _save(path: Path | None, data: dict) -> None:
    if path:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        tmp.replace(path)


_POINT = re.compile(r"POINT\s*\(\s*(-?[\d.]+)\s+(-?[\d.]+)\s*\)", re.I)


def _point(wkt: str | None) -> tuple[float, float] | None:
    m = _POINT.match((wkt or "").strip())
    return (float(m.group(2)), float(m.group(1))) if m else None


# -- judging records ---------------------------------------------------------------------------

# What a record is, and what it's worth as a lead. First match wins.
RECORD_TYPES = [
    (r"observation post|observer corps|\broc\b post|monitoring post", 25, "observation post"),
    (r"bunker|pillbox|blockhouse|gun emplacement|searchlight|anti[- ]aircraft|battery|air raid shelter", 25,
     "military structure"),
    (r"colliery|coal mine|\bmines?\b|mine shaft|mineshaft|\badit\b|quarry|quarries|limekiln|lime kiln", 22,
     "old workings"),
    (r"airfield|aerodrome|hangar|airship", 20, "airfield"),
    (r"tunnel|viaduct|railway station|signal box|engine shed|goods shed", 15, "railway structure"),
    (r"\bmills?\b|factory|\bworks\b|foundry|brewery|distillery|maltings|engine house|brickworks|gasworks"
     r"|pumping station|kiln|colliery", 15, "industrial building"),
    # A register listing a church or a big house says nothing about whether it's still in use.
    (r"asylum|sanatorium|workhouse|hospital|prison|barracks", 12, "institution"),
    (r"country house|mansion|castle|tower house|\bfolly\b", 10, "big house"),
]
_RECORD_TYPES = [(re.compile(rx, re.I), weight, kind) for rx, weight, kind in RECORD_TYPES]
# Something still stands, and it's a wreck: worth a little more.
_WRECK = re.compile(r"remains of|\bruin|derelict|disused|abandoned|former", re.I)
# Nothing left to see. "Site" on its own isn't enough: a "decoy site" or "mine site" is a place, not
# an absence.
_GONE = re.compile(r"\bsite of\b|\(site\)|demolish|destroyed|\bremoved\b|no longer extant|nothing (now )?remains"
                   r"|\blevelled\b|built over|\bobliterated\b", re.I)


# Words that say what a part of a name *is*: "Ackergill, Quadrant Observation Tower" is about the tower.
_FEATURE = re.compile("|".join(rx for rx, _, _ in RECORD_TYPES)
                      + r"|\btower\b|\bhall\b|\bstation\b|\bcamp\b|\bpit\b|\bincline\b|tramway|ropeway"
                      + r"|\btrack\b|\bbridge\b|chapel|church|\bhouse\b", re.I)
_SMALL_WORDS = {"of", "the", "and", "on", "in", "at", "by", "upon", "y", "yr"}
_ROMAN = re.compile(r"(?:i{1,3}|iv|vi{0,3}|ix|x)", re.I)
_ACRONYMS = {"roc", "raf", "mod", "nhs", "rc", "usaf", "ymca", "ywca", "gpo", "lms", "gwr", "lner", "hms", "acf",
             "atc", "hq", "ahq", "sfa", "ltpa", "dmc", "jscs", "jitg", "camhs", "cic"}


def _cased(word: str, first: bool) -> str:
    low = word.lower()
    if low in _ACRONYMS or (_ROMAN.fullmatch(low) and not first):
        return low.upper()
    if low in _SMALL_WORDS and not first:
        return low
    return low[:1].upper() + low[1:]


def tidy_name(name: str, shouting: bool = False) -> str:
    """Make a register's name read like a name. Canmore shouts ("LOCH OF BRECK, NORSE MILL") and
    both registers lead with the parish; lead with the thing instead, then where it is:
    "Coetgae, Abertillery, Former Opencast Mine" -> "Former Opencast Mine, Abertillery"."""
    name = re.sub(r"\s*\[[^\]]*\]", "", name or "")        # "[Disused]" is the condition, not the name
    if shouting:
        # Any letters (CAFÉ), and either apostrophe (VICTORIA’S).
        name = re.sub(r"[^\W\d_]+(?:['’][^\W\d_]+)?", lambda m: _cased(m.group(0), m.start() == 0), name.strip())
    parts = [p.strip() for p in re.sub(r"\s+,", ",", name).split(",") if p.strip()]
    feature = next((i for i in range(len(parts) - 1, -1, -1) if _FEATURE.search(parts[i])), None)
    if feature:                                              # found, and not already first
        parts = [parts[feature], parts[feature - 1]]
    return ", ".join(parts)


def sounds_gone(text: str) -> bool:
    """Does a record say the place isn't there any more?"""
    return bool(_GONE.search(text))


def judge_segments(site_type: str, name: str = "") -> tuple[int, str, str] | None:
    """Registers often list everything ever recorded on a spot ("FARMSTEAD (18TH CENTURY),
    OBSERVATION POST (20TH CENTURY)"). Take the first part that interests us, without its dates."""
    for raw in re.split(r"[,;]", site_type):
        verdict = judge_record(raw, name)      # with its brackets: "(SITE OF)" matters
        if verdict:
            return verdict[0], verdict[1], re.sub(r"\([^)]*\)", "", raw).strip().lower()
    return None


def judge_record(site_type: str, name: str = "") -> tuple[int, str] | None:
    """(weight, kind) for a register's own description of a place, or None if it isn't our sort of
    thing or isn't there any more. The name only says whether it's a wreck, or gone."""
    said = f"{site_type} {name}"
    if sounds_gone(said):
        return None
    for rx, weight, kind in _RECORD_TYPES:
        if rx.search(site_type):
            return (weight + 8 if _WRECK.search(said) else weight), kind
    return None


@dataclass
class Dataset:
    key: str
    label: str
    licence: str
    attribution: str
    home: str                     # the human page, for the credits
    fetch: Callable[..., Records]
    judge: Callable[[dict], dict | None]
    incremental: bool = False     # each run brings only what's new, so nothing it leaves out has gone
    every_days: int | None = None  # how often it's worth asking, if not the usual: a record that never changes
    opt_in: bool = False          # off unless BANDOBUDDY_<KEY>=1, or run by hand with `update --source`
    remembers: bool = False       # keeps notes in the data folder between runs (which reports it has read)
    checks: bool = False          # can tell when there's nothing new, or only give what is (seen.py)
    shortfall: Callable[[Path], "str | None"] | None = None   # what a finished run couldn't get, from those notes

    def enabled(self) -> bool:
        if not self.opt_in:
            return True
        return os.environ.get(f"BANDOBUDDY_{self.key.upper()}", "").strip().lower() in ("1", "true", "yes", "on")


def _dated(value) -> str | None:
    """A register's date as a day ("2024-06-28"): from ISO text, "28/06/2024", or ArcGIS's milliseconds."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value / 1000, timezone.utc).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return m.group(0)
    m = re.match(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", text)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
        except ValueError:
            return None
    m = re.match(r"(\d{4})$", text)
    return m.group(1) if m else None


def latest_date(dates) -> tuple[str | None, str | None]:
    """The most recent of a record's dates that isn't still to come, as (what, when). A bare year counts as its end
    once it's begun ("on the register in 2025" is later than "closed 2025-03-31")."""
    today = date.today().isoformat()
    past = [(what, when) for what, when in dates or () if when and (when if len(when) > 4 else f"{when}-01-01") <= today]
    if not past:
        return None, None
    return max(past, key=lambda d: d[1] + ("-12-31" if len(d[1]) == 4 else ""))


def _har(row: dict) -> dict | None:
    kinds = {"Listed Building": ("listed building", 25), "Scheduled Monument": ("scheduled monument", 15)}
    if row.get("HeritageCa") not in kinds:  # conservation areas and parks are whole districts, not places
        return None
    kind, weight = kinds[row["HeritageCa"]]
    name = (row.get("EntryName") or "").strip()
    return {
        "ref": str(row.get("List_Entry") or row.get("uid") or "").strip(),
        "name": name,
        "kind": kind,
        "evidence": f"Historic England has it on the Heritage at Risk register ({kind})",
        "weight": weight,
        "url": row.get("URL"),
        "dates": [("on the register in", str(row["year"]) if row.get("year") else None)],
    }


# What a building at risk was, where that says something about the trip: (HES's classification, kind, weight).
_BARR_KINDS = [(re.compile(rx, re.I), kind, bonus) for rx, kind, bonus in (
    (r"dovecot|doocot|mausoleum|ice ?house|boat ?house|walled garden|sundial", "monument", -10),
    (r"\bhouse\b|cottage|\blodge\b|\bvilla\b|tenement", "house", 0),
    (r"funerary|monument|bridge|\bgate", "monument", -10),
    (r"church|chapel|religion", "chapel", 0), (r"school|education", "school", 2), (r"hospital|health|asylum", "hospital", 4),
    (r"hotel|inn", "hotel", 2), (r"industrial|mill|factory|distiller|brewer", "industrial building", 2),
    (r"farm", "farm buildings", -4), (r"castle|tower house|mansion|country house|estate", "big house", 2),
    (r"defence|barracks|drill hall", "military building", 2), (r"station|railway|transport", "railway structure", 0),
    (r"cinema|theatre|recreation", "cinema", 2), (r"residential|cottage|house", "house", 0),
    (r"commercial|shop", "commercial building", -2))]


def _barr(row: dict) -> dict | None:
    """A building on Scotland's Buildings at Risk Register. Paused in 2024: the older its last note, the likelier it's
    been saved or lost since."""
    get = lambda name: re.sub(r"\s+", " ", row.get(name) or "").strip()    # noqa: E731
    condition, risk, occupied = get("Condition Text").lower(), get("Category Of Risk Text").lower(), get("Occupancy Text")
    noted = registers.excel_day(get("Latest Dev History Event Date")) or registers.excel_day(get("Event Date"))
    street = " ".join(x for x in (get("House Number"), get("Street")) if x)
    town = get("Town") or get("Locality")
    name = get("Name Of Building") or street or "Building"
    place = f"{name}, {town}" if town and town.lower() not in name.lower() else name
    said = f"{get('Classification Broad Text')} {get('Classification Narrow Text')}"
    kind, bonus = next(((k, b) for text in (name, said) for rx, k, b in _BARR_KINDS if rx.search(text)), ("building", 0))
    years = _years_since(noted) if noted else 99
    state = {"Vacant": "vacant", "Part": "partly occupied", "Full": "occupied"}.get(occupied)
    if get("Category Text") != "AT RISK":
        weight, evidence = 6, "records restoration in progress"
    else:
        weight = {"Vacant": 24, "Part": 14, "Full": 6}.get(occupied, 16) + bonus
        if years > 10:
            weight -= 10
        elif years > 5:
            weight -= 4
        about = ", ".join(x for x in (state, f"in {condition} condition" if condition not in ("", "ruinous") else condition,
                                      f"at {risk} risk" if risk else "") if x)
        evidence = f"has it as {about}" if about else "lists it"
    note = get("Latest Dev History Notes")
    return {
        "ref": get("Event Id"),
        "name": place[:100],
        "kind": kind,
        "aliases": [a.strip() for a in get("Other Name").split(";") if a.strip()][:4],
        "weight": max(weight, 4),
        "evidence": f"Scotland's Buildings at Risk Register {evidence}" + (f" ({noted[:4]})" if noted else "")
                    + (f": \"{_excerpt(note, None, 160)}\"" if note else ""),
        "url": f"https://www.buildingsatrisk.org.uk/details/{get('Event Id')}",
        "dates": [("last noted on the register", noted)],
    }


# What a closed sports site was, by its name: many were a hotel's, a school's or a works' as much as anything.
_SPORTS_KINDS = [(re.compile(rx, re.I), kind) for rx, kind in (
    (r"\bschools?\b|college|(?<!fitness )academy|universit|campus", "school"), (r"\bhotel\b|\binn\b", "hotel"),
    (r"church|chapel", "chapel"), (r"barracks|\braf\b|\barmy\b|garrison|\bcamp\b", "military building"),
    (r"hospital", "hospital"), (r"hall\b|community centre|social club|youth", "hall"))]
# A business in a unit or an office block, which the next one takes on: not a building left empty.
_HEALTH_CLUB = re.compile(r"health (?:(?:and|&) (?:fitness|leisure|racquets?) )?club|(?:leisure|country|racquets?) club|fitness|\bgyms?\b"
                          r"|\bspa\b|virgin active|bannatyne|everlast|david lloyd|esporta|\bdw\b|nuffield|bodyworks", re.I)
_SPORTS_REASONS = (("fire", "after fire damage"), ("vandalism", "after vandalism"), ("flood", "after flood damage"),
                   ("not being replaced", "not being replaced"), ("another site", "replaced somewhere else"),
                   ("insolvency", "its owners had run out of money"))


def _active_place(row: dict) -> dict | None:
    """A sports or leisure centre Sport England records as closed. The building may stand empty, or be something else by
    now: the longer ago, the likelier."""
    reasons = " | ".join(row["reasons"]).lower()
    if "existing site" in reasons or "redevelopment" in reasons:      # knocked down for a new one, or for homes
        return None
    ended = _dated(row.get("ended"))
    name = _title(re.sub(r"\s*\(closed\)\s*", " ", row.get("sitename") or "", flags=re.I).strip())
    name = re.sub(r"(?<=\d)(?:St|Nd|Rd|Th)\b", lambda m: m.group(0).lower(), name)         # "21St Century Leisure"
    town = _title((row.get("posttown") or "").strip())
    types = sorted(t.lower() for t in row["types"])
    kind = next((k for rx, k in _SPORTS_KINDS if rx.search(name)), None) or (
        "swimming pool" if types == ["swimming pool"] else "ice rink" if "ice rinks" in types else "leisure centre")
    years = _years_since(ended) if ended else 99
    weight = 20 if years <= 5 else 14 if years <= 10 else 6
    if years <= 10 and {"swimming pool", "ice rinks"} & set(types):    # a shell that's hard to use for anything else
        weight += 2
    why = next((said for word, said in _SPORTS_REASONS if word in reasons), None)
    if why in ("after fire damage", "after vandalism", "after flood damage") and years <= 10:
        weight += 4
    elif kind == "hotel" or _HEALTH_CLUB.search(name):
        weight = min(weight, 12)
    had = {"swimming pool": "a pool", "sports hall": "a sports hall", "ice rinks": "an ice rink", "squash courts": "squash courts",
           "indoor bowls": "indoor bowls", "indoor tennis centre": "indoor tennis", "ski slopes": "a ski slope"}
    listed = [had.get(t, t) for t in types]
    listed = ", ".join(listed[:-1]) + " and " + listed[-1] if len(listed) > 1 else listed[0]
    what = "it as closed"
    if kind == "hotel":                     # only its leisure club's on record
        what, listed = "this hotel's leisure club as shut", f"{listed}; the hotel itself may be open"
    return {
        "ref": str(row.get("siteid") or ""),
        "name": f"{name}, {town}" if town and town.lower() not in name.lower() else name,
        "kind": kind,
        "weight": weight,
        "evidence": f"Sport England records {what}{f' in {ended[:4]}' if ended else ''}{f', {why}' if why else ''} (it had {listed})",
        "url": None,
        "dates": [("its leisure club shut" if kind == "hotel" else "closed", ended)],
    }


def _ni_defence(row: dict) -> dict | None:
    """A wartime or Cold War structure in Northern Ireland with something of it standing, and how many more there are
    round it: an airfield can have a hundred."""
    label, kind, weight = registers.dhr_kind(row["Site_Type"])
    if row["Condition"] == "some_remains":
        weight -= 8
    use = row.get("Land_Use_A") or ""
    if re.search(r"army_barracks|airport|prison", use):                # the army's, or a working airport's, yet
        weight = min(weight, 10)
    elif re.search(r"industrial|farmyard|housing|urban", use) and kind == "military building":
        weight = min(weight, 14)                                       # somebody's store, as like as not
    place = re.sub(r"(?<=\w)['’]S\b", "'s", (row.get("Site_Name") or "").strip()) or re.sub(r"_+", " ", row.get("Townland") or "").strip().title()
    seen_on = _dated(row.get("Date_Visit"))
    left = {"substantial_remains": "with substantial remains", "some_remains": "with some remains"}[row["Condition"]]
    more = row.get("others") or 0
    return {
        "ref": row["DHR_Number"],
        "name": f"{label[:1].upper()}{label[1:]}, {place}" if place else f"{label[:1].upper()}{label[1:]}",
        "kind": kind,
        "weight": max(weight, 4),
        "evidence": f"Northern Ireland's Defence Heritage Record has {_a(label)} here {left}"
                    + (f", and {more} more structure{'s' if more > 1 else ''} near it" if more else "")
                    + (f" (surveyed {seen_on[:4]})" if seen_on else ""),
        "url": None,
        "dates": [("surveyed", seen_on)],
    }


_BUILT = re.compile(r"complete|completed|built out|under construction|now built|development finished", re.I)


def _brownfield(row: dict) -> dict | None:
    name = (row.get("site-address") or row.get("name") or "").strip()
    notes = (row.get("notes") or "").strip()
    if _BUILT.search(notes):  # the register keeps sites after they're developed
        return None
    return {
        "ref": str(row.get("entity") or row.get("reference") or "").strip(),
        "name": name.split(",")[0][:120] if name else "",
        "kind": "brownfield land",
        "evidence": "On the council's brownfield land register" + (f": {notes[:120]}" if notes else ""),
        "weight": 10,
        "url": row.get("site-plan-url") or None,
        "dates": [("first on the register", _dated(row.get("start-date"))),
                  ("register entry updated", _dated(row.get("entry-date")))],
    }


def _canmore(row: dict) -> dict | None:
    raw = (row.get("NMRSNAME") or "").strip()
    verdict = judge_segments(row.get("SITETYPE") or "", raw)
    name = tidy_name(raw, shouting=True)
    aliases = [tidy_name(a, shouting=True) for a in (row.get("ALTNAME") or "").split(";") if a.strip()]
    if not verdict:
        return None
    weight, kind, what = verdict
    return {
        "ref": str(row.get("CANMOREID") or row.get("SITENUMBER") or "").strip(),
        "name": name,
        "kind": kind,
        "evidence": f"Canmore records {_a(what)} here",
        "aliases": [a for a in aliases if a and a != name],
        "weight": weight,
        "url": row.get("URL"),
        "dates": [("recorded", _dated(row.get("ENTRYDATE"))), ("record updated", _dated(row.get("LASTUPDATE")))],
    }


def _coflein(row: dict) -> dict | None:
    raw = (row.get("name") or "").strip()
    verdict = judge_segments(row.get("site_type") or "", raw)
    name = tidy_name(raw)
    if not verdict:
        return None
    weight, kind, what = verdict
    return {
        "ref": str(row.get("nprn") or "").strip(),
        "name": name,
        "kind": kind,
        "evidence": f"Coflein records {_a(what)} here",
        "weight": weight,
        "url": row.get("url_en"),
        "dates": [("record updated", _dated(row.get("lastupdate")))],
    }


SCHOOL_FIELDS = ("URN", "EstablishmentName", "TypeOfEstablishment (name)", "PhaseOfEducation (name)",
                 "ReasonEstablishmentClosed (name)", "CloseDate", "Town")
# Closed, as in the building stopped being a school. Not conversions to academies or new sponsors (the
# school carries on under a new number), and not records closed in error.
SCHOOL_CLOSURES = {"Closure", "Close Nursery School", "Result of Amalgamation/Merger", "Not applicable", "",
                   "Fresh Start", "De-registered", "Does not meet criteria for registration"}
# Not a building in England, or not a school building of its own.
SCHOOL_ELSEWHERE = {"Welsh establishment", "Offshore schools", "Service children's education",
                    "Higher education institutions", "Miscellaneous", "Online provider", "British schools overseas",
                    "Institution funded by other government department"}


def _school_closed(row: dict) -> date | None:
    try:
        day, month, year = (int(x) for x in (row.get("CloseDate") or "").split("-"))
        closed = date(year, month, day)
    except ValueError:
        return None
    return closed if closed.year >= 1950 else None   # 1900 means "not recorded"


def _school(row: dict) -> dict | None:
    if row.get("TypeOfEstablishment (name)") in SCHOOL_ELSEWHERE \
            or row.get("ReasonEstablishmentClosed (name)") not in SCHOOL_CLOSURES:
        return None
    closed = _school_closed(row)
    years = (date.today() - closed).days / 365.25 if closed else None
    # Recently closed schools are the ones most likely to be standing empty; long-closed ones have
    # usually been sold, converted or knocked down.
    weight = 22 if years is not None and years <= 5 else 15 if years is not None and years <= 15 else 8
    kinds = f"{row.get('TypeOfEstablishment (name)', '')} {row.get('PhaseOfEducation (name)', '')}".lower()
    kind = ("nursery school" if "nursery" in kinds else "special school" if "special" in kinds
            else "school (pupil referral unit)" if "referral" in kinds else "school")
    merged = row.get("ReasonEstablishmentClosed (name)") == "Result of Amalgamation/Merger"
    when = f"closed in {closed.year}" if closed else "closed"
    return {
        "ref": str(row.get("URN") or "").strip(),
        "name": (row.get("EstablishmentName") or "").strip(),
        "kind": kind,
        "evidence": f"The Department for Education records it as {when}"
                    + (", merged into another school" if merged else ""),
        "weight": weight,
        "url": f"https://get-information-schools.service.gov.uk/Establishments/Establishment/Details/{row.get('URN')}",
        "dates": [("closed", closed.isoformat() if closed else None)],
    }


# What a Scottish derelict site used to be: (kind, how much more interesting that makes it).
VDL_USES = {
    "Defence": ("military site", 8), "Mineral Activity": ("old workings", 5), "Manufacturing": ("industrial site", 5),
    "Other General Industry": ("industrial site", 4), "Education": ("school", 5),
    "Community & Health": ("hospital or community building", 5), "Residential - Hotels, Hostels etc": ("hotel", 5),
    "Recreation & Leisure": ("leisure site", 3), "Transport": ("transport depot", 3), "Utilities": ("utility works", 3),
    "Offices": ("offices", 2), "Retailing": ("shops", 0), "Storage": ("warehouse or storage yard", 0),
    "Agriculture": ("farm buildings", 0), "Residential - Housing": ("residential buildings", 0),
}


def _vdl(row: dict) -> dict | None:
    site_type = (row.get("Site Type") or "").strip()
    use = (row.get("Previous Use of Site") or "").strip()
    kind, bonus = VDL_USES.get(use, ("site", 0))
    if site_type == "Vacant Land":
        weight = 6       # cleared ground: nothing standing, usually
    elif "Buildings" in site_type:
        weight = 22 + bonus
    else:                # derelict: damaged land, sometimes with ruins on it
        weight = 16 + bonus
    since = (row.get("Period when site became Vacant or Derelict") or "").strip()
    # Said so the condition comes out right: derelict, empty buildings, or a cleared plot.
    state = ("it as cleared vacant land" if site_type == "Vacant Land"
             else "its buildings as vacant" if "Buildings" in site_type else "it as derelict")
    said = state + (f" since {since}" if since and since != "Unknown" else "") \
        + (f", previously {use.lower()}" if use and use not in ("Unknown", "Other") else "")
    name = tidy_name(row.get("Site Name (If Supplied)") or "", shouting=True) \
        or tidy_name((row.get("Address (If Supplied)") or "").split(",")[0], shouting=True)
    return {
        "ref": f"{(row.get('Planning Authority') or '').strip()}:{(row.get('Site Code') or '').strip()}",
        "name": name,
        "kind": kind,
        "evidence": f"Scotland's land survey lists {said}",
        "weight": weight,
        "url": None,
        "dates": [("land survey of", row.get("survey"))],
    }


# A building that's falling down, or empty, is worth a look before it goes.
_RUNDOWN = re.compile(r"derelict|dilapidated|disused|vacant|redundant|fire[- ]damaged|abandoned|ruinous|unsafe"
                      r"|dangerous (structure|building)|empty|\bformer\b", re.I)
# ...a garage, a conservatory or the house itself being replaced isn't.
_SMALL_JOB = re.compile(r"demoli\w*\s+(?:of\s+)?(?:the\s+|an?\s+)?(?:existing\s+)?(?:[\w-]+\s+){0,4}?"
                        r"(garages?|conservatory|extensions?|porch|outbuildings?|sheds?|outhouses?|car ?ports?|walls?"
                        r"|chimneys?|lean[- ]to|summer ?house|greenhouse|boundary|fence|stables?|annexe?|canopy"
                        r"|kiosk|porta[ck]abins?|bungalows?|dwelling(?:house)?s?|(?<!public )houses?|garden room"
                        r"|glasshouse)\b", re.I)
# Only "former" or "empty" says less than "derelict" or "fire damaged" does.
_FALLING_DOWN = re.compile(r"derelict|dilapidated|disused|redundant|fire[- ]damaged|abandoned|ruinous|unsafe"
                           r"|dangerous (structure|building)", re.I)
# What it was, when the description says: "demolition of the former Red Lion public house".
_PLANNED_KINDS = [
    (re.compile(r"public house|\bpub\b|\binn\b|\btavern\b", re.I), "pub"),
    (re.compile(r"chapel|church", re.I), "chapel"),
    (re.compile(r"hotel", re.I), "hotel"),
    (re.compile(r"school", re.I), "school"),
    (re.compile(r"cinema|theatre", re.I), "cinema"),
    (re.compile(r"\bclub\b|social club|working men", re.I), "club"),
    (re.compile(r"care home|nursing home", re.I), "care home"),
    (re.compile(r"\bbank\b", re.I), "bank"),
    (re.compile(r"shipyard|boatyard|dockyard", re.I), "shipyard"),
    (re.compile(r"farm|barns?\b", re.I), "farm buildings"),
    (re.compile(r"warehouse|industrial|commercial|offices?\b", re.I), "industrial building"),
]
_PLANIT_DECIDED = {"Permitted": "approved", "Conditions": "approved", "Rejected": "refused",
                   "Withdrawn": "withdrawn", "Referred": "referred", "Unresolved": "undecided"}
# About an earlier application ("Discharge of condition 8 from 21/01856/O: demolition of disused bus
# depot...", "An application under Section 96A for a non-material amendment..."): that demolition was
# approved, and the work is getting going.
_FOLLOW_UP = re.compile(r"^\W*(?:application for |request for |proposed )?(?:the )?(?:discharge|details reserved"
                        r"|approval of (?:details|reserved matters)|reserved matters|confirmation)"
                        r"|discharge of conditions?|details (?:of|reserved by|for) conditions?\b|details pursuant to"
                        r"|submitted pursuant to"
                        r"|non[- ]material amendment"
                        r"|minor material amendment|variation of conditions?|removal of conditions?"
                        r"|\bs(?:ection|\.)? ?96a\b", re.I)
_POSTCODE = re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2}\b", re.I)
# Not a decision on anything: advice before applying, or a certificate that something would be lawful.
_NO_DECISION = re.compile(r"\bpre[- ]?app(?:lication)?\b|certificate of lawful|lawful development"
                          r"|screening opinion|scoping opinion", re.I)


# A building begun and never finished, or finished and never lived in.
_STALLED = re.compile(r"\b(?:unfinished|incomplete|partially (?:constructed|built|completed)|part[- ]built|partly built)"
                      r"\s+(?:dwelling|house|home|building)s?\b|\bnever (?:been )?occupied\b", re.I)
# A house that can't be lived in, said of the house: not of a loft, an annexe or a garage.
_UNLIVABLE = re.compile(r"\b(?:uninhabitable|uninhabited|unfit for (?:human )?habitation)\b", re.I)
_PARTS = (r"(?:loft|roof ?space|attic|annexe?|garages?|outbuildings?|outhouses?|sheds?|space|rooms?|area|basements?|cellars?"
          r"|island|mobile homes?|caravans?)")
_UNLIVABLE_PART = re.compile(r"(?:uninhabitable|uninhabited|unfit for (?:human )?habitation)\s+(?:[\w/-]+\s+){0,2}?"
                             + _PARTS + r"s?\b|\b" + _PARTS + r"\s+(?:[\w-]+\s+){0,3}?(?:uninhabitable|uninhabited)",
                             re.I)
# ...unless it's said of the house too: "demolish existing uninhabitable house and outbuildings".
_UNLIVABLE_HOME = re.compile(r"(?:uninhabitable|uninhabited|unfit for (?:human )?habitation)\s+(?:[\w,-]+\s+){0,3}?"
                             r"(?:house|dwelling|bungalow|cottage|property|building|farmhouse|home|maisonette|flat)s?\b"
                             r"|\b(?:house|dwelling|bungalow|cottage|property|farmhouse)s?\b[^.]{0,40}\b(?:is|was|are|were)"
                             r" (?:\w+ )?(?:uninhabitable|unfit for)", re.I)
# Living on the plot in a caravan while the house is done up...
_DOING_UP = re.compile(r"\b(?:caravan|mobile home|static home)s?\b.{0,160}?\b(?:whilst|while|during|pending|until"
                       r"|to (?:enable|allow|facilitate)|incidental to|for the duration of|for (?:the )?(?:house|home|dwelling))\b.{0,80}?\b(?:renovat|refurbish|restor|repair|rebuil"
                       r"|reconstruct)", re.I)
# ...not a holiday park, a Traveller site, or a house being knocked down and replaced.
_NOT_DOING_UP = re.compile(r"holiday|glamping|touring|\bpitch|traveller|gypsy|caravan (?:park|site|club)|camp ?site"
                           r"|camping|\blodges\b|chalets?|demoli|replacement dwelling|new dwelling", re.I)
# Said of the building itself, with no demolition in sight.
_STATE = re.compile(r"derelict|dilapidated|ruinous|fire[- ]damaged|abandoned|dangerous (?:structure|building)", re.I)
# ...but not of something too small to go and see: the windows, a tree, a shed, a wall.
_SMALL_THING = re.compile(r"(?:derelict|dilapidated|ruinous|fire[- ]damaged|abandoned)\s+(?:[\w-]+\s+){0,3}?"
                          r"(?:windows?|doors?|sash\w*|trees?|hedges?|fences?|walls?|gates?|railings?|sheds?|garages?"
                          r"|greenhouses?|outbuildings?|extensions?|conservator(?:y|ies)|porch(?:es)?|roofs?|chimneys?|signs?"
                          r"|kiosks?|canop(?:y|ies)|caravans?|vehicles?|boats?|cars?)\b", re.I)
_TREE_WORK = re.compile(r"\btrees?\b|\bT\d+\b|\bTPO\b|\bfell\b|\bpollard|\bcrown (?:reduc|lift|thin)", re.I)
# A building that's burned: "demolition of fire damaged dwelling", "replacement of house destroyed by fire".
_BURNED = re.compile(r"\bfire[- ]?damaged?\b|\b(?:burnt|burned)[- ]?(?:out|down)\b|\b(?:destroyed|gutted|damaged|lost)\s+"
                     r"(?:by|in|due to)\s+(?:an?\s+|the\s+|\w+\s+)?fire\b|\b(?:following|after|due to|resulting from)\s+(?:an?\s+"
                     r"|the\s+|extensive\s+|severe\s+|major\s+|recent\s+|previous\s+|house\s+|accidental\s+)*fire\b"
                     r"(?!\s*(?:safety|escape|doors?|alarm|station|stopping|resist|strategy|risk|statement|exit|protection"
                     r"|precaution|engine|brigade|officer|place|regulation))", re.I)
# ...the building, not a part of it, or something beside it.
_BURNED_PART = re.compile(r"fire[- ]?damaged?\s+(?:[\w/&-]+\s+){0,3}?(?:garages?|outbuildings?|sheds?|extensions?|conservator\w+"
                          r"|porch|roof|windows?|doors?|trees?|hedges?|fences?|canopy|kitchen|vehicles?|caravans?|mobile homes?"
                          r"|chimneys?|ceilings?|joists?|floors?|timbers?|cladding|signs?|plant|cable\w*|summer ?house|stables?"
                          r"|decking|render|brickwork)\b|(?:garages?|outbuildings?|sheds?|extensions?|summer ?house|stables?|roof"
                          r"|kitchen|caravans?|mobile homes?|barns?)\s+(?:[\w(),-]+\s+){0,4}?(?:destroyed|damaged|burnt|burned|lost)",
                          re.I)


_NOTICE = re.compile(r"prior (?:approval|notification|notice)|notification of (?:the )?(?:proposed |intended )?demolition"
                     r"|\bpart 11\b|intention to demolish|notice of (?:proposed |intended )?demolition", re.I)
# Some councils file them under that and only say "Demolition of church": knocking it down, and nothing in its place.
_ONLY_DEMOLITION = re.compile(r"^\W*(?:the |proposed |full |complete |total )*demolition of\b(?!.*(?:erect|construct|replace|rebuil"
                              r"|redevelop|conver|change of use|provision|residential|alteration|part(?:ial|ly)?\b|\bnew\b))",
                              re.I | re.S)
# ...of a building that's worth knowing about: not a garage, a classroom hut, or what makes way for an extension.
_NOTICE_SMALL = re.compile(r"extension|conservator|garages?\b|\bsheds?\b|outbuildings?|green ?houses?|glass ?houses?|\bwalls?\b"
                           r"|chimneys?|canop(?:y|ies)|porch|lean.?to|toilets?|modular|mobile (?:home|class)|portac?k?abins?"
                           r"|temporary|sub-? ?stations?|\bmasts?\b|\btanks?\b|\bsilos?\b|\bbridges?\b|stables?|erection of|conveyor"
                           r"|gatehouse|kiosk|bungalow|dwelling|detached|terraced|summer ?house"
                           r"|turnstiles?|garden (?:building|room)|bin store", re.I)
# ...nor a house, which is somebody's: but Mayflower House is offices.
_NOTICE_HOUSE = re.compile(r"(?<!public )(?<!guest )\bhouses?\b")
# Somewhere that's working round the building that's going.
_WORKING_SITE = re.compile(r"sellafield|dounreay|power station|substation|refinery|sewage|water treatment|airport|\bport of\b"
                           r"|\bdocks?\b|steelworks|naval|dockyard|\bawe\b|aldermaston|burghfield|prison|\bhmp\b", re.I)


def _notice(said: str, address: str) -> tuple[int, str] | None:
    """(weight, kind) for notice that a building's to be knocked down, if that's all this is."""
    if not _ONLY_DEMOLITION.search(said) and not (_NOTICE.search(said) and re.search(r"demoli", said, re.I)):
        return None
    if _NOTICE_SMALL.search(said) or _NOTICE_HOUSE.search(said):
        return None
    text = f"{said} {address}"
    kind = next((k for rx, k in _PLANNED_KINDS if rx.search(said)), None) or next(
        (k for rx, k in _PLANNED_KINDS if rx.search(address)), None) or next(
        (k for rx, k in _SPORTS_KINDS if rx.search(text)), None)
    if kind == "farm buildings" or re.search(r"agricultur|\bbarn", said, re.I):
        return 8, "farm buildings"
    if _WORKING_SITE.search(text):
        return 8, kind or "building"
    return (20, kind) if kind else (14, "building")


def _burned(said: str) -> re.Match | None:
    """What an application says of a building that's burned, if it does."""
    return None if _BURNED_PART.search(said) or _TREE_WORK.search(said) else _BURNED.search(said)


# The house itself knocked down or replaced: not a garage, an extension or a shed.
_REPLACED = re.compile(r"demoli\w*\s+(?:of\s+)?(?:the\s+)?(?:existing\s+)?(?:[\w-]+\s+){0,2}?"
                       r"(?:house|dwelling(?:house)?|bungalow|cottage|farmhouse|property|home)s?\b"
                       r"|replacement (?:dwelling|house|bungalow|home)", re.I)
# How an address can start without saying which house: "Land to the rear of 5 Mill Lane".
_NEAR = re.compile(r"^(?:land|site|plot|garden|part)s?\b(?:\s+[\w/]+){0,4}?\s+(?:at|of|adj\w*|adjoining|behind"
                   r"|opposite|next to)\s+", re.I)
SORTED_OUT_DAYS = 548       # a year and a half: what an approval's given before the work's taken to be done


def _said(row: dict) -> str:
    return re.sub(r"\s+", " ", row.get("description") or "").strip()


def _house_state(said: str) -> tuple:
    """What an application says of the house: (begun and never finished, can't be lived in, being done up), as
    matches or None."""
    unlivable = _UNLIVABLE.search(said) \
        if (_UNLIVABLE_HOME.search(said) or not _UNLIVABLE_PART.search(said)) and not _TREE_WORK.search(said) else None
    doing_up = _DOING_UP.search(said) if not _NOT_DOING_UP.search(said) else None
    return _STALLED.search(said), unlivable, doing_up


def _worth_a_second_look(row: dict, today: date) -> bool:
    """A house being done up, or one that couldn't be lived in or was never finished, applied for long enough ago
    that it should have been sorted out. Not one that was to be knocked down anyway: applying again to knock it
    down says nothing new."""
    said = _said(row)
    if _FOLLOW_UP.search(said) or re.search(r"demoli", said, re.I) or not (any(_house_state(said)) or _burned(said)):
        return False
    try:
        return date.fromisoformat((row.get("start_date") or "")[:10]) < today - timedelta(days=SORTED_OUT_DAYS)
    except ValueError:
        return False


def _gave_up_on(row: dict, since: str | None) -> bool:
    """A later application that says the work never got done: knock the house down or replace it, or do it up all
    over again a year and a half on (not the same plan sent in again a few months later)."""
    said = _said(row)
    if _FOLLOW_UP.search(said):
        return False
    if _REPLACED.search(said):
        return True
    try:
        again = date.fromisoformat((row.get("start_date") or "")[:10]) \
            >= date.fromisoformat((since or "")[:10]) + timedelta(days=SORTED_OUT_DAYS)
    except ValueError:
        return False
    return again and bool(any(_house_state(said)) or _burned(said))


def _same_house(address: str | None, other: str | None) -> bool:
    """"3 Segensworth Road Titchfield Fareham PO15 5DY" and "Land at 3 Segensworth Road, Titchfield": one house.
    13 Segensworth Road, or Oak Cottage next door, isn't."""
    def words(a):
        return re.findall(r"[a-z0-9]+", _NEAR.sub("", _POSTCODE.sub(" ", a or "").strip()).lower())
    mine, theirs = words(address), words(other)
    if len(mine) < 2 or len(theirs) < 2:
        return False
    return f" {' '.join(mine[:3])} " in f" {' '.join(theirs)} " or f" {' '.join(theirs[:3])} " in f" {' '.join(mine)} "


def _excerpt(said: str, focus: re.Match | None, size: int = 160) -> str:
    """The description, or the part of a long one that says why it's here."""
    if len(said) <= size:
        return said
    start = 0 if focus is None or focus.end() <= size - 20 else max(0, focus.start() - 60)
    return ("…" if start else "") + said[start:start + size] + ("…" if start + size < len(said) else "")


_NUMBERS = {w: n for n, w in enumerate("one two three four five six seven eight nine ten eleven twelve thirteen "
                                        "fourteen fifteen sixteen seventeen eighteen nineteen twenty".split(), 1)}
_INTO = re.compile(r"\binto (?:(\d+)|(" + "|".join(_NUMBERS) + r"))\s+(?:no\.?\s+)?(?:[\w-]+\s+){0,2}?"
                   r"(?:flats|dwellings|apartments|units|homes)\b", re.I)


def _units(said: str) -> int | None:
    m = _INTO.search(said)
    if not m:
        return None
    return int(m.group(1)) if m.group(1) else _NUMBERS[m.group(2).lower()]


def _house_key(app: dict) -> str | None:
    """Which house an application's about: its council, and the start of its address ("TestValley|golden hill
    belbins"), however the address goes on."""
    words = re.findall(r"[a-z0-9]+", _NEAR.sub("", _POSTCODE.sub(" ", app.get("address") or "").strip()).lower())
    council = str(app.get("name") or "").split("/", 1)[0]
    return f"{council}|{' '.join(words[:3])}" if len(words) >= 2 and council else None


def _converted_again(apps) -> Records:
    """Each house approved for conversion into three or more flats, and applied for again at least a year and a
    half after: the conversion was never carried out."""
    houses: dict[str, list[dict]] = {}
    for app in apps:
        said = _said(app)
        if _FOLLOW_UP.search(said) or _NO_DECISION.search(said) or (_units(said) or 3) < 3:
            continue                       # a house split in two is ordinary
        key = _house_key(app)
        if key:
            houses.setdefault(key, []).append(app)
    for key, group in houses.items():
        group.sort(key=lambda a: a.get("start_date") or "")
        lapsed = []
        for i, app in enumerate(group):
            if _PLANIT_DECIDED.get(app.get("app_state") or "") != "approved" or not app.get("decided_date"):
                continue
            try:
                due = date.fromisoformat(app["decided_date"][:10]) + timedelta(days=SORTED_OUT_DAYS)
            except ValueError:
                continue
            if any((later.get("start_date") or "")[:10] >= due.isoformat() for later in group[i + 1:]):
                lapsed.append(app)
        if lapsed:
            last = group[-1]
            yield {"conversions": group, "lapsed": lapsed, "house": key, "name": last["name"],
                   "address": last.get("address"), "url": last.get("url") or last.get("link"),
                   "start_date": last.get("start_date"),       # anything since is what it's looked up again for
                   "lat": float(last["location_y"]), "lng": float(last["location_x"])}


def _conversion(row: dict) -> dict:
    """A house approved for conversion into flats, and applied for again since: it was never converted."""
    lapsed, last = row["lapsed"], row["conversions"][-1]
    years = [a["decided_date"][:4] for a in lapsed]
    approved = " and ".join(dict.fromkeys(years))
    never = {1: "it was never", 2: "neither was"}.get(len(lapsed), "none was")
    said = (f"Planning applications to convert it into flats: approved in {approved}, and applied for again in "
            f"{(last.get('start_date') or '')[:4]}, so {never} carried out")
    parts = [_POSTCODE.sub("", p).strip(" ,") for p in (row.get("address") or "").split(",")]
    name = ", ".join([p for p in parts if p][:2])
    if len(name) > 60:
        name = name[:60].rsplit(" ", 1)[0]
    weight, url, since = 16 if len(lapsed) > 1 else 12, row.get("url"), ""
    dates = [("applied for", (last.get("start_date") or "")[:10] or None),
             ("decided", (last.get("decided_date") or "")[:10] or None)]
    # Since then, in again to be knocked down, replaced or done up. (One made before the latest conversion isn't news:
    # they've gone back to flats.)
    later = [r for r in row.get("later") or () if (r.get("start_date") or "") > (last.get("start_date") or "")
             and _gave_up_on(r, last.get("start_date"))]
    if later:
        again = _latest_of(later)
        weight, url, outcome = again["weight"], again["url"] or url, again["outcome"]
        if outcome.startswith("approved") and again["demolition"]:
            outcome = f"demolition {outcome}"             # said so, it's shown as the place's condition
        since = f"; then, in {again['applied'][:4]}, another application here ({again['ref']}, {outcome}): " \
                f"\"{again['said']}\"{again['gone']}"
        dates += again["dates"]
    return {
        "ref": f"conversions/{row['house']}",
        "name": name,
        "kind": "house",
        "weight": weight,
        "evidence": f"{said} (latest: \"{_excerpt(_said(last), None, 120)}\"){since}",
        "url": url,
        "dates": dates,
    }


def _latest_of(later: list[dict]) -> dict:
    """The latest of the applications that say the work never got done: what it asked for, how it was decided, and
    what that makes the house worth as a lead."""
    last = max(later, key=lambda r: r.get("start_date") or "")
    applied, on = (last.get("start_date") or "")[:10], (last.get("decided_date") or "")[:10]
    outcome = _PLANIT_DECIDED.get(last.get("app_state") or "", "") or "undecided"
    weight, gone = 20, ""
    try:      # knocking it down approved long enough ago to have lapsed, if it wasn't done: it may be gone
        if outcome == "approved" and _REPLACED.search(_said(last)) \
                and date.fromisoformat(on) < date.today() - timedelta(days=3 * 365):
            weight, gone = 12, ", and it may since have gone"
    except ValueError:
        pass
    return {"ref": str(last.get("name") or "").split("/", 1)[-1], "applied": applied, "url": last.get("url"),
            "outcome": outcome + (f" on {on}" if on and outcome != "undecided" else ""),
            "said": _excerpt(_said(last), None, 120), "weight": weight, "gone": gone,
            "demolition": bool(re.search(r"demoli", _said(last), re.I)),
            "dates": [("applied again", applied or None), ("decided again", on or None)]}


def _planit(row: dict) -> dict | None:
    """A planning application worth knowing about: one to demolish something derelict, empty or
    redundant; one that calls the building itself derelict or falling down, or unfit to live in, or says it's
    burned; one about a house begun and never finished, or never lived in; or one to live in a caravan on the plot while the house
    is done up. Or a house approved for conversion into flats and applied for again since (_converted_again)."""
    if row.get("conversions"):
        return _conversion(row)
    said = _said(row)
    stalled, unlivable, doing_up = _house_state(said)
    burned = _burned(said)
    # Advice before applying decides nothing, but an application that calls a house unlivable still says so.
    notice = None if (stalled or unlivable or burned or doing_up) else _notice(said, row.get("address") or "")
    if _NO_DECISION.search(said) and not (unlivable or doing_up or burned):
        return None
    demolition = bool(re.search(r"demoli", said, re.I))
    weight = kind = None
    focus = stalled or unlivable or burned or doing_up
    if burned and not (stalled or unlivable):       # standing, and not lived in, until it's rebuilt
        mending = re.search(r"reinstat|repair|restor|refurbish|renovat|reconstruct", said, re.I) \
            and not _REPLACED.search(said)
        weight, kind = 16 if mending else 20, _kind_of(said) or "building"
        if kind == "farm buildings" or re.search(r"\bagricultur", said, re.I):
            weight, kind = (weight, "house") if _HOME.search(said) else (8, "farm buildings")
    elif unlivable and not stalled:
        weight, kind = 18, _kind_of(said) or "building"
    elif doing_up and not stalled:
        weight, kind = 12, _kind_of(said) or "house"
    elif stalled:
        weight = 14
        if "occupied" in stalled.group(0).lower():      # finished, never lived in: a house, or a gym unit
            kind = _kind_of(said) or "building"
        elif re.search(r"dwelling|house|home", stalled.group(0), re.I):
            kind = "unfinished house"
        else:
            kind = "unfinished building"
    elif notice and not (_RUNDOWN.search(said) and not _SMALL_JOB.search(said)):
        weight, kind = notice
    elif demolition:
        if not _RUNDOWN.search(said) or _SMALL_JOB.search(said):
            return None
    elif not _STATE.search(said) or _SMALL_THING.search(said) or _TREE_WORK.search(said):
        return None
    if kind is None:
        verdict = judge_record(re.sub(r"demoli\w*", "", said, flags=re.I))   # "demolish" would read as gone
        if verdict:
            weight, kind = verdict
        else:
            weight = 20 if _FALLING_DOWN.search(said) else 12
            kind = next((k for rx, k in _PLANNED_KINDS if rx.search(said)), "building")
            if not demolition and kind == "farm buildings":
                weight = 8          # a derelict barn up for conversion: there are a great many of those
    outcome = _PLANIT_DECIDED.get(row.get("app_state") or "", "")
    decided = (row.get("decided_date") or "")[:10]
    if _FOLLOW_UP.search(said):
        state = (f"{'demolition' if demolition else 'the work'} approved earlier; this follows it up, "
                 "so the work may be under way")
        weight = 5
    elif outcome == "approved" and decided:
        try:
            long_ago = date.fromisoformat(decided) < date.today() - timedelta(days=SORTED_OUT_DAYS)
        except ValueError:
            long_ago = False
        if demolition:
            state = f"demolition approved on {decided}" + (", so it may well be gone" if long_ago else "")
        else:
            state = f"approved on {decided}" + (", so the work may well be done" if long_ago else "")
        weight = 5 if long_ago else weight
    elif outcome:
        state = (f"demolition {outcome}" if demolition else outcome) + (f" on {decided}" if decided else "")
    else:
        started = (row.get("start_date") or "")[:10]
        state = (f"applied to demolish it on {started}" if demolition else f"applied for on {started}") \
            + ", no decision yet"
    # Since then, the same house in again to be knocked down, replaced or done up: the work never got done.
    since, dates = "", [("applied for", (row.get("start_date") or "")[:10] or None), ("decided", decided or None)]
    later = [r for r in row.get("later") or () if _gave_up_on(r, row.get("start_date"))] \
        if focus and not demolition and not _FOLLOW_UP.search(said) else None
    if later:
        again = _latest_of(later)
        state = state.replace(", so the work may well be done", "")
        weight = again["weight"]
        since = (f"; then, in {again['applied'][:4]}, another application here ({again['ref']}, {again['outcome']}): "
                 f"\"{again['said']}\", so it seems the work was never finished{again['gone']}")
        dates += again["dates"]
    # An address for a name: without its postcode, and not the whole of a long one with no commas.
    parts = [_POSTCODE.sub("", p).strip(" ,") for p in (row.get("address") or "").split(",")]
    name = ", ".join([p for p in parts if p][:2])
    if len(name) > 60:
        name = name[:60].rsplit(" ", 1)[0]
    return {
        "ref": str(row.get("name") or row.get("uid") or "").strip(),
        "name": name,
        "kind": kind,
        "dates": dates,
        "evidence": f"Planning application ({state}): \"{_excerpt(said, focus or _STATE.search(said))}\""
                    + ("; someone was to live in a caravan on the plot meanwhile, so it couldn't be lived in then"
                       if doing_up and not (stalled or unlivable) else "") + since,
        "weight": weight,
        "url": row.get("url") or row.get("link"),
    }


@dataclass
class CommitteeReports:
    """Planning committee reports on the councils' ModernGov sites (committees.py): every report since 2016
    the first time, then the last few weeks' each week, a request a second to each council."""

    sites: tuple = committees.MODERNGOV_SITES
    gap_s: float = 1.0
    notes: str = "committee_reports.json"

    def shortfall(self, data_dir: Path) -> str | None:
        return committees.shortfall(Path(data_dir) / self.notes, self.sites)

    def __call__(self, session: requests.Session, progress: Progress, cancel=None,
                 data_dir: Path | None = None) -> Records:
        memory = committees.Memory(Path(data_dir) / self.notes if data_dir else None)
        yield from committees.crawl(session, self.sites, progress, cancel, memory, self.gap_s)


# A shop or office unit standing empty is ordinary; a house, a chapel or a mill isn't.
_UNIT = re.compile(r"\b(?:shop|retail|unit|office|premises|commercial)\b", re.I)
_HOME = re.compile(r"dwelling|house|residence|bungalow|cottage|mansion|villa|\bhome\b", re.I)
_LAND = re.compile(r"\b(?:site|land|plot)\b", re.I)
_PROPOSED = re.compile(r"\b(?:erection|construction|into|to form|to create|to provide|replacement|new build)\b", re.I)
_STANDING = re.compile(r"building|house|dwelling|residence|chapel|church|mill|hall|barn|\bpub\b|hotel|school|premises"
                       r"|\bunit\b|shop|office|factory|warehouse|property|structure|bank|\binn\b|cinema", re.I)


def _kind_of(text: str) -> str | None:
    return next((k for rx, k in _PLANNED_KINDS if rx.search(text)), None) or ("house" if _HOME.search(text) else None)


def _committee(row: dict) -> dict | None:
    """A council planning officer saying, in a committee report, that the site stands empty, unfinished or
    derelict: about as reliable as it gets, as the officer will have been to look."""
    said = row["sentence"]
    # What the officer says it is, or what the proposal says is there now: "demolition of existing B2 use
    # shipyard buildings" and not "...and the erection of 3no. replacement C3 dwellings".
    existing = _PROPOSED.split(row.get("proposal") or "", 1)[0]
    kind = _kind_of(said) or _kind_of(existing) or "building"
    if re.search(r"partially|unfinished", row["phrase"]):
        weight, kind = 16, "unfinished house" if kind == "house" else kind
    elif _UNIT.search(said) and kind in ("building", "industrial building"):
        weight = 8
    elif _LAND.search(said) and not _STANDING.search(said):    # "a vacant and derelict site": nothing standing
        weight, kind = 8, "vacant land"
    else:
        weight = 22
    try:
        years = (date.today() - date.fromisoformat(row["meeting"])).days / 365.25
    except (KeyError, ValueError):
        years = 0
    if years > 10:          # long enough ago that it may well have been done up or knocked down since
        weight = min(weight, 6)
    elif years > 5:
        weight -= 8
    parts = committees.tidy_address(row["site"]).split(", ")
    name = ", ".join(parts[:2])
    if len(name) > 60:
        name = name[:60].rsplit(" ", 1)[0]
    when = f", {row['committee']}, {row['meeting']}" if row.get("meeting") else ""
    return {
        "ref": f"{row['council']}:{row['ref']}",
        "name": name,
        "kind": kind,
        "evidence": f"{row['council']}'s planning report ({row['ref']}{when}): \"{said[:280]}\"",
        "weight": weight,
        "url": row["url"],
        "dates": [("committee meeting", row.get("meeting") or None)],
    }


def _a(thing: str) -> str:
    return f"{'an' if thing[:1].lower() in 'aeiou' else 'a'} {thing}"


# -- closed care homes and hospitals, empty NHS sites, closed railways, MOD disposals --

def _title(text: str) -> str:
    """A name a register gives in capitals, as it'd be written: "ST GEORGE'S BARRACKS" -> "St George's Barracks"."""
    if not text.isupper():
        return text
    return re.sub(r"[^\W\d_]+(?:['’][^\W\d_]+)?", lambda m: _cased(m.group(0), m.start() == 0), text.strip())


def _years_since(day: str) -> float | None:
    try:
        return (date.today() - date.fromisoformat(day[:10])).days / 365.25
    except (TypeError, ValueError):
        return None


def _cqc(row: dict) -> dict | None:
    """A care home or hospital the Care Quality Commission no longer regulates, with nothing registered there
    since: the building's empty, or turned into something else (the more years, the likelier)."""
    said = f"{row['name']} {row['category']}"
    years = _years_since(row["ended"])
    if row.get("centre"):        # a day-service building: councils take years to sell them (Fiveways, Yeovil)
        weight = 22 if years is not None and years <= 5 else 20
        if years is not None and years > 14:
            weight = 8
        elif years is not None and years > 10:
            weight = 12
        return {"ref": row["ref"], "name": row["centre"], "kind": "day centre", "weight": weight,
                "evidence": f"The Care Quality Commission records it as closed in {row['ended'][:4]}: the last care "
                            f"service at {row['centre']} ended then, and none is registered there now",
                "url": f"https://www.cqc.org.uk/location/{row['ref']}", "dates": [("closed", row["ended"])]}
    if row["care_home"]:
        kind = "nursing home" if re.search(r"nursing", said, re.I) else "care home"
        weight, what = (20 if row["beds"] >= 40 else 16), f"{_a(kind)} with {row['beds']} beds"
    else:
        kind = "hospice" if re.search(r"hospice", said, re.I) else "hospital"
        weight, what = 20, _a(kind)
    if years is not None and years <= 5:
        weight += 4
    elif years is not None and years > 12:
        weight = min(weight, 8)
    elif years is not None and years > 8:
        weight -= 6
    return {"ref": row["ref"], "name": row["name"], "kind": kind, "weight": weight,
            "evidence": f"The Care Quality Commission records it as closed in {row['ended'][:4]} ({what}); "
                        "no care service is registered there now",
            "url": f"https://www.cqc.org.uk/location/{row['ref']}", "dates": [("closed", row["ended"])]}


def _nhs_estate(row: dict) -> dict | None:
    """An NHS site its trust reports as wholly unoccupied, or mostly standing empty."""
    name = _title(row["name"])
    if re.match(r"other reportable sites?$", name, re.I):     # unnamed in the return: say whose it is
        name = f"Empty site of {_title(row['trust'])}"[:80]
    kind = "hospital" if re.search(r"hospital|infirmary|asylum|sanatori", name, re.I) else "NHS building"
    if row["whole"]:
        area = row["unoccupied_m2"] or row["floor_m2"]
        said = f"NHS estates return ({row['year']}): the whole site{f' ({int(area):,} m²)' if area else ''} is unoccupied"
        weight = 22 + (4 if row.get("pre_1948", 0) >= 50 else 0)
    else:
        said = (f"NHS estates return ({row['year']}): {int(row['empty_m2']):,} of its {int(row['floor_m2']):,} m² "
                "stand empty")
        weight = 18
    year = re.match(r"(\d{4})/(\d{2})", row.get("year") or "")
    return {"ref": row["ref"], "name": name, "kind": kind, "weight": weight, "evidence": said, "url": None,
            "dates": [("estates return for the year to", f"{year.group(1)[:2]}{year.group(2)}-03-31" if year else None)]}


def _railway_estate(row: dict) -> dict | None:
    """A tunnel or viaduct on a closed railway, looked after by National Highways."""
    tunnel = row["kind"] == "tunnel"
    kind = "railway tunnel" if tunnel else "railway viaduct"
    line = f" ({row['line']})" if row.get("line") else ""
    name = row["name"] or f"{kind.capitalize()}{line}"
    reused = row.get("path") in ("Railway Path", "Sustrans")
    said = f"National Highways' Historical Railways Estate: {_a(row['kind'])} on a closed railway{line}"
    if reused:
        said += "; the line is now a path, so it has a new use"
    weight = 10 if reused else 26 if tunnel else 14
    return {"ref": row["ref"], "name": name, "kind": kind, "weight": weight, "evidence": said, "url": None,
            "dates": [("list updated", row.get("updated"))]}


_MOD_KINDS = [(re.compile(p, re.I), k) for p, k in (
    (r"\bmess(?:es)?\b", "officers' mess"), (r"\bacf\b|\batc\b|cadet", "cadet hut"), (r"barracks", "barracks"),
    (r"\braf\b|airfield|air station|aerodrome", "airfield"), (r"\branges?\b", "firing range"),
    (r"camp\b", "military camp"), (r"depot|distribution|stores?\b", "military depot"),
    (r"school|college|academy", "military school"), (r"married quarters|\bhousing\b|\bsfa\b", "military housing"),
    (r"hospital", "military hospital"), (r"\bfort\b|citadel", "fort"))]


def _mod(row: dict) -> dict | None:
    """A site the Ministry of Defence is disposing of: given up already, or due to be."""
    establishment, parcel = _title(row["establishment"]), _title(row["parcel"])
    name = establishment if not parcel or parcel.lower() in (establishment.lower(), "various parcels") \
        else parcel if establishment.lower() in parcel.lower() else f"{parcel}, {establishment}"
    kind = next((k for text in (parcel, establishment) for rx, k in _MOD_KINDS if rx.search(text)), "military site")
    year = int(row["year"]) if (row.get("year") or "").isdigit() else None
    if year and year <= date.today().year:
        said, weight = f"The Ministry of Defence lists it as surplus, to be sold from {year}", 18
    elif year:
        said, weight = f"The Ministry of Defence is due to close it and sell it from {year}", 8
    else:
        said, weight = "The Ministry of Defence lists it as surplus, to be sold", 8
    if kind == "cadet hut":         # a hut in a town: not much to see
        weight = min(weight, 8)
    status = (row.get("status") or "").strip().lower()
    return {"ref": row["ref"], "name": name[:90], "kind": kind, "weight": weight,
            "evidence": said + (f" (stage: {status})" if status else ""),
            "url": "https://www.gov.uk/government/publications/disposal-database-house-of-commons-report",
            "dates": [("reported to Parliament", row.get("reported"))]}


# -- the old Ordnance Survey six-inch maps (GB1900) ----------------------------------------------------------

# GB1900: every word on the second edition of the OS six-inch maps of Great Britain (surveyed 1888-1913), typed in by
# volunteers. Asked for are labels that might be a building or works still standing, or its ruins: anything the map
# already called old, disused or ruined, and the kind of works that leaves lasting remains (lime kilns, engine
# houses, chimneys). Butser Hill Lime Works, above Petersfield, is on the map as "Butserhill Lime Works" and in no
# other open source.
OLD_MAP_YEARS = ("1888", "1913")
_OLD_MAP_WORDS = ("mill", "kiln", "works", "chapel", "church", "school", "smithy", "engine", "colliery", "pumping",
                  "furnace", "foundry", "brewery", "warehouse", "station", "inn", "barracks", "fort", "battery",
                  "lighthouse")


# A quarry the map shows air shafts beside was worked underground: Bethel Quarry, under Bradford-on-Avon, is a
# "Quarry" by Frome Road with "Air Shaft"s across the hill, and in no other open source. (Railway tunnels have air
# shafts too, so a quarry by one is a false lead now and then. So do mines: not one with a mine's old shafts
# or levels near.)
_QUARRY_LABELS = ("quarry", "quarries", "old quarry", "old quarries", "quarry (disused)", "stone quarry")
_SHAFT = re.compile(r"\b(?:air|slope|ventilating|ventilation) shafts?\b", re.I)
# ...unless the shafts are a mine's: a quarry in a lead or coal field, with old shafts and levels all round.
_MINE = re.compile(r"\bold shafts?\b|\bshafts? \(disused\)|\b(?:old )?levels?\b(?! crossing)|\blevel \(disused\)"
                   r"|\bmines?\b|\badits?\b|engine house|\bwhim\b|\bcoal pits?\b", re.I)
UNDERGROUND_WITHIN_M = 500


@dataclass
class OldMaps:
    """GB1900's labels, from the National Library of Scotland's map server: those _old_map judges, then every
    quarry with an air shaft within UNDERGROUND_WITHIN_M, marked as worked underground."""

    url: str = "https://geoserver.nls.uk/geoserver/wfs"
    layer: str = "nls:gb1900_21_December"

    def _ask(self, where: str) -> WFS:
        return WFS(self.url, self.layer, fields="pin_id,final_text,latitude,longitude,parish", sort_by="pin_id",
                   where=where, lat_field="latitude", lng_field="longitude")

    def __call__(self, session: requests.Session, progress: Progress, cancel=None) -> Records:
        yield from self._ask(_old_map_where())(session, progress, cancel)
        quarries = "final_text_lower IN ({})".format(", ".join(f"'{q}'" for q in _QUARRY_LABELS))
        others = " OR ".join(f"final_text_lower LIKE '%{w}%'" for w in ("shaft", "level", "mine", "adit", "engine house",
                                                                       "whim", "coal pit"))
        found, shafts, mines = [], {}, {}
        for row in self._ask(f"{quarries} OR {others}")(session, progress, cancel):
            text = (row.get("final_text") or "").strip()
            cell = (round(row["lat"], 2), round(row["lng"], 2))
            if _SHAFT.search(text):
                shafts.setdefault(cell, []).append(row)
            elif _MINE.search(text):
                mines.setdefault(cell, []).append(row)
            elif text.lower() in _QUARRY_LABELS:
                found.append(row)
        for quarry in found:
            near = _near(quarry, shafts)
            if near and not _near(quarry, mines):
                yield {**quarry, "air_shafts": len(near)}


def _near(row: dict, cells: dict) -> list[dict]:
    """What's in `cells` (rows by position to 0.01 degrees) within UNDERGROUND_WITHIN_M of the row."""
    la, ln = round(row["lat"], 2), round(row["lng"], 2)
    return [s for dla in (-0.01, 0, 0.01) for dln in (-0.01, 0, 0.01)
            for s in cells.get((round(la + dla, 2), round(ln + dln, 2)), ())
            if haversine_m(row["lat"], row["lng"], s["lat"], s["lng"]) <= UNDERGROUND_WITHIN_M]


def _old_map_where() -> str:
    like = "final_text_lower LIKE '{}'".format
    old = " OR ".join(like(f"%{w}%") for w in _OLD_MAP_WORDS)
    return " OR ".join([like(t) for t in ("%works%", "%kiln%", "%engine house%", "%disused%", "%ruin%", "%chimney%")]
                       + [f"({like('old %')} AND ({old}))"])


# What a label is, read from its end: "Butserhill Lime Works", "Corn Mill (Disused)". (pattern, kind, lasting): a
# lasting kind is worth a look even if it was working then; the rest only if the map already called it old,
# disused or ruined. Anything else ending the label ("Kiln Lane", "Limekiln Wood", "Old Mill Pond") is a place
# named after one, not the thing.
_OLD_MAP_KINDS = [(re.compile(rf"(?:^|\b){p}$", re.I), kind, lasting) for p, kind, lasting in (
    (r"lime ?works", "lime works", True),
    (r"(?:lime ?|brick ?)?kilns?", "lime kiln", True),
    (r"cement works", "cement works", True),
    (r"(?:pumping |fire )?engine ?houses?", "engine house", True),
    (r"chimneys?", "chimney", True),
    (r"(?:blast )?furnaces?", "furnace", True),
    (r"(?:brick|tile|pipe)(?: (?:&|and) (?:tile|pipe))? ?works", "brick works", False),
    (r"(?:[\w&']+ )*works", "works", False),
    (r"windmill", "windmill", False),
    (r"(?:[\w']+ )?mill", "mill", False),
    (r"colliery|(?:coal|lead|copper|tin|iron|ironstone|silver|zinc|barytes|manganese) mines?", "mine", False),
    (r"level", "adit", False),
    (r"(?:[\w.']+ )*(?:chapel|church|kirk|meeting house)", "chapel", False),
    (r"school", "school", False),
    (r"(?:[\w.']+ )*(?:castle|tower|abbey|priory)", "ruin", False),
    (r"tannery|brewery|distillery|maltings?|foundry|warehouse|granary|smithy|inn", "building", False),
    (r"(?:railway |signal |coastguard )?station|lighthouse|fort|battery|barracks", "building", False),
    (r"ruins?|ruins? of [\w .']+", "ruin", False),
)]
_OLD_MAP_SAID = re.compile(r"\s*\((?:disused|in ruins?|ruins?|ruins? of|pumping)\)\s*", re.I)


def _old_map(row: dict) -> dict | None:
    """A label on the OS six-inch map of 1888-1913 for a works, kiln or mill, or anything it already called old,
    disused or ruined."""
    label = re.sub(r"\s+", " ", row.get("final_text") or "").strip()
    lower = label.lower()
    lat, lng = float(row["lat"]), float(row["lng"])
    if row.get("air_shafts"):
        parish = (row.get("parish") or "").strip().title()
        shafts = row["air_shafts"]
        return {
            "ref": str(row.get("pin_id") or ""),
            "name": f"Underground quarry, {parish}" if lower in _QUARRY_LABELS and parish else label,
            "kind": "underground quarry",
            "weight": 20,
            "evidence": f"The Ordnance Survey six-inch map of {OLD_MAP_YEARS[0]}-{OLD_MAP_YEARS[1]} marks \"{label}\" "
                        f"here, with {shafts} air shaft{'' if shafts == 1 else 's'} within {UNDERGROUND_WITHIN_M} m: worked "
                        "underground",
            "url": f"https://maps.nls.uk/projects/os1900/#zoom=17.0&lat={lat:.5f}&lon={lng:.5f}",
            "dates": [("on the map by", OLD_MAP_YEARS[1])],
        }
    ruined = bool(re.search(r"\bruins?\b|\(in ruins?\)", lower))
    disused = "(disused)" in lower or lower.startswith("old ")
    base = _OLD_MAP_SAID.sub(" ", label).strip()
    base = re.sub(r"^old\s+", "", base, flags=re.I).strip()
    if lower.endswith("(pumping)"):
        base += " (pumping)"
    found = next(((kind, lasting) for rx, kind, lasting in _OLD_MAP_KINDS if rx.search(base.replace(" (pumping)", ""))),
                 None)
    if not found or len(base) < 3:
        return None
    kind, lasting = found
    if not (ruined or disused or lasting):
        return None          # a gas works or a mill at work in 1900 is most likely long gone, or still at work
    name = _OLD_MAP_SAID.sub(" ", label).strip()
    name = name if any(c.isupper() for c in name) else name.title()
    then = " (in ruins even then)" if ruined else " (disused even then)" if disused else ""
    return {
        "ref": str(row.get("pin_id") or ""),
        "name": name,
        "kind": kind,
        "weight": 10 if ruined or disused else 6,
        "evidence": f"The Ordnance Survey six-inch map of {OLD_MAP_YEARS[0]}-{OLD_MAP_YEARS[1]} marks "
                    f"\"{label}\" here{then}",
        "url": f"https://maps.nls.uk/projects/os1900/#zoom=17.0&lat={lat:.5f}&lon={lng:.5f}",
        "dates": [("on the map by", OLD_MAP_YEARS[1])],
    }


# -- the Crown's disclaimers of dissolved companies' land (gazette.py) -------------------------------------------

# What the property is, from its own words rather than its street's: "The Old Chapel, Chapel Street" is a chapel,
# "12 Church Street" isn't.
_STREET = re.compile(r"\b[\w'.-]+ (?:street|road|lane|way|avenue|close|place|row|walk|hill|square|terrace|drive"
                     r"|gardens|grove|court|mews|yard|green|crescent|parade|wharf|rise|vale|end|side|chase|ridge"
                     r"|meadows?|fields?|park)\b", re.I)
_DISCLAIMED_KINDS = [(re.compile(r"\bmills?\b", re.I), "mill"),
                     (re.compile(r"\bworks\b|factory|foundry", re.I), "industrial building"),
                     (re.compile(r"hospital|infirmary", re.I), "hospital"),
                     (re.compile(r"\bstation\b", re.I), "station"),
                     (re.compile(r"\bhall\b", re.I), "hall")] + _PLANNED_KINDS
# Not a building to go and see: a flat or a unit in one, a parking space, a strip of land, the airspace above.
_NOT_A_BUILDING = re.compile(r"^(?:flat|apartment|maisonette|unit|plot|parking|garage|car park|store|bin store|land"
                             r"|strip|roadway|verge|access|airspace|roof|basement|kiosk|substation)\b"
                             r"|\bflats? \d|\bapartments?\b|\bmaisonette|\bunit \d|parking space|\bgarages?\b|\bplots?\b"
                             r"|\bairspace\b|\bverges?\b|\broadway\b|strip of land|\bsubstation\b"
                             r"|service station|filling station|petrol|forecourt|rent ?charge", re.I)


def _disclaimer(row: dict) -> dict | None:
    """A building that belonged to a dissolved company and that the Crown, which then owned it, disclaimed."""
    prop = (row.get("property") or "").strip()
    if not prop or _NOT_A_BUILDING.search(prop):
        return None
    # Its own name, the first part of the address ("Ebridge Mill, Happisburgh Road, ..."); not the village it's in
    # ("26 Swainby Road, Trimdon, Trimdon Station").
    part = next((p.strip(" ()") for p in _POSTCODE.sub("", prop).split(",") if p.strip(" ()")), "")
    kind = next((k for rx, k in _DISCLAIMED_KINDS if rx.search(_STREET.sub("", part))), None)
    if not kind:
        return None                 # a house, an office: what a dissolved landlord leaves, not a place to explore
    freehold = (row.get("interest") or "").lower() == "freehold"
    company = _title(row.get("company") or "") or "a company"
    number = row.get("number")
    dissolved = row.get("dissolved")
    signed = row.get("signed") or row.get("published")
    when = f" in {dissolved[:4]}" if dissolved else ""
    if freehold:
        said = (f"The Crown disclaimed it{f' on {signed}' if signed else ''}: {company}, which owned the freehold, was "
                f"dissolved{when} and nobody took it on, so it's ownerless")
    else:
        said = (f"{company}, which held the lease, was dissolved{when}, and the Crown disclaimed the lease"
                f"{f' on {signed}' if signed else ''}: it went back to the landlord")
    return {
        "ref": str(row.get("id") or ""),
        "name": part[:90],
        "kind": kind,
        "weight": 20 if freehold else 12,
        "evidence": f"{said} (The Gazette{f', title {row['title']}' if row.get('title') else ''})",
        "url": row.get("url"),
        "aliases": [f"{company} ({number})"] if number else [],
        "dates": [("dissolved", dissolved), ("disclaimed", signed)],
    }


CANMORE_TERMS = ("OBSERVATION POST", "BUNKER", "PILLBOX", "BATTERY", "AIRFIELD", "AERODROME", "COLLIERY",
                 "MINE", "QUARR", "ADIT", "TUNNEL", "VIADUCT", "RAILWAY STATION", "MILL", "FACTORY", "FOUNDRY",
                 "BREWERY", "DISTILLERY", "ENGINE HOUSE", "IRONWORKS", "BRICKWORKS", "GASWORKS", "STEELWORKS",
                 "PUMPING STATION", "ASYLUM", "SANATORIUM", "WORKHOUSE")
CANMORE_WHERES = [f"UPPER(SITETYPE) LIKE '%{term}%'" for term in CANMORE_TERMS]

DATASETS = {
    d.key: d for d in [
        Dataset(
            key="heritage_at_risk",
            label="Heritage at Risk (England)",
            licence="Open Government Licence v3.0",
            attribution="Contains Historic England data © Historic England",
            home="https://opendata-historicengland.hub.arcgis.com/",
            fetch=HeritageAtRisk(),
            judge=_har,
            checks=True,
        ),
        Dataset(
            key="canmore",
            label="Canmore (Scotland)",
            licence="Open Government Licence v3.0",
            attribution="Contains Historic Environment Scotland and Ordnance Survey data "
                        "© Historic Environment Scotland",
            home="https://canmore.org.uk/",
            fetch=ArcGISByIds("https://inspire.hes.scot/arcgis/rest/services/CANMORE/Canmore_Points/MapServer/0",
                              CANMORE_WHERES, edited="LASTUPDATE",
                              fields="CANMOREID,SITENUMBER,NMRSNAME,ALTNAME,SITETYPE,BROADCLASS,URL,ENTRYDATE,LASTUPDATE"),
            judge=_canmore,
            checks=True,
        ),
        Dataset(
            key="coflein",
            label="Coflein (Wales)",
            licence="Open Government Licence v2.0",
            attribution="Site data from the National Monuments Record of Wales (RCAHMW)",
            home="https://coflein.gov.uk/",
            fetch=WFS("https://datamap.gov.wales/geoserver/wfs",
                      "geonode:rcahmw_nmrw_terrestrialsites_rcahmw_bng",
                      fields="nprn,name,site_type,latitude,longitude,url_en,lastupdate",
                      lat_field="latitude", lng_field="longitude", edited="lastupdate"),
            judge=_coflein,
            checks=True,
        ),
        Dataset(
            key="schools",
            label="Closed schools (England)",
            licence="Open Government Licence v3.0",
            attribution="Contains Department for Education data © Crown copyright, from Get Information about Schools",
            home="https://www.get-information-schools.service.gov.uk/",
            fetch=SchoolsRegister(),
            judge=_school,
            checks=True,
        ),
        Dataset(
            key="scotland_vdl",
            label="Vacant & derelict land (Scotland)",
            licence="Open Government Licence v3.0",
            attribution="Contains Scottish Vacant and Derelict Land Survey data © Scottish Government",
            home="https://www.gov.scot/publications/the-scottish-vacant-and-derelict-land-survey-site-register/",
            fetch=ScotlandDerelictLand(),
            judge=_vdl,
            checks=True,
        ),
        Dataset(
            key="planit",
            label="Planning applications (UK PlanIt)",
            licence="Planning register data, via UK PlanIt",
            attribution="Planning applications collected by UK PlanIt (planit.org.uk) from council websites",
            home="https://www.planit.org.uk/",
            fetch=PlanIt(),
            judge=_planit,
            incremental=True,
            opt_in=True,
            remembers=True,
        ),
        Dataset(
            key="committees",
            label="Planning committee reports",
            licence="Quoted from councils' committee papers, most published under the Open Government Licence",
            attribution="A sentence from each council's own planning report, found through its ModernGov site",
            home="https://github.com/aidenharwood/portfolio-python-bandobuddy#planning-committee-reports",
            fetch=CommitteeReports(),
            judge=_committee,
            incremental=True,
            opt_in=True,
            remembers=True,
            shortfall=CommitteeReports().shortfall,
        ),
        Dataset(
            key="disclaimers",
            label="Dissolved companies' land the Crown disclaimed",
            licence="Open Government Licence v3.0",
            attribution="Contains notices from The Gazette, Crown copyright, under the Open Government Licence",
            home="https://www.thegazette.co.uk/all-notices/notice?noticetypes=2603",
            fetch=gazette.Disclaimers(),
            judge=_disclaimer,
            incremental=True,
            remembers=True,
        ),
        Dataset(
            key="care_closures",
            label="Closed care homes & hospitals (England)",
            licence="Open Government Licence v3.0",
            attribution="Contains Care Quality Commission data © CQC",
            home="https://www.cqc.org.uk/about-us/transparency/using-cqc-data",
            fetch=registers.CqcClosures(),
            judge=_cqc,
            remembers=True,
        ),
        Dataset(
            key="nhs_estates",
            label="Empty NHS sites (England)",
            licence="Open Government Licence v3.0",
            attribution="Contains NHS England data (Estates Returns Information Collection)",
            home="https://digital.nhs.uk/data-and-information/publications/statistical/"
                 "estates-returns-information-collection",
            fetch=registers.NhsEstates(),
            judge=_nhs_estate,
            remembers=True,
            opt_in=True,       # its file host's robots.txt turns away every robot: the owner's call to make
        ),
        Dataset(
            key="railway_estate",
            label="Closed railway tunnels & viaducts",
            licence="Published by National Highways (Historical Railways Estate)",
            attribution="Contains National Highways information (Historical Railways Estate structures)",
            home="https://nationalhighways.co.uk/our-work/historical-railways-estate/about-the-hre/",
            fetch=registers.RailwayEstate(),
            judge=_railway_estate,
            checks=True,
        ),
        Dataset(
            key="mod_disposals",
            label="MOD sites being disposed of",
            licence="Open Government Licence v3.0",
            attribution="Contains Ministry of Defence data (Disposal Database)",
            home="https://www.gov.uk/government/publications/disposal-database-house-of-commons-report",
            fetch=registers.MoDisposals(),
            judge=_mod,
            remembers=True,
        ),
        Dataset(
            key="buildings_at_risk",
            label="Buildings at Risk (Scotland)",
            licence="Open Government Licence v3.0",
            attribution="Contains Historic Environment Scotland and OS data © Historic Environment Scotland and Crown "
                        "Copyright and database right, licensed under the Open Government Licence v3.0",
            home="https://www.buildingsatrisk.org.uk/",
            fetch=registers.BuildingsAtRisk(),
            judge=_barr,
            checks=True,
            every_days=30,     # paused since 2024: a look a month, in case it starts again
        ),
        Dataset(
            key="active_places",
            label="Closed sports & leisure centres (England)",
            licence="CC BY 4.0",
            attribution="Contains Data © Sport England",
            home="https://www.activeplacespower.com/",
            fetch=ActivePlaces(),
            judge=_active_place,
            checks=True,
        ),
        Dataset(
            key="ni_defence",
            label="Defence heritage (Northern Ireland)",
            licence="Open Government Licence v3.0",
            attribution="Contains Department for Communities (Historic Environment Division) data © Crown copyright",
            home="https://admin.opendatani.gov.uk/dataset/ec7d7c68-6eba-48d3-9ce0-c109b17bc3fa",
            fetch=registers.DefenceHeritage(),
            judge=_ni_defence,
            checks=True,
        ),
        Dataset(
            key="geograph",
            label="Photos of derelict buildings (Geograph)",
            licence="CC BY-SA 2.0",
            attribution="Photo captions © Geograph Britain and Ireland's contributors, each named with their photo",
            home="https://www.geograph.org.uk/",
            fetch=geograph.Geograph(),
            judge=geograph.judge,
            remembers=True,
        ),
        Dataset(
            key="old_maps",
            label="Old OS maps (1888-1913)",
            licence="CC BY-SA 4.0 (GB1900 gazetteer)",
            attribution="GB1900 gazetteer: Great Britain Historical GIS, University of Portsmouth, the GB1900 partners "
                        "and volunteers; served by the National Library of Scotland",
            home="https://www.visionofbritain.org.uk/data/#tabgb1900",
            fetch=OldMaps(),
            judge=_old_map,
            every_days=90,     # the transcription's finished: six pages a season is plenty
        ),
        Dataset(
            key="brownfield",
            label="Brownfield registers (England)",
            licence="Open Government Licence v3.0",
            attribution="Contains public sector information licensed under the Open Government Licence v3.0",
            home="https://www.planning.data.gov.uk/dataset/brownfield-land",
            fetch=PlanningData("brownfield-land"),
            judge=_brownfield,
            checks=True,
        ),
    ]
}


def collect(dataset: Dataset, session: requests.Session, progress: Progress, cancel=None,
            data_dir: Path | None = None, state: dict | None = None) -> Iterator[dict]:
    """Every record from one register that's worth keeping, ready for the store. Raises seen.Unchanged when there's
    nothing new since `state`, which is updated to say what was read."""
    extra = {**({"data_dir": data_dir} if dataset.remembers else {}), **({"state": state} if dataset.checks else {})}
    rows = dataset.fetch(session, progress, cancel, **extra)
    for row in rows:
        item = dataset.judge(row)
        if not item or not item["ref"]:
            continue
        item["dataset"] = dataset.key
        item["lat"], item["lng"] = row["lat"], row["lng"]
        item["dates"] = [[what, when] for what, when in item.get("dates") or () if when]
        item["reported_as"], item["reported"] = latest_date(item["dates"])
        if not item["name"]:
            item["name"] = f"Unnamed {item['kind']}"
        yield item
