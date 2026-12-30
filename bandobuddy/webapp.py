"""Web app: a map of every likely-abandoned place in the UK, kept up to date in the background.

Two ways to run it:
  - personal (default): open to every device on your network, with full control over updates and settings
  - public (--public): read-only for visitors, e.g. behind an ingress; updates still run on schedule

Requests must be addressed to an IP address, a bare machine name, a home-network name (.local, .lan...)
or a hostname given with --allowed-host. Anything on your network can reach it, but a public website
can't use DNS-rebinding tricks to talk to it. POSTs must also be same-origin JSON.
"""
from __future__ import annotations

import gzip
import hashlib
import ipaddress
import json
import os
import re
import signal
import socket
import sqlite3
import threading
import time
import traceback
import webbrowser
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import parse_qs, unquote, urlparse

import requests

from . import __version__, access, export, geocode, imagery, lidar, opendata, reports
from .config import (BEST, CATEGORIES, DATA_DIR, DATE_FILTERS, DB_NAME, OTHER_CATEGORY, REPORT_TAGS, REPORTS_PER_HOUR,
                     UK_BBOX, WEAK_BELOW)
from .geo import grid_ref, haversine_m, nation
from .store import INDEX_COLUMNS, Store, now_iso
from .updater import ALL_SOURCES, SOURCE_ABOUT, SOURCE_LABELS, SOURCES, Updater

DEFAULT_PORT = 8642
MAX_BODY_BYTES = 16_000
VISITOR_POSTS = {"/api/report"}   # what a read-only public copy still takes from visitors: fixed choices only
LIST_LIMIT = 100
DETAILS_LIMIT = 500        # places per page of /api/details: about 650 KB, 100 KB compressed
DETAILS_BY_KEY = 200       # places asked for by name in one go
GZIP_MIN_BYTES = 1400      # smaller than a packet: not worth compressing
COMPRESSIBLE = ("application/json", "text/html", "text/javascript")
LIDAR_TILE = re.compile(r"^/lidar/wales/(\d{1,2})/(\d{1,6})/(\d{1,6})\.png$")   # drawn here: see lidar.py
SCHEDULE_CHECK_S = 300
CACHE_TTL_S = 24 * 3600
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})
LAN_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain")
CATEGORY_KEYS = [c[0] for c in CATEGORIES] + [OTHER_CATEGORY[0]]
DATE_KEYS = {key for key, _ in DATE_FILTERS}
def asset_version() -> str:
    """The release, and a fingerprint of the app's own files: "0.13.0-1a2b3c4d". Assets are kept a week and the
    service worker by its version, so stamping them with the release alone left a changed localdb.js unfetched
    until the next release. Read fresh each time: a few hundred kilobytes, and the page is read anyway."""
    digest = hashlib.blake2b(digest_size=4)
    for name in ("app.html", "static/sw.js", "static/localdb.js"):
        digest.update(resources.files("bandobuddy").joinpath(name).read_bytes())
    return f"{__version__}-{digest.hexdigest()}"


# Files the app itself needs. Anything not named here isn't served, so no path can be walked.
STATIC = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json", "public, max-age=3600"),
    "/static/icon-192.png": ("icon-192.png", "image/png", "public, max-age=604800"),
    "/static/icon-512.png": ("icon-512.png", "image/png", "public, max-age=604800"),
    "/static/icon-maskable-512.png": ("icon-maskable-512.png", "image/png", "public, max-age=604800"),
    "/static/apple-touch-icon.png": ("apple-touch-icon.png", "image/png", "public, max-age=604800"),
    # Asked for with ?v=<version>, so a release never meets an old copy.
    "/static/localdb.js": ("localdb.js", "text/javascript; charset=utf-8", "public, max-age=604800"),
}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class TTLCache:
    """Small in-memory cache so repeat look-ups don't hit the free upstream services again."""

    def __init__(self, max_items: int = 1000, ttl: float = CACHE_TTL_S):
        self.max_items, self.ttl = max_items, ttl
        self._items: dict = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            hit = self._items.get(key)
            if hit and time.time() - hit[0] < self.ttl:
                return hit[1]
            return None

    def put(self, key, value) -> None:
        with self._lock:
            if len(self._items) >= self.max_items:
                self._items.pop(next(iter(self._items)))
            self._items[key] = (time.time(), value)


