"""Offline deployment evidence and disposable scheduler regressions."""

import asyncio
import json
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from test_agent_logs_analytics import env as env
from test_audit_storage_bounds import storage as storage
from test_dependency_cache import pr

from localci import storage_budget as sb
from localci import workflow_audit
from localci.controller import Controller
from localci.run_limits import DISK_FLOOR
from scripts import check_deployment_proof as proof

SHA = "a" * 40
NOW = 1_700_000_000


@pytest.fixture
def receipt():
    guide = Path(__file__).resolve().parents[1] / "docs/test-plans/bplus-deployment.md"
    return json.loads(guide.read_text().split("```json\n", 1)[1].split("```", 1)[0])


def results(receipt):
    return proof.validate(receipt, SHA, "sanitized-proxy", NOW)


def test_supported_profiles(receipt):
    assert results(receipt) == ("verified", "verified")
    receipt["ingress"]["profile"] = "direct"
    assert proof.validate(receipt, SHA, "direct", NOW) == ("verified", "verified")
    assert results(receipt)[0].startswith("unverified")


@pytest.mark.parametrize(
    "key,value",
    [
        ("version", 2),
        ("version", True),
        ("revision", SHA[:7]),
        ("revision", "b" * 40),
        ("revision", "not-a-commit"),
        ("raw_log", "private"),
    ],
)
def test_untrusted_envelope(receipt, key, value):
    receipt[key] = value
    assert all(outcome.startswith("unverified") for outcome in results(receipt))


@pytest.mark.parametrize(
    "changes",
    [
        {"a": "session"},
        {"a_spoofed": "session"},
        {"b": "throttled"},
        {"invalid_attempts": 4},
        {"a_after_expiry": "throttled"},
        {"checked_at": NOW - 20},
        {"finished_at": NOW - 21},
        {"started_at": NOW - 86401},
        {"finished_at": NOW + 1},
        {"checked_at": True},
        {"profile": "proxy"},
        {"max_failures": 0, "invalid_attempts": 0},
    ],
)
def test_ingress_rejection_keeps_storage_result(receipt, changes):
    receipt["ingress"].update(changes)
    ingress, storage = results(receipt)
    assert ingress != "verified" and storage == "verified"


@pytest.mark.parametrize(
    "changes",
    [
        {"policy": "advisory"},
        {"os": "darwin"},
        {"daemon": "remote"},
        {"driver": "vfs"},
        {"filesystem": "ext4"},
        {"project_quotas": False},
        {"dedicated_fully_allocated_slots": False},
        {"project_quotas": 1},
        {"claims_under_pressure": False},
        {"claims_under_pressure": 1},
        {"minimum_data_free_bytes": DISK_FLOOR - 1},
        {"minimum_daemon_free_bytes": 0},
        {"active_leases": 0, "surviving_leases": 0},
        {"surviving_leases": 0},
        {"layer_write_refused": False},
        {"mirror_fallback": False},
        {"cache_fallback": False},
        {"sqlite_marker_read_back": False},
        {"optional_stores_recovered": False},
        {"queued_run_claimed": False},
        {"started_at": NOW},
        {"finished_at": NOW - 90000},
    ],
)
def test_storage_rejection_keeps_ingress_result(receipt, changes):
    receipt["storage"].update(changes)
    ingress, storage = results(receipt)
    assert storage != "verified" and ingress == "verified"


def test_missing_recovery_and_malformed_sections(receipt):
    del receipt["storage"]["queued_run_claimed"]
    assert results(receipt)[0] == "verified"
    assert results(receipt)[1].startswith("unverified")
    receipt["ingress"] = []
    assert all(outcome.startswith("unverified") for outcome in results(receipt))
    del receipt["ingress"]
    assert all(outcome.startswith("unverified") for outcome in results(receipt))


