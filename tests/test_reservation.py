from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import reservation as reservation_api  # noqa: E402
from app.reservation import (  # noqa: E402
    BLOCK_UNIT_BYTES,
    PENDING_PREFIX,
    READY_PREFIX,
    RESERVE_SUFFIX,
    ReservationManager,
)

MiB = 1024 * 1024


@pytest.fixture
def volume(tmp_path: Path):
    root = tmp_path / "log-volume"
    root.mkdir()
    return root


def _dir(volume: Path) -> Path:
    return volume / ".emergency-reserve"


def _manager(volume: Path) -> ReservationManager:
    return ReservationManager(volume=str(volume), directory=str(_dir(volume))).initialize()


def _ready_files(volume: Path) -> list[Path]:
    return sorted(p for p in _dir(volume).iterdir() if p.name.startswith(READY_PREFIX))


def test_status_reports_volume_capacity_and_ready_reservation(volume: Path):
    manager = _manager(volume)
    status = manager.status()
    assert status["volume"] == str(volume)
    assert status["directory"] == str(_dir(volume))
    assert status["ready_reserved_bytes"] == 0
    assert status["available_bytes"] > 0
    assert status["total_bytes"] >= status["available_bytes"]

    result = manager.topup(4 * MiB)
    assert result["status"] == "ok"
    assert result["newly_allocated_bytes"] >= 4 * MiB
    assert result["ready_reserved_bytes"] >= 4 * MiB
    assert result["reserved_before_bytes"] == 0

    # Actual allocated blocks, not logical size.
    ready = _ready_files(volume)
    actual = sum(p.stat().st_blocks for p in ready) * BLOCK_UNIT_BYTES
    assert result["ready_reserved_bytes"] == actual
    assert all(p.stat().st_blocks * BLOCK_UNIT_BYTES == p.stat().st_size for p in ready)


def test_topup_only_allocates_shortfall(volume: Path):
    manager = _manager(volume)
    first = manager.topup(2 * MiB)
    before = first["ready_reserved_bytes"]

    second = manager.topup(5 * MiB)
    assert second["newly_allocated_bytes"] >= 3 * MiB
    assert second["newly_allocated_bytes"] < 5 * MiB
    assert second["ready_reserved_bytes"] >= 5 * MiB
    assert second["reserved_before_bytes"] == before

    files_before = len(_ready_files(volume))
    third = manager.topup(5 * MiB)
    assert third["newly_allocated_bytes"] == 0
    assert third["shortfall_bytes"] == 0
    assert len(_ready_files(volume)) == files_before

    # Lowering the target never discards reserved space.
    lower = manager.topup(1 * MiB)
    assert lower["newly_allocated_bytes"] == 0
    assert lower["ready_reserved_bytes"] >= 5 * MiB


def test_release_returns_actual_ready_bytes_and_empties_directory(volume: Path):
    manager = _manager(volume)
    topped = manager.topup(3 * MiB)
    reserved = topped["ready_reserved_bytes"]

    released = manager.release()
    assert released["status"] == "released"
    assert released["released_bytes"] == reserved
    assert released["ready_reserved_bytes"] == 0
    assert _ready_files(volume) == []
    # The dedicated directory itself is kept.
    assert _dir(volume).is_dir()
    # Non-reservation files placed there by an operator are untouched.
    keep = _dir(volume) / "operator-note.txt"
    keep.write_text("keep me")
    manager.release()
    assert keep.exists()


def test_failed_topup_keeps_existing_reservation(volume: Path, monkeypatch):
    manager = _manager(volume)
    topped = manager.topup(2 * MiB)
    reserved = topped["ready_reserved_bytes"]

    def boom(gap):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(manager, "_allocate_pending_file", boom)
    with pytest.raises(reservation_api.ReservationError):
        manager.topup(10 * MiB)

    status = manager.status()
    assert status["ready_reserved_bytes"] == reserved
    assert len(_ready_files(volume)) == 1
    assert not list(_dir(volume).glob(PENDING_PREFIX + "*"))


