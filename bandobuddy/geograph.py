"""Geograph: photos of derelict buildings and wartime structures, captioned by whoever stood in front of them.

Geograph Britain and Ireland has a photo of nearly every square kilometre, 8.7 million of them, each with a caption, a
date and where its subject is, usually to ten metres: "Derelict farmhouse, Kyre Green". Nothing official records
most of those places. The photos' details (not the photos) are published for download under a Creative Commons
licence, and that's what this reads: everything once (about 600 MB, read as it arrives rather than saved), then each
day's changes (about 100 KB).

A caption says what a place was like on the day, so how recent the photo is decides how good a lead it is. What
matched is kept in the data folder, and photos of one spot are one place.

Pillboxes, bunkers and airfields' battle headquarters count whatever the caption says of their state: nobody's used
one since. Geograph has photos of thousands that no open register or map has. (The Defence of Britain archive, the
fullest record of them, isn't published for reuse.)
"""
from __future__ import annotations

import gzip
import io
import json
import math
import re
import threading
import zlib
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Iterator

import requests

from .config import USER_AGENT
from .geo import haversine_m, nation, wgs84_to_bng
from .osm import Cancelled

DUMPS = "http://data.geograph.org.uk/dumps/"
CHANGES = DUMPS + "gridimage_search/"
PHOTO_URL = "https://www.geograph.org.uk/photo/{}"
MEMORY = "geograph.json"
READER = 2                 # raised when what counts as a match changes: everything's read again
SAME_SPOT_M = 60           # photos this close are of one place
SAME_HQ_M = 300            # ...and this close if they're a series on one battle headquarters: an airfield had one
HEADERS = {"User-Agent": USER_AGENT}
TIMEOUT = 120
Progress = Callable[[str, int, "int | None"], None]

# -- which photos -----------------------------------------------------------------------------------------

_BUILDING = (r"(?:farm ?house|house|cottage|bungalow|mansion|villa|lodge|hall|manor|croft|farm|barn|stables?|pub|inn|hotel"
             r"|motel|restaurant|cafe|club|cinema|theatre|school|college|church|chapel|kirk|hospital|asylum|sanatorium"
             r"|care home|nursing home|factory|works|mill|warehouse|workshop|depot|garage|petrol station|filling station"
             r"|shop|store|office|buildings?|outbuildings?|barracks|camp|hangar|control tower|bunker|police station"
             r"|fire station|library|swimming pool|lido|baths|nursery|dwelling|homestead|steading|brewery|maltings"
             r"|brickworks|power station|pumping station|sports centre|leisure centre|holiday camp|station|signal box"
             r"|premises|property|structure|flats|tower block|estate)s?")
_DEAD = (r"(?:derelict|abandoned|dilapidated|boarded[- ]?up|burnt?[- ]?out|burned[- ]?out|burnt[- ]?down|fire[- ]?damaged"
         r"|ruined|roofless|unoccupied|uninhabited|empty|disused|neglected|vacant)")
_DEAD_AFTER = (r"(?:derelict|abandoned|dilapidated|boarded[- ]?up|burnt?[- ]?out|burned[- ]?out|burnt[- ]?down"
               r"|fire[- ]?damaged|gutted by fire|destroyed by fire|unoccupied|standing empty|in ruins|disused|empty)")
# "Derelict farmhouse", "Ruined old weaving shed and barn"; or "Queen's Head pub, now boarded up".
_SAYS = re.compile(rf"\b{_DEAD}\b[\w ,'’-]{{0,30}}?\b{_BUILDING}\b"
                   rf"|\b{_BUILDING}\b[^.]{{0,40}}?\b(?:now |is |stands? |lies |currently |long |left |, |\()*\b{_DEAD_AFTER}\b",
                   re.I)
# ...not something other than a building, or one that's been put right.
_NOT = re.compile(r"railway|tramway|canal|quarr|\bpit\b|runway|trackbed|\btrack\b|\blines?\b|bridge|tunnel|phone|post ?box|trig"
                  r"|\bwells?\b|\bpumps?\b(?!ing)|signpost|\bsigns?\b|stile|\bgates?\b|\broad\b(?! )|machinery|tractor|vehicle"
                  r"|\bcars?\b|\bvans?\b|\bbus(?:es)?\b|coach(?:es)?\b|boat|trailer|nest|platform|kiln|milestone|level crossing"
                  r"|boundary|converted|restored|renovated|refurbished|not (?:derelict|abandoned)|no longer (?:derelict|empty"
                  r"|abandoned|disused)|(?:site|remains) of|demolished|\b(?:lane|street|road|avenue) \((?:disused|closed)\)"
                  r"|shieling|castle|abbey|priory|sheep ?fold|\bwall\b|tennis|equipment|hut circle|folly|henge|broch|socket"
                  r"|mill ?(?:race|pond|lade|leat|stream|stone)|canopy|notice|fence|plough|crane|locomotive|wagon|escalator|bench ?mark|greenhouse|glass ?house", re.I)
