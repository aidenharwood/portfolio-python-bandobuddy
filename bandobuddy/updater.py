"""Build and refresh the whole-UK database in the background, every day.

Independent sources, each with its own worker thread and its own resumable crawl:
  osm       the Geofabrik UK extract, read whole the first time; then each day's changes
  wikidata  Wikidata box by box across the UK the first time and once a month; then what's been edited
            since, and Wikipedia intros
  the rest  open registers (opendata.py), most of which can say when there's nothing new (seen.py)
Sites are rebuilt as results land, so the map fills in while an update runs.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import requests

from . import extract, importer, opendata, osm, seen, wikidata
from .config import DEFAULT_UPDATE_DAYS, GEOFABRIK_UK_URL, UK_BBOX
from .geo import grid_boxes
from .sites import build_sites
from .store import Store

SOURCES = ("osm", "wikidata",                              # everything that updates itself
           *(key for key, d in opendata.DATASETS.items() if d.enabled()))
OPTIONAL = tuple(key for key, d in opendata.DATASETS.items() if not d.enabled())   # by hand, or switched on
ALL_SOURCES = (*SOURCES, importer.SOURCE)                  # ...plus places you imported yourself
SOURCE_LABELS = {"osm": "OpenStreetMap", "wikidata": "Wikidata & Wikipedia",
                 **{key: d.label for key, d in opendata.DATASETS.items()},
                 importer.SOURCE: "Your own imports"}
# Where each source explains itself, and the terms it's used under: (home page, licence).
SOURCE_ABOUT = {"osm": ("https://www.openstreetmap.org/copyright", "Open Database Licence"),
                "wikidata": ("https://www.wikidata.org/wiki/Wikidata:Licensing", "CC0; Wikipedia's text CC BY-SA"),
                **{key: (d.home, d.licence) for key, d in opendata.DATASETS.items()},
                importer.SOURCE: ("", "")}
OD_BATCH = 2000               # records held before writing them to the database
INCREMENTAL_EVERY_DAYS = 7    # at least: PlanIt's asked for a fortnight of changes, so weekly leaves a week to spare
OSM_WHOLE_DAYS = 90           # how often to read the whole of OpenStreetMap again: a day's changes don't say when an
                              # outline moved because its corners did
WIKIDATA_WHOLE_DAYS = 30      # ...and of Wikidata: nor that an item's been deleted, or isn't in the UK after all
WIKIDATA_SLICE_H = 6          # edits are asked for a few hours at a time, or the query takes too long
WIKIDATA_ITEMS = 150          # items to a query
WIKIDATA_CHANGES_DAYS = 7     # longer than this since the last look, and it's as quick to read the whole
WIKIDATA_BOX_DEG = 0.5
MAX_TILE_DEPTH = 5            # 0.5 deg -> ~1.7 km boxes at most
MAX_BUSY_RETRIES = 8
POLITE_DELAY_S = 1.0          # between Wikidata queries
INTRO_MAX_AGE_DAYS = 90
REBUILD_EVERY_S = 120          # while sources run, at least this long between rebuilds of the map...
REBUILD_SHARE = 4              # ...and at least this many times as long as the last took: a rebuild of the UK is the
                               # best part of a minute's work, and every source in this process waits while it runs
SETTLE_S = 15                  # a source finishing waits this long for others to, and they share one rebuild
RETRY_FAILED_AFTER_S = 3600


class Updater:
    def __init__(
        self,
        store: Store,
        data_dir: Path,
        session_factory: Callable[[], requests.Session] = requests.Session,
        log: Callable[[str], None] = print,
        extract_url: str = GEOFABRIK_UK_URL,
        uk_bbox: tuple[float, float, float, float] = UK_BBOX,
        sources: tuple[str, ...] = SOURCES,
    ):
        self.store = store
        self.data_dir = data_dir
        self.session_factory = session_factory
        self._log = log
        self.extract_url = extract_url
        self.uk_bbox = uk_bbox
        self.pbf = data_dir / extract_url.rsplit("/", 1)[1]
        self._lock = threading.Lock()
        self._rebuild_lock = threading.Lock()
        # One at a time: rebuilding the map (600 MB or so for the UK) or reading the whole of OpenStreetMap (as much
        # again). Both at once, with a server to run, is more than the 2 GB the public site has.
        self._heavy = threading.RLock()
        self._last_rebuild = 0.0
        self._rebuild_took = 0.0
        self._rebuild_wanted = False
        self._rebuilder: threading.Thread | None = None
        self.sites_version = 0
        self.lines: list[str] = []
        self.sources = sources
        self.state = {src: {"running": False, "stage": "", "done": 0, "total": None, "error": None,
                            "paused_by_user": False, "last_attempt": 0.0} for src in sources}
        self._threads: dict[str, threading.Thread] = {}
        self._cancel = {src: threading.Event() for src in sources}
        self.polite_delay = POLITE_DELAY_S
        self.settle_s = SETTLE_S
        self.intro_delay = 0.2

    # -- logging / progress -----------------------------------------------------------------------
    def log(self, msg: str) -> None:
        with self._lock:
            self.lines.append(f"{datetime.now().strftime('%H:%M:%S')} {msg}")
            del self.lines[:-300]
        self._log(msg)

    def _progress(self, src: str) -> Callable[[str, int, "int | None"], None]:
        def report(stage: str, done: int, total: int | None) -> None:
            with self._lock:
                self.state[src].update(stage=stage, done=done, total=total)
        return report

    # -- control ----------------------------------------------------------------------------------
    def start(self, source: str, by_user: bool = False) -> bool:
        """Start updating a source in the background. False if it's already running."""
        with self._lock:
            st = self.state[source]
            if st["running"]:
                return False
            st.update(running=True, error=None, stage="Starting", done=0, total=None, last_attempt=time.time())
            if by_user:
                st["paused_by_user"] = False
            self._cancel[source].clear()
        t = threading.Thread(target=self._run_safely, args=(source, True), daemon=True, name=f"update-{source}")
        self._threads[source] = t
        t.start()
        return True

    def pause(self, source: str) -> None:
        with self._lock:
            self.state[source]["paused_by_user"] = True
        self._cancel[source].set()

    def join(self, timeout: float | None = None) -> None:
        for t in list(self._threads.values()):
            t.join(timeout)
        rebuilder = self._rebuilder
        if rebuilder:
            rebuilder.join(timeout)

    def run(self, source: str) -> None:
        """Update one source in the foreground (used by `bandobuddy update`)."""
        with self._lock:
            self.state[source].update(running=True, error=None)
        self._run_safely(source)
        if self.state[source]["error"]:
            raise RuntimeError(self.state[source]["error"])

    def _run_safely(self, source: str, settle: bool = False) -> None:
        changed = True
        try:
            if source == "osm":
                self._run_osm()
            elif source == "wikidata":
                self._run_wikidata()
            else:
                self._run_opendata(source)
        except seen.Unchanged:
            changed = False
            self.log(f"{SOURCE_LABELS[source]}: nothing new")
        except osm.Cancelled:
            self.log(f"{SOURCE_LABELS[source]}: paused")
        except Exception as exc:  # keep the app alive; show the problem in the UI
            with self._lock:
                self.state[source]["error"] = f"{type(exc).__name__}: {exc}"
            self.log(f"{SOURCE_LABELS[source]}: failed - {exc}")
        finally:
            with self._lock:
                self.state[source].update(running=False, stage="")
            if not changed:
                pass
            elif settle:
                self.rebuild_soon()
            else:   # in the foreground (`bandobuddy update`): the map's up to date when it returns
                self.rebuild(force=True)

    # -- scheduling -------------------------------------------------------------------------------
    def due_sources(self) -> list[str]:
        """Sources that should update now: never built, unfinished, or older than the schedule."""
        if not self.store.get_setting("auto_update", True):
            return []
        due = []
        now = datetime.now(timezone.utc)
        for src in self.sources:
            st = self.state[src]
            if st["running"] or st["paused_by_user"]:
                continue
            if st["error"] and time.time() - st["last_attempt"] < RETRY_FAILED_AFTER_S:
                continue
            last = self.store.last_finished(src)
            if self.store.unfinished_crawl(src) or not last or self._next_due(src, last) <= now:
                due.append(src)
        return due

    def _next_due(self, source: str, last: dict) -> datetime:
        """A day (or however long) from when the last update started, so daily ones don't creep round the clock; but not
        within half that of its finishing, in case it took as long."""
        days = self.store.get_setting("update_days", DEFAULT_UPDATE_DAYS)
        dataset = opendata.DATASETS.get(source)
        if dataset and dataset.incremental:     # it only asks for what's new lately: back before that window closes
            days = min(days, INCREMENTAL_EVERY_DAYS)
        elif dataset and dataset.every_days:
            days = max(days, dataset.every_days)
        started, finished = (datetime.fromisoformat(last[k]) for k in ("started_at", "finished_at"))
        return max(started + timedelta(days=days), finished + timedelta(days=days) / 2)

    def status(self) -> dict:
        days = self.store.get_setting("update_days", DEFAULT_UPDATE_DAYS)
        sources = {}
        for src in self.sources:
            with self._lock:
                st = {k: v for k, v in self.state[src].items() if k != "last_attempt"}
            last = self.store.last_finished(src)
            st["label"] = SOURCE_LABELS[src]
            st["last_update"] = last["finished_at"] if last else None
            # What the last update couldn't get, though it ran to the end ("some areas could not be fetched").
            st["shortfall"] = last["note"] if last else None
            st["next_due"] = self._next_due(src, last).isoformat(timespec="seconds") if last else None
            if src == "wikidata":
                st["tiles"] = self.store.tile_counts("wikidata")
            if src == "osm":
                st["data_as_of"] = self.store.get_setting("osm_data_as_of")
            sources[src] = st
        with self._lock:
            lines = list(self.lines[-60:])
        return {
            "sources": sources,
            "items": self.store.count_items(),
            "sites": self.store.site_stats(),
            "sites_version": self.sites_version,
            "auto_update": self.store.get_setting("auto_update", True),
            "update_days": days,
            "data_dir": str(self.data_dir),
            "log": lines,
        }

    # -- rebuilding sites ---------------------------------------------------------------------------
    def rebuild(self, force: bool = False) -> None:
        if not force and time.time() - self._last_rebuild < max(REBUILD_EVERY_S, REBUILD_SHARE * self._rebuild_took):
            return
        if not self._heavy.acquire(blocking=force):
            return                       # OpenStreetMap's being read: there'll be a rebuild after it
        try:
            self._rebuild(force)
        finally:
            self._heavy.release()

    def _rebuild(self, force: bool) -> None:
        with self._rebuild_lock:
            started = time.time()
            try:
                n = build_sites(self.store)
            except Exception as exc:
                if force:
                    raise
                # Asked for along the way by a source: it carries on, and the next rebuild may do better.
                self.log(f"map rebuild failed - {type(exc).__name__}: {exc}")
                self._last_rebuild = time.time()
                return
            self._rebuild_took = time.time() - started
            self._last_rebuild = time.time()
            self.sites_version += 1
        self.log(f"map updated: {n:,} sites")

    def rebuild_soon(self) -> None:
        """A source has finished: rebuild once things settle, however many sources finish together."""
        with self._lock:
            self._rebuild_wanted = True
            if self._rebuilder is None:
                self._rebuilder = threading.Thread(target=self._settle_and_rebuild, daemon=True, name="rebuild")
                self._rebuilder.start()

    def _settle_and_rebuild(self) -> None:
        while True:
            time.sleep(self.settle_s)
            # With every source refreshing daily they finish one after another: no more than a fifth of the time goes on
            # rebuilding for them.
            time.sleep(max(0.0, self._last_rebuild + REBUILD_SHARE * self._rebuild_took - time.time()))
            with self._lock:
                if not self._rebuild_wanted:
                    self._rebuilder = None
                    return
                self._rebuild_wanted = False
            try:
                self.rebuild(force=True)
            except Exception as exc:   # keep the app alive; the next one may do better
                self.log(f"map rebuild failed - {exc}")

    def _finish(self, source: str, crawl: dict, complete: bool, partial: bool = False) -> bool:
        """Whether it went as it should. `partial`: it read only what's changed, so what it didn't see hasn't gone."""
        dataset = opendata.DATASETS.get(source)
        if complete and not partial and not (dataset and dataset.incremental):
            # Only a complete crawl can say what has disappeared (one that only asks what's new can't), and not
            # one that saw nothing at all: that's a crawl gone wrong, not a source emptied overnight.
            if not self.store.seen_since(source, crawl["started_at"]):
                self.log(f"{SOURCE_LABELS[source]}: the update found nothing, so nothing's taken as gone")
                self.store.set_crawl_status(crawl["id"], "failed", "found nothing")
                return False
            gone = self.store.mark_gone(source, crawl["started_at"])
            if gone:
                self.log(f"{SOURCE_LABELS[source]}: {gone:,} items no longer in the source")
        if not self.store.get_setting(f"baseline_{source}"):
            # Everything from the first build is the starting point, not "new".
            self.store.set_setting(f"baseline_{source}", crawl["started_at"])
        missed = dataset.shortfall(self.data_dir) if dataset and dataset.shortfall else None
        if missed:
            self.log(f"{SOURCE_LABELS[source]}: {missed}")
        self.store.set_crawl_status(crawl["id"], "done" if complete else "failed",
                                    missed if complete else "some areas could not be fetched")
        return complete

    # -- OpenStreetMap ------------------------------------------------------------------------------
    def _run_osm(self) -> None:
        cancel = self._cancel["osm"]
        progress = self._progress("osm")
        crawl = self.store.unfinished_crawl("osm") or self.store.start_crawl("osm")
        self.store.set_crawl_status(crawl["id"], "running")
        session = self.session_factory()
        state = self.store.get_setting("seen_osm") or {}
        try:
            whole = state.get("sequence") is None or state.get("rules") != seen.rules("osm.py") \
                or seen.whole_is_due(state, OSM_WHOLE_DAYS)
            if not whole:
                try:
                    self._osm_changes(state, crawl, session, progress, cancel)
                except extract.TooOld as exc:
                    self.log(f"OpenStreetMap: {exc}, so starting from a fresh extract")
                    self.pbf.unlink(missing_ok=True)
                    whole = True
            if whole:
                state = self._osm_whole(crawl, session, progress, cancel)
                if state.get("sequence") is not None:     # ...and what's changed since the extract was made
                    self._osm_changes(state, crawl, session, progress, cancel)
            self._finish("osm", crawl, complete=True, partial=True)      # what's gone has been seen to already
        except osm.Cancelled:
            self.store.set_crawl_status(crawl["id"], "paused")
            raise

    def _osm_whole(self, crawl: dict, session, progress, cancel) -> dict:
        """Read the whole UK extract: the first time, when what counts has changed, and every few months."""
        since = extract.replication(self.pbf) if self.pbf.exists() else None
        if self.pbf.exists() and (not since or time.time() - self.pbf.stat().st_mtime > extract.TOO_OLD_DAYS * 86400):
            self.pbf.unlink()
        if not self.pbf.exists():
            self.log("OpenStreetMap: downloading the UK extract")
            extract.download(self.extract_url, self.pbf, session, progress, cancel)
            since = extract.replication(self.pbf)
        seen_at = crawl["started_at"]
        first = not self.store.count_items()["osm"]

        def early_nodes(nodes: list[dict]) -> None:
            if first:       # nothing on the map yet: show these while the outlines are placed
                self.store.upsert_osm(nodes, seen_at)
                self.log(f"OpenStreetMap: {len(nodes):,} points found, placing outlines next")
                self.rebuild(force=True)

        with self._heavy:
            items = osm.extract_candidates(self.pbf, progress, cancel, on_nodes=early_nodes)
            self.store.upsert_osm(items, seen_at)
        self.log(f"OpenStreetMap: {len(items):,} tagged places")
        if self.store.seen_since("osm", seen_at):
            gone = self.store.mark_gone("osm", seen_at)
            if gone:
                self.log(f"OpenStreetMap: {gone:,} items no longer in the source")
        # From here on a stopped update carries on with the changes.
        state = {"rules": seen.rules("osm.py"), "whole_on": datetime.now().date().isoformat(),
                 "url": since[0] if since else None, "sequence": since[1] if since else None}
        self.store.set_setting("seen_osm", state)
        return state

    def _osm_changes(self, state: dict, crawl: dict, session, progress, cancel) -> None:
        """What's been edited since, from OpenStreetMap's daily change files: seconds, where reading the extract again
        takes ten minutes."""
        known = self.store.osm_ids()
        changed: dict[str, dict | None] = {}
        number = as_of = None
        for number, latest, as_of, data, kind in extract.changes_since(state["url"], state["sequence"], cancel):
            progress("Reading the day's changes", number - state["sequence"], latest - state["sequence"])
            for osm_id, item in osm.read_changes(data, kind):
                if item is not None or osm_id in known or osm_id in changed:
                    changed[osm_id] = item           # the last word on it, when it's edited more than once
        if number is None:
            self.log("OpenStreetMap: no changes since the last update")
            return
        items = [i for i in changed.values() if i is not None]
        outlines = [i for i in items if "lat" not in i]
        progress("Placing changed outlines", 0, len(outlines))
        placed = osm.place_outlines(outlines, session, cancel)
        have = {i["osm_id"] for i in placed}
        self.store.upsert_osm([i for i in items if "lat" in i] + placed, crawl["started_at"])
        gone = self.store.take_gone([k for k, i in changed.items() if i is None or ("lat" not in i and k not in have)])
        self.log(f"OpenStreetMap: {len(items):,} places new or edited, {gone:,} gone")
        if as_of:
            self.store.set_setting("osm_data_as_of", as_of)
        state["sequence"] = number
        self.store.set_setting("seen_osm", state)

    # -- open registers ----------------------------------------------------------------------------------
    def _run_opendata(self, key: str) -> None:
        """Historic England, Canmore, Coflein, brownfield registers: fetch the lot, keep what counts."""
        dataset = opendata.DATASETS[key]
        cancel = self._cancel[key]
        progress = self._progress(key)
        session = self.session_factory()
        crawl = self.store.unfinished_crawl(key) or self.store.start_crawl(key)
        self.store.set_crawl_status(crawl["id"], "running")
        seen_at = crawl["started_at"]
        batch: list[dict] = []
        kept = 0
        # A slow, paced source (PlanIt: a minute between pages) saves each record as it comes, so
        # stopping part-way keeps what it has; the rest save in big batches.
        save_every = 1 if dataset.incremental else OD_BATCH
        # What it was like when last read, if it can tell: forgotten when the rules for reading it change.
        state = self.store.get_setting(f"seen_{key}") or {}
        if state.get("rules") != seen.rules():
            state = {"rules": seen.rules()}
        try:
            for item in opendata.collect(dataset, session, progress, cancel, data_dir=self.data_dir, state=state):
                batch.append(item)
                if len(batch) >= save_every:
                    self.store.upsert_od(batch, seen_at)
                    kept += len(batch)
                    batch = []
                    self.rebuild()
            if batch:
                self.store.upsert_od(batch, seen_at)
                kept += len(batch)
            partial = state.pop("partial", False)
            self.log(f"{dataset.label}: {kept:,} {'new or edited ' if partial else ''}records worth keeping")
            self._finish(key, crawl, complete=True, partial=partial)
            if dataset.checks:
                self.store.set_setting(f"seen_{key}", state)
            if partial and not kept:
                raise seen.Unchanged()
        except seen.Unchanged:
            if self.store.unfinished_crawl(key):       # it's as it was: everything from it stands
                self._finish(key, crawl, complete=True, partial=True)
            raise
        except osm.Cancelled:
            self.store.set_crawl_status(crawl["id"], "paused")
            raise

    # -- Wikidata ---------------------------------------------------------------------------------------
    def _run_wikidata(self) -> None:
        cancel = self._cancel["wikidata"]
        progress = self._progress("wikidata")
        session = self.session_factory()
        crawl = self.store.unfinished_crawl("wikidata")
        state = self.store.get_setting("seen_wikidata") or {}
        mid_way = crawl and self.store.tiles_of("wikidata", crawl["id"])
        if not mid_way and state.get("upto") and not seen.whole_is_due(state, WIKIDATA_WHOLE_DAYS) \
                and datetime.fromisoformat(state["upto"]) > datetime.now(timezone.utc) - timedelta(days=WIKIDATA_CHANGES_DAYS):
            try:
                return self._wikidata_changes(crawl or self.store.start_crawl("wikidata"), state, session, progress, cancel)
            except wikidata.TileTooBig:
                self.log("Wikidata: too much has changed to ask for, so reading the whole")
                crawl = self.store.unfinished_crawl("wikidata")
        # Resume only from the crawl's own boxes. One that stopped before it queued them (the database busy, say)
        # would otherwise find the last crawl's, all done, fetch nothing, and take everything as gone.
        if crawl and self.store.tiles_of("wikidata", crawl["id"]):
            self.log("Wikidata: resuming where the last update stopped")
        else:
            crawl = crawl or self.store.start_crawl("wikidata")
            self.store.seed_tiles("wikidata", crawl["id"], grid_boxes(self.uk_bbox, WIKIDATA_BOX_DEG))
        self.store.set_crawl_status(crawl["id"], "running")
        seen_at = crawl["started_at"]

        busy_retries = 0
        while True:
            if cancel.is_set():
                self.store.set_crawl_status(crawl["id"], "paused")
                raise osm.Cancelled()
            counts = self.store.tile_counts("wikidata")
            done = counts.get("done", 0) + counts.get("failed", 0)
            progress("Querying Wikidata", done, done + counts.get("pending", 0))
            tile = self.store.next_tile("wikidata")
            if not tile:
                break
            try:
                rows = wikidata.fetch_tile(tile["s"], tile["w"], tile["n"], tile["e"], session)
            except wikidata.TileTooBig as exc:
                if tile["depth"] < MAX_TILE_DEPTH:
                    self.store.split_tile("wikidata", tile)
                else:
                    self.store.finish_tile("wikidata", tile["tile"], "failed", error=str(exc))
                continue
            except wikidata.ServiceBusy as exc:
                busy_retries += 1
                if busy_retries > MAX_BUSY_RETRIES:
                    self.store.set_crawl_status(crawl["id"], "paused", "Wikidata busy")
                    raise RuntimeError(f"Wikidata is busy ({exc}); the update will resume later")
                self._sleep(min(exc.retry_after * busy_retries, 300), cancel)
                continue
            busy_retries = 0
            self.store.upsert_wd(rows, seen_at)
            self.store.finish_tile("wikidata", tile["tile"], "done", rows=len(rows))
            self.rebuild()
            self._sleep(self.polite_delay, cancel)

        self._fetch_intros(session, progress, cancel)
        failed = self.store.tile_counts("wikidata").get("failed", 0)
        if failed:
            self.log(f"Wikidata: {failed} small areas could not be fetched; they'll be retried next update")
        read = self._finish("wikidata", crawl, complete=not failed)
        # From here, only what's edited since this began. (A few boxes that couldn't be fetched wait for the next whole
        # reading, rather than have the other six hundred asked for again tomorrow.)
        if read or 0 < failed <= 0.05 * self.store.tiles_of("wikidata", crawl["id"]):
            self.store.set_setting("seen_wikidata", {"upto": crawl["started_at"],
                                                     "whole_on": datetime.now().date().isoformat()})

    def _wikidata_changes(self, crawl: dict, state: dict, session, progress, cancel) -> None:
        """What's been edited since the last look: a handful of queries, where the whole UK is six hundred."""
        self.store.set_crawl_status(crawl["id"], "running")
        now = datetime.now(timezone.utc)
        start = datetime.fromisoformat(state["upto"]) - timedelta(hours=1)     # the query service runs a little behind
        slices, at = [], start
        while at < now:
            slices.append((at, min(at + timedelta(hours=WIKIDATA_SLICE_H), now)))
            at = slices[-1][1]
        try:
            edited: set[str] = set()
            for n, (since, until) in enumerate(slices):
                progress("Asking Wikidata what's been edited", n, len(slices))
                edited.update(self._when_free(lambda: wikidata.fetch_changed(since, until, session), cancel))
            ids, found = sorted(edited), 0
            for n in range(0, len(ids), WIKIDATA_ITEMS):
                progress("Reading what's been edited", n, len(ids))
                some = ids[n:n + WIKIDATA_ITEMS]
                rows = self._when_free(lambda: wikidata.fetch_items(some, session), cancel)
                self.store.upsert_wd(rows, crawl["started_at"])
                self.store.take_wd_gone(set(some) - {r["qid"] for r in rows})       # not candidates (any more)
                found += len(rows)
        except osm.Cancelled:
            self.store.set_crawl_status(crawl["id"], "paused")
            raise
        self._fetch_intros(session, progress, cancel)
        self.log(f"Wikidata: {len(ids):,} items edited, {found:,} of them of interest")
        self._finish("wikidata", crawl, complete=True, partial=True)
        self.store.set_setting("seen_wikidata", {**state, "upto": now.isoformat()})
        if not found:
            raise seen.Unchanged()

    def _when_free(self, ask, cancel):
        """The answer, politely: a pause before asking, and longer ones while Wikidata's busy."""
        for tries in range(1, MAX_BUSY_RETRIES + 1):
            self._sleep(self.polite_delay, cancel)
            try:
                return ask()
            except wikidata.ServiceBusy as exc:
                busy = exc
                self._sleep(min(exc.retry_after * tries, 300), cancel)
        raise RuntimeError(f"Wikidata is busy ({busy}); the update will resume later")

    def _fetch_intros(self, session: requests.Session, progress, cancel: threading.Event) -> None:
        """Wikipedia intros for candidate items with an article, cached for INTRO_MAX_AGE_DAYS."""
        ages = self.store.intro_ages()
        stale_before = (datetime.now(timezone.utc) - timedelta(days=INTRO_MAX_AGE_DAYS)).isoformat()
        titles = sorted({
            t for row in self.store.active_wd()
            if (t := wikidata.wikipedia_title(row["wiki"]))
            and (t not in ages or ages[t] < stale_before)
            and wikidata.evaluate(row, None)
        })
        for i in range(0, len(titles), wikidata.INTRO_BATCH):
            if cancel.is_set():
                raise osm.Cancelled()
            progress("Reading Wikipedia intros", i, len(titles))
            batch = titles[i:i + wikidata.INTRO_BATCH]
            got = wikidata.fetch_intros(batch, session)
            if got:
                self.store.save_intros(got)
            self._sleep(self.intro_delay, cancel)
        if titles:
            self.log(f"Wikidata: read {len(titles):,} Wikipedia intros")

    @staticmethod
    def _sleep(seconds: float, cancel: threading.Event) -> None:
        if cancel.wait(seconds):
            raise osm.Cancelled()
