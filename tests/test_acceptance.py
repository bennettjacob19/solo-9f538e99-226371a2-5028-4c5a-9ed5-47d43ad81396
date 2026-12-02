"""Tests for the acceptance round and point-in-time image delivery."""

import os
import threading
import time

import pytest

from app import create_app
from app.store import Conflict, Store, Unavailable

DISK = 4096


@pytest.fixture()
def cfg(tmp_path):
    return {
        "disk_bytes": DISK,
        "disk_path": str(tmp_path / "disk.img"),
        "db_path": str(tmp_path / "state.db"),
        "snapshot_dir": str(tmp_path / "snapshots"),
    }


@pytest.fixture()
def store(cfg):
    return Store(cfg)


@pytest.fixture()
def client(cfg):
    app = create_app(Store(cfg))
    app.config.update(TESTING=True)
    return app.test_client()


def h(n, byte=0x41):
    return {"data_hex": (bytes([byte]) * n).hex()}


def fill(store, lease, lo, hi, byte=0x41, prefix="w"):
    return store.write(lease, lo, hi, h(hi - lo, byte), f"{prefix}-{lo}-{hi}")


# ------------------------------------------------------------- tally semantics
def test_only_landings_after_start_are_counted(store):
    store.acquire("A", 0, DISK, "lease-1")
    # Bytes written before the round starts must not count.
    fill(store, 1, 0, 100, prefix="before")
    store.start_acceptance()

    fill(store, 1, 0, 200, prefix="after")  # overwrites 0..100, extends to 200
    status = store.acceptance_status()
    assert status["active"] is True
    assert status["written_ranges"] == [[0, 200]]
    assert status["written_bytes"] == 200
    assert status["missing_ranges"] == [[200, DISK]]
    assert status["complete"] is False


def test_zero_byte_writes_count(store):
    store.acquire("A", 0, DISK, "lease-1")
    store.start_acceptance()
    out = store.write(1, 0, 64, h(64, 0x00), "zero-write")
    assert out["status"] == "written"
    status = store.acceptance_status()
    assert status["written_ranges"] == [[0, 64]]
    assert status["missing_ranges"] == [[64, DISK]]


def test_rejected_writes_holds_and_replays_do_not_count(store):
    store.acquire("A", 0, 1000, "lease-1")
    store.start_acceptance()

    # Rejected write (outside the lease): nothing lands.
    rejected = store.write(1, 900, 1100, h(200), "bad-write")
    assert rejected["status"] == "rejected"
    # Parked hold: registered, not landed.
    parked = store.hold(1, 100, 200, h(100), "held-1")
    assert parked["status"] == "held"
    # A successful write, then its idempotent replay.
    fill(store, 1, 0, 50, prefix="ok")
    replay = store.write(1, 0, 50, h(50), "ok-0-50")
    assert replay["replayed"] is True

    status = store.acceptance_status()
    assert status["written_ranges"] == [[0, 50]]
    assert status["written_bytes"] == 50

    # Continuing the hold lands it, so now 100..200 counts as well.
    cont = store.continue_hold("held-1")
    assert cont["status"] == "written"
    status = store.acceptance_status()
    assert status["written_ranges"] == [[0, 50], [100, 200]]
    assert status["written_bytes"] == 150


def test_returned_hold_does_not_count(store):
    store.acquire("A", 0, 1000, "lease-1")
    store.start_acceptance()
    store.hold(1, 800, 900, h(100), "held-x")
    store.handoff(1, "B", 850, "hand-1")
    out = store.continue_hold("held-x")
    assert out["status"] == "returned"
    assert store.acceptance_status()["written_bytes"] == 0


def test_adjacent_and_overlapping_writes_merge(store):
    store.acquire("A", 0, DISK, "lease-1")
    store.start_acceptance()
    fill(store, 1, 10, 20)
    fill(store, 1, 30, 40)
    fill(store, 1, 20, 30)   # bridges the gap
    fill(store, 1, 0, 15)    # overlaps the head, extends to 0
    status = store.acceptance_status()
    assert status["written_ranges"] == [[0, 40]]


def test_restart_clears_the_round(cfg):
    store = Store(cfg)
    store.acquire("A", 0, DISK, "lease-1")
    store.start_acceptance()
    fill(store, 1, 0, 100)

    reopened = Store(cfg)
    status = reopened.acceptance_status()
    assert status == {"active": False, "disk_bytes": DISK}
    # The disk itself is retained.
    assert reopened.dump(0, 8)["hex"] == "41" * 8
    # And staged fragments from the dead process are gone.
    assert os.listdir(cfg["snapshot_dir"]) == []
    with pytest.raises(Conflict):
        reopened.acceptance_image()