# Tags saying it outright: "derelict house", "house (derelict)", "public house (disused)". The broad category
# "Derelict, Disused" is no help by itself: it's on old railways, bench marks and lumps in fields.
_TAG = re.compile(rf"^(?:subject:|disused:|derelict:)?(?:(?:derelict|abandoned|vacant|empty|disused|dilapidated|boarded[- ]up"
                  rf"|burnt[- ]out)\b.*\b{_BUILDING}|(?:.*\b)?{_BUILDING} \((?:derelict|vacant|disused|abandoned|empty)\))$", re.I)
_RUINED = re.compile(r"\bruin|roofless", re.I)
_STATES = re.compile(r"derelict|abandoned|disused|empty|boarded|burnt|burned|fire[- ]?damaged|vacant|unoccupied|uninhabited"
                     r"|dilapidated|neglected", re.I)


# Wartime and Cold War structures by what they're called, what kind each is, and how good a lead: a battle headquarters
# has rooms to see, a pillbox one. Not Nissen huts (most are somebody's store) or radar stations (most are working).
_WARTIME = [(re.compile(rx, re.I), kind, weight) for rx, kind, weight in (
    (r"battle (?:command )?(?:headquarters|hq)\b", "bunker", 24),
    (r"\b(?:nuclear|cold war|ww ?(?:2|ii)|world war(?: two| ii| 2)?|wartime|war[- ]time|military|raf|underground|command|roc"
     r"|control|ammunition|starfish|decoy|civil defence|auxiliary unit) (?:control |command |observation )?bunker", "bunker", 24),
    (r"\broc (?:monitoring |observation |underground |nuclear )*(?:post|bunker)|(?:royal )?observer corps (?:\w+ ){0,2}(?:post|bunker)",
     "observation post", 24),
    (r"\b(?:raf|airfield|wartime|ww ?(?:2|ii)|disused|old|former)\b[^.]{0,40}\b(?:control tower|watch office)", "military building", 20),
    (r"\bpill[ -]?box(?:es)?\b", "pillbox", 20), (r"\bgun emplacement|anti[- ]?aircraft (?:battery|gun site|site|post)", "pillbox", 20),
    (r"\bair[- ]raid shelter", "air raid shelter", 20))]
_NOT_WARTIME = re.compile(r"museum|memorial|plaque|\b(?:site|remains) of\b|converted|conversion|restored|demolished|removed|golf|replica"
                          r"|reconstruct|re-?enact|post ?box|\bsigns?\b|\bnotice\b|\bbench ?mark|pill ?box (?:hill|lane|road|cottage)", re.I)
# "View from the pillbox", "Path past an air raid shelter": a photo of something else.
_BACKGROUND = re.compile(r"\b(?:from|past|near|towards|beyond|behind|above|opposite|below|approaching|beside|by|to|between|with)\b"
                         r"[^,:;(]{0,25}$", re.I)


def wartime(title: str) -> tuple[str, int] | None:
    """(kind, weight) for a caption that names a wartime structure as what's in the photo."""
    if _NOT_WARTIME.search(title):
        return None
    for rx, kind, weight in _WARTIME:
        m = rx.search(title)
        if m and not _BACKGROUND.search(title[:m.start()]):
            return kind, weight
    return None


def matches(title: str, tags: str = "", comment: str = "") -> tuple[str, str] | None:
    """What says this is a photo of a derelict building: its ("title", ""), a ("tag", which), its ("words", them). Or of
    a ("wartime", "") structure."""
    if wartime(title):
        return "wartime", ""
    if _NOT.search(title):
        return None
    if _SAYS.search(title):
        return "title", ""
    labels = [t.strip() for t in tags.split("?")]
    tag = next((t for t in labels if _TAG.match(t) and not _NOT.search(t)), None)
    if tag:
        return "tag", tag
    if any(t.startswith("top:Derelict") for t in labels) and _SAYS.search(comment) and not _NOT.search(comment):
        return "words", comment[:200]
    return None


