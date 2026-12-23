"""SPEC 8.13: the publish rules, against a fake store. No network, no token.

Since 23 December 2026 this also holds `PagesStore` (SPEC 8.16 to 8.19),
which stages a deploy into a folder instead of uploading blobs. Its tests
answer the network from a dict and assert that no subprocess is started at
all, so the Blob uploader cannot be reached from any of them.

Everything here runs on a made-up run on a small grid, except the two tests
that read the real run on this laptop, which skip when `data/` is not there
(it is never committed, so they skip in CI).

The order tests are the point of the fake store: "the manifest is written
last" and "no deletion happens before that write" are claims about the order
of calls, not about their contents, so `FakeStore.calls` is what they check.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import numpy as np
import pytest

from pipeline import config as cfg
from pipeline import india_mask, publish, run_live
from pipeline.publish import (
    MANIFEST,
    MANIFEST_MAX_AGE,
    MEMBER_STEP,
    NOT_INDIA,
    RUN_FILE_MAX_AGE,
    FakeStore,
    PublishError,
    display_mm,
    member_codes,
    retention_plan,
    tile_id,
)
from pipeline.run_live import counts_from, dots_from

N_LAT, N_LON = 8, 7          # a small grid, so the tests are quick
N_DAYS = 5
LAT_MAX, LON_MIN = 24.0, 72.0
REAL_RUN = "20261112T00Z"


# ------------------------------------------------------------------ a made-up run

def small_grid(monkeypatch) -> np.ndarray:
    """Put a small grid and a small India mask in front of the real ones."""
    lats = tuple(LAT_MAX - cfg.GRID_STEP * i for i in range(N_LAT))
    lons = tuple(LON_MIN + cfg.GRID_STEP * j for j in range(N_LON))
    monkeypatch.setattr(cfg, "INDIA_LATS", lats)
    monkeypatch.setattr(cfg, "INDIA_LONS", lons)

    india = np.zeros((N_LAT, N_LON), dtype=bool)
    india[1:7, 1:6] = True                      # 30 India squares, not all
    monkeypatch.setattr(india_mask, "load", lambda: {"india": india})
    return india


def totals_for(india: np.ndarray, seed: int = 7) -> np.ndarray:
    """Member totals that land on exact multiples of MEMBER_STEP, as real
    ones do, and that straddle all three thresholds."""
    rng = np.random.default_rng(seed)
    codes = rng.integers(0, 1200, size=(N_DAYS, cfg.N_MEMBERS, *india.shape))
    totals = (codes * MEMBER_STEP).astype(np.float32)
    totals[:, :, ~india] = 0.0
    return totals


def write_run(root: Path, run_id: str, india: np.ndarray,
              totals: np.ndarray | None = None,
              published: bool = False, with_manifest: bool = True) -> Path:
    """A run directory shaped like the one SPEC 4.6 writes."""
    if totals is None:
        totals = totals_for(india)
    out = root / run_id
    out.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        out / "squares.npz",
        member_totals=totals,
        counts=counts_from(totals),
        dots=dots_from(totals),
        india=india,
        lat=np.asarray(cfg.INDIA_LATS, dtype=np.float64),
        lon=np.asarray(cfg.INDIA_LONS, dtype=np.float64),
    )
    # The real day records, from the code that writes them in a live run, so
    # the fixture carries real IST windows and real labels. They used to be
    # `{"lead_day": d, "label": "day d"}`, which was enough for publishing but
    # gave api/health nothing to derive a date from (SPEC 11.23).
    (out / "days.json").write_text(json.dumps(
        run_live.day_records(run_id[:8]), indent=2), encoding="utf-8")
    if with_manifest:
        (out / MANIFEST).write_text(json.dumps({
            "run_id": run_id,
            "model": "aifs-ens", "stream": "enfo", "param": "tp",
            "steps": list(cfg.STEPS), "members": cfg.N_MEMBERS,
            "run_time_utc": "2026-11-12T00:00:00+00:00",
            "run_time_ist": "2026-11-12T05:30:00+05:30",
            "publish_time_ist": "2026-11-12T12:36:12+05:30",
            "india": {"india_squares": int(india.sum())},
            "published": published,
        }, indent=2), encoding="utf-8")
    return out


@pytest.fixture()
def run_root(tmp_path, monkeypatch):
    """A fake data/live, with publish.py pointed at it."""
    live = tmp_path / "live"
    live.mkdir()
    monkeypatch.setattr(publish, "LIVE", live)
    monkeypatch.setattr(publish, "run_dir", lambda run_id: live / run_id)
    return live


@pytest.fixture()
def india(monkeypatch):
    return small_grid(monkeypatch)


def seed_store(store: FakeStore, run_id: str, runs: list[str] | None = None,
               manifest: dict | None = None, markers: bool = True,
               marked: list[str] | None = None) -> FakeStore:
    """A store that already publishes `run_id`, with blobs for `runs`.

    `markers=False` seeds the store the old code left behind: a manifest and
    no marker at all, which is the legacy state of SPEC 8.6.
    """
    for old in runs if runs is not None else [run_id]:
        for name in ("days.json", "grid.json"):
            store.data[f"runs/{old}/{name}"] = f"{old} {name}".encode()
    body = manifest if manifest is not None else {"run_id": run_id}
    store.data[MANIFEST] = json.dumps(body).encode()
    if markers:
        for marked_run in marked if marked is not None else [run_id]:
            store.data[publish.marker_name(marked_run)] = json.dumps(
                {"run_id": marked_run}).encode()
    store.calls.clear()
    return store


def puts(store: FakeStore) -> list[str]:
    return [p for kind, p in ((c[0], c[1]) for c in store.calls)
            if kind == "put"]


def published_tiles(store: FakeStore, run_id: str) -> list[dict]:
    records = []
    for pathname, data in store.data.items():
        if pathname.startswith(f"runs/{run_id}/tiles/"):
            records.extend(json.loads(data.decode())["squares"])
    return records


# ------------------------------------------------------------------ order

def test_the_manifest_is_written_after_every_run_file(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    result = publish.publish(store, "20261112T00Z", mark=False)

    assert result["published"] is True
    written = puts(store)
    assert written.count(MANIFEST) == 1

    manifest = json.loads(store.data[MANIFEST].decode())
    order = {pathname: i for i, pathname in enumerate(written)}
    for pathname in manifest["files"]:
        assert order[pathname] < order[MANIFEST], pathname
    # The immutable copy carries the same bytes and goes up first, so the
    # manifest's bytes are on a never-overwritten pathname before the
    # mutable one moves (SPEC 8.5).
    copy = "runs/20261112T00Z/manifest.json"
    assert order[copy] < order[MANIFEST]
    assert store.data[copy] == store.data[MANIFEST]


def test_the_marker_is_the_very_last_write(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    result = publish.publish(store, "20261112T00Z", mark=False)

    written = puts(store)
    marker = publish.marker_name("20261112T00Z")
    assert written[-1] == marker
    assert result["marker"] == marker
    assert written.index(MANIFEST) < written.index(marker)

    # It is written after the read-back, so a publish that cannot be read
    # back leaves no marker and is retried rather than remembered as done.
    kinds = [c[0] for c in store.calls]
    assert kinds.index("fetch") < len(kinds) - 1
    assert store.calls[-1] == ("put", marker)

    body = json.loads(store.data[marker].decode())
    assert body["run_id"] == "20261112T00Z"
    assert body["manifest_sha256"] == hashlib.sha256(
        store.data[MANIFEST]).hexdigest()
    assert body["manifest_etag"] == store.etag_of(store.data[MANIFEST])
    assert store.meta[marker]["max_age"] == RUN_FILE_MAX_AGE


def test_no_deletion_happens_before_the_manifest_write(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    old = [f"202610{day:02d}T00Z" for day in range(1, 11)]
    store = seed_store(FakeStore(), "20261111T00Z", runs=[*old, "20261111T00Z"])

    publish.publish(store, "20261112T00Z", mark=False)

    kinds = [c[0] for c in store.calls]
    manifest_at = store.calls.index(("put", MANIFEST))
    assert "delete" in kinds, "this run should have deleted something"
    assert kinds.index("delete") > manifest_at


# ------------------------------------------------------------------ which run

def test_an_older_local_run_never_replaces_a_newer_published_one(run_root,
                                                                 india):
    write_run(run_root, "20261110T00Z", india)
    store = seed_store(FakeStore(), "20261112T00Z")

    result = publish.publish(store, "20261110T00Z", mark=False)

    assert result["published"] is False
    assert "older" in result["reason"]
    assert puts(store) == []


def test_the_same_run_is_never_republished(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    store = seed_store(FakeStore(), "20261112T00Z")

    result = publish.publish(store, "20261112T00Z", mark=False)

    assert result["published"] is False
    assert "already published" in result["reason"]
    assert puts(store) == []


def test_a_run_with_no_manifest_is_not_publishable(run_root, india):
    write_run(run_root, "20261112T00Z", india, with_manifest=False)
    run_id, reason = publish.newest_publishable()
    assert run_id is None
    assert "did not finish its checks" in reason


def test_a_run_already_marked_published_is_not_publishable(run_root, india):
    write_run(run_root, "20261112T00Z", india, published=True)
    run_id, reason = publish.newest_publishable()
    assert run_id is None
    assert "is published" in reason


def test_the_newest_run_is_the_one_chosen(run_root, india):
    write_run(run_root, "20261110T00Z", india)
    write_run(run_root, "20261112T00Z", india)
    run_id, _ = publish.newest_publishable()
    assert run_id == "20261112T00Z"


def test_an_empty_store_publishes_the_first_run(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()

    remote = publish.read_published(store)
    assert remote["run_id"] is None
    assert remote["source"] == "empty"
    assert "nothing is published yet" in remote["reason"]

    assert publish.publish(store, "20261112T00Z", mark=False)["published"]


# ------------------------------------------- what is published, from list only

def test_the_published_run_comes_from_the_marker_without_any_fetch():
    store = seed_store(FakeStore(), "20261112T00Z")

    remote = publish.read_published(store)

    assert remote["run_id"] == "20261112T00Z"
    assert remote["source"] == "marker"
    assert remote["legacy"] is False
    # The whole point: no public URL was read, so nothing a CDN holds can
    # change this answer (SPEC 8.6).
    assert [c for c in store.calls if c[0] == "fetch"] == []


def test_the_newest_marker_wins_when_there_are_several():
    runs = ["20261105T00Z", "20261112T00Z", "20261031T00Z"]
    store = seed_store(FakeStore(), "20261112T00Z", runs=runs, marked=runs)

    assert publish.read_published(store)["run_id"] == "20261112T00Z"


def test_a_stale_public_manifest_cannot_change_the_published_run(run_root,
                                                                india):
    """The edge is serving yesterday's manifest. The marker still rules."""
    store = seed_store(FakeStore(), "20261112T00Z",
                       runs=["20261111T00Z", "20261112T00Z"],
                       marked=["20261111T00Z", "20261112T00Z"])
    store.stale[MANIFEST] = json.dumps({"run_id": "20261111T00Z"}).encode()

    assert publish.read_published(store)["run_id"] == "20261112T00Z"

    # And the same run is therefore not republished, which is what a stale
    # body would otherwise have caused.
    write_run(run_root, "20261112T00Z", india)
    result = publish.publish(store, "20261112T00Z", mark=False)
    assert result["published"] is False
    assert "already published" in result["reason"]