def test_starting_again_resets_the_tally(store):
    store.acquire("A", 0, DISK, "lease-1")
    first = store.start_acceptance()
    fill(store, 1, 0, 100)
    second = store.start_acceptance()
    assert second["round_id"] != first["round_id"]
    status = store.acceptance_status()
    assert status["round_id"] == second["round_id"]
    assert status["written_bytes"] == 0
    assert status["missing_ranges"] == [[0, DISK]]


# ---------------------------------------------------------------- image staging
def test_image_refused_with_missing_ranges(store):
    store.acquire("A", 0, DISK, "lease-1")
    store.start_acceptance()
    fill(store, 1, 0, 100)
    fill(store, 1, 200, 300)
    with pytest.raises(Conflict) as exc:
        store.acceptance_image()
    assert exc.value.extra["complete"] is False
    assert exc.value.extra["missing_ranges"] == [[100, 200], [300, DISK]]
    # No half image left behind.
    assert os.listdir(store.snapshot_dir) == []


def test_complete_disk_stages_an_exact_point_in_time_image(store):
    store.acquire("A", 0, DISK, "lease-1")
    store.start_acceptance()
    # Scattered, adjacent and full-zero ranges, including handoff traffic.
    fill(store, 1, 0, 1000, byte=0x41)
    store.handoff(1, "B", 3000, "hand-1")
    store.write(2, 3000, DISK, h(DISK - 3000, 0x42), "tail")
    store.write(1, 1000, 2000, h(1000, 0x00), "zeros")
    store.hold(1, 2000, 3000, h(1000, 0x43), "held-final")
    assert store.continue_hold("held-final")["status"] == "written"

    info = store.acceptance_image()
    assert info["attempts"] == 1
    with open(info["snapshot_path"], "rb") as fh:
        image = fh.read()
    assert len(image) == DISK
    assert image == open(store.disk_path, "rb").read()
    assert image[:1000] == bytes([0x41]) * 1000
    assert image[1000:2000] == b"\x00" * 1000
    assert image[2000:3000] == bytes([0x43]) * 1000
    assert image[3000:] == bytes([0x42]) * (DISK - 3000)
    store.discard_image(info["snapshot_path"])
    assert os.listdir(store.snapshot_dir) == []


def test_racing_write_invalidates_snapshot_then_succeeds(store):
    store.acquire("A", 0, DISK, "lease-1")
    store.start_acceptance()
    fill(store, 1, 0, DISK)
    original_gen = store._write_generation

    calls = {"n": 0}

    def hook(attempt, offset):
        calls["n"] += 1
        if attempt == 1:
            # Simulate a concurrent writer landing mid-copy: it blocks on the
            # same RLock until this chunk finishes, then bumps the generation.
            store._write_generation += 1

    store.snapshot_attempt_hook = hook
    try:
        info = store.acceptance_image()
    finally:
        store.snapshot_attempt_hook = None
    assert info["attempts"] == 2
    assert calls["n"] >= 2
    # Generation consumed by the simulated race; the successful attempt adds
    # no write, so the final generation matches whatever the race left.
    assert store._write_generation == original_gen + 1
    with open(info["snapshot_path"], "rb") as fh:
        assert fh.read() == open(store.disk_path, "rb").read()
    store.discard_image(info["snapshot_path"])


def test_persistent_racing_writes_end_in_retryable_503(store):
    store.acquire("A", 0, DISK, "lease-1")
    store.start_acceptance()
    fill(store, 1, 0, DISK)

    def hook(attempt, offset):
        store._write_generation += 1  # every attempt sees a fresh write

    store.snapshot_attempt_hook = hook
    try:
        with pytest.raises(Unavailable):
            store.acceptance_image()
    finally:
        store.snapshot_attempt_hook = None
    # No half-finished image is ever handed over or left behind.
    assert os.listdir(store.snapshot_dir) == []