def parse_filters(qs: dict[str, list[str]]) -> dict:
    def one(name: str, default: str = "") -> str:
        return (qs.get(name) or [default])[0].strip()

    filters: dict = {}
    if one("bbox"):
        try:
            w, s, e, n = (float(x) for x in one("bbox").split(","))
        except ValueError:
            raise ApiError(400, "bbox must be west,south,east,north")
        filters["bbox"] = (w, s, e, n)
    # Weak leads (closed shop units, heritage ruins, caves, brownfield...) only when asked for.
    filters["min_score"] = 0 if one("weak") in ("1", "true", "yes") else WEAK_BELOW
    if one("best") in ("1", "true", "yes"):     # config.BEST: the places worth the trip
        filters["best"] = True
    if one("vacancy") in ("1", "true", "yes"):
        filters["vacancy"] = True
    cats = [c for c in one("categories").split(",") if c in CATEGORY_KEYS]
    if cats:
        filters["categories"] = cats
    srcs = [s for s in one("sources").split(",") if s in ALL_SOURCES]
    if srcs:
        filters["sources"] = srcs
    if one("added_since"):
        try:
            datetime.fromisoformat(one("added_since").replace("Z", "+00:00"))
        except ValueError:
            raise ApiError(400, "added_since must be an ISO date")
        filters["added_since"] = one("added_since")
    if one("date"):        # "closed more than five years ago": the page works out the day
        if one("date") not in DATE_KEYS:
            raise ApiError(400, "Unknown kind of date")
        for name in ("date_from", "date_to"):
            if one(name) and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", one(name)):
                raise ApiError(400, f"{name} must be a day, YYYY-MM-DD")
        filters.update(date_kind=one("date"), date_from=one("date_from") or None, date_to=one("date_to") or None)
    if one("q"):
        filters["q"] = one("q")[:80]
    return filters


def with_pointers(site: dict) -> dict:
    """A full place as the page shows it: links out, which country it's in (which picks the records
    and maps worth pointing at) and its grid reference, as the registers and old maps give places."""
    site["links"] = export.links(site)
    site["nation"] = nation(site["lat"], site["lng"])
    site["grid_ref"] = grid_ref(site["lat"], site["lng"]) if site["nation"] not in (None, "northern_ireland") else None
    return site