# What a line of the download has in it if it might matter. Looked for a block at a time: 17 million lines, and a
# pattern tried on each took five minutes.
_WORDS = (b"derelict", b"abandoned", b"disused", b"dilapidated", b"boarded", b"burnt", b"burned", b"fire damaged",
          b"fire-damaged", b"by fire", b"ruin", b"roofless", b"unoccupied", b"uninhabited", b"empty", b"neglected",
          b"vacant")
_WARTIME_WORDS = (b"battle h", b"battle command", b"bunker", b"roc ", b"observer corps", b"control tower", b"watch office",
                  b"pillbox", b"pill box", b"pill-box", b"gun emplacement", b"aircraft", b"raid shelter")


def _photo(title, taken, lat, lng, who, match: tuple[str, str]) -> dict | None:
    try:
        lat, lng = round(float(lat), 6), round(float(lng), 6)
    except ValueError:
        return None
    if not taken or taken.startswith("0000") or nation(lat, lng) is None:       # the Republic's photos are in there too
        return None
    if nation(lat, lng) != "northern_ireland":
        e, n = wgs84_to_bng(lat, lng)
        if abs(e % 1000 - 500) < 3 and abs(n % 1000 - 500) < 3:      # only the kilometre square is known
            return None
    why, said = match
    return {"title": title, "on": taken.replace("-00", "-01"), "lat": lat, "lng": lng, "by": who, "why": why,
            **({"said": said} if said else {})}


# -- reading the downloads ----------------------------------------------------------------------------------

