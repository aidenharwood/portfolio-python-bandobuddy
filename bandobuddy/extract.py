"""Get the Geofabrik UK extract onto disk, and the changes to it since.

The first run downloads the whole file (~2.3 GB; resumable, checked against Geofabrik's .md5) for osm.py to read.
After that, each day's change file, a few MB, is read straight into the database: the extract itself isn't touched
again until the whole of it needs reading.
"""
from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Callable, Iterator

import requests

from .config import USER_AGENT
from .osm import Cancelled

CHUNK = 1 << 20
TOO_OLD_DAYS = 45         # an extract older than this is downloaded again rather than caught up by its changes
Progress = Callable[[str, int, "int | None"], None]


def _noop(stage: str, done: int, total: int | None) -> None:
    pass


def download(url: str, dest: Path, session: requests.Session, progress: Progress = _noop,
             cancel: threading.Event | None = None) -> None:
    """Download url to dest, resuming a previous partial download if the file hasn't changed since."""
    cancel = cancel or threading.Event()
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    meta_path = dest.with_name(dest.name + ".part.json")
    meta = json.loads(meta_path.read_text()) if meta_path.exists() and part.exists() else {}
    have = part.stat().st_size if part.exists() and meta else 0

    headers = {"User-Agent": USER_AGENT}
    if have and meta.get("last_modified"):
        headers["Range"] = f"bytes={have}-"
        headers["If-Range"] = meta["last_modified"]  # file changed upstream? then start again
    with session.get(url, headers=headers, stream=True, timeout=60) as resp:
        if resp.status_code == 206:
            mode = "ab"
        elif resp.status_code == 200:
            mode, have = "wb", 0
            meta = {"last_modified": resp.headers.get("Last-Modified")}
            meta_path.write_text(json.dumps(meta))
        else:
            raise RuntimeError(f"download failed: HTTP {resp.status_code} for {url}")
        total = have + int(resp.headers.get("Content-Length") or 0)
        with part.open(mode) as f:
            for chunk in resp.iter_content(CHUNK):
                if cancel.is_set():
                    raise Cancelled()
                f.write(chunk)
                have += len(chunk)
                progress("Downloading UK map data", have, total or None)

    expected = _published_md5(url, session)
    if expected:
        progress("Checking the download", 0, None)
        digest = hashlib.md5()
        with part.open("rb") as f:
            for chunk in iter(lambda: f.read(CHUNK * 8), b""):
                digest.update(chunk)
        if digest.hexdigest() != expected:
            part.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
            raise RuntimeError("download was corrupted (checksum mismatch); it will start again next time")
    part.replace(dest)
    meta_path.unlink(missing_ok=True)


def _published_md5(url: str, session: requests.Session) -> str | None:
    try:
        resp = session.get(url + ".md5", headers={"User-Agent": USER_AGENT}, timeout=30)
        if resp.status_code == 200 and resp.text.strip():
            return resp.text.split()[0].lower()
    except requests.RequestException:
        pass
    return None


def replication(pbf: Path) -> tuple[str, int] | None:
    """Where the extract's changes are published, and the last one it has in it: (address, number)."""
    from osmium.replication.utils import get_replication_header

    try:
        header = get_replication_header(str(pbf))
    except Exception:       # not a file it can read: a download cut short, say
        return None
    return (header.url, header.sequence) if header.url and header.sequence is not None else None


class TooOld(Exception):
    """The changes since aren't all published any more: start again from a fresh extract."""


def changes_since(url: str, sequence: int, cancel: threading.Event | None = None,
                  most: int = 60) -> Iterator[tuple[int, int, str | None, bytes, str]]:
    """Each change file published after number `sequence`: its number, the latest there is, when that's up to, the file,
    and its format. Geofabrik publishes one a day, a few MB for the UK."""
    from osmium.replication.server import ReplicationServer

    server = ReplicationServer(url)
    try:
        server.set_request_parameter("headers", {"User-Agent": USER_AGENT})
        latest = server.get_state_info()
        if latest is None:
            raise RuntimeError("OpenStreetMap's change files aren't available just now")
        if latest.sequence - sequence > most:
            raise TooOld(f"{latest.sequence - sequence} change files behind")
        as_of = latest.timestamp.isoformat(timespec="seconds") if latest.timestamp else None
        for number in range(sequence + 1, latest.sequence + 1):
            if cancel and cancel.is_set():
                raise Cancelled()
            try:
                data = server.get_diff_block(number)
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code in (404, 410):
                    raise TooOld(f"change file {number} isn't there any more")
                raise
            yield number, latest.sequence, as_of, data, server.diff_type
    finally:
        server.close()
