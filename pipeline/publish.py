"""Publishing a built run to the site it is served from. SPEC section 8.

Since 23 December 2026 that site is **GitHub Pages** (SPEC 8.15 to 8.21).
`BlobStore` and `scripts/publish/blob.mjs` are still here, still tested and
unused: `store` in `config/store.json` chooses between them, and that one
word is the whole of switching back.

Three things this module is careful about:

1. **It makes every decision and touches no network.** Everything that
   reaches the store goes through the `Store` interface below: three verbs,
   `put_many`, `list` and `delete`, plus `fetch` for reading a public URL
   back. `BlobStore` runs the Node script; `FakeStore` keeps the lot in a
   dictionary and records the order of every call, which is how the rules in
   SPEC 8.5 to 8.7 are tested without a network or a token.
2. **It never sees the write token.** `BLOB_READ_WRITE_TOKEN` is read from
   the environment by the Node SDK, inside Actions, on the two steps that
   talk to the store. Nothing here reads it, prints it or passes it on.
3. **An empty store and a broken store are not the same thing** (SPEC 8.6).
   Only a `list` that succeeds and finds nothing published means "nothing has
   been published yet". A failed list is a failure and publishes nothing.
4. **Nothing is decided from a CDN-served body** (SPEC 8.5, 8.6). What is
   published is read from `list`, which is an API call and is never cached,
   by taking the newest immutable marker under `published/`. A public `fetch`
   can be up to 60 seconds behind an overwrite by Vercel's own documentation,
   and was measured serving a 60 second manifest at `Age: 583`, so it is used
   only to check bytes on pathnames that are never overwritten.

Usage
  python -m pipeline.publish                  publish the newest built run
  python -m pipeline.publish --dry-run        build and check the payload
                                              into site/, deploy nothing
  python -m pipeline.publish --bootstrap      allow the very first publish on
                                              a site with no published index
  python -m pipeline.publish remote-run-id    print the site's current run id
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import numpy as np

from . import config as cfg
from .run_live import (
    DOT_NAMES,
    IST,
    LIVE,
    THRESHOLDS,
    counts_from,
    dots_from,
    parse_run_id,
    run_dir,
)

# ------------------------------------------------------------------ numbers

# SPEC 8.12. The numbers live in config.py, where they moved on 12 November
# 2026 once Pile A had stopped importing it. The names stay here as aliases,
# so the tests and the rest of this module read them unchanged.
KEEP_RUNS = cfg.KEEP_RUNS
MANIFEST_MAX_AGE = cfg.MANIFEST_MAX_AGE
RUN_FILE_MAX_AGE = cfg.RUN_FILE_MAX_AGE
TILE_DEGREES = cfg.TILE_DEGREES
NOT_INDIA = cfg.NOT_INDIA
MEMBER_STEP = cfg.MEMBER_STEP
MEMBER_MAX_CODE = cfg.MEMBER_MAX_CODE
STEPS_PER_MM = cfg.STEPS_PER_MM

MANIFEST = cfg.MANIFEST_NAME
MARKERS = cfg.MARKERS_PREFIX
RUNS = cfg.RUNS_PREFIX
PUBLISH = cfg.PUBLISH_DIR
NODE_SCRIPT = cfg.ROOT / "scripts" / "publish" / "blob.mjs"

# SPEC 8.15 to 8.21, added 23 December 2026 with the move to GitHub Pages.
KEEP_RUNS_PAGES = cfg.KEEP_RUNS_PAGES
SITE_DIR = cfg.SITE_DIR
INDEX = cfg.INDEX_NAME
COUNTS_BUNDLE = cfg.COUNTS_BUNDLE_NAME
STORE_CONFIG = cfg.STORE_CONFIG

JSON_TYPE = "application/json"
BYTES_TYPE = "application/octet-stream"


class PublishError(RuntimeError):
    """Anything that must stop a publish."""


# ------------------------------------------------------------------ the store

@dataclass(frozen=True)
class Upload:
    """One blob: its pathname in the store and the exact bytes for it."""

    pathname: str
    data: bytes
    content_type: str
    max_age: int

    @property
    def size(self) -> int:
        return len(self.data)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


class Store(Protocol):
    """The only way this module reaches the store."""

    def put_many(self, uploads: list[Upload]) -> list[dict]: ...

    def list(self, prefix: str = "") -> list[dict]: ...

    def delete(self, pathnames: list[str]) -> None: ...

    def fetch(self, url: str) -> bytes: ...


class BlobStore:
    """The real store, through `scripts/publish/blob.mjs`.

    The token never appears here: the Node SDK reads it from the environment
    this process was given. There is no token argument and no token flag.
    """

    def __init__(self, work_dir: Path, script: Path = NODE_SCRIPT) -> None:
        self.work_dir = work_dir
        self.script = script

    def _node(self, request: dict) -> dict:
        if not self.script.exists():
            raise PublishError(f"{self.script} is missing")
        try:
            done = subprocess.run(
                ["node", str(self.script)],
                input=json.dumps(request),
                capture_output=True, text=True, check=False,
            )
        except OSError as exc:
            raise PublishError(f"could not run node: {exc}") from exc
        if done.stderr.strip():
            for line in done.stderr.strip().splitlines():
                log(f"  node: {line}")
        try:
            reply = json.loads(done.stdout or "{}")
        except ValueError:
            raise PublishError(
                f"node exited {done.returncode} without a JSON reply") from None
        if done.returncode != 0 or not reply.get("ok"):
            error = reply.get("error", {})
            raise PublishError(
                f"{request['op']} failed: {error.get('name', 'Unknown')}: "
                f"{error.get('message', 'no message')}")
        return reply

    def put_many(self, uploads: list[Upload]) -> list[dict]:
        items = []
        for upload in uploads:
            local = self.work_dir / upload.pathname
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(upload.data)
            items.append({
                "pathname": upload.pathname,
                "file": str(local),
                "contentType": upload.content_type,
                "maxAge": upload.max_age,
            })
        return self._node({"op": "put", "items": items})["results"]

    def list(self, prefix: str = "") -> list[dict]:
        return self._node({"op": "list", "prefix": prefix})["blobs"]

    def delete(self, pathnames: list[str]) -> None:
        if not pathnames:
            return
        for start in range(0, len(pathnames), 1000):      # SDK limit
            self._node({"op": "delete",
                        "pathnames": pathnames[start:start + 1000]})

    def fetch(self, url: str) -> bytes:
        """Read a public URL. No token: this is what the website does.

        There is no cache-busting here any more, because there is no cache
        busting to be had: measured on the real store, `?cb=<nonce>` and a
        `Cache-Control: no-cache` request header both came back
        `X-Vercel-Cache: HIT` with the same `Age` and the same `ETag`. The
        query-parameter trick in Vercel's own documentation is for defeating
        a **browser** cache, not theirs (SPEC 8.10).
        """
        request = urllib.request.Request(url, headers={
            "User-Agent": "precipitation-forecast/publish",
        })
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                if response.status != 200:
                    raise PublishError(f"{url} returned {response.status}")
                return response.read()
        except urllib.error.HTTPError as exc:
            raise PublishError(f"{url} returned {exc.code}") from exc
        except OSError as exc:
            raise PublishError(f"{url} could not be read: {exc}") from exc


@dataclass
class FakeStore:
    """An in-memory store. No network, no token, and it remembers the order.

    `calls` is the point of it: SPEC 8.5 says the manifest is written last and
    SPEC 8.7 says no deletion happens before that write, and both are claims
    about order rather than about contents.
    """

    base: str = "https://fake.public.blob.vercel-storage.com"
    data: dict[str, bytes] = field(default_factory=dict)
    meta: dict[str, dict] = field(default_factory=dict)
    calls: list[tuple] = field(default_factory=list)
    list_error: str | None = None
    fetch_status: dict[str, int] = field(default_factory=dict)
    # SPEC 8.10: what the edge is still serving, pathname -> bytes. `data` is
    # the store itself, which `list` reads; `stale` is what a public `fetch`
    # of that pathname answers instead. This is how a CDN that is up to 60
    # seconds behind an overwrite is reproduced without a network.
    stale: dict[str, bytes] = field(default_factory=dict)
    stale_etag: dict[str, str] = field(default_factory=dict)

    def url_for(self, pathname: str) -> str:
        return f"{self.base}/{pathname}"

    def _pathname_of(self, url: str) -> str:
        return url.split("?", 1)[0][len(self.base) + 1:]

    @staticmethod
    def etag_of(data: bytes) -> str:
        return hashlib.md5(data, usedforsecurity=False).hexdigest()

    def put_many(self, uploads: list[Upload]) -> list[dict]:
        results = []
        for upload in uploads:
            self.calls.append(("put", upload.pathname))
            self.data[upload.pathname] = upload.data
            self.meta[upload.pathname] = {
                "content_type": upload.content_type,
                "max_age": upload.max_age,
                "size": upload.size,
                "uploadedAt": f"fake-{len(self.calls):06d}",
            }
            results.append({"pathname": upload.pathname,
                            "url": self.url_for(upload.pathname),
                            "size": upload.size,
                            "etag": self.etag_of(upload.data)})
        return results

    def list(self, prefix: str = "") -> list[dict]:
        self.calls.append(("list", prefix))
        if self.list_error is not None:
            raise PublishError(f"list failed: {self.list_error}")
        return [{"pathname": p, "url": self.url_for(p),
                 "size": len(self.data[p]),
                 "etag": self.stale_etag.get(p, self.etag_of(self.data[p])),
                 "uploadedAt": self.meta.get(p, {}).get("uploadedAt", "")}
                for p in sorted(self.data) if p.startswith(prefix)]

    def delete(self, pathnames: list[str]) -> None:
        for pathname in pathnames:
            self.calls.append(("delete", pathname))
            self.data.pop(pathname, None)
            self.meta.pop(pathname, None)

    def fetch(self, url: str) -> bytes:
        self.calls.append(("fetch", url))
        pathname = self._pathname_of(url)
        status = self.fetch_status.get(pathname)
        if status is not None and status != 200:
            raise PublishError(f"{url} returned {status}")
        if pathname in self.stale:
            return self.stale[pathname]
        if pathname not in self.data:
            raise PublishError(f"{url} returned 404")
        return self.data[pathname]


# ------------------------------------------------------- GitHub Pages, SPEC 8.16

def store_base_url() -> str:
    """The site's one public address (SPEC 11.5).

    `publish.py` used to read nothing at all here, because `list` found the
    Blob store without being told where it was. GitHub Pages has no `list`
    and no API: the only way to ask it what is published is to read a file
    from the site, so the publisher now needs the address too. It reads it
    from the same `config/store.json` that `api/health` and `api/place`
    read, so there is still exactly one place the address lives.
    """
    base = os.environ.get("STORE_BASE_URL")
    if not base:
        try:
            file = json.loads(STORE_CONFIG.read_text(encoding="utf-8"))
            # SPEC 8.21: `store` names which of the two addresses is live, so
            # switching back to the Blob store is one word and not two edits.
            base = (file.get("base_urls") or {}).get(
                file.get("store")) or file.get("base_url")
        except OSError as exc:
            raise PublishError(
                f"{STORE_CONFIG} could not be read: {exc}") from exc
        except ValueError as exc:
            raise PublishError(
                f"{STORE_CONFIG} is not valid JSON: {exc}") from exc
    if not base:
        raise PublishError(
            "no base URL: STORE_BASE_URL is not set and "
            f"{STORE_CONFIG} has no base_url")
    return str(base).rstrip("/")


def store_kind() -> str:
    """Which store publishes: `pages` or `blob`. SPEC 8.21, one setting.

    `BlobStore` and `scripts/publish/blob.mjs` are still here and still
    tested. Changing `store` in `config/store.json` back to `blob` is the
    whole of switching back.
    """
    kind = os.environ.get("STORE_KIND")
    if not kind:
        try:
            kind = json.loads(
                STORE_CONFIG.read_text(encoding="utf-8")).get("store")
        except (OSError, ValueError):
            kind = None
    kind = (kind or "pages").strip().lower()
    if kind not in ("pages", "blob"):
        raise PublishError(
            f"store {kind!r} is neither 'pages' nor 'blob'; see SPEC 8.21")
    return kind


class PagesStore:
    """The site as GitHub Pages serves it. SPEC 8.16 to 8.19.

    Four things make this different from `BlobStore`, and each of them is a
    rule rather than a detail:

    1. **`put_many` writes files and touches no network.** A deploy is one
       artefact of one folder, so publishing is staging: every upload lands
       under `site/` and the workflow hands that folder to
       `actions/upload-pages-artifact`. There is no per-file operation to
       spend, which is the whole reason for the move (SPEC 8.15).
    2. **There is no `list` API, so the site carries its own listing.**
       `published/index.json` names every published run, its marker and its
       files, and is the only thing that says what is live. It is read from
       the Pages URL, with a cache-busting query that is kept for a
       browser's sake and measured **not** to defeat the Pages CDN (SPEC
       8.17) - the same thing that was measured and written down for the
       Blob store's manifest.
    3. **A failed read is never "nothing published".** An index that cannot
       be fetched, or is not an index, raises. `--bootstrap` is the only way
       past that, it exists for the very first publish on a site that has
       never had one, and the workflow only ever passes it from a hand-typed
       input (SPEC 8.17).
    4. **Keeping an old run means re-staging it.** Every deploy replaces the
       whole site, so a run that is kept has to be fetched back from the
       live site and written into `site/` again. A run that cannot be
       fetched whole is dropped and logged, and never stops the new run
       being published (SPEC 8.18).
    """

    # Read by `publish` rather than hardcoded there, so BlobStore keeps the
    # eight runs of SPEC 8.7 and this keeps the three of SPEC 8.18.
    keep_runs = KEEP_RUNS_PAGES
    needs_index = True

    def __init__(self, site_dir: Path | None = None,
                 base_url: str | None = None,
                 bootstrap: bool = False,
                 clean: bool = True) -> None:
        self.site = Path(site_dir) if site_dir is not None else SITE_DIR
        self.base = (base_url or store_base_url()).rstrip("/")
        self.bootstrap = bootstrap
        self.calls: list[tuple] = []
        self.staged: dict[str, dict] = {}
        self._index: dict | None = None
        self._loaded = False
        self._dropped: set[str] = set()
        self.carried: list[dict] = []
        self.not_carried: list[dict] = []
        if clean and self.site.exists():
            # The staging folder is a build output, like data/publish. A
            # left-over file from a previous attempt would be deployed with
            # this run and would be a file no manifest names.
            shutil.rmtree(self.site)
        self.site.mkdir(parents=True, exist_ok=True)

    # -------------------------------------------------------------- reading

    def url_for(self, pathname: str) -> str:
        return f"{self.base}/{pathname}"

    def _http(self, url: str) -> bytes:
        request = urllib.request.Request(url, headers={
            "User-Agent": "precipitation-forecast/publish",
        })
        try:
            with urllib.request.urlopen(
                    request, timeout=cfg.PAGES_FETCH_TIMEOUT) as response:
                if response.status != 200:
                    raise PublishError(f"{url} returned {response.status}")
                return response.read()
        except urllib.error.HTTPError as exc:
            raise PublishError(f"{url} returned {exc.code}") from exc
        except OSError as exc:
            raise PublishError(f"{url} could not be read: {exc}") from exc

    def _http_retrying(self, url: str, what: str) -> bytes:
        """SPEC 8.18: a read of the live site, retried before it is believed.

        Carrying a run forward is the one thing here that depends on the
        network answering, and a single dropped connection should not cost a
        reader two days of history.
        """
        last = None
        for attempt in range(1, cfg.PAGES_FETCH_RETRIES + 1):
            try:
                return self._http(url)
            except PublishError as exc:
                last = exc
                if attempt == cfg.PAGES_FETCH_RETRIES:
                    break
                wait = cfg.PAGES_FETCH_BACKOFF * (2 ** (attempt - 1))
                log(f"{what}: attempt {attempt} failed ({exc}); "
                    f"retrying in {wait:.0f}s")
                time.sleep(wait)
        raise PublishError(
            f"{what}: {cfg.PAGES_FETCH_RETRIES} attempts all failed, the "
            f"last being {last}")

    def _load_index(self) -> dict:
        """SPEC 8.17. What the live site says is published."""
        if self._loaded:
            return self._index or {"runs": []}
        self._loaded = True
        # The query is a nonce so that a **browser** cannot answer from its
        # own cache. It does not defeat the Pages CDN: measured on
        # 23 December 2026, three never-used nonces all came back
        # `X-Cache: HIT` with the same `Age`, as did `Cache-Control:
        # no-cache`. The index can therefore be up to the ten minutes of
        # `max-age=600` behind a deploy, which SPEC 8.17 accounts for.
        url = f"{self.url_for(INDEX)}?cb={uuid.uuid4().hex[:12]}"
        self.calls.append(("index", url))
        try:
            raw = self._http(url)
        except PublishError as exc:
            if self.bootstrap:
                log(f"--bootstrap: {INDEX} could not be read ({exc}); "
                    "treating this as the first publish on a site that has "
                    "never had one. This flag is the only way to say that, "
                    "and it is never passed by a schedule")
                self._index = {"runs": [], "bootstrap": True}
                return self._index
            raise PublishError(
                f"{INDEX} could not be read ({exc}). A failed read is not an "
                "empty site: it could be a broken deploy, a renamed "
                "repository or a network fault, and publishing over it would "
                "throw away every run that is live. Pass --bootstrap only if "
                "this site has genuinely never published anything") from exc
        try:
            index = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise PublishError(
                f"{INDEX} is not valid JSON: {exc}. Something is published "
                "there; this is not an empty site") from exc
        if not isinstance(index, dict) or not isinstance(
                index.get("runs"), list):
            raise PublishError(
                f"{INDEX} has no runs list, so it is not a published index. "
                "Something is published there; this is not an empty site")
        # SPEC 8.17. `read_published` decides from markers, and reads "no
        # marker and no manifest" as an empty site. An index that lists runs
        # and names not one usable marker would reach that branch and be
        # treated as empty, which would carry nothing forward and destroy
        # every run that is live. It is a failure instead.
        listed = [e for e in index["runs"] if isinstance(e, dict)]
        if listed and not any(
                run_id_of_marker(str(e.get("marker") or "")) for e in listed):
            raise PublishError(
                f"{INDEX} lists {len(listed)} run(s) and not one usable "
                "marker, so what is published cannot be decided from it. "
                "Something is published there; this is not an empty site")
        self._index = index
        return index

    def _indexed(self) -> list[dict]:
        """One blob record per file the live site says it holds."""
        rows: list[dict] = []
        for entry in self._load_index().get("runs", []):
            if not isinstance(entry, dict):
                continue
            run_id = entry.get("run_id")
            pathnames = list(entry.get("files") or [])
            marker = entry.get("marker")
            if marker:
                pathnames.append(marker)
            sizes = entry.get("file_bytes") or {}
            for pathname in pathnames:
                if not isinstance(pathname, str) or pathname in self._dropped:
                    continue
                rows.append({
                    "pathname": pathname,
                    "url": self.url_for(pathname),
                    "size": int(sizes.get(pathname, 0)),
                    "etag": "",
                    "uploadedAt": entry.get("published_at_ist") or "",
                    "run_id": run_id,
                })
        return rows

    def list(self, prefix: str = "") -> list[dict]:
        """Everything the deploy will hold: the live site, plus what is staged.

        Nothing here is an API call. The live half comes from the index and
        the staged half from this folder, which together are exactly the set
        of pathnames that are about to be served.
        """
        self.calls.append(("list", prefix))
        rows = {row["pathname"]: row for row in self._indexed()}
        for pathname, row in self.staged.items():
            rows[pathname] = row
        return [rows[p] for p in sorted(rows)
                if p.startswith(prefix) and p not in self._dropped]

    def fetch(self, url: str) -> bytes:
        """Staged first, then the live site.

        The read-back of SPEC 8.10 runs before anything is deployed, so for
        Pages it reads the folder that is about to be deployed. That still
        does what the read-back is for - it proves the bytes on disk are the
        bytes that were hashed, and catches a short write - and it is
        written down rather than left looking like a network check. What
        genuinely is read over the network is the index and the runs being
        carried forward, and both are read through the methods above.
        """
        self.calls.append(("fetch", url))
        pathname = url.split("?", 1)[0]
        if pathname.startswith(self.base + "/"):
            pathname = pathname[len(self.base) + 1:]
            local = self.site / pathname
            if local.is_file():
                return local.read_bytes()
        return self._http(url)

    # -------------------------------------------------------------- writing

    def put_many(self, uploads: list[Upload]) -> list[dict]:
        """Write into `site/`. No network, no token, no operation spent."""
        results = []
        for upload in uploads:
            self.calls.append(("put", upload.pathname))
            local = self.site / upload.pathname
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(upload.data)
            written = local.stat().st_size
            if written != upload.size:
                raise PublishError(
                    f"{upload.pathname} is {written} bytes on disk but "
                    f"{upload.size} were staged")
            row = {
                "pathname": upload.pathname,
                "url": self.url_for(upload.pathname),
                "size": upload.size,
                # There is no store to give us an ETag, so the bytes are
                # their own: the same hash on both sides of the comparison in
                # verify_manifest, which on Pages is asking "did the staged
                # manifest land whole", not "did a remote write land".
                "etag": upload.sha256,
                "content_type": upload.content_type,
                "max_age": upload.max_age,
            }
            self.staged[upload.pathname] = dict(row, uploadedAt="staged")
            self._dropped.discard(upload.pathname)
            results.append(row)
        return results

    def delete(self, pathnames: list[str]) -> None:
        """Not carried forward. There is nothing to delete.

        A deploy replaces the whole site, so a file that is not staged is
        simply not served after it. Each one is still recorded, because SPEC
        8.7 rule 4 wants every dropped file logged by name and because
        `verify_retention` asks afterwards whether they are gone.
        """
        for pathname in pathnames:
            self.calls.append(("delete", pathname))
            self._dropped.add(pathname)
            self.staged.pop(pathname, None)
            local = self.site / pathname
            if local.is_file():
                local.unlink()

    # ------------------------------------------------------- carrying forward

    def carry_forward(self, plan: dict) -> dict:
        """SPEC 8.18. Re-stage the kept runs that are not this one.

        Their files are fetched from the live site, with retries, and written
        into `site/` so the next deploy still serves them. A run that cannot
        be fetched whole is dropped: its part-written files are removed, the
        drop is logged by name, and **the new run is published anyway**. A
        reader losing one day of history is a smaller harm than a reader
        losing today's forecast.
        """
        current = plan["current_run_id"]
        want = [r for r in plan["kept"] if r != current]
        by_run = {entry.get("run_id"): entry
                  for entry in self._load_index().get("runs", [])
                  if isinstance(entry, dict)}
        for run_id in sorted(want, reverse=True):
            entry = by_run.get(run_id)
            if entry is None:
                self.not_carried.append(
                    {"run_id": run_id, "why": f"{INDEX} does not list it",
                     "files": 0})
                log(f"carry forward: {run_id} is not in {INDEX}; dropped")
                continue
            pathnames = list(entry.get("files") or [])
            marker = entry.get("marker")
            if marker:
                pathnames.append(marker)
            written: list[Path] = []
            total = 0
            try:
                for pathname in pathnames:
                    # Carrying forward happens after this run's own files are
                    # staged, so a pathname that is already there belongs to
                    # the new run and must not be fetched over. The index
                    # this publish writes cannot name one, but an index
                    # written by other code could, and the failure that
                    # would cause -- a manifest a day behind its own files --
                    # is invisible from the outside.
                    if pathname in self.staged:
                        raise PublishError(
                            f"{pathname} is already staged by the run being "
                            f"published, so {run_id} cannot be carried "
                            "forward over it")
                    data = self._http_retrying(
                        self.url_for(pathname), f"carry forward {pathname}")
                    local = self.site / pathname
                    local.parent.mkdir(parents=True, exist_ok=True)
                    local.write_bytes(data)
                    written.append(local)
                    total += len(data)
                    self.staged[pathname] = {
                        "pathname": pathname,
                        "url": self.url_for(pathname),
                        "size": len(data),
                        "etag": hashlib.sha256(data).hexdigest(),
                        "uploadedAt": entry.get("published_at_ist") or "",
                    }
            except PublishError as exc:
                for local in written:
                    local.unlink(missing_ok=True)
                for pathname in pathnames:
                    self.staged.pop(pathname, None)
                self.not_carried.append(
                    {"run_id": run_id, "why": str(exc),
                     "files": len(pathnames)})
                log(f"carry forward: {run_id} could not be fetched whole "
                    f"({exc}); dropped from this deploy, and the new run is "
                    "published anyway")
                continue
            self.carried.append({
                "run_id": run_id,
                "marker": marker,
                "files": pathnames,
                "file_bytes": {p: self.staged[p]["size"] for p in pathnames},
                "bytes": total,
                "published_at_ist": entry.get("published_at_ist"),
            })
            log(f"carry forward: {run_id}, {len(pathnames)} files, "
                f"{total / 1e6:.2f} MB re-staged")
        return {
            "carried": [c["run_id"] for c in self.carried],
            "dropped": [d["run_id"] for d in self.not_carried],
            "files": sum(len(c["files"]) for c in self.carried),
            "bytes": sum(c["bytes"] for c in self.carried),
            "detail": list(self.not_carried),
        }

    def site_files(self) -> list[Path]:
        return sorted(p for p in self.site.rglob("*") if p.is_file())


def published_index(run_id: str, uploads: list[Upload], marker: Upload,
                    store: PagesStore) -> Upload:
    """SPEC 8.17: the file that says what this site publishes.

    It is the Pages answer to `list`, and it is written last for the same
    reason the marker is written late: its presence, naming this run, is what
    makes the publish finished. It names every file of every run the deploy
    holds, so the next publish knows exactly what to fetch back.

    **`manifest.json` is never one of them.** It is the one shared, mutable
    pathname: it always names the current run. A later publish carries every
    file this list names back into `site/` *after* writing its own manifest,
    so an entry for `manifest.json` here would overwrite the new manifest
    with an old one and leave the site serving a run id a day behind its own
    files. That is a silent, plausible-looking wrong answer, so it is a
    `PublishError` rather than a comment.
    """
    shared = [u.pathname for u in uploads if u.pathname == MANIFEST]
    if shared:
        raise PublishError(
            f"the published index would name {MANIFEST}, which is shared and "
            "mutable; carrying it forward would overwrite a later run's "
            "manifest with an older one")
    current = {
        "run_id": run_id,
        "marker": marker.pathname,
        "files": [u.pathname for u in uploads],
        "file_bytes": {u.pathname: u.size for u in uploads},
        "bytes": sum(u.size for u in uploads) + marker.size,
        "published_at_ist": dt.datetime.now(IST).isoformat(timespec="seconds"),
    }
    runs = [current] + list(store.carried)
    runs.sort(key=lambda entry: entry["run_id"], reverse=True)
    index = {
        "schema": "precipitation-forecast/published-index/1",
        "current": run_id,
        "keep_runs": store.keep_runs,
        "runs": runs,
        "not_carried": list(store.not_carried),
        "written_at_ist": current["published_at_ist"],
        "note": "GitHub Pages has no list API, so this file is the listing. "
                "It names every run this site serves, its marker and its "
                "files. A publisher that cannot read it refuses to publish "
                "rather than treat the site as empty (SPEC 8.17).",
    }
    return Upload(INDEX, as_json(index), JSON_TYPE, MANIFEST_MAX_AGE)


# ------------------------------------------------------------------ the local run

def local_runs() -> list[str]:
    """Run ids under data/live, newest first. A run id sorts as text."""
    if not LIVE.is_dir():
        return []
    found = []
    for path in LIVE.iterdir():
        if not path.is_dir():
            continue
        try:
            parse_run_id(path.name)
        except Exception:                                   # noqa: BLE001
            continue
        found.append(path.name)
    return sorted(found, reverse=True)


def local_manifest(run_id: str) -> dict:
    path = run_dir(run_id) / MANIFEST
    if not path.exists():
        raise PublishError(f"{path} is missing, so {run_id} is not finished")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise PublishError(f"{path} is not valid JSON: {exc}") from exc


def newest_publishable() -> tuple[str | None, str]:
    """The newest local run that finished its checks and is not published."""
    runs = local_runs()
    if not runs:
        return None, "no run has been built yet"
    for run_id in runs:
        if not (run_dir(run_id) / MANIFEST).exists():
            continue
        manifest = local_manifest(run_id)
        if manifest.get("published"):
            return None, f"{run_id} is the newest built run and is published"
        return run_id, f"{run_id} is built, checked and not published"
    return None, (f"{runs[0]} has no manifest, so it did not finish its "
                  "checks; nothing is publishable")


# ------------------------------------------------------------------ the payload

def tile_corner(lat: float, lon: float) -> tuple[float, float]:
    return (math.floor(lat / TILE_DEGREES) * TILE_DEGREES,
            math.floor(lon / TILE_DEGREES) * TILE_DEGREES)


def tile_id(lat: float, lon: float) -> str:
    """SPEC 8.4: the tile is named after its south-west corner."""
    lat_s, lon_w = tile_corner(lat, lon)
    ns = "N" if lat_s >= 0 else "S"
    ew = "E" if lon_w >= 0 else "W"
    return f"{abs(int(lat_s))}{ns}_{abs(int(lon_w))}{ew}"


def member_codes(member_totals: np.ndarray) -> np.ndarray:
    """mm to integer steps of MEMBER_STEP, rounded down (SPEC 8.4)."""
    if member_totals.min() < 0:
        raise PublishError(
            f"a member total of {float(member_totals.min())} mm is negative; "
            "SPEC 3.6 negatives are set to 0 in daily_totals, so this run "
            "did not come through that path")
    codes = np.floor(member_totals.astype(np.float64) / MEMBER_STEP + 1e-9)
    if codes.max() > MEMBER_MAX_CODE:
        raise PublishError(
            f"a member total of {float(member_totals.max())} mm needs code "
            f"{int(codes.max())}, which does not fit in 16 bits")
    return codes.astype(np.uint16)


def display_mm(codes: np.ndarray) -> np.ndarray:
    """What the panel shows: whole millimetres, rounded down (SPEC 8.4)."""
    return codes // STEPS_PER_MM


def check_codes(codes: np.ndarray, counts: np.ndarray,
                dots: np.ndarray) -> None:
    """The integers must rebuild the counts and the dots exactly."""
    back = (codes.astype(np.float64) * MEMBER_STEP).astype(np.float32)
    if not np.array_equal(counts_from(back), counts):
        raise PublishError("the published integers do not rebuild the counts")
    if not np.array_equal(dots_from(back), dots):
        raise PublishError("the published integers do not rebuild the dots")

    # SPEC 8.4: the displayed whole millimetre is on the same side of every
    # threshold as the count, because 1, 10 and 50 are whole numbers and
    # MEMBER_STEP divides a millimetre exactly.
    shown = display_mm(codes)
    for threshold in THRESHOLDS:
        if not np.array_equal(shown >= threshold, back >= threshold):
            raise PublishError(
                f"the whole-millimetre display disagrees with the "
                f"{threshold:g} mm threshold")


def counts_file_name(threshold: float, lead_day: int) -> str:
    return f"ge{threshold:g}mm_day{lead_day}.u8"


def counts_bytes(counts_2d: np.ndarray, india: np.ndarray) -> bytes:
    """One count a square, row major, 255 outside India (SPEC 8.4)."""
    if counts_2d.max() > cfg.N_MEMBERS:
        raise PublishError(f"a count of {int(counts_2d.max())} is above 51")
    out = np.where(india, counts_2d, NOT_INDIA).astype(np.uint8)
    return out.tobytes(order="C")


def map_bytes() -> int:
    """One count map: one byte a square of the 129 by 121 grid."""
    return len(cfg.INDIA_LATS) * len(cfg.INDIA_LONS)


def bundle_offset(threshold_index: int, lead_day: int, n_days: int,
                  per_map: int | None = None) -> int:
    """SPEC 8.15: where one map starts inside `counts.u8`.

    The order is **threshold first, then lead day**, so the fifteen maps run
    ge1 day 1..5, ge10 day 1..5, ge50 day 1..5. One rule, written once here,
    once in the manifest the site reads, and once in the test that drives
    both: a reader never has to guess which map a byte belongs to.
    """
    if per_map is None:
        per_map = map_bytes()
    if not 0 <= threshold_index < len(THRESHOLDS):
        raise PublishError(f"threshold index {threshold_index} is not one of "
                           f"the {len(THRESHOLDS)} thresholds")
    if not 1 <= lead_day <= n_days:
        raise PublishError(f"lead day {lead_day} is not in 1 to {n_days}")
    return (threshold_index * n_days + lead_day - 1) * per_map


def counts_bundle(counts: np.ndarray, india: np.ndarray) -> tuple[bytes, dict]:
    """SPEC 8.15: the fifteen count maps as one file, and how to read it.

    Fifteen separate files were fifteen separate writes a run, which is what
    exhausted the old store's operation allowance (SPEC 8.15). The bytes are
    identical and in the same row-major order as before; only the number of
    files changed. 255 still means "outside India", in every map.
    """
    n_days = counts.shape[1]
    per_map = map_bytes()
    maps: list[bytes] = []
    names: list[str] = []
    for k, threshold in enumerate(THRESHOLDS):
        for day in range(1, n_days + 1):
            names.append(counts_file_name(threshold, day))
            one = counts_bytes(counts[k, day - 1], india)
            if len(one) != per_map:
                raise PublishError(
                    f"{names[-1]} is {len(one)} bytes, not {per_map}")
            maps.append(one)

    data = b"".join(maps)
    if len(data) != len(maps) * per_map:
        raise PublishError(
            f"{COUNTS_BUNDLE} is {len(data)} bytes, not "
            f"{len(maps)} x {per_map}")

    # Every map must be findable by the rule the manifest publishes, and the
    # bytes at that offset must be the bytes that went in. This is the whole
    # contract the site depends on, so it is asserted and not assumed.
    for k in range(len(THRESHOLDS)):
        for day in range(1, n_days + 1):
            at = bundle_offset(k, day, n_days, per_map)
            if data[at:at + per_map] != maps[k * n_days + day - 1]:
                raise PublishError(
                    f"{counts_file_name(THRESHOLDS[k], day)} is not at "
                    f"offset {at} of {COUNTS_BUNDLE}")

    layout = {
        "file": COUNTS_BUNDLE,
        "maps": len(maps),
        "map_bytes": per_map,
        "bytes": len(data),
        "n_days": n_days,
        "thresholds_mm": list(THRESHOLDS),
        "order": names,
        "rule": "threshold first, then lead day: offset = (threshold index * "
                f"{n_days} + lead_day - 1) * {per_map}, with the threshold "
                "index taken from thresholds_mm",
        "not_india": NOT_INDIA,
    }
    return data, layout


def tile_records(counts: np.ndarray, dots: np.ndarray, codes: np.ndarray,
                 india: np.ndarray) -> dict[str, dict]:
    """Per-square records, grouped into tiles, in grid order."""
    lats, lons = cfg.INDIA_LATS, cfg.INDIA_LONS
    tiles: dict[str, dict] = {}
    n_days = counts.shape[1]
    for i in range(len(lats)):
        for j in range(len(lons)):
            if not india[i, j]:
                continue
            lat, lon = lats[i], lons[j]
            name = tile_id(lat, lon)
            if name not in tiles:
                lat_s, lon_w = tile_corner(lat, lon)
                tiles[name] = {
                    "tile": name,
                    "lat_south": lat_s,
                    "lon_west": lon_w,
                    "degrees": TILE_DEGREES,
                    "step_mm": MEMBER_STEP,
                    "thresholds_mm": list(THRESHOLDS),
                    "dot_categories": list(DOT_NAMES),
                    "squares": [],
                }
            record = {
                "lat": round(float(lat), 2),
                "lon": round(float(lon), 2),
                "c": [[int(counts[k, d, i, j]) for k in range(len(THRESHOLDS))]
                      for d in range(n_days)],
                "d": [[int(dots[k, d, i, j]) for k in range(len(DOT_NAMES))]
                      for d in range(n_days)],
                "m": [[int(codes[d, m, i, j])
                       for m in range(codes.shape[1])]
                      for d in range(n_days)],
            }
            check_record(record)
            tiles[name]["squares"].append(record)
    return tiles


def check_record(record: dict) -> None:
    """SPEC 4.6's four identities, on the numbers actually being published,
    and the member integers against the square's own counts and dots."""
    for day, (counts, dots, codes) in enumerate(
            zip(record["c"], record["d"], record["m"]), start=1):
        where = f"{record['lat']} N {record['lon']} E day {day}"
        if sum(dots) != cfg.N_MEMBERS:
            raise PublishError(f"{where}: dots sum to {sum(dots)}, not 51")
        if counts[0] != dots[1] + dots[2] + dots[3]:
            raise PublishError(f"{where}: the 1 mm count and the dots differ")
        if counts[1] != dots[2] + dots[3]:
            raise PublishError(f"{where}: the 10 mm count and the dots differ")
        if counts[2] != dots[3]:
            raise PublishError(f"{where}: the 50 mm count and the dots differ")
        if len(codes) != cfg.N_MEMBERS:
            raise PublishError(f"{where}: {len(codes)} members, not 51")
        totals = [code * MEMBER_STEP for code in codes]
        for k, threshold in enumerate(THRESHOLDS):
            from_members = sum(1 for t in totals if t >= threshold)
            if from_members != counts[k]:
                raise PublishError(
                    f"{where}: {from_members} members reach {threshold:g} mm "
                    f"but the count says {counts[k]}")