def _stop(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def _gz_blocks(chunks) -> Iterator[bytes]:
    """A gzipped download as it arrives, in blocks of whole lines."""
    unzip, pending = zlib.decompressobj(31), b""
    for chunk in chunks:
        block = pending + unzip.decompress(chunk)
        end = block.rfind(b"\n") + 1
        pending = block[end:]
        if end:
            yield block[:end]
    if pending:
        yield pending + b"\n"


def _lines_with(block: bytes, words=_WORDS) -> set[bytes]:
    low, found = block.lower(), {}
    for word in words:
        at = low.find(word)
        while at >= 0:
            start, end = low.rfind(b"\n", 0, at) + 1, low.find(b"\n", at)
            found[start] = end
            at = low.find(word, end)
    return {block[start:end] for start, end in found.items()}


def _text(raw: bytes) -> str:
    """The tables are in Windows' Latin; tabs and line breaks inside a field are written out."""
    return raw.decode("cp1252", "replace").replace("\\r", "").replace("\\n", " ").replace("\\t", " ")


# A row of a MySQL dump: quoted text (with its escapes), or anything else up to the comma.
_FIELD = re.compile(r"'((?:[^'\\]|\\.|'')*)'|([^,()']+)")
_ESCAPED = re.compile(r"\\(.)")
_COLUMNS = {"id": 0, "title": 3, "taken": 6, "who": 12, "words": 14, "lat": 15, "lng": 16, "tags": 21}


def _sql_row(line: str) -> dict | None:
    fields = [_ESCAPED.sub(lambda m: {"n": " ", "r": "", "t": " "}.get(m.group(1), m.group(1)), m.group(1)).replace("''", "'")
              if m.group(1) is not None else m.group(2).strip() for m in _FIELD.finditer(line)]
    if len(fields) <= _COLUMNS["tags"] or not fields[0].isdigit():
        return None
    return {name: fields[at] for name, at in _COLUMNS.items()}


class Photos:
    """What's matched so far, in the data folder: {photo id: its details}, and the day it's up to."""

    def __init__(self, path: Path | None):
        self.path = path
        self.data: dict = {"reader": READER, "upto": None, "photos": {}}
        if path and path.exists():
            try:
                kept = json.loads(path.read_text(encoding="utf-8"))
                if kept.get("reader") == READER:
                    self.data = kept
            except (OSError, ValueError):
                pass

    def save(self) -> None:
        if self.path:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            tmp.replace(self.path)


class Geograph:
    def __call__(self, session: requests.Session, progress: Progress, cancel=None,
                 data_dir: Path | None = None) -> Iterator[dict]:
        kept = Photos(Path(data_dir) / MEMORY if data_dir else None)
        listed = session.get(CHANGES + "files.json", headers=HEADERS, timeout=TIMEOUT)
        listed.raise_for_status()
        days = sorted((f["time"], f["filename"]) for f in listed.json() if ".incremental." in f["filename"])
        upto = kept.data["upto"]
        if not upto or not days or days[0][0] > upto + 2 * 86400:      # never read, or so long ago that days are missing
            kept.data = self._everything(session, progress, cancel)
            upto = kept.data["upto"]
            kept.save()
        new = [(when, name) for when, name in days if when > upto]
        for n, (when, name) in enumerate(new, 1):
            _stop(cancel)
            progress("reading each day's new photos", n, len(new))
            self._one_day(session, name, kept.data["photos"])
            kept.data["upto"] = when
        if new:
            kept.save()
        places = spots(kept.data["photos"])
        progress("photos of derelict buildings and wartime structures", len(places), len(places))
        yield from places

    def _everything(self, session: requests.Session, progress: Progress, cancel) -> dict:
        """Every photo there is. The descriptions and tags first, for the photos whose caption doesn't say; then the
        captions, which come with where each photo is."""
        said: dict[bytes, tuple[str, str]] = {}
        blocks, _ = self._table(session, "gridimage_text", "reading Geograph's descriptions", progress, cancel)
        for block in blocks:
            for line in _lines_with(block):
                f = _text(line).split("\t")
                match = matches("", f[3], f[2]) if len(f) > 3 else None
                if match:
                    said[f[0].encode()] = match
        photos: dict[str, dict] = {}
        blocks, upto = self._table(session, "gridimage_base", "reading Geograph's captions", progress, cancel)
        for block in blocks:
            lines = _lines_with(block, _WORDS + _WARTIME_WORDS)
            lines.update(line for line in block.split(b"\n") if line[:line.find(b"\t")] in said)
            for line in lines:
                f = _text(line).split("\t")
                if len(f) <= 10 or f[4] not in ("geograph", "accepted"):
                    continue
                match = matches(f[3]) or (None if _NOT.search(f[3]) else said.get(f[0].encode()))
                photo = _photo(f[3], f[5], f[9], f[10], f[2], match) if match else None
                if photo:
                    photos[f[0]] = photo
        return {"reader": READER, "upto": upto, "photos": photos}

    @staticmethod
    def _table(session: requests.Session, name: str, stage: str, progress: Progress, cancel):
        """One of Geograph's tables, a block of lines at a time, and when it was made."""
        resp = session.get(f"{DUMPS}{name}.tsv.gz", headers=HEADERS, timeout=TIMEOUT, stream=True)
        resp.raise_for_status()
        try:
            made = int(parsedate_to_datetime(resp.headers.get("Last-Modified")).timestamp())
        except (TypeError, ValueError):
            made = int((datetime.now(timezone.utc) - timedelta(days=2)).timestamp())

        def blocks():
            lines = 0
            with resp:
                for n, block in enumerate(_gz_blocks(resp.iter_content(1 << 18))):
                    lines += block.count(b"\n")
                    if n % 50 == 0:
                        _stop(cancel)
                        progress(stage, lines, None)
                    yield block
        return blocks(), made

    @staticmethod
    def _one_day(session: requests.Session, name: str, photos: dict) -> None:
        resp = session.get(CHANGES + name, headers=HEADERS, timeout=TIMEOUT)
        resp.raise_for_status()
        for raw in gzip.open(io.BytesIO(resp.content)):
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("DELETE"):
                for gone in re.findall(r"\d+", line.partition(" IN ")[2]):
                    photos.pop(gone, None)
                continue
            row = _sql_row(line) if line.startswith("(") else None
            if not row:
                continue
            match = matches(row["title"], row["tags"], row["words"])
            photo = _photo(row["title"], row["taken"], row["lat"], row["lng"], row["who"], match) if match else None
            if photo:
                photos[row["id"]] = photo
            else:
                photos.pop(row["id"], None)        # its caption's been changed, or it's been moved


def spots(photos: dict[str, dict]) -> list[dict]:
    """One row a place: its latest photo, and how many there are. Known by its first photo, so a new photo of it
    isn't a new place."""
    cells: dict[tuple[int, int], list[dict]] = {}
    headquarters: dict[str, list[dict]] = {}
    out = []
    for pid, p in sorted(photos.items(), key=lambda kv: int(kv[0])):
        ci, cj = math.floor(p["lat"] / 0.001), math.floor(p["lng"] / 0.0015)
        place = next((s for di in (-1, 0, 1) for dj in (-1, 0, 1) for s in cells.get((ci + di, cj + dj), ())
                      if haversine_m(p["lat"], p["lng"], s["at"][0], s["at"][1]) <= SAME_SPOT_M), None)
        hq = _place_name(p["title"]).lower() if p["why"] == "wartime" and _WARTIME[0][0].search(p["title"]) else None
        if place is None and hq:
            place = next((s for s in headquarters.get(hq, ())
                          if haversine_m(p["lat"], p["lng"], s["at"][0], s["at"][1]) <= SAME_HQ_M), None)
        if place is None:
            place = {"ref": pid, "at": (p["lat"], p["lng"]), "photos": 0, "on": ""}
            cells.setdefault((ci, cj), []).append(place)
            out.append(place)
        if hq and place not in headquarters.setdefault(hq, []):
            headquarters[hq].append(place)
        place["photos"] += 1
        if p["on"] >= place["on"]:
            place.update(p, photo=pid)
    return out


# "Discovering RAF Ibsley: Battle Command Headquarters (5)", "WWII Hampshire - RAF Chilbolton Battle HQ (1)": a series of photos.
_SERIES = re.compile(r"^(?:discovering |[\w ]{0,20}\bww ?(?:2|ii)\b[\w ]{0,20}(?::| -)\s+)", re.I)


def _place_name(title: str) -> str:
    name = _SERIES.sub("", re.sub(r"\s*[(\[]?\d+ of \d+[)\]]?\s*$|\s*\(\d+\)\s*$", "", title)).strip(" .,:-")
    return (name[:1].upper() + name[1:] if name else title)[:80]


def judge(row: dict) -> dict:
    """A photo captioned as a derelict building, as a lead: better the more recent it is."""
    title = re.sub(r"\s+", " ", row["title"]).strip()
    said = title if row["why"] == "title" else f"{title} {row.get('said') or ''}"
    try:
        years = (date.today() - date.fromisoformat(row["on"])).days / 365.25
    except ValueError:
        years = 99
    kind = next((k for rx, k in _KINDS if rx.search(title)), "building")
    weight = 20 if years <= 5 else 14 if years <= 10 else 6
    if row["why"] == "wartime":        # concrete: it'll be there yet, if the photo isn't too old
        kind, weight = wartime(title) or ("military building", 12)
        weight -= 0 if years <= 10 else 4
    elif kind in ("farm buildings", "shop") or (_RUINED.search(said) and not _STATES.search(said)):
        weight = min(weight, 12)       # a great many barns, and roofless crofts
    if row["why"] in ("tag", "words"):          # a tag or a description can be of something in the background
        weight = min(weight, 16 if row["why"] == "tag" else 14)
    more = f", one of {row['photos']} here" if row["photos"] > 1 else ""
    quote = f"\"{title}\"" + (f", tagged \"{row['said']}\"" if row["why"] == "tag" and row.get("said") else
                              f": \"{row['said'].strip()[:160]}\"" if row.get("said") else "")
    return {
        "ref": row["ref"],
        "name": _place_name(title) if row["why"] == "wartime" else title[:80],
        "kind": kind,
        "weight": weight,
        "evidence": f"A photo on Geograph by {row['by']}, {row['on']}{more}: {quote}",
        "url": PHOTO_URL.format(row["photo"]),
        "dates": [("photographed", row["on"])],
    }


_KINDS = [(re.compile(rx, re.I), kind) for rx, kind in (
    (r"farm ?house|cottage|bungalow|mansion|villa|lodge|manor|croft|dwelling|\bhomes?\b|(?<!public )(?<!ware)\bhouses?\b", "house"),
    (r"public house|\bpub\b|\binn\b|tavern", "pub"), (r"hotel|motel", "hotel"), (r"chapel|church|kirk", "chapel"),
    (r"school|college", "school"), (r"hospital|asylum|sanatorium|care home|nursing home", "hospital"),
    (r"cinema|theatre", "cinema"), (r"swimming|lido|baths", "swimming pool"),
    (r"bunker|barracks|\bcamp\b|hangar|control tower|military|pillbox|airfield", "military building"),
    (r"mill|factory|works|warehouse|brewery|maltings|power station|pumping station|depot", "industrial building"),
    (r"\bshops?\b|\bstores?\b|restaurant|cafe", "shop"), (r"\bfarm|barns?\b|stables?|steading|outbuilding|cowshed", "farm buildings"),
)]
