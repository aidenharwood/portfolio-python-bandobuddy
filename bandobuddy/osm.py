"""OpenStreetMap: find places mappers have tagged as abandoned, disused or ruined - plus old mines,
bunkers, pillboxes, caves and dead railway tunnels - in a local .osm.pbf extract (see extract.py), and then
in each day's changes to it.

Reading a local file means no rate limits, full coverage, and free-text checks on every
name/description/note, which public Overpass servers can't afford to do for a whole country.
"""
from __future__ import annotations

import math
import re
import threading
from array import array
from bisect import bisect_left
from pathlib import Path
from typing import Callable, Iterator

from .access import OVERPASS
from .config import USER_AGENT
from .geo import haversine_m

# Lifecycle prefixes on things that are just lines on the ground (old trackbeds,
# removed power lines, etc.) - not somewhere to explore.
LINEAR_VALUES = {
    "rail", "tram", "light_rail", "narrow_gauge", "subway", "monorail", "funicular",
    "line", "minor_line", "cable", "road", "track", "path", "footway", "service",
    "unclassified", "residential", "canal", "ditch", "drain", "pipeline",
    "motorway", "trunk", "primary", "secondary", "tertiary", "motorway_link", "trunk_link", "primary_link",
    "secondary_link", "tertiary_link", "living_street", "pedestrian", "bridleway", "cycleway", "steps",
}

# Evidence weights, fed into the score in scoring.py.
STRONG = 35
MEDIUM = 25
CAVE = 15
WEAK = 10

DEAD_WORDS_RX = "derelict|abandoned|disused|boarded[- ]up|ruined|unoccupied|stands? empty|standing empty|vacant|mothballed"
_DEAD_WORDS = re.compile(rf"\b({DEAD_WORDS_RX})\b", re.I)
_PAST_OR_NEGATED = re.compile(r"\b(?:not|never|no longer|formerly|previously|once|was|temporarily|possibly)"
                              r"(?:\s+\w+){0,2}\s+$", re.I)
MINE_TAGS = {("man_made", "adit"), ("man_made", "mineshaft"), ("historic", "mine"), ("historic", "mine_shaft"),
             ("historic", "mine_adit"), ("historic", "quarry")}

# Cheap first check while streaming millions of tagged objects: key -> values worth a closer look.
_INTERESTING = {
    "abandoned": {"yes"},
    "disused": {"yes"},
    "building": {"ruins", "abandoned", "bunker", "derelict", "disused", "vacant", "demolished", "razed"},
    "building:condition": {"derelict", "abandoned", "ruinous", "ruined", "disused", "vacant"},
    "building:use": {"vacant", "disused", "abandoned", "unoccupied"},
    "vacant": {"yes"},
    "derelict": {"yes"},
    "ruins": {"yes"},
    "historic": {"ruins", "mine", "mine_shaft", "mine_adit", "quarry", "bunker", "pillbox", "railway_station"},
    "landuse": {"brownfield"},
    "man_made": {"adit", "mineshaft"},
    "natural": {"cave_entrance"},
    "military": {"bunker"},
    "railway": {"abandoned", "disused"},
}
_TEXT_KEYS = ("name", "description", "note")


HERITAGE_OPERATORS = re.compile(r"english heritage|national trust|cadw|historic (environment )?scotland", re.I)
# A closed shop, bank or pub mapped as a single point is usually a unit in a busy street,
# not a building standing empty.
POINT_UNIT_KEYS = ("disused:shop", "disused:amenity", "disused:office", "disused:craft", "disused:healthcare")
POINT_UNIT = 15


# In use as somewhere to visit: whatever it was, it's open, staffed and looked after now.
ATTRACTIONS = {"museum": "Museum", "gallery": "Gallery", "attraction": "Visitor attraction",
               "theme_park": "Theme park", "zoo": "Zoo", "aquarium": "Aquarium"}


# Gone, or going: mapped with OpenStreetMap's "demolished:" and "razed:" lifecycle prefixes, or as a
# building site now. Not leads themselves, but whatever they cover isn't worth the trip any more.
GONE_PREFIXES = ("demolished", "razed", "destroyed")