def build_payload(run_id: str) -> tuple[list[Upload], dict]:
    """Every blob of a run, and the parts of the manifest that describe it."""
    from .india_mask import load as load_mask

    source = run_dir(run_id)
    run_manifest = local_manifest(run_id)
    days_bytes = (source / "days.json").read_bytes()
    days = json.loads(days_bytes.decode("utf-8"))

    with np.load(source / "squares.npz") as f:
        member_totals = f["member_totals"]
        counts = f["counts"]
        dots = f["dots"]
        india = f["india"]
        lat = f["lat"]
        lon = f["lon"]

    mask = load_mask()["india"]
    if not np.array_equal(india, mask):
        raise PublishError("the run's India mask is not the current mask")

    codes = member_codes(member_totals)
    check_codes(codes, counts, dots)

    prefix = f"runs/{run_id}"
    uploads: list[Upload] = []

    def add(pathname: str, data: bytes, content_type: str) -> None:
        uploads.append(Upload(pathname, data, content_type, RUN_FILE_MAX_AGE))

    published_at = dt.datetime.now(IST)
    run_record = dict(run_manifest)
    run_record["published"] = True
    run_record["published_at_ist"] = published_at.isoformat(timespec="seconds")
    add(f"{prefix}/run.json", as_json(run_record), JSON_TYPE)

    grid = {
        "n_lat": len(cfg.INDIA_LATS),
        "n_lon": len(cfg.INDIA_LONS),
        "grid_step_degrees": cfg.GRID_STEP,
        "lat": [round(float(v), 2) for v in lat],
        "lon": [round(float(v), 2) for v in lon],
        "order": f"row major, index = i * {len(cfg.INDIA_LONS)} + j, "
                 "i north to south, j west to east",
        "not_india": NOT_INDIA,
        "thresholds_mm": list(THRESHOLDS),
        "dot_categories": list(DOT_NAMES),
        "member_step_mm": MEMBER_STEP,
        "member_display": "whole millimetres, rounded down: "
                          "floor(code / 16)",
        "tile_degrees": TILE_DEGREES,
        "tile_rule": "a tile is named after its south-west corner in whole "
                     "degrees: floor(lat / 4) * 4, floor(lon / 4) * 4",
    }
    add(f"{prefix}/grid.json", as_json(grid), JSON_TYPE)
    add(f"{prefix}/days.json", days_bytes, JSON_TYPE)
    add(f"{prefix}/india.u8", india.astype(np.uint8).tobytes(order="C"),
        BYTES_TYPE)

    # SPEC 8.15. One file, fifteen maps, in a fixed order the manifest also
    # states. The separate counts/ge<T>mm_day<d>.u8 files are gone: the bytes
    # are the same bytes, joined in threshold-then-day order.
    bundle, bundle_layout = counts_bundle(counts, india)
    counts_files = list(bundle_layout["order"])
    add(f"{prefix}/{COUNTS_BUNDLE}", bundle, BYTES_TYPE)

    tiles = tile_records(counts, dots, codes, india)
    square_count = sum(len(t["squares"]) for t in tiles.values())
    if square_count != int(india.sum()):
        raise PublishError(
            f"the tiles hold {square_count} squares but the mask has "
            f"{int(india.sum())}")
    for name in sorted(tiles):
        add(f"{prefix}/tiles/{name}.json", as_json(tiles[name]), JSON_TYPE)

    core = {
        "run_id": run_id,
        "model": run_manifest.get("model"),
        "stream": run_manifest.get("stream"),
        "param": run_manifest.get("param"),
        "steps": run_manifest.get("steps"),
        "members": run_manifest.get("members"),
        "run_time_utc": run_manifest.get("run_time_utc"),
        "run_time_ist": run_manifest.get("run_time_ist"),
        "built_time_ist": run_manifest.get("publish_time_ist"),
        "publish_time_ist": published_at.isoformat(timespec="seconds"),
        "thresholds_mm": list(THRESHOLDS),
        "dot_categories": list(DOT_NAMES),
        "member_step_mm": MEMBER_STEP,
        "member_display": "whole millimetres, rounded down",
        "grid": {k: grid[k] for k in ("n_lat", "n_lon", "grid_step_degrees",
                                      "order", "not_india", "tile_degrees")},
        "days": days,
        "counts_files": counts_files,
        "counts_bundle": bundle_layout,
        "tiles": sorted(tiles),
        "india_squares": int(india.sum()),
        "india": run_manifest.get("india"),
        "paths": {
            "run": f"{prefix}/run.json",
            "grid": f"{prefix}/grid.json",
            "days": f"{prefix}/days.json",
            "india": f"{prefix}/india.u8",
            "counts_bundle": f"{prefix}/{COUNTS_BUNDLE}",
            "tiles": f"{prefix}/tiles",
        },
    }
    return uploads, core