def test_restart_restores_ready_and_removes_pending(volume: Path):
    manager = _manager(volume)
    topped = manager.topup(2 * MiB)
    reserved = topped["ready_reserved_bytes"]

    # Simulate an interrupted top-up: a pending file that never completed.
    leftover = _dir(volume) / f"{PENDING_PREFIX}deadbeef{RESERVE_SUFFIX}"
    leftover.write_bytes(b"\0" * 4096)

    restarted = ReservationManager(
        volume=str(volume), directory=str(_dir(volume))
    ).initialize()
    status = restarted.status()
    assert status["ready_reserved_bytes"] == reserved
    assert not leftover.exists()
    assert len(_ready_files(volume)) == 1


def test_release_completes_while_topup_allocation_is_blocked(volume: Path):
    manager = _manager(volume)
    manager.topup(1 * MiB)

    allocation_started = threading.Event()
    allow_allocation = threading.Event()
    original = ReservationManager._allocate_pending_file

    def blocking_allocate(self, gap):
        allocation_started.set()
        # Stay here until the test releases the lock; a real disk allocation
        # can block for a long time on a full volume.
        assert allow_allocation.wait(10)
        return original(self, gap)

    ReservationManager._allocate_pending_file = blocking_allocate
    results: dict[str, object] = {}

    def run_topup():
        try:
            results["topup"] = manager.topup(8 * MiB)
        except Exception as exc:  # pragma: no cover - surfaced below
            results["error"] = exc

    thread = threading.Thread(target=run_topup)
    thread.start()
    try:
        assert allocation_started.wait(5)
        start = time.time()
        released = manager.release()
        elapsed = time.time() - start
        assert elapsed < 5
        assert released["ready_reserved_bytes"] == 0
        assert released["released_bytes"] > 0
        # The blocked top-up must not have added ready space.
        status = manager.status()
        assert status["ready_reserved_bytes"] == 0
        allow_allocation.set()
        thread.join(timeout=10)
    finally:
        ReservationManager._allocate_pending_file = original
        allow_allocation.set()
        thread.join(timeout=10)

    assert "error" not in results, results.get("error")
    topup = results["topup"]
    assert topup["discarded_due_to_release"] is True
    assert topup["newly_allocated_bytes"] == 0
    assert topup["returned_bytes"] > 0
    assert topup["ready_reserved_bytes"] == 0
    # Newly allocated blocks were returned, not counted as ready.
    assert _ready_files(volume) == []
    assert not list(_dir(volume).glob(PENDING_PREFIX + "*"))


def test_concurrent_release_after_allocation_before_promotion(volume: Path):
    """A release that happens while a completed allocation waits to promote."""
    manager = _manager(volume)
    manager.topup(1 * MiB)
    epoch_at_start = manager.epoch

    original = ReservationManager._allocate_pending_file
    allocation_done = threading.Event()
    proceed = threading.Event()

    def allocate_then_pause(self, gap):
        result = original(self, gap)
        allocation_done.set()
        assert proceed.wait(10)
        return result

    ReservationManager._allocate_pending_file = allocate_then_pause
    results: dict[str, object] = {}
    try:
        thread = threading.Thread(target=lambda: results.update(topup=manager.topup(5 * MiB)))
        thread.start()
        assert allocation_done.wait(5)
        released = manager.release()
        assert released["ready_reserved_bytes"] == 0
        proceed.set()
        thread.join(timeout=10)
    finally:
        ReservationManager._allocate_pending_file = original
        proceed.set()

    assert manager.epoch > epoch_at_start
    topup = results["topup"]
    assert topup["discarded_due_to_release"] is True
    assert topup["ready_reserved_bytes"] == 0
    assert _ready_files(volume) == []