def test_a_stray_file_under_published_is_left_alone():
    store = seed_store(FakeStore(), "20261112T00Z")
    store.data["published/README.txt"] = b"notes by hand"
    store.data["published/old/20261101T00Z.json"] = b"{}"

    remote = publish.read_published(store)

    assert remote["run_id"] == "20261112T00Z"
    assert remote["strays"] == ["published/README.txt",
                               "published/old/20261101T00Z.json"]
    assert [c for c in store.calls if c[0] == "delete"] == []


# ------------------------------------------------------------------ a broken store

def test_a_failed_list_is_a_failure_and_not_an_empty_store(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore(list_error="403 from the store")

    with pytest.raises(PublishError, match="list failed"):
        publish.read_published(store)
    with pytest.raises(PublishError):
        publish.publish(store, "20261112T00Z", mark=False)
    assert puts(store) == []


@pytest.mark.parametrize("status", [404, 500])
def test_a_manifest_that_cannot_be_fetched_is_a_failure(status):
    """Only reachable on the legacy path, which is the one that fetches."""
    store = seed_store(FakeStore(), "20261112T00Z", markers=False)
    store.fetch_status[MANIFEST] = status

    with pytest.raises(PublishError, match=str(status)):
        publish.read_published(store)


@pytest.mark.parametrize("body, complaint", [
    (b"not json at all", "not valid JSON"),
    (b"[1, 2, 3]", "not an object"),
    (b'{"run": "20261112T00Z"}', "no run_id"),
    (b'{"run_id": ""}', "no run_id"),
    (b'{"run_id": "yesterday"}', "not a run id"),
    (b'{"run_id": "20261112T00"}', "not a run id"),
])
def test_a_manifest_that_cannot_be_trusted_is_a_failure(body, complaint):
    store = FakeStore()
    store.data[MANIFEST] = body

    with pytest.raises(PublishError, match=complaint):
        publish.read_published(store)


# ------------------------------------------- a store published before markers

def test_a_store_with_no_marker_is_adopted_and_not_republished(run_root,
                                                               india):
    """SPEC 8.6: the real store on 12 November 2026, before this change."""
    write_run(run_root, "20261112T00Z", india)
    store = seed_store(FakeStore(), "20261112T00Z", markers=False)
    before = dict(store.data)

    remote = publish.read_published(store)
    assert remote["run_id"] == "20261112T00Z"
    assert remote["source"] == "manifest"
    assert remote["legacy"] is True

    result = publish.publish(store, "20261112T00Z", mark=False)

    assert result["published"] is False
    assert "already published" in result["reason"]
    marker = publish.marker_name("20261112T00Z")
    assert puts(store) == [marker], "the marker is the only write"
    assert [c for c in store.calls if c[0] == "delete"] == []
    for pathname, data in before.items():
        assert store.data[pathname] == data, f"{pathname} was changed"

    body = json.loads(store.data[marker].decode())
    assert body["adopted_from"] == MANIFEST
    assert body["published_at_ist"] is None
    assert body["manifest_sha256"] == hashlib.sha256(
        store.data[MANIFEST]).hexdigest()

    # Once adopted, selection never looks at the manifest body again.
    store.calls.clear()
    again = publish.read_published(store)
    assert again["source"] == "marker"
    assert [c for c in store.calls if c[0] == "fetch"] == []


def test_adoption_does_not_stop_a_newer_run_being_published(run_root, india):
    write_run(run_root, "20261113T00Z", india)
    store = seed_store(FakeStore(), "20261112T00Z", markers=False)

    result = publish.publish(store, "20261113T00Z", mark=False)

    assert result["published"] is True
    assert publish.marker_name("20261112T00Z") in store.data
    assert publish.marker_name("20261113T00Z") in store.data
    assert [c for c in store.calls if c[0] == "delete"] == []
    assert store.data["runs/20261112T00Z/days.json"] == b"20261112T00Z days.json"
    assert publish.read_published(store)["run_id"] == "20261113T00Z"


# ------------------------------------------------------------------ read-back

def test_the_read_back_notices_a_difference(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    publish.publish(store, "20261112T00Z", mark=False)

    uploads, _ = publish.build_payload("20261112T00Z")
    urls = {u.pathname: store.url_for(u.pathname) for u in uploads}
    tampered = uploads[0]
    store.data[tampered.pathname] = store.data[tampered.pathname] + b" "

    with pytest.raises(PublishError, match="read back different"):
        publish.read_back(store, uploads, urls)


def test_the_read_back_refuses_to_judge_the_mutable_manifest(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    uploads, core = publish.build_payload("20261112T00Z")
    manifest = publish.manifest_upload(core, uploads, {"deleted": []}, None)
    store = FakeStore()

    with pytest.raises(PublishError, match="cannot be byte-verified"):
        publish.read_back(store, [manifest], {MANIFEST: store.url_for(MANIFEST)})


def test_a_stale_edge_does_not_fail_a_correct_publish(run_root, india):
    """The edge still serves yesterday's manifest. Documented: up to 60 s."""
    write_run(run_root, "20261112T00Z", india)
    store = seed_store(FakeStore(), "20261111T00Z",
                       runs=["20261111T00Z"], marked=["20261111T00Z"])
    store.stale[MANIFEST] = json.dumps({"run_id": "20261111T00Z"}).encode()

    result = publish.publish(store, "20261112T00Z", mark=False)

    assert result["published"] is True
    assert result["manifest"]["edge_stale"] is True
    assert result["manifest"]["etags_agree"] is True
    assert publish.marker_name("20261112T00Z") in store.data
    # The bytes really are in the store, whatever the edge is saying.
    assert json.loads(store.data[MANIFEST].decode())["run_id"] == "20261112T00Z"
    assert publish.read_published(store)["run_id"] == "20261112T00Z"


def test_a_manifest_overwritten_by_someone_else_is_a_failure(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    uploads, core = publish.build_payload("20261112T00Z")
    manifest = publish.manifest_upload(core, uploads, {"deleted": []}, None)
    store = FakeStore()
    result = store.put_many([manifest])[0]
    store.stale_etag[MANIFEST] = "something-else-entirely"

    with pytest.raises(PublishError, match="another publish overwrote it"):
        publish.verify_manifest(store, manifest, result)


@pytest.mark.parametrize("put_etag, list_etag, agree", [
    ("abc123", "abc123", True),
    ('"abc123"', "abc123", True),            # quoted one side only
    ("abc123", '"abc123"', True),
    ('W/"abc123"', '"abc123"', True),        # a weak ETag
    (' "abc123" ', "abc123", True),
    ("abc123", "def456", False),
    ('"abc123"', '"def456"', False),
])
def test_etags_are_compared_without_caring_about_quoting(put_etag, list_etag,
                                                         agree):
    assert (publish.etag_key(put_etag) == publish.etag_key(list_etag)) is agree


def test_a_quoted_etag_from_one_call_and_a_bare_one_from_the_other_agree(
        run_root, india):
    """The SDK copies both out of the same API field, but a publish must not
    go red if one of them ever arrives quoted."""
    write_run(run_root, "20261112T00Z", india)
    uploads, core = publish.build_payload("20261112T00Z")
    manifest = publish.manifest_upload(core, uploads, {"deleted": []}, None)
    store = FakeStore()
    result = store.put_many([manifest])[0]
    bare = result["etag"]
    store.stale_etag[MANIFEST] = f'"{bare}"'       # list answers quoted

    check = publish.verify_manifest(store, manifest, result)

    assert check["etags_agree"] is True
    assert check["edge_stale"] is False


def test_a_store_that_returns_no_etag_cannot_confirm_the_manifest(run_root,
                                                                 india):
    write_run(run_root, "20261112T00Z", india)
    uploads, core = publish.build_payload("20261112T00Z")
    manifest = publish.manifest_upload(core, uploads, {"deleted": []}, None)
    store = FakeStore()
    store.put_many([manifest])

    with pytest.raises(PublishError, match="no ETag"):
        publish.verify_manifest(store, manifest, {"etag": None})


# ------------------------------------------------------------------ retention

def listing_for(runs: list[str], extra: list[str] | None = None) -> list[dict]:
    blobs = [{"pathname": f"runs/{run}/days.json", "size": 10, "url": ""}
             for run in runs]
    blobs += [{"pathname": p, "size": 10, "url": ""} for p in extra or []]
    return blobs


def test_retention_keeps_the_newest_eight_including_this_run():
    old = [f"202611{day:02d}T00Z" for day in range(1, 12)]     # 01 to 11
    plan = retention_plan(listing_for(old), "20261112T00Z")

    assert plan["kept"][0] == "20261112T00Z"
    assert len(plan["kept"]) == 8
    assert plan["deleted_runs"] == ["20261104T00Z", "20261103T00Z",
                                    "20261102T00Z", "20261101T00Z"]
    assert all(d["run_id"] in plan["deleted_runs"] for d in plan["deleted"])


def test_retention_never_deletes_the_run_the_manifest_points_at():
    # The current run is the ninth newest, which should not happen, and must
    # still survive (SPEC 8.7 rule 2).
    runs = [f"202611{day:02d}T00Z" for day in range(4, 13)]    # 04 to 12
    current = "20261104T00Z"
    plan = retention_plan(listing_for(runs), current)

    assert current in plan["kept"]
    assert current not in plan["deleted_runs"]
    assert all(d["run_id"] != current for d in plan["deleted"])
    assert len(plan["kept"]) == 8


def test_retention_leaves_prefixes_that_are_not_run_ids():
    plan = retention_plan(
        listing_for(["20261101T00Z"],
                    extra=["runs/scratch/notes.txt", "runs/old backup/x.json"]),
        "20261112T00Z")

    assert plan["left_alone"] == ["old backup", "scratch"]
    assert all("scratch" not in d["pathname"] for d in plan["deleted"])
    assert all("backup" not in d["pathname"] for d in plan["deleted"])


def test_retention_deletes_nothing_when_there_are_few_runs():
    plan = retention_plan(listing_for(["20261110T00Z", "20261111T00Z"]),
                          "20261112T00Z")
    assert plan["deleted"] == []
    assert plan["deleted_runs"] == []


def test_retention_takes_a_dropped_runs_marker_with_it():
    old = [f"202611{day:02d}T00Z" for day in range(1, 12)]     # 01 to 11
    listing = listing_for(
        old, extra=[publish.marker_name(run) for run in old])

    plan = retention_plan(listing, "20261112T00Z")

    dropped = set(plan["deleted_runs"])
    assert dropped == {"20261104T00Z", "20261103T00Z",
                       "20261102T00Z", "20261101T00Z"}
    deleted = {d["pathname"] for d in plan["deleted"]}
    for run in dropped:
        assert publish.marker_name(run) in deleted
        assert f"runs/{run}/days.json" in deleted
    for run in plan["kept"]:
        assert publish.marker_name(run) not in deleted
    # The marker of the run being published does not exist yet, so retention
    # cannot name it, let alone delete it.
    assert publish.marker_name("20261112T00Z") not in deleted
    for entry in plan["deleted"]:
        assert entry["run_id"] in dropped


def test_retention_never_deletes_the_current_runs_marker():
    runs = [f"202611{day:02d}T00Z" for day in range(4, 13)]    # 04 to 12
    current = "20261104T00Z"                                   # the ninth
    listing = listing_for(
        runs, extra=[publish.marker_name(run) for run in runs])

    plan = retention_plan(listing, current)

    deleted = {d["pathname"] for d in plan["deleted"]}
    assert publish.marker_name(current) not in deleted
    assert f"runs/{current}/days.json" not in deleted


# ------------------------------------------------------------------ the bytes

def test_every_sha256_in_the_manifest_matches_the_bytes(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    publish.publish(store, "20261112T00Z", mark=False)

    manifest = json.loads(store.data[MANIFEST].decode())
    assert manifest["files"]
    for pathname, record in manifest["files"].items():
        data = store.data[pathname]
        assert record["bytes"] == len(data)
        assert record["sha256"] == hashlib.sha256(data).hexdigest()
    assert manifest["bytes_total"] == sum(
        len(store.data[p]) for p in manifest["files"])


def test_the_cache_ages_are_sixty_seconds_and_one_month(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    publish.publish(store, "20261112T00Z", mark=False)

    assert store.meta[MANIFEST]["max_age"] == MANIFEST_MAX_AGE == 60
    for pathname, meta in store.meta.items():
        if pathname == MANIFEST:
            continue
        assert meta["max_age"] == RUN_FILE_MAX_AGE == 2_592_000


def test_the_content_types_are_set(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    publish.publish(store, "20261112T00Z", mark=False)

    for pathname, meta in store.meta.items():
        expected = ("application/json" if pathname.endswith(".json")
                    else "application/octet-stream")
        assert meta["content_type"] == expected, pathname


def test_the_india_mask_is_published_as_bytes(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    publish.publish(store, "20261112T00Z", mark=False)

    data = store.data["runs/20261112T00Z/india.u8"]
    grid = np.frombuffer(data, dtype=np.uint8).reshape(india.shape)
    assert np.array_equal(grid.astype(bool), india)


# ------------------------------------------------------------------ the tiles

def test_every_india_square_is_in_exactly_one_tile(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    publish.publish(store, "20261112T00Z", mark=False)

    squares = published_tiles(store, "20261112T00Z")
    keys = [(r["lat"], r["lon"]) for r in squares]
    assert len(keys) == len(set(keys)) == int(india.sum())

    expected = {(round(cfg.INDIA_LATS[i], 2), round(cfg.INDIA_LONS[j], 2))
                for i in range(N_LAT) for j in range(N_LON) if india[i, j]}
    assert set(keys) == expected


def test_a_square_is_in_the_tile_the_formula_names(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    publish.publish(store, "20261112T00Z", mark=False)

    for pathname, data in store.data.items():
        if "/tiles/" not in pathname:
            continue
        tile = json.loads(data.decode())
        name = Path(pathname).stem
        assert tile["tile"] == name
        for record in tile["squares"]:
            # longhand, with no help from publish.py
            lat_south = int(record["lat"] // 4 * 4)
            lon_west = int(record["lon"] // 4 * 4)
            assert name == f"{lat_south}N_{lon_west}E"
            assert tile["lat_south"] == lat_south
            assert tile["lon_west"] == lon_west


def test_tile_id_naming_including_the_southern_and_western_cases():
    assert tile_id(20.25, 72.75) == "20N_72E"
    assert tile_id(23.75, 75.75) == "20N_72E"
    assert tile_id(24.00, 76.00) == "24N_76E"
    assert tile_id(6.00, 68.00) == "4N_68E"
    assert tile_id(-1.5, -2.5) == "4S_4W"


def test_the_four_identities_hold_in_the_published_tiles(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    publish.publish(store, "20261112T00Z", mark=False)

    for record in published_tiles(store, "20261112T00Z"):
        for counts, dots in zip(record["c"], record["d"]):
            assert sum(dots) == 51
            assert counts[0] == dots[1] + dots[2] + dots[3]
            assert counts[1] == dots[2] + dots[3]
            assert counts[2] == dots[3]


def test_the_member_integers_rebuild_the_counts_and_the_dots(run_root, india):
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    publish.publish(store, "20261112T00Z", mark=False)

    for record in published_tiles(store, "20261112T00Z"):
        for counts, dots, codes in zip(record["c"], record["d"], record["m"]):
            assert len(codes) == 51
            totals = [code * MEMBER_STEP for code in codes]
            assert [sum(1 for t in totals if t >= T) for T in (1.0, 10.0, 50.0)] \
                == counts
            assert [
                sum(1 for t in totals if t < 1.0),
                sum(1 for t in totals if 1.0 <= t < 10.0),
                sum(1 for t in totals if 10.0 <= t < 50.0),
                sum(1 for t in totals if t >= 50.0),
            ] == dots


def test_the_member_totals_survive_the_round_trip_exactly(run_root, india):
    totals = totals_for(india, seed=11)
    write_run(run_root, "20261112T00Z", india, totals=totals)
    store = FakeStore()
    publish.publish(store, "20261112T00Z", mark=False)

    codes = member_codes(totals)
    back = (codes.astype(np.float64) * MEMBER_STEP).astype(np.float32)
    assert np.array_equal(back, totals)


# ------------------------------------------------------------------ the integers

def test_member_codes_round_down():
    values = np.array([[[[0.0, 0.9375, 1.0, 9.9375, 10.0, 49.9375, 50.0]]]],
                      dtype=np.float32)
    codes = member_codes(values)
    assert list(codes.ravel()) == [0, 15, 16, 159, 160, 799, 800]
    assert list(display_mm(codes).ravel()) == [0, 0, 1, 9, 10, 49, 50]


def test_rounding_down_never_promotes_a_member_over_a_threshold():
    # Values that are NOT multiples of the step, to show the direction.
    values = np.array([[[[9.99, 0.99, 49.999, 10.001]]]], dtype=np.float32)
    shown = display_mm(member_codes(values))
    assert list(shown.ravel()) == [9, 0, 49, 10]


def test_every_whole_millimetre_agrees_with_every_threshold():
    codes = np.arange(0, 1601, dtype=np.uint16).reshape(1, 1, 1, -1)
    totals = codes.astype(np.float64) * MEMBER_STEP
    shown = display_mm(codes)
    for threshold in (1.0, 10.0, 50.0):
        assert np.array_equal(shown >= threshold, totals >= threshold)


def test_a_negative_member_total_fails_the_publish():
    values = np.array([[[[-0.125, 1.0]]]], dtype=np.float32)
    with pytest.raises(PublishError, match="negative"):
        member_codes(values)


def test_a_member_total_too_big_for_sixteen_bits_fails_the_publish():
    values = np.array([[[[4096.0]]]], dtype=np.float32)
    with pytest.raises(PublishError, match="16 bits"):
        member_codes(values)


def test_integers_that_disagree_with_the_counts_fail_the_publish(india):
    totals = totals_for(india)
    counts = counts_from(totals)
    dots = dots_from(totals)
    codes = member_codes(totals)
    publish.check_codes(codes, counts, dots)          # the honest case

    broken = counts.copy()
    broken[1, 0, 1, 1] = (broken[1, 0, 1, 1] + 1) % 52
    with pytest.raises(PublishError, match="rebuild the counts"):
        publish.check_codes(codes, broken, dots)

    broken_dots = dots.copy()
    broken_dots[0, 0, 1, 1] = (broken_dots[0, 0, 1, 1] + 1) % 52
    with pytest.raises(PublishError, match="rebuild the dots"):
        publish.check_codes(codes, counts, broken_dots)


def test_a_tile_record_whose_counts_and_dots_disagree_fails():
    record = {"lat": 20.25, "lon": 72.75,
              "c": [[2, 1, 0]], "d": [[49, 1, 1, 0]],
              "m": [[0] * 51]}
    with pytest.raises(PublishError):
        publish.check_record(record)


# ------------------------------------------------------------------ the local state

def test_a_dry_run_does_not_mark_the_local_run_published(run_root, india):
    out = write_run(run_root, "20261112T00Z", india)
    publish.publish(FakeStore(), "20261112T00Z", mark=False)
    assert json.loads((out / MANIFEST).read_text())["published"] is False


def test_a_real_publish_marks_the_local_run_published(run_root, india):
    out = write_run(run_root, "20261112T00Z", india)
    publish.publish(FakeStore(), "20261112T00Z", mark=True)
    manifest = json.loads((out / MANIFEST).read_text())
    assert manifest["published"] is True
    assert "published_at_ist" in manifest
    assert publish.newest_publishable()[0] is None


def test_the_payload_is_written_where_it_can_be_compared(run_root, india,
                                                         tmp_path):
    write_run(run_root, "20261112T00Z", india)
    work = tmp_path / "publish" / "20261112T00Z"
    store = FakeStore()
    publish.publish(store, "20261112T00Z", work_dir=work, mark=False)

    for pathname, data in store.data.items():
        assert (work / pathname).read_bytes() == data


# ------------------------------------------------------------------ the real run

real = pytest.mark.skipif(
    not (cfg.DATA / "live" / REAL_RUN / "squares.npz").exists(),
    reason="data/ is never committed, so the real run is not always here")


@real
def test_the_real_runs_display_agrees_with_its_counts_and_dots():
    """SPEC 8.4, on every member of every India square of a real run."""
    with np.load(cfg.DATA / "live" / REAL_RUN / "squares.npz") as f:
        totals = f["member_totals"]
        counts = f["counts"]
        dots = f["dots"]
        mask = f["india"]

    codes = member_codes(totals)
    publish.check_codes(codes, counts, dots)

    shown = display_mm(codes)[:, :, mask]
    true = totals[:, :, mask]
    for threshold in (1.0, 10.0, 50.0):
        assert np.array_equal(shown >= threshold, true >= threshold)
    assert int(shown.max()) == int(np.floor(true.max()))


@real
def test_the_real_run_has_no_negative_member_total():
    with np.load(cfg.DATA / "live" / REAL_RUN / "squares.npz") as f:
        totals = f["member_totals"]
    assert float(totals.min()) == 0.0


# ------------------------------------------------- the counts bundle, SPEC 8.15

def bundle_of(store: FakeStore, run_id: str) -> bytes:
    return store.data[f"runs/{run_id}/{publish.COUNTS_BUNDLE}"]


def test_the_fifteen_counts_files_are_one_file_now(run_root, india):
    """SPEC 8.15: one counts.u8, and no counts/ pathname at all."""
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    publish.publish(store, "20261112T00Z", mark=False)

    bundle = f"runs/20261112T00Z/{publish.COUNTS_BUNDLE}"
    assert bundle in store.data
    assert [p for p in store.data if "/counts/" in p] == []
    manifest = json.loads(store.data[MANIFEST].decode())
    assert manifest["paths"]["counts_bundle"] == bundle
    assert "counts" not in manifest["paths"]
    # Five files and a tile each, not nineteen and a tile each: the run has
    # run.json, grid.json, days.json, india.u8 and counts.u8, where it used
    # to have those four and fifteen counts files.
    run_files = [p for p in manifest["files"]
                 if p.startswith("runs/20261112T00Z/")]
    assert len(run_files) == 5 + len(manifest["tiles"])
    assert sorted(p.rsplit("/", 1)[1] for p in run_files
                  if "/tiles/" not in p) == [
        "counts.u8", "days.json", "grid.json", "india.u8", "run.json"]


def test_the_counts_bundle_is_one_byte_a_square_with_255_outside_india(
        run_root, india):
    """SPEC 8.15 and 8.4, on every one of the fifteen maps in the bundle."""
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    publish.publish(store, "20261112T00Z", mark=False)

    with np.load(run_root / "20261112T00Z" / "squares.npz") as f:
        counts = f["counts"]

    data = bundle_of(store, "20261112T00Z")
    layout = json.loads(store.data[MANIFEST].decode())["counts_bundle"]
    per = layout["map_bytes"]
    assert per == india.size
    assert len(data) == layout["bytes"] == 15 * per

    seen = 0
    for k, threshold in enumerate((1.0, 10.0, 50.0)):
        for day in range(N_DAYS):
            at = publish.bundle_offset(k, day + 1, N_DAYS, per)
            one = data[at:at + per]
            assert len(one) == per
            grid = np.frombuffer(one, dtype=np.uint8).reshape(india.shape)
            assert np.array_equal(grid[~india],
                                  np.full((~india).sum(), NOT_INDIA, np.uint8))
            assert np.array_equal(grid[india], counts[k, day][india])
            assert grid[india].max() <= cfg.N_MEMBERS
            seen += 1
    assert seen == 15


def test_the_manifest_states_the_bundle_layout(run_root, india):
    """A reader never has to guess which map a byte belongs to (SPEC 8.15)."""
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    publish.publish(store, "20261112T00Z", mark=False)

    layout = json.loads(store.data[MANIFEST].decode())["counts_bundle"]
    assert layout["file"] == publish.COUNTS_BUNDLE == "counts.u8"
    assert layout["maps"] == 15
    assert layout["map_bytes"] == india.size
    assert layout["bytes"] == 15 * india.size
    assert layout["n_days"] == N_DAYS
    assert layout["thresholds_mm"] == [1.0, 10.0, 50.0]
    assert layout["not_india"] == NOT_INDIA == 255
    assert "threshold first, then lead day" in layout["rule"]
    # The order is the thing the page slices by, so it is stated in full.
    assert layout["order"] == [
        f"ge{t:g}mm_day{d}.u8"
        for t in (1.0, 10.0, 50.0) for d in range(1, N_DAYS + 1)]


def test_the_bundle_order_is_threshold_then_day(run_root, india):
    """The first five maps are 1 mm, the next five 10 mm, the last five 50."""
    write_run(run_root, "20261112T00Z", india)
    store = FakeStore()
    publish.publish(store, "20261112T00Z", mark=False)

    with np.load(run_root / "20261112T00Z" / "squares.npz") as f:
        counts = f["counts"]
    data = bundle_of(store, "20261112T00Z")
    per = india.size

    for at in range(15):
        k, day = divmod(at, N_DAYS)
        grid = np.frombuffer(data[at * per:(at + 1) * per],
                             dtype=np.uint8).reshape(india.shape)
        assert np.array_equal(grid[india], counts[k, day][india]), at
    # And the counts are monotone across the thresholds, map by map, which is
    # what makes "threshold first" a readable order rather than an arbitrary
    # one (SPEC 4.2).
    for day in range(N_DAYS):
        maps = [np.frombuffer(data[(k * N_DAYS + day) * per:
                                   (k * N_DAYS + day + 1) * per],
                              dtype=np.uint8).reshape(india.shape)[india]
                for k in range(3)]
        assert (maps[0] >= maps[1]).all() and (maps[1] >= maps[2]).all()


@pytest.mark.parametrize("k, day", [(-1, 1), (3, 1), (0, 0), (0, 6)])
def test_the_bundle_offset_refuses_a_map_that_is_not_there(k, day):
    with pytest.raises(PublishError):
        publish.bundle_offset(k, day, N_DAYS, 15609)


def test_the_bundle_is_the_fifteen_maps_joined_and_nothing_else(india):
    """Built here from the same two functions, outside publish()."""
    totals = totals_for(india)
    counts = counts_from(totals)
    data, layout = publish.counts_bundle(counts, india)

    joined = b"".join(
        publish.counts_bytes(counts[k, day], india)
        for k in range(3) for day in range(N_DAYS))
    assert data == joined
    assert layout["bytes"] == len(joined)


# ------------------------------------------------- GitHub Pages, SPEC 8.16-8.19

PAGES_BASE = "https://example.github.io/Precipitation-Forecast-App"


class FakeSite:
    """GitHub Pages, answered from a dict. No network anywhere in these tests.

    `broken` is the pathnames that answer 404 however often they are asked,
    which is how "an old run cannot be fetched whole" is reproduced.
    """

    def __init__(self, files: dict | None = None, broken=()) -> None:
        self.files = dict(files or {})
        self.broken = set(broken)
        self.asked: list[str] = []

    def serve(self, url: str) -> bytes:
        self.asked.append(url)
        pathname = url.split("?", 1)[0]
        assert pathname.startswith(PAGES_BASE + "/"), url
        pathname = pathname[len(PAGES_BASE) + 1:]
        if pathname in self.broken or pathname not in self.files:
            raise PublishError(f"{url} returned 404")
        return self.files[pathname]


def run_entry(run_id: str, names=("run.json", "grid.json", "days.json")):
    """One run as the published index records it, and its bytes."""
    files = [f"runs/{run_id}/{name}" for name in names]
    marker = publish.marker_name(run_id)
    bytes_of = {p: f"{p} of {run_id}".encode() for p in [*files, marker]}
    entry = {
        "run_id": run_id,
        "marker": marker,
        "files": files,
        "file_bytes": {p: len(b) for p, b in bytes_of.items()},
        "published_at_ist": "2026-12-20T13:00:00+05:30",
    }
    return entry, bytes_of


def site_with(run_ids: list[str], broken=()) -> FakeSite:
    """A live site publishing `run_ids`, index and all."""
    entries, files = [], {}
    for run_id in run_ids:
        entry, bytes_of = run_entry(run_id)
        entries.append(entry)
        files.update(bytes_of)
    entries.sort(key=lambda e: e["run_id"], reverse=True)
    index = {
        "schema": "precipitation-forecast/published-index/1",
        "current": entries[0]["run_id"] if entries else None,
        "keep_runs": publish.KEEP_RUNS_PAGES,
        "runs": entries,
    }
    files[publish.INDEX] = json.dumps(index).encode()
    files[MANIFEST] = json.dumps(
        {"run_id": index["current"]}).encode()
    return FakeSite(files, broken=broken)


def pages_store(tmp_path, monkeypatch, site: FakeSite | None = None,
                bootstrap: bool = False) -> publish.PagesStore:
    """A PagesStore whose only network is a dict, and which never sleeps."""
    monkeypatch.setattr(publish.time, "sleep", lambda _s: None)
    # Nothing here may reach the Blob uploader. A subprocess is the only way
    # it could, so make one fail the test rather than merely be unexpected.
    def no_subprocess(*args, **kwargs):              # noqa: ANN002, ANN003
        raise AssertionError(f"a subprocess was started: {args!r}")
    monkeypatch.setattr(publish.subprocess, "run", no_subprocess)

    store = publish.PagesStore(tmp_path / "site", PAGES_BASE,
                               bootstrap=bootstrap)
    store.source = site if site is not None else FakeSite()
    monkeypatch.setattr(store, "_http", store.source.serve)
    return store


def staged(store: publish.PagesStore) -> dict[str, bytes]:
    return {p.relative_to(store.site).as_posix(): p.read_bytes()
            for p in store.site_files()}


def test_pages_put_many_writes_files_and_touches_no_network(tmp_path,
                                                            monkeypatch):
    """SPEC 8.16: publishing on Pages is staging. There is nothing to upload."""
    store = pages_store(tmp_path, monkeypatch)
    uploads = [
        publish.Upload("manifest.json", b'{"run_id":"x"}', "application/json",
                       MANIFEST_MAX_AGE),
        publish.Upload("runs/x/counts.u8", bytes(range(256)),
                       "application/octet-stream", RUN_FILE_MAX_AGE),
    ]
    results = store.put_many(uploads)

    on_disk = staged(store)
    assert on_disk == {u.pathname: u.data for u in uploads}
    assert store.source.asked == [], "put_many made a request"
    for upload, row in zip(uploads, results):
        assert row["pathname"] == upload.pathname
        assert row["size"] == upload.size
        assert row["etag"] == upload.sha256
        assert row["url"] == f"{PAGES_BASE}/{upload.pathname}"


def test_pages_reads_what_is_published_from_the_index(tmp_path, monkeypatch):
    """SPEC 8.17: the site's own listing, with a cache-busting query."""
    site = site_with(["20261210T00Z", "20261211T00Z", "20261212T00Z"])
    store = pages_store(tmp_path, monkeypatch, site)

    remote = publish.read_published(store)

    assert remote["run_id"] == "20261212T00Z"
    assert remote["source"] == "marker"
    assert remote["legacy"] is False
    # One read, of the index, and the query is a nonce. It is kept for a
    # browser's sake and is measured not to defeat the Pages CDN (SPEC 8.17),
    # which is why nothing else is read from a URL to decide anything.
    reads = [u for u in site.asked if publish.INDEX in u]
    assert len(reads) == 1
    assert reads[0].startswith(f"{PAGES_BASE}/{publish.INDEX}?cb=")
    assert MANIFEST not in "".join(
        u for u in site.asked if publish.INDEX not in u)


def test_pages_reads_the_index_once_however_often_it_is_listed(tmp_path,
                                                               monkeypatch):
    site = site_with(["20261212T00Z"])
    store = pages_store(tmp_path, monkeypatch, site)

    store.list(publish.MARKERS)
    store.list(publish.RUNS)
    store.list("")

    assert len([u for u in site.asked if publish.INDEX in u]) == 1


def test_a_failed_index_read_is_never_an_empty_site(tmp_path, monkeypatch):
    """SPEC 8.17, the rule the whole move turns on."""
    site = site_with(["20261212T00Z"], broken=[publish.INDEX])
    store = pages_store(tmp_path, monkeypatch, site)

    with pytest.raises(PublishError) as raised:
        publish.read_published(store)

    said = str(raised.value)
    assert "not an empty site" in said
    assert "--bootstrap" in said
    assert staged(store) == {}, "nothing may be staged after a failed read"


@pytest.mark.parametrize("body, complaint", [
    (b"not json at all", "not valid JSON"),
    (b'{"current": "20261212T00Z"}', "no runs list"),
    (b'["20261212T00Z"]', "no runs list"),
])
def test_an_index_that_is_not_an_index_is_a_failure(tmp_path, monkeypatch,
                                                    body, complaint):
    site = site_with(["20261212T00Z"])
    site.files[publish.INDEX] = body
    store = pages_store(tmp_path, monkeypatch, site)

    with pytest.raises(PublishError) as raised:
        publish.read_published(store)
    assert complaint in str(raised.value)
    assert "not an empty site" in str(raised.value)


def test_an_index_with_runs_and_no_marker_is_a_failure(tmp_path, monkeypatch):
    """SPEC 8.17, the near miss this guard is for.

    `read_published` decides from markers and reads "no marker and no
    manifest" as an empty site. An index that lists runs and names not one
    usable marker would walk straight into that branch, be read as empty, and
    the next deploy would carry nothing forward and take every live run with
    it. So it is a failure, before anything else looks at it.
    """
    site = site_with(["20261211T00Z", "20261212T00Z"])
    index = json.loads(site.files[publish.INDEX].decode())
    for entry in index["runs"]:
        entry["marker"] = None
    site.files[publish.INDEX] = json.dumps(index).encode()
    store = pages_store(tmp_path, monkeypatch, site)

    with pytest.raises(PublishError) as raised:
        publish.read_published(store)
    said = str(raised.value)
    assert "not one usable marker" in said
    assert "not an empty site" in said


def test_an_index_with_no_runs_at_all_is_an_empty_site(tmp_path, monkeypatch):
    """The one shape that genuinely is empty: an index that says so."""
    site = site_with([])
    site.files[publish.INDEX] = json.dumps(
        {"schema": "precipitation-forecast/published-index/1",
         "current": None, "keep_runs": 3, "runs": []}).encode()
    store = pages_store(tmp_path, monkeypatch, site)

    remote = publish.read_published(store)
    assert remote["run_id"] is None
    assert remote["source"] == "empty"


def test_a_bad_index_is_a_failure_even_with_bootstrap(tmp_path, monkeypatch):
    """--bootstrap excuses a read that failed, not an index that is wrong.

    A 404 can mean "this site has never published". A body that is there and
    is not an index cannot: something is published and this code does not
    understand it.
    """
    site = site_with(["20261212T00Z"])
    site.files[publish.INDEX] = b'{"runs": "lots"}'
    store = pages_store(tmp_path, monkeypatch, site, bootstrap=True)

    with pytest.raises(PublishError):
        publish.read_published(store)


def test_bootstrap_allows_the_very_first_publish(run_root, india, tmp_path,
                                                 monkeypatch):
    """SPEC 8.17: the one exception, and it has to be asked for."""
    write_run(run_root, "20261112T00Z", india)
    site = FakeSite()                       # nothing published, not even an index

    without = pages_store(tmp_path / "a", monkeypatch, site)
    with pytest.raises(PublishError):
        publish.read_published(without)

    store = pages_store(tmp_path / "b", monkeypatch, site, bootstrap=True)
    remote = publish.read_published(store)
    assert remote["run_id"] is None
    assert remote["source"] == "empty"

    result = publish.publish(store, "20261112T00Z", mark=False)
    assert result["published"] is True
    on_disk = staged(store)
    assert MANIFEST in on_disk
    assert publish.INDEX in on_disk


def test_pages_keeps_the_newest_three_runs(run_root, india, tmp_path,
                                           monkeypatch):
    """SPEC 8.18: three on Pages, where eight cost nothing on Blob."""
    write_run(run_root, "20261112T00Z", india)
    old = ["20261108T00Z", "20261109T00Z", "20261110T00Z", "20261111T00Z"]
    store = pages_store(tmp_path, monkeypatch, site_with(old))
    assert store.keep_runs == publish.KEEP_RUNS_PAGES == 3

    result = publish.publish(store, "20261112T00Z", mark=False)

    plan = result["retention"]
    assert plan["keep_runs"] == 3
    assert plan["kept"] == ["20261112T00Z", "20261111T00Z", "20261110T00Z"]
    assert plan["deleted_runs"] == ["20261109T00Z", "20261108T00Z"]
    # A deploy replaces the whole site, so a dropped run is simply not staged.
    on_disk = staged(store)
    assert not [p for p in on_disk if "20261109T00Z" in p]
    assert not [p for p in on_disk if "20261108T00Z" in p]
    assert result["carried"]["carried"] == ["20261111T00Z", "20261110T00Z"]


def test_pages_carries_the_kept_runs_forward_byte_for_byte(run_root, india,
                                                           tmp_path,
                                                           monkeypatch):
    """SPEC 8.18: kept means re-fetched and re-staged, or it means nothing."""
    write_run(run_root, "20261112T00Z", india)
    site = site_with(["20261110T00Z", "20261111T00Z"])
    store = pages_store(tmp_path, monkeypatch, site)

    result = publish.publish(store, "20261112T00Z", mark=False)

    on_disk = staged(store)
    for run_id in ("20261110T00Z", "20261111T00Z"):
        for pathname, data in run_entry(run_id)[1].items():
            assert on_disk[pathname] == data, pathname
    assert result["carried"]["files"] == 8      # two runs, three files and a marker
    assert result["carried"]["dropped"] == []
    # The index the next publish will read names all three runs and every
    # file of each, which is what makes the next carry-forward possible.
    index = json.loads(on_disk[publish.INDEX].decode())
    assert index["current"] == "20261112T00Z"
    assert [r["run_id"] for r in index["runs"]] == [
        "20261112T00Z", "20261111T00Z", "20261110T00Z"]
    for entry in index["runs"]:
        assert entry["marker"] == publish.marker_name(entry["run_id"])
        for pathname in entry["files"]:
            assert pathname in on_disk, pathname


def test_the_index_never_names_the_shared_mutable_manifest(run_root, india,
                                                           tmp_path,
                                                           monkeypatch):
    """SPEC 8.17, and the fault this guard was written for.

    Carrying a run forward happens **after** this publish has staged its own
    `manifest.json`. So if the index named `manifest.json` among a run's
    files, the next publish would fetch the old one and write it over the new
    one, and the site would serve a manifest naming yesterday's run beside
    today's files. Nothing would 404 and nothing would look broken; the run
    id on the page would simply be wrong. The index therefore names a run's
    own files and the immutable copy of its manifest, and never the shared
    one.
    """
    write_run(run_root, "20261112T00Z", india)
    store = pages_store(tmp_path, monkeypatch, site_with(["20261111T00Z"]))

    publish.publish(store, "20261112T00Z", mark=False)

    index = json.loads(staged(store)[publish.INDEX].decode())
    for entry in index["runs"]:
        assert MANIFEST not in entry["files"], entry["run_id"]
        assert entry["marker"] != MANIFEST
    # The copy under the run's own prefix is named, because that is the one
    # a reader of an old manifest needs and it can never collide.
    current = next(e for e in index["runs"]
                   if e["run_id"] == "20261112T00Z")
    assert f"{publish.RUNS}20261112T00Z/{MANIFEST}" in current["files"]
    manifest = json.loads(staged(store)[MANIFEST].decode())
    assert sorted(current["files"]) == sorted(
        [*manifest["files"], f"{publish.RUNS}20261112T00Z/{MANIFEST}"])


def test_an_index_that_names_the_shared_manifest_is_refused(tmp_path,
                                                            monkeypatch):
    """The guard itself, asked directly."""
    store = pages_store(tmp_path, monkeypatch)
    marker = publish.Upload(publish.marker_name("20261112T00Z"), b"{}",
                            "application/json", RUN_FILE_MAX_AGE)
    uploads = [publish.Upload(MANIFEST, b"{}", "application/json",
                              MANIFEST_MAX_AGE)]

    with pytest.raises(PublishError) as raised:
        publish.published_index("20261112T00Z", uploads, marker, store)
    assert "shared and" in str(raised.value)


def test_carrying_forward_never_writes_over_a_staged_file(tmp_path,
                                                           monkeypatch):
    """The second belt: an index from other code cannot overwrite this run."""
    site = site_with(["20261111T00Z"])
    index = json.loads(site.files[publish.INDEX].decode())
    index["runs"][0]["files"].append(MANIFEST)
    site.files[publish.INDEX] = json.dumps(index).encode()
    site.files[MANIFEST] = b'{"run_id":"20261111T00Z"}'
    store = pages_store(tmp_path, monkeypatch, site)

    store.put_many([publish.Upload(MANIFEST, b'{"run_id":"20261112T00Z"}',
                                   "application/json", MANIFEST_MAX_AGE)])
    carried = store.carry_forward(
        {"current_run_id": "20261112T00Z",
         "kept": ["20261112T00Z", "20261111T00Z"]})

    assert carried["carried"] == []
    assert carried["dropped"] == ["20261111T00Z"]
    assert "already staged" in carried["detail"][0]["why"]
    # The new run's manifest is untouched, which is the whole point.
    assert staged(store)[MANIFEST] == b'{"run_id":"20261112T00Z"}'


def test_an_old_run_that_cannot_be_fetched_whole_is_dropped_not_fatal(
        run_root, india, tmp_path, monkeypatch):
    """SPEC 8.18. A day of history is a smaller harm than today's forecast."""
    write_run(run_root, "20261112T00Z", india)
    site = site_with(["20261110T00Z", "20261111T00Z"],
                     broken=["runs/20261110T00Z/grid.json"])
    store = pages_store(tmp_path, monkeypatch, site)

    result = publish.publish(store, "20261112T00Z", mark=False)

    assert result["published"] is True, "the new run must still be published"
    assert result["carried"]["carried"] == ["20261111T00Z"]
    assert result["carried"]["dropped"] == ["20261110T00Z"]
    assert "20261110T00Z" in result["carried"]["detail"][0]["run_id"]

    # Its part-written files are cleaned up, so the deploy never carries half
    # a run, and the index does not claim it.
    on_disk = staged(store)
    assert not [p for p in on_disk if "20261110T00Z" in p]
    index = json.loads(on_disk[publish.INDEX].decode())
    assert [r["run_id"] for r in index["runs"]] == ["20261112T00Z",
                                                    "20261111T00Z"]
    assert index["not_carried"][0]["run_id"] == "20261110T00Z"

    # It was retried before being believed (SPEC 8.18).
    tries = [u for u in site.asked if u.endswith("20261110T00Z/grid.json")]
    assert len(tries) == cfg.PAGES_FETCH_RETRIES == 3


def test_a_kept_run_the_index_does_not_list_is_dropped_and_logged(
        run_root, india, tmp_path, monkeypatch):
    write_run(run_root, "20261112T00Z", india)
    site = site_with(["20261111T00Z"])
    store = pages_store(tmp_path, monkeypatch, site)
    # A marker with no entry of its own: retention keeps the run, and there
    # is nothing to fetch for it.
    plan = {"current_run_id": "20261112T00Z",
            "kept": ["20261112T00Z", "20261111T00Z", "20260101T00Z"]}

    carried = store.carry_forward(plan)

    assert carried["carried"] == ["20261111T00Z"]
    assert carried["dropped"] == ["20260101T00Z"]
    assert "does not list it" in carried["detail"][0]["why"]


def test_a_reader_ten_minutes_behind_still_finds_the_run_they_are_told_about(
        run_root, india, tmp_path, monkeypatch):
    """SPEC 8.18 and 8.19, the reason three runs are kept rather than one.

    GitHub Pages caches for ten minutes and a query string does not defeat
    it, measured on 23 December 2026. So a reader can be handed the previous
    manifest for up to ten minutes after a deploy, and `api/place` can be
    handed it too. That is only safe if the run it names is still served, and
    carrying the kept runs forward is what makes it so: everything the
    previous manifest named is in this deploy as well.
    """
    write_run(run_root, "20261112T00Z", india)
    previous = "20261111T00Z"
    site = site_with([previous, "20261110T00Z"])
    store = pages_store(tmp_path, monkeypatch, site)

    publish.publish(store, "20261112T00Z", mark=False)
    on_disk = staged(store)

    # Everything the previous publish said it served is still served.
    was = json.loads(site.files[publish.INDEX].decode())
    for entry in was["runs"]:
        for pathname in [*entry["files"], entry["marker"]]:
            assert pathname in on_disk, pathname


def test_pages_writes_run_files_then_the_manifest_then_the_index(
        run_root, india, tmp_path, monkeypatch):
    """SPEC 8.16: the same order rule as the Blob store, in the folder."""
    write_run(run_root, "20261112T00Z", india)
    store = pages_store(tmp_path, monkeypatch, site_with(["20261111T00Z"]))

    result = publish.publish(store, "20261112T00Z", mark=False)

    written = [p for kind, p in ((c[0], c[1]) for c in store.calls)
               if kind == "put"]
    manifest_at = written.index(MANIFEST)
    marker_at = written.index(publish.marker_name("20261112T00Z"))
    index_at = written.index(publish.INDEX)

    manifest = json.loads(staged(store)[MANIFEST].decode())
    for pathname in manifest["files"]:
        assert written.index(pathname) < manifest_at, pathname
    assert manifest_at < marker_at < index_at
    assert index_at == len(written) - 1, "the index is the last write of all"
    assert result["index"] == publish.INDEX


def test_the_pages_read_back_reads_the_folder_that_is_about_to_be_deployed(
        run_root, india, tmp_path, monkeypatch):
    """SPEC 8.16. Nothing is deployed yet, so there is nothing else to read."""
    write_run(run_root, "20261112T00Z", india)
    store = pages_store(tmp_path, monkeypatch, site_with(["20261111T00Z"]))

    result = publish.publish(store, "20261112T00Z", mark=False)

    manifest = json.loads(staged(store)[MANIFEST].decode())
    # Every run file, plus the immutable copy of the manifest.
    assert result["read_back"]["files"] == len(manifest["files"]) + 1
    # Every read-back fetch was answered from site/, so not one of them went
    # anywhere near the network.
    fetched = [c[1] for c in store.calls if c[0] == "fetch"]
    assert fetched
    for url in fetched:
        pathname = url[len(PAGES_BASE) + 1:]
        assert (store.site / pathname).is_file(), url
    assert not [u for u in store.source.asked
                if u.startswith(f"{PAGES_BASE}/runs/20261112T00Z/")]


def test_the_pages_read_back_notices_a_changed_byte(run_root, india, tmp_path,
                                                    monkeypatch):
    write_run(run_root, "20261112T00Z", india)
    store = pages_store(tmp_path, monkeypatch, site_with(["20261111T00Z"]))
    real_put = store.put_many

    def bent(uploads):
        results = real_put(uploads)
        for upload in uploads:
            if upload.pathname.endswith(publish.COUNTS_BUNDLE):
                path = store.site / upload.pathname
                data = bytearray(path.read_bytes())
                data[7] = (data[7] + 1) % 256
                path.write_bytes(bytes(data))
        return results

    monkeypatch.setattr(store, "put_many", bent)
    with pytest.raises(PublishError) as raised:
        publish.publish(store, "20261112T00Z", mark=False)
    assert "read back different" in str(raised.value)


def test_a_short_write_into_the_staging_folder_fails_the_publish(tmp_path,
                                                                 monkeypatch):
    store = pages_store(tmp_path, monkeypatch)
    upload = publish.Upload("runs/x/counts.u8", b"0123456789",
                            "application/octet-stream", RUN_FILE_MAX_AGE)
    real_write = publish.Path.write_bytes

    def short(self, data):
        return real_write(self, data[:3])

    monkeypatch.setattr(publish.Path, "write_bytes", short)
    with pytest.raises(PublishError) as raised:
        store.put_many([upload])
    assert "bytes on disk" in str(raised.value)


def test_the_staging_folder_is_emptied_before_it_is_filled(tmp_path,
                                                           monkeypatch):
    """A file left by a previous attempt would be deployed with this run."""
    site = tmp_path / "site"
    (site / "runs" / "20260101T00Z").mkdir(parents=True)
    (site / "runs" / "20260101T00Z" / "stale.json").write_text("{}")

    store = pages_store(tmp_path, monkeypatch)

    assert staged(store) == {}
    assert store.site.is_dir()


def test_reading_what_is_published_leaves_the_staging_folder_alone(tmp_path,
                                                                   monkeypatch):
    """`remote-run-id` only reads, so it must not empty site/."""
    site = tmp_path / "site"
    site.mkdir()
    (site / "keep.json").write_text("{}")

    monkeypatch.setattr(publish.time, "sleep", lambda _s: None)
    store = publish.PagesStore(site, PAGES_BASE, clean=False)
    source = site_with(["20261212T00Z"])
    monkeypatch.setattr(store, "_http", source.serve)

    assert publish.read_published(store)["run_id"] == "20261212T00Z"
    assert (site / "keep.json").exists()


@pytest.mark.parametrize("setting, expected", [
    ({"store": "pages"}, "pages"),
    ({"store": "blob"}, "blob"),
    ({}, "pages"),
])
def test_one_setting_chooses_the_store(tmp_path, monkeypatch, setting,
                                       expected):
    """SPEC 8.21: `store` in config/store.json, and nothing else."""
    path = tmp_path / "store.json"
    path.write_text(json.dumps(
        {"base_url": "https://b.example", **setting}), encoding="utf-8")
    monkeypatch.setattr(publish, "STORE_CONFIG", path)
    monkeypatch.delenv("STORE_KIND", raising=False)

    assert publish.store_kind() == expected


def test_a_store_that_is_neither_is_a_failure(tmp_path, monkeypatch):
    path = tmp_path / "store.json"
    path.write_text(json.dumps({"store": "s3"}), encoding="utf-8")
    monkeypatch.setattr(publish, "STORE_CONFIG", path)
    monkeypatch.delenv("STORE_KIND", raising=False)

    with pytest.raises(PublishError):
        publish.store_kind()


def test_the_base_url_follows_the_chosen_store(tmp_path, monkeypatch):
    """SPEC 8.21: switching back is one word, not a word and an address."""
    path = tmp_path / "store.json"
    path.write_text(json.dumps({
        "store": "pages",
        "base_url": "https://pages.example/Repo",
        "base_urls": {"pages": "https://pages.example/Repo",
                      "blob": "https://blob.example"},
    }), encoding="utf-8")
    monkeypatch.setattr(publish, "STORE_CONFIG", path)
    monkeypatch.delenv("STORE_BASE_URL", raising=False)
    assert publish.store_base_url() == "https://pages.example/Repo"

    path.write_text(path.read_text(encoding="utf-8").replace(
        '"store": "pages"', '"store": "blob"'), encoding="utf-8")
    assert publish.store_base_url() == "https://blob.example"
    assert publish.store_kind() == "blob"


def test_the_real_config_points_at_github_pages():
    """The committed setting, read as the three readers read it."""
    file = json.loads(cfg.STORE_CONFIG.read_text(encoding="utf-8"))
    assert file["store"] == "pages"
    base = file["base_urls"][file["store"]]
    assert base == "https://sumedhakar.github.io/Precipitation-Forecast-App"
    # The repository segment of a Pages URL is case-sensitive, measured on
    # 23 December 2026: the wrong case answers 404. The owner segment is a
    # hostname and is not. So it is spelled exactly as the repository is.
    assert base.endswith("/Precipitation-Forecast-App")
    assert file["base_urls"]["blob"].endswith(
        ".public.blob.vercel-storage.com")


def test_the_plain_base_url_mirrors_the_store_that_is_live():
    """SPEC 8.21. `base_urls[store]` is what the code reads; `base_url` is the
    same address spelled plainly, for anything that only knows that key.

    They are held in step by this test rather than by a convention, because a
    `base_url` left pointing at the store that is **not** live is a file that
    tells two different stories about where the forecast is.
    """
    file = json.loads(cfg.STORE_CONFIG.read_text(encoding="utf-8"))
    assert file["base_url"] == file["base_urls"][file["store"]]
    assert set(file["base_urls"]) == {"pages", "blob"}


# --------------------------------------------- the workflow itself, SPEC 8.22

WORKFLOW = cfg.ROOT / ".github" / "workflows" / "forecast.yml"


def workflow_jobs() -> dict[str, str]:
    """`forecast.yml` split into its jobs, as text, with comments dropped.

    Read as text rather than with a YAML parser because `pyyaml` is not one
    of this project's requirements and adding a dependency to assert one file
    is the wrong trade. The slicing is on the two-space job headers, which is
    the one structural fact it needs, and comment lines are dropped so that a
    job's prose about another job cannot answer for it.
    """
    body = WORKFLOW.read_text(encoding="utf-8").split("\njobs:\n", 1)[1]
    jobs: dict[str, list[str]] = {}
    name = None
    for line in body.splitlines():
        if line.strip().startswith("#"):
            continue
        found = re.fullmatch(r"  ([a-z][a-z0-9_-]*):", line)
        if found:
            name = found.group(1)
            jobs[name] = []
        elif name is not None:
            jobs[name].append(line)
    return {job: "\n".join(lines) for job, lines in jobs.items()}


def test_the_workflow_deploys_in_a_job_of_its_own():
    """SPEC 8.22. The fault run #190 found, and the shape that prevents it.

    Run #190, 23 December 2026, built and staged the run correctly and
    uploaded the 518 KB github-pages artefact, and then
    `actions/deploy-pages` failed in the same job with "No artifacts named
    "github-pages" were found for this workflow run". The artefact existed;
    GitHub's artefact listing had not caught up with it. A job boundary
    finalises the upload, so the two are two jobs -- and a one-line edit is
    all it would take to put them back together, which is what this holds.
    """
    jobs = workflow_jobs()
    assert list(jobs) == ["build", "deploy"], list(jobs)

    # The whole of it: the upload and the deploy are never in one job.
    assert "actions/upload-pages-artifact@" in jobs["build"]
    assert "actions/deploy-pages@" not in jobs["build"]
    assert "actions/deploy-pages@" in jobs["deploy"]
    assert "actions/upload-pages-artifact@" not in jobs["deploy"]

    # The deploy job runs only when something was staged, and learns that
    # from a **job** output: a step output does not cross a job boundary.
    assert "needs: build" in jobs["deploy"]
    assert "if: needs.build.outputs.deploy == 'true'" in jobs["deploy"]
    assert "deploy: ${{ steps.publish.outputs.deploy }}" in jobs["build"]

    # The environment is the deploy job's and nowhere else, so a quiet run
    # records no deployment it never made.
    assert "name: github-pages" in jobs["deploy"]
    assert "environment:" in jobs["deploy"]
    assert "environment:" not in jobs["build"]
    assert "github-pages" not in jobs["build"]

    # Deciding what to publish is still entirely the build job's.
    for step in ("python -m pipeline.publish remote-run-id",
                 "python -m pipeline.run_live --published",
                 "python -m pipeline.publish ${BOOTSTRAP}"):
        assert step in jobs["build"], step
        assert step not in jobs["deploy"], step


def test_the_workflow_asks_for_four_permissions_and_no_write_token():
    """SPEC 8.20 and 8.22. `actions: read` is what the split needs.

    Reading the artefact listing of another job in the same run is an Actions
    API read, which the default token does not have unless it is asked for.
    """
    text = WORKFLOW.read_text(encoding="utf-8")
    block = text.split("\npermissions:\n", 1)[1].split("\n\n", 1)[0]
    asked = dict(
        line.split("#", 1)[0].strip().split(": ", 1)
        for line in block.splitlines() if line.strip())
    assert asked == {
        "contents": "read",     # nothing is written back to the repository
        "actions": "read",      # the artefact listing, for the deploy job
        "pages": "write",       # the deploy itself
        "id-token": "write",    # the OIDC token deploy-pages authenticates with
    }, asked

    # SPEC 8.20: no step of this workflow can write to the Blob store. The
    # name appears in prose, saying exactly that, and on no step.
    for line in text.splitlines():
        if "BLOB_READ_WRITE_TOKEN" in line:
            assert line.strip().startswith("#"), line
    assert "secrets." not in text


def test_the_split_left_the_trigger_alone():
    """SPEC 8.22. cron-job.org must not need to know any of this happened."""
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "\nname: forecast\n" in text
    assert "forecast · ${{ github.event_name == 'schedule'" in text
    assert "|| inputs.source || 'manual' }}" in text
    assert "- cron: '5 7,9,11,13 * * *'" in text      # SPEC 8.20, 4 a day
    assert "  group: live\n  cancel-in-progress: false" in text
    for want in ("      source:", "      bootstrap:", "        default: false"):
        assert want in text, want