def as_json(value) -> bytes:
    """One formatting of JSON everywhere, so a sha256 means something."""
    return json.dumps(value, separators=(",", ":"),
                      sort_keys=False).encode("utf-8")


def manifest_upload(core: dict, uploads: list[Upload], retention: dict,
                    previous: str | None) -> Upload:
    manifest = dict(core)
    manifest["previous_run_id"] = previous
    manifest["retention"] = retention
    manifest["files"] = {u.pathname: {"bytes": u.size, "sha256": u.sha256}
                         for u in uploads}
    manifest["bytes_total"] = sum(u.size for u in uploads)
    return Upload(MANIFEST, as_json(manifest), JSON_TYPE, MANIFEST_MAX_AGE)


def immutable_manifest_upload(run_id: str, manifest: Upload) -> Upload:
    """The same bytes as `manifest.json`, on a pathname never overwritten.

    SPEC 8.10: the bytes of the current manifest can then be read back and
    hashed like everything else, because nothing has ever been served from
    this pathname before.
    """
    return Upload(f"{RUNS}{run_id}/{MANIFEST}", manifest.data,
                  JSON_TYPE, RUN_FILE_MAX_AGE)


def marker_upload(run_id: str, manifest: Upload, manifest_etag: str | None,
                  uploads: list[Upload], retention: dict,
                  adopted: dict | None = None) -> Upload:
    """SPEC 8.5: the last write of a publish, and the only one that counts.

    It is immutable, so `list` can be trusted about it forever, and its
    pathname carries the run id, so run selection needs no body at all.
    """
    marker = {
        "run_id": run_id,
        "published_at_ist": dt.datetime.now(IST).isoformat(timespec="seconds"),
        "manifest_sha256": manifest.sha256,
        "manifest_etag": manifest_etag,
        "manifest_copy": f"{RUNS}{run_id}/{MANIFEST}",
        "files": len(uploads) + 2,
        "bytes_total": sum(u.size for u in uploads) + manifest.size * 2,
        "retention": retention,
        "note": "written last, after the manifest and after the read-back. "
                "Its presence means this publish finished.",
    }
    if adopted is not None:
        marker.update(adopted)
    return Upload(marker_name(run_id), as_json(marker), JSON_TYPE,
                  RUN_FILE_MAX_AGE)