def gone_as(tags: dict[str, str]) -> str | None:
    """"Demolished" or "Building site" if that's what's mapped here now, else None."""
    if tags.get("building") in ("demolished", "razed"):
        return "Demolished"
    for key, value in tags.items():
        if key.split(":", 1)[0] in GONE_PREFIXES and value != "no":
            return "Demolished"
    if tags.get("landuse") == "construction" or tags.get("building") == "construction":
        return "Building site"
    return None


def _looked_after(tags: dict[str, str]) -> bool:
    """Something the National Trust or the like runs for visitors: a house, a castle, a garden, a visitor centre. It
    also has walking routes, woods, commons, car parks and benches, and a bunker in a wood it owns is still a bunker in
    a wood: nobody's at the door."""
    if tags.get("highway") or tags.get("barrier"):
        return False
    return (tags.get("historic") not in (None, "no", "memorial", "milestone", "boundary_stone", "archaeological_site")
            or tags.get("building") not in (None, "no") or bool(tags.get("shop") or tags.get("fee") == "yes")
            or tags.get("leisure") == "garden" or tags.get("amenity") in ("cafe", "restaurant", "pub", "place_of_worship")
            or tags.get("information") in ("office", "visitor_centre"))


def in_use_as(tags: dict[str, str]) -> str | None:
    """What a place is in use as today, if that's a visitor attraction ("Museum"), else None."""
    if tags.get("type") == "route" or tags.get("route"):       # the line of a walk or a railway, not what it passes
        return None
    if tags.get("tourism") in ATTRACTIONS:
        return ATTRACTIONS[tags["tourism"]]
    if tags.get("railway") in ("station", "halt") and (tags.get("usage") == "tourism"
                                                       or tags.get("railway:preserved") == "yes"):
        return "Heritage railway"
    if HERITAGE_OPERATORS.search(tags.get("operator", "")) and _looked_after(tags):
        return "Heritage site"
    return None


ALT_NAME_KEYS = ("alt_name", "old_name", "loc_name", "official_name", "short_name")


def alt_names(tags: dict[str, str]) -> list[str]:
    """The other names a feature goes by ("Bethel Quarry" for Gripwood Quarry)."""
    names = []
    for key in ALT_NAME_KEYS:
        for name in (tags.get(key) or "").split(";"):
            if name.strip() and name.strip() != tags.get("name") and name.strip() not in names:
                names.append(name.strip())
    return names


def entrance_kind(tags: dict[str, str]) -> str | None:
    """Is this feature a way in (a cave entrance, adit or shaft), and which?"""
    if tags.get("natural") == "cave_entrance":
        return "Cave entrance"
    made = next((tags.get(k) for k in ("man_made", "disused:man_made", "abandoned:man_made") if tags.get(k)), None)
    if made == "adit" or tags.get("historic") in ("mine_adit", "adit"):
        return "Adit"
    if made == "mineshaft" or tags.get("historic") in ("mine_shaft", "mineshaft"):
        return "Air shaft" if tags.get("mineshaft_type") in ("air", "ventilation") else "Shaft"
    return None


def is_heritage_site(tags: dict[str, str]) -> bool:
    """Ruins that are a visitor attraction (castles, abbeys) rather than somewhere to explore."""
    return (tags.get("historic") in ("castle", "abbey", "monastery", "archaeological_site")
            or tags.get("tourism") in ("attraction", "museum")
            or bool(tags.get("opening_hours") or tags.get("fee"))
            or bool(HERITAGE_OPERATORS.search(tags.get("operator", ""))))


# Not places to go and see, whatever state they're in: a disused phone box (or one turned into a book swap),
# a post box, a cash machine, a capped well-head.
NOT_PLACES = {"telephone", "public_bookcase", "post_box", "vending_machine", "atm", "bench", "waste_basket", "recycling",
              "drinking_water", "charging_station", "bicycle_parking", "parking_space", "petroleum_well", "water_well",
              "street_cabinet", "survey_point", "letter_box", "grit_bin", "fire_hydrant", "defibrillator", "clock",
              "parcel_locker", "toilets", "shelter", "telephone_box"}


def not_a_place(tags: dict[str, str]) -> bool:
    for key in ("amenity", "man_made", "street_furniture"):
        for prefix in ("", "disused:", "abandoned:"):
            if tags.get(prefix + key) in NOT_PLACES:
                return True
    return False