class App:
    def __init__(self, store: Store, updater: Updater,
                 session_factory: Callable[[], requests.Session] = requests.Session, read_only: bool = False):
        self.store = store
        self.updater = updater
        self.session_factory = session_factory
        self.read_only = read_only
        self._search_cache = TTLCache()
        self._photo_cache = TTLCache()
        self._access_cache = TTLCache(ttl=7 * 24 * 3600)  # paths and car parks rarely move
        # Welsh LiDAR tiles, drawn here and kept beside the database (nothing is read until one's asked for).
        self.wales_lidar = lidar.WalesRelief(Path(getattr(updater, "data_dir", None) or DATA_DIR) / "lidar-wales",
                                             session_factory)
        self._index: tuple[str, bytes] | None = None   # (built, gzipped JSON): 3 MB rather than 25
        self._index_lock = threading.Lock()
        self._reported: dict[str, list[float]] = {}   # address -> when it last reported, this past hour
        self._reported_lock = threading.Lock()

    def with_schema(self, fn):
        """fn(), and once more after putting back any column it found missing: an older copy of bandobuddy
        running on the same data (a second instance, mid-upgrade) rebuilds the map in its own layout."""
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if "no such column" not in str(exc):
                raise
            self.store.ensure_schema()
            return fn()

    def static(self, path: str) -> tuple[bytes, str, str]:
        name, ctype, cache = STATIC[path]
        return resources.files("bandobuddy.static").joinpath(name).read_bytes(), ctype, cache

    def worker(self) -> bytes:
        """The service worker, stamped with the assets' version so any change to them retires the old caches."""
        js = resources.files("bandobuddy.static").joinpath("sw.js").read_text(encoding="utf-8")
        return js.replace("__VERSION__", asset_version()).encode("utf-8")

    def page(self) -> bytes:
        boot = {
            "version": __version__,
            "categories": [[k, label] for k, label, _ in CATEGORIES] + [list(OTHER_CATEGORY)],
            "sources": [[s, SOURCE_LABELS[s]] for s in ALL_SOURCES],
            # Every source a place can come from, switched on here or not: name, home page, licence.
            "about": {s: [label, *SOURCE_ABOUT[s]] for s, label in SOURCE_LABELS.items()},
            "credits": [[d.label, d.home, d.attribution, d.licence] for d in opendata.DATASETS.values() if d.enabled()],
            "uk_bbox": UK_BBOX,
            "read_only": self.read_only,
            "report_tags": REPORT_TAGS,
            "date_filters": DATE_FILTERS,
        }
        template = resources.files("bandobuddy").joinpath("app.html").read_text(encoding="utf-8")
        return (template.replace("__BOOT__", json.dumps(boot).replace("<", "\\u003c"))
                .replace("__ASSET_VERSION__", asset_version()).encode("utf-8"))

    def health(self) -> dict:
        with self.store.connect() as db:
            sites = db.execute("SELECT COUNT(*) FROM sites").fetchone()[0]
        return {"ok": True, "version": __version__, "sites": sites}

    def map(self, qs: dict) -> dict:
        filters = parse_filters(qs)
        if "bbox" not in filters:
            raise ApiError(400, "bbox required")
        try:
            zoom = max(0, min(22, int(float((qs.get("zoom") or ["10"])[0]))))
        except ValueError:
            raise ApiError(400, "zoom must be a number")
        view = self.store.map_view(filters.pop("bbox"), zoom, **filters)
        view["version"] = self.updater.sites_version
        view["built"] = self.store.sites_built()     # what the phone's copy is compared with
        return view

    def list(self, qs: dict) -> dict:
        filters = parse_filters(qs)
        near = None
        if (qs.get("near") or [""])[0]:
            try:
                near = tuple(float(x) for x in qs["near"][0].split(","))
                assert len(near) == 2
            except (ValueError, AssertionError):
                raise ApiError(400, "near must be lat,lng")
        sort = (qs.get("sort") or ["nearest"])[0]
        if sort not in ("nearest", "evidence", "newest"):
            raise ApiError(400, "sort must be nearest, evidence or newest")
        try:
            limit = max(0, min(500, int((qs.get("limit") or [str(LIST_LIMIT)])[0])))
        except ValueError:
            raise ApiError(400, "limit must be a number")
        total, rows = self.store.list_sites(near=near, sort=sort, limit=limit, **filters)
        if near:
            for r in rows:
                r["distance_m"] = round(haversine_m(near[0], near[1], r["lat"], r["lng"]))
        return {"total": total, "sites": rows, "version": self.updater.sites_version, "built": self.store.sites_built()}

    def site(self, key: str) -> dict:
        site = self.store.get_site(key)
        if not site:
            raise ApiError(404, "Place not found")
        return with_pointers(site)

    def index(self, qs: dict) -> bytes:
        """Every place in brief, for a phone to keep so the map, list and search work with no signal.
        About 3 MB for the whole UK. Returns gzipped JSON."""
        built = self.store.sites_built()
        if (qs.get("have") or [""])[0] == built:
            return gzip.compress(json.dumps({"built": built, "unchanged": True}).encode("utf-8"))
        with self._index_lock:   # built once per rebuild, however many phones ask
            if not self._index or self._index[0] != built:
                body = json.dumps({"built": built, "weak_below": WEAK_BELOW, "best": BEST, "columns": INDEX_COLUMNS,
                                   "rows": self.store.index_rows()}, ensure_ascii=False,
                                  separators=(",", ":")).encode("utf-8")
                self._index = (built, gzip.compress(body, 6))
            return self._index[1]

    def details(self, qs: dict) -> dict:
        """Everything about the places in an area, a page at a time, or about particular places (key=...,
        repeated, since a key can hold a comma): what a phone keeps for offline."""
        if qs.get("key"):
            sites = [with_pointers(s) for s in self.store.sites_by_key(qs["key"][:DETAILS_BY_KEY])]
            return {"built": self.store.sites_built(), "sites": sites, "next": None}
        bbox = parse_filters(qs).get("bbox")
        after = (qs.get("after") or [""])[0]
        try:
            limit = max(1, min(1000, int((qs.get("limit") or [str(DETAILS_LIMIT)])[0])))
        except ValueError:
            raise ApiError(400, "limit must be a number")
        sites = [with_pointers(s) for s in self.store.details_page(bbox=bbox, after=after, limit=limit)]
        return {"built": self.store.sites_built(), "sites": sites,
                "next": sites[-1]["key"] if len(sites) == limit else None}

    # -- visitors' reports: fixed choices only; the one thing the public copy lets visitors change ---------------
    def reports(self, qs: dict) -> dict:
        key, device = (qs.get("key") or [""])[0], (qs.get("device") or [""])[0]
        return self._reports_of(key, device)

    def my_reports(self, qs: dict) -> dict:
        """The places this device has reported on. Nothing stored links them: each report is tested against the
        device's id, which only the device knows."""
        device = (qs.get("device") or [""])[0]
        if not reports.valid_device(device):
            raise ApiError(400, "This device has no id")
        return {"keys": sorted({key for key, reporter in self.store.report_pairs()
                                if reporter == reports.reporter_id(device, key)})}

    def _reports_of(self, key: str, device: str) -> dict:
        rows, history = self.store.reports_for(key)
        reporter = reports.reporter_id(device, key) if device else None
        return {"summary": reports.summarize(rows, history),
                "mine": reports.mine(next((r for r in rows if r["reporter"] == reporter), None))}

    def report(self, body: dict, client: str) -> dict:
        self._limit_reports(client)
        try:
            r = reports.parse(body)
        except reports.Invalid as exc:
            raise ApiError(400, str(exc))
        if not self.store.site_exists(r["key"]):
            raise ApiError(404, "Place not found")
        reporter = reports.reporter_id(r["device"], r["key"])
        if r["clear"]:
            self.store.clear_report(r["key"], reporter)
        else:
            self.store.save_report(r["key"], reporter, r["difficulty"], r["access"], r["tags"], now_iso())
        rows, _ = self.store.reports_for(r["key"])
        self.store.set_site_report(r["key"], reports.summarize(rows))
        return self._reports_of(r["key"], r["device"])

    def _limit_reports(self, client: str) -> None:
        now = time.monotonic()
        with self._reported_lock:
            recent = [t for t in self._reported.get(client, []) if now - t < 3600]
            if len(recent) >= REPORTS_PER_HOUR:
                raise ApiError(429, "That's a lot of reports from here: try again in a while")
            self._reported[client] = recent + [now]
            if len(self._reported) > 10_000:   # forget addresses that have gone quiet
                self._reported = {c: ts for c, ts in self._reported.items() if ts and now - ts[-1] < 3600}

    def photos(self, qs: dict) -> dict:
        try:
            lat, lng = float(qs["lat"][0]), float(qs["lng"][0])
        except (KeyError, ValueError):
            raise ApiError(400, "lat and lng required")
        key = (round(lat, 5), round(lng, 5))
        cached = self._photo_cache.get(key)
        if cached is not None:
            return cached
        try:
            result = {"photos": imagery.nearby_photos(lat, lng, self.session_factory())}
        except requests.RequestException as exc:
            raise ApiError(502, f"Panoramax unavailable: {type(exc).__name__}")
        self._photo_cache.put(key, result)
        return result

    def access(self, qs: dict) -> dict:
        try:
            lat, lng = float(qs["lat"][0]), float(qs["lng"][0])
        except (KeyError, ValueError):
            raise ApiError(400, "lat and lng required")
        key = (round(lat, 4), round(lng, 4))
        cached = self._access_cache.get(key)
        if cached is not None:
            return cached
        try:
            result = access.around(lat, lng, self.session_factory())
        except (requests.RequestException, ValueError) as exc:
            raise ApiError(502, f"OpenStreetMap's path data is unavailable: {type(exc).__name__}")
        self._access_cache.put(key, result)
        return result

    def search(self, q: str) -> dict:
        q = q.strip()[:200]
        if not q:
            raise ApiError(400, "Type a place to search for.")
        hit = self._search_cache.get(q.lower())
        if hit is None:
            try:
                hit = geocode.search(q, self.session_factory()) or {}
            except requests.RequestException as exc:
                raise ApiError(502, f"Search unavailable: {type(exc).__name__}")
            self._search_cache.put(q.lower(), hit)
        if not hit:
            raise ApiError(404, f"Couldn't find '{q}'.")
        return hit

    def status(self) -> dict:
        st = self.updater.status()
        st["read_only"] = self.read_only
        st["sites_built"] = self.store.sites_built()
        if self.read_only:  # visitors don't need server paths or logs
            st["data_dir"] = None
            st["log"] = []
        return st

    def update(self, body: dict) -> dict:
        wanted = body.get("source", "all")
        sources = SOURCES if wanted == "all" else [wanted] if wanted in SOURCES else None
        if not sources:
            raise ApiError(400, "Unknown source")
        started = [s for s in sources if self.updater.start(s, by_user=True)]
        return {"started": started}

    def pause(self, body: dict) -> dict:
        wanted = body.get("source", "all")
        for s in SOURCES if wanted == "all" else [wanted] if wanted in SOURCES else []:
            self.updater.pause(s)
        return {"ok": True}

    def settings(self, body: dict) -> dict:
        if "auto_update" in body:
            self.store.set_setting("auto_update", bool(body["auto_update"]))
        if "update_days" in body:
            try:
                days = int(body["update_days"])
            except (TypeError, ValueError):
                raise ApiError(400, "update_days must be a whole number")
            self.store.set_setting("update_days", max(1, min(90, days)))
        return self.status()

    def export(self, qs: dict) -> tuple[bytes, str, str]:
        fmt = (qs.get("format") or ["csv"])[0]
        if fmt not in export.FORMATS:
            raise ApiError(400, "format must be csv, kml or gpx")
        sites = self.store.full_sites(**parse_filters(qs))
        render, ctype = export.FORMATS[fmt]
        return render(sites).encode("utf-8"), ctype, f"bandobuddy-{date.today().isoformat()}.{fmt}"