def test_cli_checks_both_sections_and_never_echoes_input(tmp_path, capsys, receipt, monkeypatch):
    monkeypatch.setattr(proof, "time", lambda: NOW)
    path = tmp_path / "receipt.json"
    args = [str(path), "--revision", SHA, "--ingress", "sanitized-proxy"]
    path.write_text(json.dumps(receipt))
    assert proof.main(args) == 0
    assert capsys.readouterr().out.splitlines() == ["ingress: verified", "storage: verified"]
    valid = json.dumps(receipt)
    receipt["ingress"]["a_spoofed"] = "session"
    path.write_text(json.dumps(receipt))
    assert proof.main(args) != 0
    output = capsys.readouterr().out
    assert "ingress: failed" in output and "storage: verified" in output
    for bad in (
        "not JSON private",
        valid.replace('"version": 1', '"version": 2, "version": 1'),
        "[]",
        valid + " " * proof.MAX_BYTES,
        json.dumps({"private": True}),
    ):
        path.write_text(bad)
        assert proof.main(args) != 0
        output = capsys.readouterr().out
        assert output.count("unverified") == 2 and "private" not in output


async def test_quota_pressure_preserves_lease_and_recovers_before_claim(storage, monkeypatch):
    """Simulated devices, real Storage, scheduler and temporary SQLite database."""
    manager, devices, mounts = storage
    slot = sb.SLOTS / "1"
    slot.mkdir()
    mounts[slot] = ("/", "ext4", "rw")
    devices[slot] = sb.Device(5, 8 * sb.GIB, 8 * sb.GIB)
    manager.sources[slot] = slot
    manager.validate()
    controller = Controller(manager.root)
    controller.storage = manager
    controller.capacity = {"cpus": 16, "memory_gb": 32}
    controller.store.enqueue("o/r", pr(), {})
    claim = Mock(wraps=controller.store.claim)
    monkeypatch.setattr(controller.store, "claim", claim)
    monkeypatch.setattr(controller, "execute_run", AsyncMock())
    monkeypatch.setattr(controller, "heartbeat", AsyncMock(side_effect=asyncio.CancelledError))
    monkeypatch.setattr("localci.controller.has_space", lambda *_: True)
    active = await manager.acquire()
    assert active is not None
    original = {active.slot: manager.budget.leases[active.slot].copy()}
    # Only the existing lease and the floor fit. A second reservation must fail.
    devices[sb.DAEMON] = sb.Device(1, 2 * active.layer + sb.GIB + DISK_FLOOR, 64 * sb.GIB)
    for kind in ("mirrors", "caches"):
        path = manager.root / kind
        devices[path] = sb.Device(devices[path].number, DISK_FLOOR - 1, 8 * sb.GIB)
        assert not manager.available(kind)
    with pytest.raises(asyncio.CancelledError):
        await controller.schedule()
    claim.assert_not_called()
    assert manager.budget.leases == original
    assert controller.capacity_error and controller.store.rows("SELECT state FROM runs") == [
        {"state": "queued"}
    ]
    controller.store.execute("INSERT INTO settings(key,value) VALUES('probe', 'marker')")
    assert controller.store.rows("SELECT value FROM settings WHERE key='probe'") == [{"value": "marker"}]
    devices[sb.DAEMON] = sb.Device(1, 64 * sb.GIB, 64 * sb.GIB)
    for kind in ("mirrors", "caches"):
        path = manager.root / kind
        devices[path] = sb.Device(devices[path].number, 8 * sb.GIB, 8 * sb.GIB)
        assert manager.available(kind)
    with pytest.raises(asyncio.CancelledError):
        await controller.schedule()
    claim.assert_called_once()
    assert not controller.capacity_error and controller.store.rows("SELECT state FROM runs") == [
        {"state": "running"}
    ]
    assert manager.budget.leases == original
    manager.budget.release(active.slot)


async def test_heartbeat_committed_while_audit_read_is_held(env, monkeypatch):
    http, controller, *_ = env
    controller.refresh_review_image = AsyncMock()
    workflow_audit.save_cached(controller.store, "o/r", {"ok": True})
    read = workflow_audit.load_cached
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def hold(*args):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(10), "audit read blocked the loop"
        return read(*args)

    monkeypatch.setattr(workflow_audit, "load_cached", hold)
    endpoint = next(route.endpoint for route in http.app.routes if route.name == "workflow_audit_get")
    assert controller.status()["heartbeat"] == 0
    task = asyncio.create_task(endpoint("o", "r"))
    try:
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.wait_for(controller.heartbeat({}), 5)
        assert controller.status()["heartbeat"] > 0
        assert not task.done()
    finally:
        release.set()
        await task
    assert task.result() == {"ok": True}