def classify(tags: dict[str, str], element: str | None = None) -> tuple[str, int] | None:
    """Return (evidence description, weight) or None if this element is just noise.

    `element` is "node", "way" or "relation" when known; it only changes a few weights.
    """
    if not_a_place(tags) or gone_as(tags):
        return None
    verdict = _classify(tags)
    if not verdict:
        return None
    evidence, weight = verdict
    if weight == STRONG and ("building=" in evidence or "ruins" in evidence) and is_heritage_site(tags):
        return f"{evidence} (heritage site open to visitors)", WEAK
    if element == "node" and weight == MEDIUM and evidence.startswith(tuple(f"OSM: {k}" for k in POINT_UNIT_KEYS)):
        return f"{evidence} (a single shop unit)", POINT_UNIT
    return evidence, weight


# What a place *is*, most telling first. A lifecycle prefix only means something on one of these:
# "disused:amenity=pub" is a shut pub, but "disused:website" is only a lapsed website.
FEATURE_KEYS = ("amenity", "shop", "railway", "aeroway", "military", "healthcare", "office", "craft", "tourism",
                "leisure", "club", "industrial", "man_made", "power", "public_transport", "emergency", "historic",
                "landuse", "building", "highway", "waterway")


def _classify(tags: dict[str, str]) -> tuple[str, int] | None:
    tunnel = tags.get("tunnel") not in (None, "no")
    meaningful = {}
    for base in FEATURE_KEYS:
        for state in ("abandoned", "disused"):
            v = tags.get(f"{state}:{base}")
            if v in (None, "", "no", "false", "0") or (base in ("railway", "highway", "power", "waterway", "man_made")
                             and v in LINEAR_VALUES and not tunnel):
                continue
            meaningful[f"{state}:{base}"] = v

    if tags.get("ruins") == "yes":
        return "OSM: building=ruins", STRONG
    for key in ("building", "building:condition", "building:use", "derelict", "vacant"):
        value = tags.get(key)
        if value not in _INTERESTING[key] or value == "bunker":
            continue
        if key in ("vacant", "derelict") and tags.get("building") in (None, "no"):
            continue
        weight = MEDIUM if key == "vacant" or value in ("disused", "vacant", "unoccupied") else STRONG
        return f"OSM: {key}={value}", weight
    if tags.get("abandoned") == "yes":
        return "OSM: abandoned=yes", STRONG
    for k, v in meaningful.items():
        if k.startswith("abandoned:"):
            what = "abandoned railway tunnel" if tunnel and v in LINEAR_VALUES else f"{k}={v}"
            return f"OSM: {what}", STRONG
    if tunnel and tags.get("railway") in ("abandoned", "disused"):
        return f"OSM: {tags['railway']} railway tunnel", STRONG
    for key in _TEXT_KEYS:
        m = _DEAD_WORDS.search(tags.get(key) or "")
        if m and not _PAST_OR_NEGATED.search(tags[key][:m.start()]):
            word = m.group(1).lower()
            if word in ("vacant", "unoccupied") and (key == "name" or not tags.get("building")):
                continue
            if word == "vacant" and re.match(r" (?:land|plot|possession|unit|shop)\b", tags[key][m.end():], re.I):
                continue
            return f"OSM: {key} says '{word}'", MEDIUM
    if tags.get("disused") == "yes":
        return "OSM: disused=yes", MEDIUM
    for k, v in meaningful.items():
        what = "disused railway tunnel" if tunnel and v in LINEAR_VALUES else f"{k}={v}"
        return f"OSM: {what}", MEDIUM
    for k, v in MINE_TAGS:
        if tags.get(k) == v:
            return f"OSM: old mine or quarry ({k}={v})", MEDIUM
    if tags.get("military") == "bunker" or tags.get("building") == "bunker" or tags.get("historic") in ("bunker", "pillbox"):
        kind = tags.get("bunker_type") or tags.get("historic") or "bunker"
        return f"OSM: military bunker ({kind})", MEDIUM
    if tags.get("historic") == "railway_station":
        return "OSM: former railway station (historic=railway_station)", MEDIUM
    if tags.get("natural") == "cave_entrance":
        return "OSM: cave entrance", CAVE
    # Usually castles, abbeys and other heritage sites open to visitors, not bandos.
    if tags.get("historic") == "ruins":
        return "OSM: historic=ruins (often a heritage site)", WEAK
    if tags.get("landuse") == "brownfield":
        return "OSM: landuse=brownfield", WEAK
    return None


