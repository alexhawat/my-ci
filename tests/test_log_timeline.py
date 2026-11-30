import json
import logging

import pytest
from fastapi.testclient import TestClient

from localci import log_timeline, updater
from localci.app import create_app
from localci.log_context import log_context
from localci.service_logs import ServiceFormatter

OWNER = {"Tailscale-User-Login": "owner@example.com"}


@pytest.fixture
def logs(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", OWNER["Tailscale-User-Login"])
    app = create_app(tmp_path)
    with TestClient(app) as client:
        yield client, app.state.controller.store, tmp_path


def add_run(store, key, repo, pr, attempt=1):
    rid = key * 32
    store.execute(
        "INSERT INTO runs (id,repo,pr,head,base,attempt,state,created,started,finished,snapshot,config) "
        "VALUES (?, ?, ?, 'head', 'base', ?, 'success', 1, 2, 3, '{}', '{}')",
        (rid, repo, pr, attempt),
    )
    return rid


def query(client, **params):
    response = client.get("/api/logs/events", params=params, headers=OWNER)
    assert response.status_code == 200, response.text
    return response.json()


def test_combined_timeline_searches_legacy_services_runs_and_update(logs):
    client, store, root = logs
    rid = add_run(store, "a", "owner/repo", 8, 2)
    store.append_events([(rid, 10, "Test", "unit", "warning", "Slow request")])
    directory = root / "service-logs"
    directory.mkdir()
    (directory / "worker.log").write_text("1970-01-01T00:00:08Z [ERROR] Older service output\nTrace line\n")
    sha = "b" * 40
    record = logging.makeLogRecord(
        {
            **log_context("merge", repo="owner/repo", pr=8, merge=sha),
            "name": "localci.dashboard",
            "levelname": "INFO",
            "created": 9,
            "msecs": 0,
            "msg": "GitHub confirmed the pull request merge",
        }
    )
    formatter = ServiceFormatter("%(asctime)s.%(msecs)03dZ [%(levelname)s] %(message)s", "%Y-%m-%dT%H:%M:%S")
    (directory / "dashboard.log").write_text(formatter.format(record) + "\n")
    updater.save(store, {"state": "failed", "finished": 7, "log": "warning: fixture update"})

    assert client.get("/api/logs/events").status_code == 403
    assert client.get("/api/logs/events?before=invalid", headers=OWNER).status_code == 400
    events = query(client)["events"]
    assert [event["source"] for event in events] == ["run", "dashboard", "worker", "update", "update"]
    filtered = query(client, level=["info", "error", "warning"], exclude_level=["info", "warning"])
    assert [entry["level"] for entry in filtered["events"]] == ["error", "error"]
    assert events[2]["message"] == "Older service output\nTrace line"
    assert events[2]["level"] == "error" and events[2]["pr"] is None
    assert [event["source"] for event in query(client, q="owner/repo #8")["events"]] == ["run", "dashboard"]
    assert query(client, q="warning workflow test unit")["events"][0]["run"] == rid
    assert query(client, q="merge #8")["events"][0]["merge"] == sha
    assert (
        query(client, repo="OWNER/REPO", pr=8, attempt=2, level="warning", tag="test")["events"][0]["run"]
        == rid
    )
    assert query(client, merge=sha[:12].upper())["events"][0]["tag"] == "merge"
    assert query(client, source="service", q="slow")["events"] == []


def test_bounded_cursor_keeps_older_matches_and_duplicate_timestamps(logs, monkeypatch):
    client, store, root = logs
    monkeypatch.setattr(log_timeline, "SCAN_SIZE", 2)
    monkeypatch.setattr(log_timeline, "PAGE_SIZE", 2)
    first = add_run(store, "a", "owner/repo", 12)
    second = add_run(store, "b", "owner/repo", 13)
    store.append_events(
        [
            (first, 3, "test", "", "info", "Needle across runs"),
            (second, 4, "test", "", "warning", "Needle again"),
            (first, 5, "test", "", "info", "Earlier ID at same timestamp"),
            (second, 5, "test", "", "info", "Later ID at same timestamp"),
        ]
    )
    page = query(client, source="run", q="needle")
    assert page["events"] == [] and page["next"]
    older = query(client, source="run", q="needle", before=page["next"])
    assert [entry["pr"] for entry in older["events"]] == [13, 12]
    assert older["next"] is None
    newer = query(client)
    assert [entry["pr"] for entry in newer["events"]] == [13, 12]
    assert len(query(client, before=newer["next"])["events"]) == 2


def test_raw_only_runs_are_indexed_without_becoming_report_evidence(logs):
    client, store, root = logs
    rid = add_run(store, "a", "owner/historic", 10)
    directory = root / "logs"
    directory.mkdir()
    (directory / f"{rid}.log").write_text("1970-01-01T00:00:12+00:00 warning: historical artifact\n")
    assert log_timeline.index_legacy_run(root, store)
    assert not log_timeline.index_legacy_run(root, store)
    assert not store.rows("SELECT id FROM run_events")
    event = query(client, source="all", q="historical artifact")["events"][0]
    assert (event["timestamp"], event["tag"], event["level"], event["pr"]) == (
        12,
        "legacy-output",
        "warning",
        10,
    )
    assert query(client, source="run", run=rid)["events"][0]["run"] == rid
    exported = client.get("/api/logs/export", headers=OWNER)
    assert "historical artifact" in exported.text


def test_update_timeline_redacts_before_splitting_lines():
    value = "fixture-secret-token"
    entries = log_timeline.update_entries({"log": json.dumps({"password": value})}, [value])
    assert value not in next(entries).message


def test_pause_event_keeps_its_pr_in_filtered_results(logs):
    client, _, root = logs
    directory = root / "service-logs"
    directory.mkdir()
    metadata = json.dumps({"repo": "owner/repo", "pr": "8", "tag": "pr-pause"})
    (directory / "dashboard.log").write_text(f"1970-01-01T00:00:08Z [INFO]\t{metadata}\tPaused\n")
    event = query(client, pr=8, tag="pr-pause")["events"][0]
    assert (event["repo"], event["pr"]) == ("owner/repo", 8)


def test_legacy_index_retries_a_temporarily_unreadable_run(logs, monkeypatch):
    import errno

    _, store, root = logs
    rid = add_run(store, "a", "owner/historic", 10)
    log_directory = root / "logs"
    log_directory.mkdir()
    (log_directory / f"{rid}.log").write_text("retained output")

    def temporarily_unavailable(path):
        raise OSError(errno.EIO, "temporary read error")

    with monkeypatch.context() as patch:
        patch.setattr(log_timeline, "open_log", temporarily_unavailable)
        with pytest.raises(OSError, match="temporary read error"):
            log_timeline.index_legacy_run(root, store)
    assert not store.rows("SELECT run_id FROM legacy_log_imports")
    assert log_timeline.index_legacy_run(root, store)
    assert store.rows("SELECT message FROM legacy_log_events") == [{"message": "retained output"}]