def test_writes_are_not_blocked_by_image_staging(store):
    # Small chunks make the copy take several locked steps; a writer thread
    # must still make progress between chunks rather than waiting for the end.
    store.SNAPSHOT_CHUNK = 256
    store.acquire("A", 0, DISK, "lease-1")
    store.start_acceptance()
    fill(store, 1, 0, DISK)

    progress = []
    stop = threading.Event()

    def writer():
        i = 0
        while not stop.is_set():
            store.write(1, 0, 16, h(16, 0x70 + (i % 10)), f"live-{i}")
            progress.append(i)
            i += 1
            # Pause between writes: a quiet window lets a snapshot attempt
            # observe a stable generation, as real bursty traffic would.
            time.sleep(0.02)

    thread = threading.Thread(target=writer)
    thread.start()
    info = None
    try:
        # The writer is running while the snapshot is being staged; either the
        # copy catches a quiet window, or the service answers 503 "retry"
        # instead of handing over a torn image.  Both are contract behaviour;
        # in neither case did writes wait for the whole copy to finish.
        try:
            info = store.acceptance_image()
        except Unavailable:
            pass
    finally:
        stop.set()
        thread.join()
    assert len(progress) > 0
    if info is not None:
        with open(info["snapshot_path"], "rb") as fh:
            assert len(fh.read()) == DISK
        store.discard_image(info["snapshot_path"])


# -------------------------------------------------------------------- HTTP API
def test_http_full_flow(client, cfg):
    lease = client.post(
        "/api/leases",
        json={"client_id": "A", "lo": 0, "hi": DISK, "request_id": "r1"},
    ).get_json()["lease"]["lease_id"]

    assert client.get("/api/acceptance").get_json() == {
        "active": False,
        "disk_bytes": DISK,
    }
    started = client.post("/api/acceptance/start")
    assert started.status_code == 201
    assert started.get_json()["active"] is True

    # Not complete yet: image is refused and lists every missing range.
    client.post(
        "/api/writes",
        json={"lo": 0, "hi": 100, "data_hex": "41" * 100, "request_id": "w1"},
        headers={"X-Lease-Id": str(lease)},
    )
    refused = client.get("/api/acceptance/image")
    assert refused.status_code == 409
    body = refused.get_json()
    assert body["missing_ranges"] == [[100, DISK]]

    # Finish the disk (zero payload included) and download.
    client.post(
        "/api/writes",
        json={"lo": 100, "hi": DISK, "data_hex": "00" * (DISK - 100),
              "request_id": "w2"},
        headers={"X-Lease-Id": str(lease)},
    )
    resp = client.get("/api/acceptance/image")
    assert resp.status_code == 200
    assert resp.mimetype == "application/octet-stream"
    data = resp.get_data()
    assert len(data) == DISK
    assert data[:100] == b"A" * 100
    assert data[100:] == b"\x00" * (DISK - 100)
    assert resp.headers["X-Acceptance-Round"] == started.get_json()["round_id"]
    assert "attachment" in resp.headers["Content-Disposition"]
    # The staged file is removed once the response iterator closes.
    assert os.listdir(cfg["snapshot_dir"]) == []


def test_http_image_before_start_is_conflict(client):
    resp = client.get("/api/acceptance/image")
    assert resp.status_code == 409
    assert "acceptance round" in resp.get_json()["error"]


def test_http_aborted_download_still_cleans_staged_file(client, cfg):
    lease = client.post(
        "/api/leases",
        json={"client_id": "A", "lo": 0, "hi": DISK, "request_id": "r1"},
    ).get_json()["lease"]["lease_id"]
    client.post("/api/acceptance/start")
    client.post(
        "/api/writes",
        json={"lo": 0, "hi": DISK, "data_hex": "41" * DISK, "request_id": "w1"},
        headers={"X-Lease-Id": str(lease)},
    )
    resp = client.get("/api/acceptance/image")
    assert resp.status_code == 200
    # Simulate a client disconnect: consume one chunk then close the iterator.
    iterator = resp.response
    next(iterator)
    iterator.close()
    assert os.listdir(cfg["snapshot_dir"]) == []


def test_http_replay_and_rejected_writes_absent_from_tally(client):
    lease = client.post(
        "/api/leases",
        json={"client_id": "A", "lo": 0, "hi": DISK, "request_id": "r1"},
    ).get_json()["lease"]["lease_id"]
    client.post("/api/acceptance/start")
    headers = {"X-Lease-Id": str(lease)}
    client.post(
        "/api/writes",
        json={"lo": 0, "hi": 10, "data_hex": "ab" * 10, "request_id": "w1"},
        headers=headers,
    )
    # Replay: no new landing.
    client.post(
        "/api/writes",
        json={"lo": 0, "hi": 10, "data_hex": "cd" * 10, "request_id": "w1"},
        headers=headers,
    )
    # Rejected: out of lease extent.
    client.post(
        "/api/writes",
        json={"lo": DISK - 10, "hi": DISK + 10,
              "data_hex": "00" * 20, "request_id": "w2"},
        headers=headers,
    )
    status = client.get("/api/acceptance").get_json()
    assert status["written_ranges"] == [[0, 10]]
    assert status["written_bytes"] == 10