def best_name(tags: dict[str, str]) -> str | None:
    for key in ("name", "abandoned:name", "disused:name", "old_name", "was:name", "official_name"):
        if tags.get(key):
            return tags[key]
    return None


def describe_kind(tags: dict[str, str]) -> str:
    if tags.get("natural") == "cave_entrance":
        return "cave entrance"
    for key in ("building", "amenity", "shop", "tourism", "leisure", "industrial",
                "man_made", "railway", "military", "historic", "landuse"):
        for prefix in ("", "abandoned:", "disused:"):
            v = tags.get(prefix + key)
            if key == "building" and v in ("vacant", "derelict", "disused", "abandoned"):
                continue
            if v and v not in ("yes", "ruins"):
                return v.replace("_", " ")
    return "building" if tags.get("building") in ("vacant", "derelict", "disused", "abandoned") else "structure"


def is_candidate(tags) -> bool:
    """Fast pre-check on an osmium TagList (or any iterable of objects with .k/.v)."""
    for tag in tags:
        k = tag.k
        if k.startswith(("abandoned", "disused")):
            base = k.split(":", 1)[1] if ":" in k else ""
            if base in FEATURE_KEYS or (not base and tag.v == "yes"):
                return True
            continue
        values = _INTERESTING.get(k)
        if values is not None and tag.v in values:
            return True
        if (k == "tourism" and tag.v in ATTRACTIONS) or (k == "usage" and tag.v == "tourism") \
                or (k == "operator" and HERITAGE_OPERATORS.search(tag.v)):
            return True  # not a lead itself, but it tells us a lead nearby is open to the public
        if k.split(":", 1)[0] in GONE_PREFIXES or (k in ("landuse", "building") and tag.v == "construction"):
            return True  # nor this, but it says a lead here has gone
        if k in _TEXT_KEYS and _DEAD_WORDS.search(tag.v):
            return True
    return False


class Cancelled(Exception):
    pass


def _edited(obj) -> str | None:
    """When an element was last edited, as a day: None if the extract doesn't say (it's 1970 then)."""
    try:
        stamp = obj.timestamp
        return stamp.strftime("%Y-%m-%d") if stamp and stamp.year >= 2004 else None
    except (AttributeError, ValueError):
        return None


# The same test in pyosmium's own code, for reading a whole country: what's-it=this pairs, keys that are rare enough to
# look at whatever they say, and the few with text in them.
_PAIRS = ([(key, value) for key, values in _INTERESTING.items() for value in values]
          + [("tourism", kind) for kind in ATTRACTIONS]
          + [("usage", "tourism"), ("landuse", "construction"), ("building", "construction")])
_RARE_KEYS = [f"{state}:{key}" for state in ("abandoned", "disused", *GONE_PREFIXES) for key in FEATURE_KEYS] \
    + list(GONE_PREFIXES)
_DEAD_TEXT = ("derelict", "abandoned", "disused", "boarded", "ruined", "unoccupied", "empty", "vacant", "mothballed")
_HERITAGE_TEXT = ("english heritage", "national trust", "cadw", "historic ")


def _might_say_so(tags) -> bool:
    text = f"{tags.get('name', '')}\n{tags.get('description', '')}\n{tags.get('note', '')}".lower()
    if any(word in text for word in _DEAD_TEXT):
        return True
    operator = tags.get("operator")
    return operator is not None and any(who in operator.lower() for who in _HERITAGE_TEXT)


def _candidates(path: str, cancel: threading.Event, report) -> Iterator:
    """Every object in the extract that is_candidate() accepts, once. Three passes, each filtered in pyosmium's own
    code before Python sees anything: trying is_candidate() on all 45 million tagged objects took 12 minutes."""
    import osmium
    from osmium.filter import KeyFilter, TagFilter

    had: set[tuple[str, int]] = set()
    for n, (wanted, check) in enumerate(((TagFilter(*_PAIRS), None), (KeyFilter(*_RARE_KEYS), None),
                                         (KeyFilter(*_TEXT_KEYS, "operator"), _might_say_so)), 1):
        seen = 0
        for obj in osmium.FileProcessor(path).with_filter(wanted):
            seen += 1
            if seen % 10_000 == 1:
                if cancel.is_set():
                    raise Cancelled()
                report(f"Reading OSM tags ({n} of 3)", seen, None)
            if (check and not check(obj.tags)) or not is_candidate(obj.tags):
                continue
            key = (obj.type_str(), obj.id)
            if key not in had:
                had.add(key)
                yield obj


