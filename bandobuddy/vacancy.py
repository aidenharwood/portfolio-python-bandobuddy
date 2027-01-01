"""Evidence about the building itself. A business closing doesn't establish vacancy."""
from __future__ import annotations

import re
from datetime import date, timedelta

from .config import WEAK_BELOW
from .scoring import describe_osm

_DIRECT = re.compile(
    r"\b(?:derelict|abandoned|boarded[- ]up|vacant|unoccupied|(?:standing|stands?|stood|remains?|remained|been|"
    r"now) empty|empty (?:house|cottage|farmhouse|pub|hotel|school|church|chapel|factory|mill|warehouse|building)s?|"
    r"burnt?[- ]?(?:out|down)|fire[- ]?damaged|(?:gutted|destroyed) by fire|never (?:been )?occupied|not been occupied|mothballed|"
    r"uninhabitable|uninhabited|dilapidated|out of use|not in use|no longer in use|disused)\b", re.I)
_CONTRARY = re.compile(
    r"\b(?:no longer (?:vacant|abandoned|disused|derelict|empty|unoccupied)|"
    r"(?:now|still|currently|partly|partially) (?:in use|occupied|used as|operating)|"
    r"re[- ]?opened|has been converted|converted into|now houses|still in use|"
    r"(?:not|formerly|previously|was) (?:vacant|derelict|abandoned|disused)|temporarily (?:closed|vacant)|"
    r"vacant (?:land|plot|possession)|demolition approved|cleared vacant land)\b", re.I)


def conflict(site: dict) -> str | None:
    if site.get("wikidata_warning"):
        return site["wikidata_warning"]
    for item in site.get("osm", []):
        tags = item.get("tags", {})
        if (tags.get("occupied") == "yes" or tags.get("building:use") in
                {"residential", "apartments", "office", "commercial", "retail", "industrial"}
                or any(tags.get(k) not in (None, "", "no", "vacant", "disused", "abandoned", "closed")
                       for k in ("shop", "office", "craft", "amenity", "healthcare", "tourism"))
                and not any(tags.get(k) == "yes" for k in ("disused", "abandoned"))):
            return "OpenStreetMap also maps a current use here"
        if any(_CONTRARY.search(tags.get(k, "")) for k in ("description", "note")):
            return "OpenStreetMap notes conflict with vacancy"
    for item in site.get("wikidata", []):
        if item.get("conflict"):
            return item["conflict"]
    return None


def _stale(item: dict, today: date) -> bool:
    # An old edit bounds the age of a claim. A recent edit does not prove a visit.
    tags = item.get("tags", {})
    stamp = (tags.get("check_date:building") or tags.get("survey:date") or tags.get("check_date")
             or item.get("reported"))
    if not stamp:
        return False
    try:
        day = date.fromisoformat(stamp + "-01-01" if len(stamp) == 4 else stamp[:10])
    except ValueError:
        return True
    return day > today or (today - day) > timedelta(days=round(365.25 * 5))


def vacancy_reason(site: dict, today: date | None = None) -> str | None:
    """Require one direct source of sufficient weight before name/type bonuses or merging."""
    today = today or date.today()
    if site.get("gone") or site.get("in_use") or site.get("conflict"):
        return None
    for item in site["osm"]:
        tags = item["tags"]
        if item["weight"] < WEAK_BELOW or _stale(item, today) or "no" in (tags.get("vacant"), tags.get("building")):
            continue
        building = any(tags.get(k) not in (None, "", "no", "false", "0", "ruins", "roof")
                       for k in ("building", "abandoned:building", "disused:building",
                                 "building:condition", "building:use"))
        if not building or tags.get("ruins") == "yes" or tags.get("building") == "ruins":
            continue
        evidence = item["evidence"]
        if evidence.startswith(("OSM: name ", "OSM: disused:", "OSM: abandoned:")):
            # A former tenant or a name alone doesn't establish the state of the building.
            for state in ("abandoned", "disused"):
                value = tags.get(state + ":building")
                if value and value not in ("no", "0", "false"):
                    return describe_osm(f"OSM: {state}:building={value}")
            continue
        if _DIRECT.search(evidence):
            return describe_osm(evidence)
    for item in site["wikidata"]:
        if item["weight"] < WEAK_BELOW or _stale(item, today):
            continue
        state = item["evidence"].split(";")[0]
        if state.startswith("Wikidata: state of use") and _DIRECT.search(state):
            return state
    for item in site["open"]:
        text = item["evidence"]
        if item["weight"] < WEAK_BELOW or _stale(item, today) or _CONTRARY.search(text):
            continue
        if item["source"] == "nhs_estates" and "whole site" in text and "is unoccupied" in text:
            return text
        if item["source"] == "scotland_vdl" and "buildings as vacant" in text:
            return text
        if item["source"] in ("committees", "planit", "geograph") and _DIRECT.search(text):
            return text
        if item["source"] == "buildings_at_risk" and "has it as vacant" in text:
            return text
    return None