def adoption_marker(published: dict) -> Upload:
    """SPEC 8.6: the marker a pre-marker publish never wrote.

    Written when `list` finds a manifest and no marker at all. It records
    what the store itself says, claims nothing about bytes this job did not
    write, and deletes and republishes nothing.
    """
    run_id = published["run_id"]
    marker = {
        "run_id": run_id,
        "published_at_ist": None,
        "adopted_at_ist": dt.datetime.now(IST).isoformat(timespec="seconds"),
        "adopted_from": MANIFEST,
        "manifest_sha256": published.get("manifest_sha256"),
        "manifest_etag": None,
        "note": "This run was published before publish.py wrote markers, so "
                "no marker existed for it. This one was written from the "
                "store's own manifest.json, which named this run. Nothing "
                "was republished and nothing was deleted.",
    }
    return Upload(marker_name(run_id), as_json(marker), JSON_TYPE,
                  RUN_FILE_MAX_AGE)


# ------------------------------------------------------------------ the store side

def etag_key(value: str | None) -> str | None:
    """An ETag, compared without caring how it is quoted.

    `@vercel/blob` 2.9.0 declares `etag: string` on both `PutBlobResult` and
    `ListBlobResultBlob`, and the compiled SDK copies both straight out of
    the API response (`etag: response.etag` for a put, `etag: result.etag`
    for a list), so the two are in the same format by construction. An HTTP
    `ETag` header, which is where the same value shows up in a browser, is
    quoted and may carry a weak prefix. Normalising costs two lines and
    means the publish cannot go red over a pair of quotation marks.
    """
    if not value:
        return None
    text = value.strip()
    if text.startswith("W/"):
        text = text[2:]
    return text.strip('"')


