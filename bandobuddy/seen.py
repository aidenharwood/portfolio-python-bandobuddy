"""What each source looked like when it was last read, so looking again every day costs a request or two rather
than the whole register. Most change a few records a day, or nothing for months.

A source that can tell it hasn't changed (a file's ETag, a layer's last edit, this month's file name) raises
Unchanged, and everything it gave last time stands. One that can list what changed (Canmore, Coflein) gives just
those, and says the reading was `partial`, so what it leaves out isn't taken as gone. Either way the whole is read
again every REREAD_DAYS: for what's been taken off a register, and because how good a lead is fades with time."""
from __future__ import annotations

import hashlib
from datetime import date, timedelta
from functools import lru_cache
from importlib import resources

REREAD_DAYS = 30
OVERLAP_DAYS = 3          # changes are asked for from a few days before the last look, for records filed late
_RULES = ("opendata.py", "registers.py", "geo.py")     # what reads and judges the registers


class Unchanged(Exception):
    """Nothing to read: it's as it was."""


@lru_cache(maxsize=None)
def rules(*files: str) -> str:
    """Changes when the code that reads the registers (or these files) does: what's stored was judged by the old rules,
    so the next look reads everything again, changed or not."""
    digest = hashlib.blake2b(digest_size=8)
    for name in files or _RULES:
        digest.update(resources.files("bandobuddy").joinpath(name).read_bytes())
    return digest.hexdigest()


def whole_is_due(state: dict, every_days: int = REREAD_DAYS) -> bool:
    try:
        return date.fromisoformat(state["whole_on"]) <= date.today() - timedelta(days=every_days)
    except (KeyError, TypeError, ValueError):
        return True


def check(state: dict | None, version: str | None) -> None:
    """Stops here (Unchanged) if the source is the version last read; else notes this one as read. No version, when a
    source doesn't say, means reading it."""
    if state is None:
        return
    if version and state.get("version") == version and not whole_is_due(state):
        raise Unchanged()
    state.update(version=version, whole_on=date.today().isoformat())


def changed_since(state: dict | None) -> date | None:
    """The day to ask for changes from, or None when it's time to read the whole. Notes the look either way."""
    if state is None:
        return None
    looked, today = state.get("looked_on"), date.today()
    state["looked_on"] = today.isoformat()
    if not looked or whole_is_due(state):
        state["whole_on"] = today.isoformat()
        return None
    state["partial"] = True
    return date.fromisoformat(looked) - timedelta(days=OVERLAP_DAYS)


def conditional(state: dict | None) -> dict:
    """Headers asking for a file only if it's not the one last read (the server answers 304 if it is)."""
    return {"If-None-Match": state["version"]} if state and state.get("version") and not whole_is_due(state) else {}