# pyosmium's id filter holds a bit for every id up to the highest, in blocks it makes as they're needed: for nodes
# scattered over all 13 billion, 1.5 GB however few are asked for. That's what ran the server out of memory each time it
# got to the outlines, for ten weeks. So a range of ids at a time: 250 MB, and half a minute a pass.
ID_SPAN = 2_000_000_000


def _by_id(path: str, entity, ids: array) -> Iterator:
    """The objects with these ids (sorted)."""
    import osmium
    from osmium.filter import IdFilter

    at = 0
    while at < len(ids):
        end = bisect_left(ids, (ids[at] // ID_SPAN + 1) * ID_SPAN, at)
        yield from osmium.FileProcessor(path, entity).with_filter(IdFilter(ids[at:end]))
        at = end


def extract_candidates(
    pbf: Path,
    progress: Callable[[str, int, int | None], None] | None = None,
    cancel: threading.Event | None = None,
    on_nodes: Callable[[list[dict]], None] | None = None,
) -> list[dict]:
    """Every OSM element in the extract that classify() accepts, as {osm_id, lat, lng, tags, edited}.

    In stages, so no giant node-location index is needed:
      1. tagged objects: keep matching nodes (they carry coordinates), ways and relations
      2. member ways of matching relations: their node lists
      3. the nodes those ways use: their coordinates, to place each way/relation at its bbox centre
    """
    import osmium  # optional heavy dependency; only needed when building the database

    report = progress or (lambda stage, done, total: None)
    cancel = cancel or threading.Event()
    path = str(pbf)

    nodes: list[dict] = []
    ways: dict[int, tuple[dict, array]] = {}     # node ids as 8-byte integers: a UK run holds millions
    rels: dict[int, tuple[dict, array]] = {}
    for obj in _candidates(path, cancel, report):
        tags = {t.k: t.v for t in obj.tags}
        if classify(tags) is None and in_use_as(tags) is None and gone_as(tags) is None:
            continue
        kind = obj.type_str()
        edited = _edited(obj)
        if kind == "n":
            if obj.location.valid():
                nodes.append({"osm_id": f"node/{obj.id}", "lat": obj.location.lat, "lng": obj.location.lon,
                              "extent_m": 0, "tags": tags, "edited": edited})
        elif kind == "w":
            ways[obj.id] = (tags, array("q", (n.ref for n in obj.nodes)), edited)
        else:
            rels[obj.id] = (tags, array("q", (m.ref for m in obj.members if m.type == "w")), edited)
    if on_nodes and nodes:
        on_nodes(nodes)  # points are ready now; outlines need more passes

    member_ways: dict[int, array] = {}
    wanted_ways = {ref for _, members, _ in rels.values() for ref in members} - set(ways)
    if wanted_ways:
        report("Reading relation outlines", 0, len(wanted_ways))
        for w in _by_id(path, osmium.osm.WAY, array("q", sorted(wanted_ways))):
            member_ways[w.id] = array("q", (n.ref for n in w.nodes))
        if cancel.is_set():
            raise Cancelled()
    for wid, (_, refs, _) in ways.items():
        member_ways.setdefault(wid, refs)

    # Where every node those outlines use is. For the UK that's millions of nodes: held as a sorted array of
    # ids with their positions in two arrays alongside (about 24 bytes a node), not a dict of tuples (about
    # 200), which ran the server out of memory before it could save a single outline.
    ids = array("q", sorted({ref for refs in member_ways.values() for ref in refs}))
    lats, lngs = array("d", bytes(8 * len(ids))), array("d", bytes(8 * len(ids)))
    placed = bytearray(len(ids))
    if ids:
        report("Placing outlines", 0, len(ids))
        found = 0
        for n in _by_id(path, osmium.osm.NODE, ids):
            found += 1
            if found % 50_000 == 0:
                if cancel.is_set():
                    raise Cancelled()
                report("Placing outlines", found, len(ids))
            if n.location.valid():
                i = bisect_left(ids, n.id)
                if i < len(ids) and ids[i] == n.id:
                    lats[i], lngs[i], placed[i] = n.location.lat, n.location.lon, 1
        if cancel.is_set():
            raise Cancelled()

    def place(refs) -> tuple[float, float, int] | None:
        """Centre of the outline's box, and half its diagonal: how far the outline reaches."""
        s = w = math.inf
        n = e = -math.inf
        for ref in refs:
            i = bisect_left(ids, ref)
            if i < len(ids) and ids[i] == ref and placed[i]:
                s, n, w, e = min(s, lats[i]), max(n, lats[i]), min(w, lngs[i]), max(e, lngs[i])
        if s == math.inf:
            return None
        return (s + n) / 2, (w + e) / 2, round(haversine_m(s, w, n, e) / 2)

    out = list(nodes)
    for wid, (tags, refs, edited) in ways.items():
        c = place(refs)
        if c:
            out.append({"osm_id": f"way/{wid}", "lat": c[0], "lng": c[1], "extent_m": c[2], "tags": tags,
                        "edited": edited})
    for rid, (tags, members, edited) in rels.items():
        c = place(r for wid in members for r in member_ways.get(wid, ()))
        if c:
            out.append({"osm_id": f"relation/{rid}", "lat": c[0], "lng": c[1], "extent_m": c[2], "tags": tags,
                        "edited": edited})
    report("Placing outlines", len(ids), len(ids))
    return out


# -- each day's changes --------------------------------------------------------------------------------------

_TYPES = {"n": "node", "w": "way", "r": "relation"}


def read_changes(data: bytes, kind: str = "osc.gz") -> Iterator[tuple[str, dict | None]]:
    """What one change file says of each object in it, in order: its item, as extract_candidates() gives (but an outline
    isn't placed: the file has only its corners' ids); or None, for one that's deleted or isn't a candidate (now)."""
    import osmium

    for obj in osmium.FileProcessor(osmium.io.FileBuffer(data, kind)):
        osm_id = f"{_TYPES[obj.type_str()]}/{obj.id}"
        if obj.deleted or not is_candidate(obj.tags):
            yield osm_id, None
            continue
        tags = {t.k: t.v for t in obj.tags}
        if classify(tags) is None and in_use_as(tags) is None and gone_as(tags) is None:
            yield osm_id, None
            continue
        item = {"osm_id": osm_id, "tags": tags, "edited": _edited(obj)}
        if obj.type_str() == "n":
            if not obj.location.valid():
                continue
            item.update(lat=obj.location.lat, lng=obj.location.lon, extent_m=0)
        yield osm_id, item


OUTLINES_AT_ONCE = 400


def place_outlines(items: list[dict], session, cancel: threading.Event | None = None) -> list[dict]:
    """Where the outlines in a day's changes are (there are a few hundred), from Overpass: the middle of each one's box,
    and how far it reaches. Any Overpass doesn't have has been deleted since."""
    placed = []
    for at in range(0, len(items), OUTLINES_AT_ONCE):
        if at and (cancel or threading.Event()).wait(5):
            raise Cancelled()
        some = {i["osm_id"]: i for i in items[at:at + OUTLINES_AT_ONCE]}
        ids = {kind: ",".join(k.split("/")[1] for k in some if k.startswith(kind)) for kind in ("way", "relation")}
        wanted = "".join(f"{kind}(id:{which});" for kind, which in ids.items() if which)
        resp = session.post(OVERPASS, data={"data": f"[out:json][timeout:60];({wanted});out ids bb;"},
                            headers={"User-Agent": USER_AGENT}, timeout=90)
        resp.raise_for_status()
        answer = resp.json()
        if answer.get("remark"):      # it gave up part-way (too busy, say): what's missing hasn't been deleted
            raise RuntimeError(f"Overpass couldn't say where the changed outlines are: {answer['remark']}")
        for el in answer.get("elements") or []:
            box, item = el.get("bounds"), some.get(f"{el.get('type')}/{el.get('id')}")
            if box and item:
                s, w, n, e = box["minlat"], box["minlon"], box["maxlat"], box["maxlon"]
                placed.append({**item, "lat": (s + n) / 2, "lng": (w + e) / 2,
                               "extent_m": round(haversine_m(s, w, n, e) / 2)})
    return placed