def marker_name(run_id: str) -> str:
    return f"{MARKERS}{run_id}.json"


def run_id_of_marker(pathname: str) -> str | None:
    """`published/20261112T00Z.json` -> `20261112T00Z`, or None."""
    if not pathname.startswith(MARKERS) or not pathname.endswith(".json"):
        return None
    name = pathname[len(MARKERS):-len(".json")]
    if "/" in name:
        return None
    try:
        parse_run_id(name)
    except Exception:                                       # noqa: BLE001
        return None
    return name


def read_published(store: Store) -> dict:
    """SPEC 8.6: what the store publishes, decided from `list` alone.

    `list` is an API call. It is not served by the CDN, it cannot be stale,
    and a marker pathname carries its own run id, so in the normal case this
    answers without fetching anything at all.

    Returns a dict with `run_id` (None for an empty store), `source`
    (`marker`, `manifest` or `empty`), `legacy` and `reason`. Only a `list`
    that succeeds and finds neither a marker nor a manifest is an empty
    store; every other failure raises.
    """
    blobs = store.list(MARKERS)
    markers, strays = [], []
    for blob in blobs:
        pathname = blob.get("pathname", "")
        run_id = run_id_of_marker(pathname)
        if run_id is None:
            strays.append(pathname)
        else:
            markers.append(run_id)

    if markers:
        run_id = max(markers)
        return {
            "run_id": run_id,
            "source": "marker",
            "legacy": False,
            "strays": sorted(strays),
            "reason": (f"the store publishes {run_id}, from "
                       f"{marker_name(run_id)} of {len(markers)} marker(s)"),
        }

    # No marker. Either the store is empty, or it was published by the code
    # that existed before markers did, in which case manifest.json is the
    # only record of it. This branch is the one place a CDN-served body is
    # believed, and it is believed once: the next publish writes the marker
    # that was missing (SPEC 8.6).
    listed = store.list(MANIFEST)
    exact = [b for b in listed if b.get("pathname") == MANIFEST]
    if not exact:
        return {"run_id": None, "source": "empty", "legacy": False,
                "strays": sorted(strays),
                "reason": "the store has no marker and no manifest.json; "
                          "nothing is published yet"}

    url = exact[0].get("url")
    if not url:
        raise PublishError("the store listed manifest.json with no URL")
    raw = store.fetch(url)
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise PublishError(
            f"the store's manifest.json is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise PublishError("the store's manifest.json is not an object")
    run_id = manifest.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise PublishError("the store's manifest.json has no run_id")
    try:
        parse_run_id(run_id)
    except Exception as exc:                                # noqa: BLE001
        raise PublishError(
            f"the store's manifest.json has run_id {run_id!r}, which is not "
            f"a run id: {exc}") from exc
    return {
        "run_id": run_id,
        "source": "manifest",
        "legacy": True,
        "strays": sorted(strays),
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "reason": (f"the store publishes {run_id}, from manifest.json at "
                   f"{url}, with no marker: published before markers existed"),
    }


def retention_plan(listing: list[dict], current: str,
                   keep: int = KEEP_RUNS) -> dict:
    """SPEC 8.7. Which run prefixes to keep, which blobs to delete.

    The listing may hold both `runs/<run_id>/...` files and the
    `published/<run_id>.json` markers of 8.5. A run that is dropped loses
    both; a marker whose run has already gone is dropped with it, so markers
    cannot pile up for runs that no longer exist.
    """
    by_run: dict[str, list[dict]] = {}
    for blob in listing:
        pathname = blob.get("pathname", "")
        marker_run = run_id_of_marker(pathname)
        if marker_run is not None:
            by_run.setdefault(marker_run, []).append(blob)
            continue
        parts = pathname.split("/")
        if len(parts) < 3 or parts[0] != "runs":
            continue
        by_run.setdefault(parts[1], []).append(blob)

    valid, invalid = [], []
    for run_id in by_run:
        try:
            parse_run_id(run_id)
        except Exception:                                   # noqa: BLE001
            invalid.append(run_id)
            continue
        valid.append(run_id)

    # The listing is taken before this run is uploaded, so its own blobs are
    # not in it yet. It still counts as one of the eight.
    if current not in valid:
        valid.append(current)

    ordered = sorted(valid, reverse=True)
    kept = ordered[:keep]
    if current not in kept:                 # rule 2, whatever its position
        kept = [current] + [r for r in kept if r != current][:keep - 1]
    dropped = [r for r in ordered if r not in kept]

    deleted = [{"pathname": b["pathname"], "bytes": int(b.get("size", 0)),
                "run_id": run_id}
               for run_id in dropped for b in by_run[run_id]]
    deleted.sort(key=lambda d: d["pathname"])
    return {
        "keep_runs": keep,
        "current_run_id": current,
        "kept": sorted(kept, reverse=True),
        "deleted_runs": dropped,
        "deleted": deleted,
        "deleted_bytes": sum(d["bytes"] for d in deleted),
        "left_alone": sorted(invalid),
    }


def read_back(store: Store, uploads: list[Upload],
              results: dict[str, str]) -> dict:
    """SPEC 8.10: fetch every immutable file from its public URL, no token.

    Every pathname here is written once and never overwritten, so the CDN
    cannot be holding an older version of it: a byte that comes back wrong
    is wrong. `manifest.json` is **not** in this list, because it is the one
    blob that is rewritten and the edge may legitimately serve the previous
    copy for up to 60 seconds. It is checked by its ETag instead, in
    `verify_manifest`.
    """
    checked = 0
    for upload in uploads:
        if upload.pathname == MANIFEST:
            raise PublishError("manifest.json cannot be byte-verified from a "
                               "public URL; see verify_manifest")
        url = results.get(upload.pathname)
        if not url:
            raise PublishError(f"{upload.pathname} came back with no URL")
        got = store.fetch(url)
        if hashlib.sha256(got).hexdigest() != upload.sha256:
            raise PublishError(
                f"{upload.pathname} read back different from what was sent")
        checked += 1
    return {"files": checked, "bytes": sum(u.size for u in uploads)}


def verify_manifest(store: Store, manifest: Upload,
                    put_result: dict) -> dict:
    """SPEC 8.10: did the manifest write land? Decided by ETag, not by bytes.

    `put` returns the ETag the store recorded and `list` returns the ETag the
    store holds now. Both come from the API, neither is served by the CDN, so
    agreement between them means the write landed, whatever the edge is still
    handing out. The public body is fetched too, but a difference there is
    **logged and not failed**: by Vercel's documentation an overwrite takes
    up to 60 seconds to propagate, and failing a publish for that would mean
    failing a publish that was entirely correct.
    """
    put_etag = put_result.get("etag")
    listed = [b for b in store.list(MANIFEST)
              if b.get("pathname") == MANIFEST]
    if not listed:
        raise PublishError(
            "manifest.json is not in the store after being written")
    list_etag = listed[0].get("etag")
    if not put_etag or not list_etag:
        raise PublishError(
            "the store returned no ETag for manifest.json, so there is no "
            "way to confirm the write without trusting a cached body")
    if etag_key(put_etag) != etag_key(list_etag):
        raise PublishError(
            f"manifest.json was written with ETag {put_etag} but the store "
            f"now holds {list_etag}: another publish overwrote it")

    stale = False
    url = put_result.get("url") or listed[0].get("url")
    if url:
        try:
            got = store.fetch(url)
        except PublishError as exc:
            log(f"manifest.json could not be read from its public URL "
                f"({exc}); the ETags agree, so the write landed")
        else:
            stale = hashlib.sha256(got).hexdigest() != manifest.sha256
    return {"put_etag": put_etag, "list_etag": list_etag,
            "etags_agree": True, "edge_stale": stale}


# ------------------------------------------------------------------ the publish

def publish(store: Store, run_id: str | None = None,
            work_dir: Path | None = None, mark: bool = True) -> dict:
    """Publish one run. SPEC 8.5 to 8.10, in that order."""
    remote = read_published(store)
    log(f"store: {remote['reason']}")
    for stray in remote["strays"]:
        log(f"store: {stray!r} under {MARKERS} is not a marker; left alone")
    published = remote["run_id"]

    # SPEC 8.6. A store published before markers existed gets the marker it
    # never had, written from its own manifest. This is an addition and
    # nothing else: no file is overwritten, nothing is deleted, and the run
    # it names is not republished.
    if remote["legacy"]:
        marker = adoption_marker(remote)
        store.put_many([marker])
        log(f"store: wrote the missing marker {marker.pathname} for "
            f"{published}, which was published before markers existed")

    if run_id is None:
        run_id, local_reason = newest_publishable()
        log(f"local: {local_reason}")
        if run_id is None:
            return {"published": False, "reason": local_reason}

    if published is not None:
        if run_id == published:
            reason = f"{run_id} is already published"
            log(f"decision: {reason}")
            return {"published": False, "reason": reason}
        if run_id < published:
            reason = (f"{run_id} is older than the published run "
                      f"{published}; an older run never replaces a newer one")
            log(f"decision: {reason}")
            return {"published": False, "reason": reason}

    uploads, core = build_payload(run_id)
    log(f"{run_id}: {len(uploads)} run files, "
        f"{sum(u.size for u in uploads) / 1e6:.2f} MB, "
        f"{len(core['tiles'])} tiles")

    listing = store.list(RUNS) + store.list(MARKERS)
    # SPEC 8.18. The Blob store keeps eight runs because keeping one costs a
    # delete; Pages keeps three because keeping one costs a re-fetch and a
    # re-stage on every publish. The store says which it is.
    plan = retention_plan(listing, run_id,
                          keep=getattr(store, "keep_runs", KEEP_RUNS))
    manifest = manifest_upload(core, uploads, plan, published)
    copy = immutable_manifest_upload(run_id, manifest)

    if work_dir is not None:
        write_locally(work_dir, [*uploads, copy, manifest])

    # 1. The run's own files, then the immutable copy of the manifest. The
    #    store still describes the previous run throughout.
    results = {r["pathname"]: r["url"]
               for r in store.put_many([*uploads, copy])}
    log(f"{run_id}: {len(uploads) + 1} run files uploaded, including the "
        f"immutable copy of the manifest; manifest not yet moved")

    # 2. The one mutable blob. This is the moment the site changes.
    manifest_result = store.put_many([manifest])[0]
    results[MANIFEST] = manifest_result["url"]
    log(f"{run_id}: manifest written; the site now shows this run")
    # The public address of the manifest, logged because the store id is
    # nowhere in the repository (SPEC 8.14) and the site and HC7 both need
    # it. It is a read-only public URL and not a credential.
    log(f"manifest URL: {results[MANIFEST]}")

    for entry in plan["deleted"]:
        log(f"retention: deleting {entry['pathname']} "
            f"({entry['bytes']} bytes, run {entry['run_id']})")
    store.delete([entry["pathname"] for entry in plan["deleted"]])
    for run in plan["left_alone"]:
        log(f"retention: left alone, {run!r} is not a run id")
    verify_retention(store, plan)

    # SPEC 8.18. On Pages a kept run has to be re-staged, because the deploy
    # replaces the whole site. A run that cannot be fetched whole is dropped
    # and logged here and the new run is published anyway, so a bad network
    # costs a day of history and never today's forecast.
    carry = getattr(store, "carry_forward", None)
    carried = carry(plan) if carry is not None else None
    if carried is not None:
        dropped = carried["dropped"]
        log(f"{run_id}: carried forward {len(carried['carried'])} run(s), "
            f"{carried['files']} files, {carried['bytes'] / 1e6:.2f} MB"
            + (f"; dropped {dropped}" if dropped else ""))

    checked = read_back(store, [*uploads, copy], results)
    log(f"{run_id}: read back {checked['files']} immutable files from their "
        f"public URLs, {checked['bytes'] / 1e6:.2f} MB, every sha256 matched")

    manifest_check = verify_manifest(store, manifest, manifest_result)
    log(f"{run_id}: manifest confirmed by ETag {manifest_check['put_etag']}, "
        f"the same one list returns")
    if manifest_check["edge_stale"]:
        log("note: the public manifest.json is still the previous one. "
            "Vercel documents up to 60 s for an overwrite to propagate, the "
            "ETags agree, and the immutable copy read back exactly, so this "
            "is not a failure")

    # 3. The marker, last of all, because it means "this publish finished".
    #    A publish that died before here is retried by the next run rather
    #    than remembered as done.
    marker = marker_upload(run_id, manifest, manifest_check["put_etag"],
                           uploads, plan)
    if work_dir is not None:
        write_locally(work_dir, [marker])
    store.put_many([marker])
    log(f"{run_id}: {marker.pathname} written; the store now says this "
        f"run is published")

    # SPEC 8.17. Pages has no list API, so the listing is a file, and it is
    # the very last thing written: it names this run, every file of it, and
    # every run carried forward, and the next publish reads it to learn all
    # three. A store with a real list API needs none of this.
    index = None
    if getattr(store, "needs_index", False):
        # The run's own files and the immutable copy of its manifest, and
        # **not** `manifest.json`. That one is shared and mutable: it always
        # names the current run, so it is the only file a later publish must
        # never carry forward. See the guard in `published_index`.
        index = published_index(run_id, [*uploads, copy], marker, store)
        if work_dir is not None:
            write_locally(work_dir, [index])
        store.put_many([index])
        log(f"{run_id}: {index.pathname} written last, naming "
            f"{len(json.loads(index.data)['runs'])} run(s) this site serves")

    if mark:
        mark_published(run_id)
    written = [*uploads, copy, manifest, marker]
    if index is not None:
        written.append(index)
    return {"published": True, "run_id": run_id, "files": len(written),
            "bytes": sum(u.size for u in written),
            "retention": plan, "read_back": checked,
            "manifest": manifest_check, "marker": marker.pathname,
            "index": None if index is None else index.pathname,
            "carried": carried,
            "reason": f"{run_id} published"}


def verify_retention(store: Store, plan: dict) -> None:
    if not plan["deleted"]:
        return
    left = {b["pathname"] for b in store.list("runs/")}
    still = sorted(d["pathname"] for d in plan["deleted"]
                   if d["pathname"] in left)
    if still:
        raise PublishError(
            f"{len(still)} blob(s) the manifest says were deleted are still "
            f"there, the first being {still[0]}")


def write_locally(work_dir: Path, uploads: list[Upload]) -> None:
    """Keep the exact bytes that were published (SPEC 8.1)."""
    for upload in uploads:
        path = work_dir / upload.pathname
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(upload.data)


def mark_published(run_id: str) -> None:
    path = run_dir(run_id) / MANIFEST
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["published"] = True
    manifest["published_at_ist"] = dt.datetime.now(IST).isoformat(
        timespec="seconds")
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


LOG_STREAM = sys.stdout      # remote-run-id moves this to stderr


def log(message: str) -> None:
    stamp = dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    line = f"{stamp} IST  {message}"
    print(line, file=LOG_STREAM, flush=True)
    try:
        cfg.LOGS.mkdir(parents=True, exist_ok=True)
        with open(cfg.LOGS / "publish.log", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


# ------------------------------------------------------------------ the CLI

def work_dir_for(run_id: str) -> Path:
    path = PUBLISH / run_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def log_site(store: PagesStore) -> dict:
    """What is in `site/`, which is exactly what a deploy would serve.

    Printed on every Pages publish, dry run or real, because on Pages the
    folder *is* the publish: there is no store to ask afterwards.
    """
    files = store.site_files()
    total = sum(f.stat().st_size for f in files)
    top: dict[str, list[int]] = {}
    for path in files:
        rel = path.relative_to(store.site).as_posix()
        head = rel.split("/", 1)[0]
        seen = top.setdefault(head, [0, 0])
        seen[0] += 1
        seen[1] += path.stat().st_size
    log(f"site/: {len(files)} files, {total} bytes "
        f"({total / 1e6:.2f} MB), {len(top)} top-level path(s)")
    for head in sorted(top):
        count, size = top[head]
        kind = "file" if (store.site / head).is_file() else "folder"
        log(f"site/{head}  ({kind}): {count} file(s), {size} bytes")
    return {"files": len(files), "bytes": total, "top_level": sorted(top)}


def chosen_store(run_id: str, bootstrap: bool, kind: str):
    """The store `store` in config/store.json names. SPEC 8.21."""
    if kind == "pages":
        return PagesStore(SITE_DIR, bootstrap=bootstrap)
    return BlobStore(work_dir_for(run_id))


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    dry_run = "--dry-run" in argv
    bootstrap = "--bootstrap" in argv

    if "remote-run-id" in argv:
        # SPEC 8.6 step 1. Prints the run id, or an empty line for a site
        # that has never published, and exits 1 on anything else. Standard
        # output carries the run id and nothing else, so the workflow can
        # read it straight; every log line goes to standard error.
        global LOG_STREAM
        LOG_STREAM = sys.stderr
        try:
            kind = store_kind()
            if kind == "pages":
                reader = PagesStore(SITE_DIR, bootstrap=bootstrap,
                                    clean=False)
            else:
                reader = BlobStore(PUBLISH)
            remote = read_published(reader)
        except PublishError as exc:
            log(f"FAILED reading what the site publishes: {exc}")
            return 1
        print(remote["run_id"] or "")
        log(remote["reason"])
        return 0

    try:
        kind = store_kind()
        log(f"store: {kind} (config/store.json)")
        if bootstrap:
            log("--bootstrap: a published index that cannot be read will be "
                "treated as a site that has never published. This is the "
                "only way to say that, and no schedule passes it")
        if dry_run:
            run_id, reason = newest_publishable()
            log(f"local: {reason}")
            if run_id is None:
                return 0
            if kind == "pages":
                # A dry run never deploys, so a missing index cannot cost
                # anything: bootstrap is forced rather than demanded.
                store = PagesStore(SITE_DIR, bootstrap=True)
                result = publish(store, run_id, None, mark=False)
                log("--dry-run: nothing was deployed and no artefact was "
                    "uploaded; site/ holds exactly what a deploy would serve")
                log_site(store)
            else:
                store = FakeStore()
                result = publish(store, run_id, work_dir_for(run_id),
                                 mark=False)
                log("--dry-run: nothing left this laptop; the uploads went "
                    "to an in-memory store")
                log(f"--dry-run: the exact bytes are in "
                    f"{work_dir_for(run_id)}")
        else:
            run_id, reason = newest_publishable()
            if run_id is None:
                log(f"nothing to publish: {reason}")
                return 0
            store = chosen_store(run_id, bootstrap, kind)
            result = publish(store, run_id)
            if kind == "pages":
                log_site(store)
        if not result["published"]:
            log(f"nothing published: {result['reason']}")
            return 0
        log(f"{result['run_id']}: published {result['files']} files, "
            f"{result['bytes'] / 1e6:.2f} MB, "
            f"{len(result['retention']['deleted'])} old blob(s) deleted")
        return 0
    except Exception as exc:                                # noqa: BLE001
        log(f"FAILED {type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