def host_only(value: str) -> str:
    """'Example.org:8080' -> 'example.org'; '[::1]:8642' -> '[::1]'."""
    v = value.strip().lower()
    if v.startswith("["):
        return v.split("]", 1)[0] + "]"
    return v.split(":", 1)[0]


def is_lan_host(host: str) -> bool:
    """An IP address, a bare machine name ("desktop-4r6u799") or a home-network name ("nas.local").
    A DNS-rebinding attack needs a public domain name, and none of these can be one."""
    bare = host.strip("[]")
    try:
        ipaddress.ip_address(bare)
        return True
    except ValueError:
        return bool(bare) and ("." not in bare or bare.endswith(LAN_SUFFIXES))


def make_handler(app: App, allowed_hosts: Iterable[str] = ()) -> type[BaseHTTPRequestHandler]:
    allowed = LOCAL_HOSTS | {host_only(h) for h in allowed_hosts if h}

    def host_ok(value: str | None) -> bool:
        if not value:
            return False
        host = host_only(value)
        return "*" in allowed or host in allowed or is_lan_host(host)

    class Handler(BaseHTTPRequestHandler):
        server_version = f"bandobuddy/{__version__}"

        def log_message(self, *args):  # keep the terminal quiet
            pass

        def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None,
                  cache: str = "no-store", gzipped: bytes | None = None) -> None:
            extra = dict(extra or {})
            if ctype.startswith(COMPRESSIBLE):
                extra["Vary"] = "Accept-Encoding"
                if "gzip" in (self.headers.get("Accept-Encoding") or "") and (gzipped or len(body) >= GZIP_MIN_BYTES):
                    body = gzipped or gzip.compress(body, 6)
                    extra["Content-Encoding"] = "gzip"
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            # Map tile servers (OpenStreetMap's included) require a Referer, so don't strip it.
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
            for k, v in extra.items():
                self.send_header(k, v)
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                self.close_connection = True    # the page stopped waiting: panned on, and asked again

        def _json(self, status: int, data) -> None:
            self._send(status, json.dumps(data).encode("utf-8"), "application/json")

        def _refuse(self, status: int, message: str) -> bool:
            # Read (and discard) any request body first, or some clients see a reset instead of the error.
            length = int(self.headers.get("Content-Length") or 0)
            if 0 < length <= MAX_BODY_BYTES:
                self.rfile.read(length)
            self._json(status, {"error": message})
            return False

        def _client(self) -> str:
            """Who's asking, for the reports limit: the visitor, not the ingress in front of us."""
            forwarded = (self.headers.get("X-Forwarded-For") or "").split(",")[0]
            return (self.headers.get("X-Real-IP") or forwarded or self.client_address[0]).strip()

        def _guard(self, post: bool, path: str = "") -> bool:
            if not host_ok(self.headers.get("Host")):
                return self._refuse(403, "Forbidden host")
            if post:
                origin = self.headers.get("Origin")
                if origin and not host_ok(urlparse(origin).netloc):
                    return self._refuse(403, "Cross-origin request refused")
                if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                    return self._refuse(415, "Expected JSON")
                if app.read_only and path not in VISITOR_POSTS:
                    return self._refuse(403, "This is a read-only copy of bandobuddy")
            return True

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY_BYTES:
                raise ApiError(413, "Request too large")
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                raise ApiError(400, "Invalid JSON")
            if not isinstance(data, dict):
                raise ApiError(400, "Expected a JSON object")
            return data

        def _dispatch(self, fn) -> None:
            try:
                result = app.with_schema(fn)
            except ApiError as exc:
                self._json(exc.status, {"error": str(exc)})
            except Exception as exc:
                traceback.print_exc()
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
            else:
                self._json(200, result)

        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/healthz":  # probes come from the orchestrator with its own Host header
                self._dispatch(app.health)
                return
            if not self._guard(post=False):
                return
            qs = parse_qs(url.query)
            path = url.path
            if path == "/":
                self._send(200, app.page(), "text/html; charset=utf-8")
            elif path in STATIC:
                body, ctype, cache = app.static(path)
                self._send(200, body, ctype, cache=cache)
            elif LIDAR_TILE.match(path):
                z, x, y = (int(v) for v in LIDAR_TILE.match(path).groups())
                try:
                    png = app.wales_lidar.tile(z, x, y)
                except ValueError as exc:
                    self._json(404, {"error": str(exc)})
                except (lidar.LidarError, requests.RequestException, OSError) as exc:
                    self._json(502, {"error": f"Welsh LiDAR unavailable: {type(exc).__name__}"})
                else:   # the same picture for a month: browsers, Cloudflare and the phone can all keep it
                    self._send(200, png, "image/png", cache="public, max-age=2592000")
            elif path == "/sw.js":
                # Never cached: it's what tells the browser everything else has changed.
                self._send(200, app.worker(), "text/javascript; charset=utf-8",
                           {"Service-Worker-Allowed": "/"}, cache="no-cache")
            elif path == "/api/map":
                self._dispatch(lambda: app.map(qs))
            elif path == "/api/list":
                self._dispatch(lambda: app.list(qs))
            elif path.startswith("/api/site/"):
                self._dispatch(lambda: app.site(unquote(path[len("/api/site/"):])))
            elif path == "/api/index":
                try:
                    packed = app.with_schema(lambda: app.index(qs))
                except Exception as exc:
                    traceback.print_exc()
                    self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
                    return
                plain = b"" if "gzip" in (self.headers.get("Accept-Encoding") or "") else gzip.decompress(packed)
                self._send(200, plain, "application/json", gzipped=packed)
            elif path == "/api/details":
                self._dispatch(lambda: app.details(qs))
            elif path == "/api/photos":
                self._dispatch(lambda: app.photos(qs))
            elif path == "/api/report":
                self._dispatch(lambda: app.reports(qs))
            elif path == "/api/report/mine":
                self._dispatch(lambda: app.my_reports(qs))
            elif path == "/api/access":
                self._dispatch(lambda: app.access(qs))
            elif path == "/api/search":
                self._dispatch(lambda: app.search((qs.get("q") or [""])[0]))
            elif path == "/api/status":
                self._dispatch(app.status)
            elif path == "/api/export":
                try:
                    body, ctype, name = app.with_schema(lambda: app.export(qs))
                except ApiError as exc:
                    self._json(exc.status, {"error": str(exc)})
                    return
                self._send(200, body, ctype, {"Content-Disposition": f'attachment; filename="{name}"'})
            else:
                self._json(404, {"error": "Not found"})

        def do_POST(self):
            path = urlparse(self.path).path
            if not self._guard(post=True, path=path):
                return
            routes = {"/api/update": app.update, "/api/pause": app.pause, "/api/settings": app.settings,
                      "/api/report": lambda body: app.report(body, self._client())}
            if path in routes:
                self._dispatch(lambda: routes[path](self._body()))
            else:
                self._json(404, {"error": "Not found"})

    return Handler