def test_api_endpoints(tmp_path: Path, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from app.main import app

    volume = tmp_path / "api-volume"
    volume.mkdir()
    monkeypatch.setenv("RESERVATION_VOLUME", str(volume))

    with TestClient(app) as client:
        status = client.get("/reservations", params={"volume": str(volume)})
        assert status.status_code == 200
        assert status.json()["ready_reserved_bytes"] == 0
        assert status.json()["available_bytes"] > 0

        topup = client.post(
            "/reservations/topup",
            json={"volume": str(volume), "target_bytes": 2 * MiB},
        )
        assert topup.status_code == 200
        body = topup.json()
        assert body["ready_reserved_bytes"] >= 2 * MiB
        reserved = body["ready_reserved_bytes"]

        again = client.post(
            "/api/v1/reservations",
            json={"volume": str(volume), "action": "topup", "target_bytes": 2 * MiB},
        )
        assert again.json()["newly_allocated_bytes"] == 0

        release = client.delete("/reservations/release", params={"volume": str(volume)})
        assert release.status_code == 200
        assert release.json()["released_bytes"] == reserved
        assert release.json()["ready_reserved_bytes"] == 0


def test_api_rejects_directory_outside_volume(tmp_path: Path, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from app.main import app

    volume = tmp_path / "volume"
    volume.mkdir()
    outside = tmp_path / "outside"

    with TestClient(app) as client:
        response = client.post(
            "/reservations/topup",
            json={
                "volume": str(volume),
                "reservation_directory": str(outside),
                "target_bytes": MiB,
            },
        )
        assert response.status_code == 400
        assert not outside.exists()


def test_foreign_files_in_dedicated_directory_are_never_deleted(volume: Path):
    reserved_dir = _dir(volume)
    reserved_dir.mkdir()
    foreign_ready = reserved_dir / f"{READY_PREFIX}foreign{RESERVE_SUFFIX}"
    foreign_ready.write_bytes(b"operator data")
    operator_note = reserved_dir / "note.txt"
    operator_note.write_text("keep")

    manager = _manager(volume)
    # A foreign file that merely shares the ready prefix is not counted.
    assert manager.status()["ready_reserved_bytes"] == 0
    manager.topup(MiB)
    released = manager.release()
    assert released["ready_reserved_bytes"] == 0
    assert foreign_ready.exists()
    assert operator_note.exists()
    assert foreign_ready.read_bytes() == b"operator data"


def test_topup_response_reports_only_shortfall_and_synonyms(volume: Path):
    manager = _manager(volume)
    first = manager.topup(delta_bytes=MiB)
    assert first["ready_reserved_bytes"] >= MiB
    second = manager.topup(delta_bytes=MiB)
    assert second["reserved_before_bytes"] == first["ready_reserved_bytes"]
    assert second["ready_reserved_bytes"] >= 2 * MiB
    assert second["newly_allocated_bytes"] < 2 * MiB


def test_release_on_empty_reservation_is_idempotent(volume: Path):
    manager = _manager(volume)
    first = manager.release()
    second = manager.release()
    assert first["released_bytes"] == 0
    assert second["released_bytes"] == 0
    assert second["ready_reserved_bytes"] == 0


def test_status_requires_an_existing_volume(tmp_path: Path):
    missing = tmp_path / "missing"
    with pytest.raises(reservation_api.ReservationError) as excinfo:
        reservation_api.get_manager(str(missing), ".reserve")
    assert excinfo.value.status_code == 404


def test_partial_topup_failure_removes_pending_files(volume: Path, monkeypatch):
    manager = _manager(volume)
    manager.topup(MiB)
    calls = {"n": 0}
    original = ReservationManager._allocate_pending_file

    def half_then_fail(self, gap):
        calls["n"] += 1
        if calls["n"] == 1:
            return original(self, gap // 2)
        raise reservation_api.ReservationError(
            507, "reservation_allocation_failed", "disk full"
        )

    monkeypatch.setattr(ReservationManager, "_allocate_pending_file", half_then_fail)
    with pytest.raises(reservation_api.ReservationError):
        manager.topup(20 * MiB)
    assert not list(_dir(volume).glob(PENDING_PREFIX + "*"))
    # The first (uncommitted) half allocation was rolled back too, so the
    # reservation is exactly what it was before the failed call.
    assert len(_ready_files(volume)) == 1