def in_container() -> bool:
    return Path("/.dockerenv").exists() or "KUBERNETES_SERVICE_HOST" in os.environ


def lan_addresses() -> list[str]:
    """This machine's private IPv4 addresses (the one used for outgoing traffic first), so a phone
    on the same network can reach it."""
    found: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # UDP: nothing is sent, it just picks the outgoing interface
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        found += [info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except OSError:
        pass
    usable = []
    for ip in found:
        addr = ipaddress.ip_address(ip)
        if addr.is_private and not (addr.is_loopback or addr.is_link_local) and ip not in usable:
            usable.append(ip)
    return usable


def make_server(app: App, port: int = DEFAULT_PORT, host: str = "127.0.0.1",
                allowed_hosts: Iterable[str] = (), fallback: bool = True) -> ThreadingHTTPServer:
    """Bind to the port (trying the next few, then any free port, if fallback is on)."""
    handler = make_handler(app, allowed_hosts)
    candidates = [*range(port, port + 10), 0] if port and fallback else [port]
    last: OSError | None = None
    for candidate in candidates:
        try:
            return ThreadingHTTPServer((host, candidate), handler)
        except OSError as exc:
            last = exc
    raise OSError(f"Could not listen on {host}:{port}: {last}")


def run_scheduler(updater: Updater, stop: threading.Event, check_every: float = SCHEDULE_CHECK_S) -> None:
    """Start any source that's due (never built, interrupted, or older than the schedule)."""
    stop.wait(3)
    while not stop.is_set():
        for src in updater.due_sources():
            if updater.start(src):
                updater.log(f"{SOURCE_LABELS[src]}: update started (scheduled)")
        stop.wait(check_every)


def already_running(port: int) -> bool:
    """Is bandobuddy already answering on this port, on this computer?"""
    try:
        resp = requests.get(f"http://127.0.0.1:{port}/api/status", timeout=3)
        return resp.ok and "sites_version" in resp.json()
    except (requests.RequestException, ValueError):
        return False


def serve(data_dir: Path, port: int = DEFAULT_PORT, open_browser: bool = True, auto_update: bool = True,
          session_factory: Callable[[], requests.Session] = requests.Session, host: str = "0.0.0.0",
          read_only: bool = False, allowed_hosts: Iterable[str] = ()) -> bool:
    """Serve the map until stopped. False if it didn't start, because a copy is already running here."""
    container = in_container()
    # A second copy would share the database and update it too, and on Windows it can even share the port, with the
    # older copy still answering. So open the one that's running instead.
    if not container and port and already_running(port):
        print(f"bandobuddy is already running at http://127.0.0.1:{port}/, so this copy won't start another.\n"
              "To restart it (to pick up an update, say), close its window first.")
        if open_browser:
            webbrowser.open(f"http://127.0.0.1:{port}/")
        return False
    store = Store(data_dir / DB_NAME)
    updater = Updater(store, data_dir, session_factory=session_factory)
    app = App(store, updater, session_factory, read_only=read_only)
    if not container:  # e.g. desktop.example.com on a work network
        allowed_hosts = [*allowed_hosts, socket.gethostname(), socket.getfqdn()]
    # In a container the published port is fixed, so never quietly move to another one.
    server = make_server(app, port, host, allowed_hosts, fallback=not container)
    bound = server.server_address[1]
    everywhere = host in ("0.0.0.0", "::")
    shown = "127.0.0.1" if everywhere else host
    print(f"bandobuddy {__version__} listening on http://{shown}:{bound}/"
          f"{' (read-only public mode)' if read_only else ''}")
    if everywhere and not container:
        for i, ip in enumerate(lan_addresses()):
            print(f"{'On other devices on your network:' if i == 0 else '                              or'} http://{ip}:{bound}/")
        print("  (Phones only share their location with HTTPS sites, so the locate button needs this computer or HTTPS.)")
        if os.name == "nt":
            print("  If other devices can't connect, allow Python through Windows Firewall on private networks.")
    print(f"Data is kept in {data_dir}")

    stop = threading.Event()

    def request_stop(signum, frame):  # docker stop / kubectl delete send SIGTERM
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, request_stop)
    # Re-score what's already stored (picks up any rule changes), then keep things up to date. Through the updater,
    # so it's never at the same time as a rebuild a source asks for.
    threading.Thread(target=updater.rebuild, kwargs={"force": True}, daemon=True).start()
    if auto_update:
        threading.Thread(target=run_scheduler, args=(updater, stop), daemon=True).start()
    if open_browser:
        webbrowser.open(f"http://{shown}:{server.server_address[1]}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        print("Stopping; any update in progress will carry on from here next time.")
        stop.set()
        for src in SOURCES:
            updater.pause(src)
        updater.join(timeout=20)
        server.server_close()
    return True
