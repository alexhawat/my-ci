import asyncio
import json
import sqlite3
import time
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from localci.app import Controller, create_app
from localci.dashboard import github_checks
from localci.github import GitHub, GitHubError
from localci.runner import Runner
from localci.store import Store
from localci.telemetry import memory_bytes

WORKFLOW = (
    "on: pull_request\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hello\n"
)
PATH = ".github/workflows/ci.yml"


def pr(n=1):
    return {
        "number": n,
        "title": "Test <script>",
        "state": "open",
        "draft": False,
        "head": {"sha": "a" * 40, "ref": "feature", "repo": {"full_name": "o/r"}},
        "base": {"sha": "b" * 40, "repo": {"full_name": "o/r"}},
        "user": {"login": "o"},
    }


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.capacity = {"cpus": 32, "memory_gb": 125}
    # An installation that has added mergeCraft in Settings.
    controller.store.save_integrations({"mergecraft": True})
    controller.store.discover(
        [
            {
                "full_name": "o/r",
                "private": True,
                "html_url": "https://github.com/o/r",
                "default_branch": "main",
            }
        ]
    )
    with TestClient(
        app, headers={"Tailscale-User-Login": "owner@example.com", "Origin": controller.base_url}
    ) as http:
        yield http, controller


@pytest.mark.parametrize(
    ("step", "review"),
    [
        ("run: echo mergeCraft", False),
        ("uses: actions/checkout@v6", False),
        ("uses: alexhawat/mergeCraft@main", True),
        ("uses: ./.github/actions/mergecraft", True),
    ],
)
def test_workflow_picker_recognizes_review_action_steps(client, step, review):
    http, controller = client
    content = "name: CI with mergeCraft mentioned\n# mergeCraft is a separate toggle\n" + WORKFLOW
    controller.github.content = AsyncMock(return_value=content.replace("run: echo hello", step))
    controller.github.request = AsyncMock(return_value=[{"type": "file", "path": PATH, "name": "ci.yml"}])
    (item,) = http.get("/api/repos/o/r/workflows").json()
    assert item["pr"] and item["review"] is review


def test_workflow_versions_are_local_immutable_snapshots(client):
    http, c = client
    c.github.request = AsyncMock(return_value={"sha": "c" * 40})
    c.github.content = AsyncMock(return_value=WORKFLOW)
    imported = http.get("/api/repos/o/r/workflow", params={"path": PATH}).json()
    assert imported["version"] == 0 and imported["source_ref"] == "c" * 40
    payload = {"path": PATH, "content": WORKFLOW, "source_ref": imported["source_ref"], "expected_version": 0}
    assert http.put("/api/repos/o/r/workflow", json=payload).json()["version"] == 1
    rid = c.store.enqueue("o/r", pr(), {"workflows": [PATH]})
    payload.update(content=WORKFLOW.replace("hello", "second"), expected_version=1)
    assert http.put("/api/repos/o/r/workflow", json=payload).json()["version"] == 2
    snapshot = json.loads(c.store.rows("SELECT config FROM runs WHERE id=?", (rid,))[0]["config"])
    assert snapshot["workflow_overrides"][PATH]["version"] == 1
    assert "second" not in snapshot["workflow_overrides"][PATH]["content"]
    assert http.put("/api/repos/o/r/workflow", json=payload).status_code == 409
    assert http.delete("/api/repos/o/r/workflow", params={"path": PATH}).status_code == 200
    assert http.get("/api/repos/o/r/workflow", params={"path": PATH}).json()["version"] == 0
    assert (
        http.get("/api/repos/o/r/workflow", params={"path": PATH, "version": 1}).json()["content"] == WORKFLOW
    )
    assert all(call.args[0] == "GET" for call in c.github.request.call_args_list)


def test_workflow_validation_and_protected_routes(client):
    http, c = client
    for path, content in [
        ("../../evil.yml", WORKFLOW),
        (PATH, "not yaml"),
        (PATH, WORKFLOW.replace("pull_request", "push")),
    ]:
        assert http.put(
            "/api/repos/o/r/workflow", json={"path": path, "content": content, "source_ref": "main"}
        ).status_code in {400, 422}
    assert http.put("/api/execution", json={}, headers={"Origin": "https://evil.test"}).status_code == 403
    assert http.get("/api/analytics", headers={"Tailscale-User-Login": "other"}).status_code == 403


def test_execution_bounds_and_config_preservation(client):
    http, c = client
    valid = {
        "max_parallel_runs": 3,
        "cpus_per_run": 8,
        "memory_gb_per_run": 24,
        "paused": False,
        "max_retries": 2,
    }
    assert http.put("/api/execution", json=valid).status_code == 200
    assert http.get("/api/execution").json()["settings"] == valid
    lowered = {**valid, "max_parallel_runs": 2}
    assert http.put("/api/execution", json=lowered).json()["settings"] == lowered
    assert http.get("/api/state").json()["execution"] == lowered
    assert http.put("/api/execution", json={**valid, "max_parallel_runs": 8}).status_code == 400
    assert http.put("/api/execution", json={**valid, "memory_gb_per_run": 64}).status_code == 400
    assert http.put("/api/execution", json={**valid, "max_parallel_runs": 0}).status_code == 422
    assert http.put("/api/repos/o/r", json={"job_parallelism": 4, "timeout": 600}).status_code == 200
    assert json.loads(c.store.repo("o/r")["config"])["job_parallelism"] == 4


def test_queue_counts_include_active_runs_outside_recent_history(client):
    http, controller = client
    store = controller.store
    store.enqueue("o/r", pr(), {})
    store.claim()
    for number in range(2, 103):
        store.enqueue("o/r", pr(number), {})
    state = http.get("/api/state").json()
    assert len(state["runs"]) == 100
    assert all(run["state"] == "queued" for run in state["runs"])
    assert state["queue"] == {"running": 1, "queued": 101}


def test_logs_export_timestamp_and_usage(client):
    http, c = client
    rid = c.store.enqueue("o/r", pr(), {"workflows": []})
    run = c.store.claim()
    r = Runner(c.store, c.github, c.root, lambda *_: {})
    r.run = run
    r.log_path = c.root / "logs" / f"{rid}.log"
    r.sensitive = ["private-value"]
    r.step("ci.yml", "running")
    r.log("[Build/test] failure private-value\n")
    r.step("ci.yml", "failure", "failed")
    c.store.usage_sample(rid, 100, 250, 2**30, 4)
    c.store.usage_sample(rid, 105, 100, 2 * 2**30, 5)
    c.store.finish(rid, "failure", "Fixture")
    events = http.get(f"/api/runs/{rid}/events").json()
    assert (
        events[0]["job"] == "Build/test" and events[0]["phase"] == "ci.yml" and events[0]["level"] == "error"
    )
    assert events[0]["timestamp"] > 0 and events[0]["message"] == "failure [redacted]"
    text = http.get(f"/api/runs/{rid}/download-log")
    assert "attachment" in text.headers["content-disposition"] and "private-value" not in text.text
    assert "T" in text.text[:11] and "+00:00" in text.text
    details = http.get(f"/api/runs/{rid}").json()
    assert details["branch"] == "feature" and details["actor"] == "o" and details["attempt"] == 1
    assert details["steps"][0]["finished"] >= details["steps"][0]["started"]
    assert details["usage"]["cpu_seconds"] == 15 and details["usage"]["peak_memory_bytes"] == 2 * 2**30
    totals = http.get("/api/analytics").json()["totals"]
    assert totals["runs"] == 1 and totals["cpu_minutes"] == 0.25 and totals["failure"] == 1
    # Compact aggregates survive normal log retention; resource samples do not.
    c.store.execute("UPDATE runs SET finished=?,published=1 WHERE id=?", (time.time() - 15 * 86400, rid))
    c.prune()
    assert not c.store.rows("SELECT * FROM run_events")
    assert not c.store.rows("SELECT * FROM resource_samples")
    assert http.get("/api/analytics").json()["totals"]["cpu_minutes"] == 0.25


def test_v1_migration_backup_and_restore(tmp_path):
    path = tmp_path / "localci.db"
    store = Store(path)
    rid = store.enqueue("o/r", pr(), {})
    with sqlite3.connect(path) as db:
        for table in ("settings", "workflow_versions", "run_events", "resource_samples", "run_usage"):
            db.execute(f"DROP TABLE {table}")
        db.execute("PRAGMA user_version=1")
    migrated = Store(path)
    assert migrated.rows("SELECT id FROM runs")[0]["id"] == rid
    backup = path.with_suffix(".pre-v2.sqlite")
    assert backup.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(backup) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT id FROM runs").fetchone()[0] == rid
    migrated.save_workflow("o/r", PATH, WORKFLOW, "base")
    migrated.backup(tmp_path / "backup.sqlite")
    assert (
        Store(tmp_path / "backup.sqlite").rows("SELECT content FROM workflow_versions")[0]["content"]
        == WORKFLOW
    )


@pytest.mark.parametrize(
    "value,expected",
    [("1.25GiB", int(1.25 * 2**30)), ("512MiB", 512 * 2**20), ("12.3MB", 12300000), ("0B", 0), ("broken", 0)],
)
def test_docker_memory_units(value, expected):
    assert memory_bytes(value) == expected


async def test_scheduler_parallel_slots_drain_and_resource_reservation(tmp_path):
    c = Controller(tmp_path)
    c.capacity = {"cpus": 32, "memory_gb": 125}
    c.store.save_settings(
        {"max_parallel_runs": 1, "cpus_per_run": 24, "memory_gb_per_run": 24, "paused": False}
    )
    for n in range(1, 5):
        c.store.enqueue("o/r", pr(n), {})
    started = []
    release = asyncio.Event()

    async def execute(run):
        started.append(run)
        await release.wait()
        c.store.finish(run["id"], "success", "done")

    async def until(predicate):
        # The scheduler polls once a second, and a pass on a busy runner can outlast
        # a fixed margin over that period: wait for the starts instead of timing them.
        async with asyncio.timeout(5):
            while not predicate():  # noqa: ASYNC110  (observes the scheduler loop from outside)
                await asyncio.sleep(0.05)

    c.execute_run = execute
    task = asyncio.create_task(c.schedule())
    try:
        await until(lambda: len(started) == 1)
        # New 3x8 plan is valid, but cannot overlap a prior 24-CPU worker.
        c.store.save_settings(
            {"max_parallel_runs": 3, "cpus_per_run": 8, "memory_gb_per_run": 24, "paused": False}
        )
        await asyncio.sleep(1.1)
        assert len(started) == 1
        release.set()
        await until(lambda: len(started) == 4)
        assert all(json.loads(r["config"])["execution"]["cpus_per_run"] == 8 for r in started[1:])
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_scheduler_pause_and_live_parallel_limit(tmp_path):
    c = Controller(tmp_path)
    c.capacity = {"cpus": 32, "memory_gb": 125}
    settings = {"max_parallel_runs": 2, "cpus_per_run": 8, "memory_gb_per_run": 24, "paused": False}
    c.store.save_settings(settings)
    for n in range(4):
        c.store.enqueue("o/r", pr(n), {})
    started = []
    release = asyncio.Event()

    async def execute(run):
        started.append(run)
        await release.wait()
        c.store.finish(run["id"], "success", "done")

    c.execute_run = execute
    task = asyncio.create_task(c.schedule())
    try:
        async with asyncio.timeout(5):
            while len(started) < 2:  # noqa: ASYNC110  (observes the scheduler loop from outside)
                await asyncio.sleep(0.05)
        c.store.save_settings({**settings, "paused": True})
        release.set()
        await asyncio.sleep(1.1)
        assert len(started) == 2
        assert len(c.store.rows("SELECT id FROM runs WHERE state='queued'")) == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_final_usage_is_idempotent(tmp_path):
    store = Store(tmp_path / "db")
    rid = store.enqueue("o/r", pr(), {})
    store.claim()
    store.finish(rid, "success", "done")
    before = store.rows("SELECT * FROM run_usage")[0]
    store.finish(rid, "error", "late failure")
    assert store.rows("SELECT * FROM run_usage")[0] == before
    assert store.rows("SELECT state FROM runs")[0]["state"] == "success"


def test_pr_tab_includes_all_open_enabled_prs_with_current_revision_status(client):
    http, c = client
    assert (
        http.put("/api/repos/o/r", json={"enabled": True, "review": True, "github_auth": "gh"}).status_code
        == 200
    )
    c.store.discover([{"full_name": "o/disabled", "private": True, "default_branch": "main"}])
    items = [pr(i) for i in range(1, 105)]
    items[0]["draft"] = True
    items[1]["head"]["repo"]["full_name"] = "fork/r"
    items[2]["state"] = "closed"
    items[3].update(created_at="2026-11-12T10:00:00Z", updated_at="2026-11-13T11:00:00Z")
    c.store.replace_prs("o/r", items)
    c.store.replace_prs("o/disabled", [pr(1)])
    rid = c.store.enqueue("o/r", pr(4), {})
    c.store.finish(rid, "success", "passed")
    data = http.get("/api/prs").json()
    assert len(data["prs"]) == 103
    assert all(p["repo"] == "o/r" for p in data["prs"])
    by_number = {p["number"]: p for p in data["prs"]}
    assert by_number[1]["draft"] and "not scheduled" in by_number[1]["ci_eligibility"]
    assert by_number[2]["fork"] and "not scheduled" in by_number[2]["ci_eligibility"]
    assert 3 not in by_number
    assert by_number[4]["latest_run"]["current"] is True
    assert by_number[4]["latest_run"]["id"] == rid
    assert by_number[4]["url"] == "https://github.com/o/r/pull/4"
    assert data["prs"][0]["number"] == 4
    items[3]["head"]["sha"] = "c" * 40
    c.store.replace_prs("o/r", items)
    c.store.execute("UPDATE repos SET error='GitHub returned HTTP 403' WHERE name='o/r'")
    changed = http.get("/api/prs").json()
    assert not next(p for p in changed["prs"] if p["number"] == 4)["latest_run"]["current"]
    assert changed["errors"] == [{"name": "o/r", "error": "GitHub returned HTTP 403"}]
    assert http.get("/api/prs", headers={"Tailscale-User-Login": "stranger"}).status_code == 403
    assert http.put("/api/repos/o/r", json={"enabled": False}).status_code == 200
    assert http.get("/api/prs").json()["prs"] == []


def test_pr_latest_run_carries_the_mergecraft_step_summary(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"enabled": True, "review": True}).status_code == 200
    c.store.replace_prs("o/r", [pr(1), pr(2)])
    reviewed = c.store.enqueue("o/r", pr(1), {})
    steps = [
        {"name": "ci.yml", "state": "success"},
        {
            "name": "mergeCraft",
            "state": "cancelled",
            "never_started": True,
            "message": "Cancelled by operator",
        },
    ]
    c.store.execute("UPDATE runs SET steps=? WHERE id=?", (json.dumps(steps), reviewed))
    c.store.finish(reviewed, "cancelled", "Cancelled by operator")
    plain = c.store.enqueue("o/r", pr(2), {})
    c.store.execute("UPDATE runs SET steps=? WHERE id=?", (json.dumps(steps[:1]), plain))
    c.store.finish(plain, "success", "passed")
    by_number = {p["number"]: p["latest_run"] for p in http.get("/api/prs").json()["prs"]}
    assert by_number[1]["mergecraft"] == {
        "state": "cancelled",
        "non_blocking_findings": 0,
        "never_started": True,
        "message": "Cancelled by operator",
    }
    assert "mergecraft" not in by_number[2]
    assert all("steps" not in run for run in by_number.values())


def test_pr_refresh_replaces_closed_prs_atomically(client):
    _, c = client
    c.store.replace_prs("o/r", [pr(1), pr(2)])
    with pytest.raises(sqlite3.IntegrityError):
        c.store.replace_prs("o/r", [pr(3), pr(3)])
    assert [r["number"] for r in c.store.rows("SELECT number FROM prs ORDER BY number")] == [1, 2]
    c.store.replace_prs("o/r", [pr(2)])
    assert [r["number"] for r in c.store.rows("SELECT number FROM prs")] == [2]


def test_retry_api_and_history_share_the_configured_limit(client):
    http, c = client
    c.store.execute("UPDATE repos SET enabled=1 WHERE name='o/r'")
    c.github.request = AsyncMock(return_value=pr())
    rid = c.store.enqueue("o/r", pr(), {})
    c.store.finish(rid, "failure", "fixture")
    for _ in range(2):
        response = http.post(f"/api/runs/{rid}/retry")
        assert response.status_code == 200
        c.store.finish(response.json()["id"], "failure", "fixture")
    response = http.post(f"/api/runs/{rid}/retry")
    assert response.status_code == 409 and "3 attempts" in response.json()["detail"]
    runs = http.get("/api/state").json()["runs"]
    assert all(r["retry_limit_reached"] and r["retries_remaining"] == 0 for r in runs)
    settings = http.get("/api/execution").json()["settings"]
    assert settings["max_retries"] == 2
    assert http.put("/api/execution", json=settings | {"max_retries": 6}).status_code == 422
    assert http.put("/api/execution", json=settings | {"max_retries": 0}).status_code == 200
    assert http.post(f"/api/runs/{rid}/retry").status_code == 409
    assert http.put("/api/execution", json=settings | {"max_retries": 3}).status_code == 200
    assert http.post(f"/api/runs/{rid}/retry").json()["id"]


def test_state_needs_decision_lists_retry_exhausted(client):
    http, c = client
    c.store.execute("UPDATE repos SET enabled=1 WHERE name='o/r'")
    c.github.request = AsyncMock(return_value=pr())
    c.store.replace_prs("o/r", [pr(1)])
    rid = c.store.enqueue("o/r", pr(1), {})
    c.store.finish(rid, "failure", "fixture")
    for _ in range(2):
        response = http.post(f"/api/runs/{rid}/retry")
        assert response.status_code == 200
        c.store.finish(response.json()["id"], "failure", "fixture")
        rid = response.json()["id"]
    state = http.get("/api/state").json()
    assert isinstance(state["needs_decision"], list)
    assert any(row["kind"] == "retry_exhausted" and row["pr"] == 1 for row in state["needs_decision"])


def test_overview_latest_per_repo_pr_is_selected_before_history_limit(client):
    http, c = client
    older = c.store.enqueue("o/r", pr(2), {})
    other_repo = c.store.enqueue("other/repo", pr(1), {})
    newest = None
    for index in range(101):
        revision = pr(1)
        revision["head"]["sha"] = f"{index:040x}"
        newest = c.store.enqueue("o/r", revision, {})
    result = http.get("/api/state").json()
    assert len(result["runs"]) == 100
    assert older not in {r["id"] for r in result["runs"]}
    assert [r["id"] for r in result["latest_runs"]] == [newest, other_repo, older]
    assert len({(r["repo"], r["pr"]) for r in result["latest_runs"]}) == 3


def test_overview_backfills_and_persists_confirmed_merges(client):
    http, c = client
    c.store.execute("UPDATE repos SET enabled=1 WHERE name='o/r'")
    c.store.replace_prs("o/r", [pr(3)])
    for number in (1, 2, 3):
        c.store.enqueue("o/r", pr(number), {})
    other_head = pr(1)
    other_head["head"]["sha"] = "c" * 40
    c.store.enqueue("o/r", other_head, {})
    c.store.enqueue("other/repo", pr(1), {})

    def lookup(method, path, *, timeout):
        assert method == "GET" and timeout == 5
        assert path in {"repos/o/r/pulls/1", "repos/o/r/pulls/2", "repos/other/repo/pulls/1"}
        return {
            "state": "closed",
            "merged_at": "2026-11-14T11:00:00Z" if path == "repos/o/r/pulls/1" else None,
        }

    c.github.request = AsyncMock(side_effect=lookup)
    assert not any(r["pr_merged"] for r in http.get("/api/state").json()["runs"])
    c.github.request.assert_not_called()
    asyncio.run(c.sync_dashboard_pr_statuses())
    asyncio.run(c.sync_dashboard_pr_statuses())  # Worker wakes do not bypass throttling.
    assert c.github.request.call_count == 3
    Store(c.store.path).record_dashboard_pr_status("o/r", 1, False)  # A stale lookup cannot clear a merge.
    result = http.get("/api/state").json()
    assert [(r["repo"], r["pr"]) for r in result["runs"] if r["pr_merged"]] == [("o/r", 1), ("o/r", 1)]
    assert [(r["repo"], r["pr"]) for r in result["latest_runs"] if r["pr_merged"]] == [("o/r", 1)]


def test_closed_prs_are_display_only_cached_and_limited_to_enabled_repos(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"enabled": True, "review": True}).status_code == 200
    c.store.discover([{"full_name": "o/disabled", "private": True, "default_branch": "main"}])
    c.store.replace_prs("o/r", [pr(124)])
    closed, merged = pr(12), pr(13)
    closed.update(state="closed", closed_at="2026-11-14T10:00:00Z")
    merged.update(state="closed", merged_at="2026-11-14T11:00:00Z")
    c.github.pages = AsyncMock(return_value=[closed, merged])
    result = http.get("/api/prs?state=closed").json()
    assert [p["number"] for p in result["prs"]] == [13, 12]
    assert all(
        p["state"] == "closed" and p["ci_eligibility"] == "Closed — not scheduled" for p in result["prs"]
    )
    assert result["prs"][0]["merged"] and not result["prs"][1]["merged"]
    assert http.get("/api/prs?state=closed").json()["prs"] == result["prs"]
    c.github.pages.assert_awaited_once_with(
        "repos/o/r/pulls?state=closed&sort=updated&direction=desc", max_pages=2, truncate=True
    )
    assert [p["number"] for p in http.get("/api/prs").json()["prs"]] == [124]
    assert c.store.rows("SELECT * FROM runs") == []
    http.put("/api/repos/o/r", json={"enabled": False})
    assert http.get("/api/prs?state=closed").json()["prs"] == []
    assert http.get("/api/prs?state=invalid").status_code == 422


async def test_simultaneous_closed_pr_requests_share_one_fetch_per_repository(tmp_path, monkeypatch):
    import asyncio

    import httpx

    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    monkeypatch.setenv("LOCALCI_URL", "https://machine.example:9443")
    app = create_app(tmp_path, background=False)
    c = app.state.controller
    for name in ("o/r", "o/second"):
        c.store.discover([{"full_name": name, "private": True, "default_branch": "main"}])
    c.store.execute("UPDATE repos SET enabled=1")
    release, running, peak, calls = asyncio.Event(), 0, 0, []

    async def pages(path, **_):
        nonlocal running, peak
        calls.append(path)
        running += 1
        peak = max(peak, running)
        if running == 2:
            release.set()
        await release.wait()
        running -= 1
        return []

    c.github.pages = pages
    transport = httpx.ASGITransport(app=app)
    headers = {"Tailscale-User-Login": "owner@example.com"}
    async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers) as http:
        requests = [asyncio.create_task(http.get("/api/prs?state=closed")) for _ in range(5)]
        # Both fetches must overlap. Bound the wait if a regression serializes them.
        responses = await asyncio.wait_for(asyncio.gather(*requests), timeout=10)
        assert all(r.status_code == 200 for r in responses)
    # One request per repository, and the two repositories were fetched at the same time.
    assert sorted(calls) == sorted(
        f"repos/{n}/pulls?state=closed&sort=updated&direction=desc" for n in ("o/r", "o/second")
    )
    assert peak == 2
    c.store.close()


def test_failed_closed_pr_refresh_keeps_the_time_of_the_last_success(client, monkeypatch):
    import localci.dashboard as module

    http, c = client
    assert http.put("/api/repos/o/r", json={"enabled": True, "review": True}).status_code == 200
    closed = pr(12)
    closed.update(state="closed", closed_at="2026-11-14T10:00:00Z")
    c.github.pages = AsyncMock(return_value=[closed])
    first = http.get("/api/prs?state=closed").json()
    now = module.time.time()
    monkeypatch.setattr(module.time, "time", lambda: now + 120)  # The cache is stale.
    c.github.pages = AsyncMock(side_effect=RuntimeError("GitHub returned HTTP 403"))
    second = http.get("/api/prs?state=closed").json()
    assert [p["number"] for p in second["prs"]] == [12] and second["errors"]
    # The time of the last success (within the first request), not of the failed attempt.
    assert abs(second["last_poll"] - first["last_poll"]) < 5 and second["last_poll"] < now + 60


def test_closed_pr_fetch_failure_is_reported_without_changing_open_snapshot(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"enabled": True, "review": True}).status_code == 200
    c.store.replace_prs("o/r", [pr(124)])
    c.github.pages = AsyncMock(side_effect=RuntimeError("GitHub returned HTTP 403"))
    result = http.get("/api/prs?state=closed").json()
    assert result["prs"] == []
    assert result["errors"] == [{"name": "o/r", "error": "GitHub returned HTTP 403"}]
    assert len(http.get("/api/prs").json()["prs"]) == 1


def test_threshold_is_validated_and_snapshotted_for_new_runs(client):
    http, c = client
    for invalid in ("off", "critical", "MAJOR", None):
        assert http.put("/api/repos/o/r", json={"review_failure_threshold": invalid}).status_code == 422
    for number, threshold in enumerate(("major", "minor", "trivial"), start=1):
        assert (
            http.put(
                "/api/repos/o/r", json={"review": True, "review_failure_threshold": threshold}
            ).status_code
            == 200
        )
        config = json.loads(c.store.repo("o/r")["config"])
        rid = c.store.enqueue("o/r", pr(number), config)
        saved = json.loads(c.store.rows("SELECT config FROM runs WHERE id=?", (rid,))[0]["config"])
        assert saved["review_failure_threshold"] == threshold and saved["review_policy_version"] == 1
    http.put("/api/repos/o/r", json={"review_failure_threshold": "major"})
    assert (
        json.loads(c.store.rows("SELECT config FROM runs WHERE id=?", (rid,))[0]["config"])[
            "review_failure_threshold"
        ]
        == "trivial"
    )


def test_operator_token_ceiling_validation_and_run_snapshot(client):
    http, c = client
    for invalid in (0, -1, 100_000_001, 1.5, True, "5000000"):
        assert http.put("/api/repos/o/r", json={"review_token_ceiling": invalid}).status_code == 422
    assert (
        http.put("/api/repos/o/r", json={"review": True, "review_token_ceiling": 5_000_000}).status_code
        == 200
    )
    config = json.loads(c.store.repo("o/r")["config"])
    rid = c.store.enqueue("o/r", pr(), config)
    assert http.put("/api/repos/o/r", json={"review": True, "review_token_ceiling": None}).status_code == 200
    assert json.loads(c.store.repo("o/r")["config"])["review_token_ceiling"] is None
    assert (
        json.loads(c.store.rows("SELECT config FROM runs WHERE id=?", (rid,))[0]["config"])[
            "review_token_ceiling"
        ]
        == 5_000_000
    )


def remote_pr(number=1, head="a" * 40, contexts=(), **extra):
    return {
        "number": number,
        "headRefOid": head,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": None,
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "oid": head,
                        "statusCheckRollup": {
                            "contexts": {"totalCount": len(contexts), "nodes": list(contexts)}
                        },
                    }
                }
            ]
        },
        **extra,
    }


def check_run(name, status="COMPLETED", conclusion="SUCCESS", workflow_name="CI"):
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "detailsUrl": f"https://github.com/o/r/actions/runs/1/job/{name}",
        "checkSuite": {"workflowRun": {"workflow": {"name": workflow_name}}},
    }


def test_open_prs_show_github_checks_without_the_local_ci_status(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"enabled": True, "review": True}).status_code == 200
    draft = pr(2)
    draft["draft"] = True
    c.store.replace_prs("o/r", [pr(1), draft, pr(3)])
    c.github.pull_request_checks = AsyncMock(
        return_value={
            "merge_methods": ["squash", "merge"],
            "prs": {
                1: remote_pr(
                    1,
                    contexts=[
                        check_run("test"),
                        check_run("lint", conclusion="FAILURE"),
                        check_run("deploy", status="IN_PROGRESS", conclusion=None),
                        check_run("my-ci", workflow_name=None),
                        {
                            "__typename": "StatusContext",
                            "context": "my-ci",
                            "state": "SUCCESS",
                            "targetUrl": "https://ci.example.com/?run=1",
                        },
                        # Published before the rename; still this service's own result.
                        check_run("local-ci", workflow_name=None, conclusion="FAILURE"),
                        {
                            "__typename": "StatusContext",
                            "context": "local-ci",
                            "state": "FAILURE",
                            "targetUrl": "https://ci.example.com/?run=0",
                        },
                        {
                            "__typename": "StatusContext",
                            "context": "coverage",
                            "state": "PENDING",
                            "targetUrl": "javascript:alert(1)",
                        },
                    ],
                ),
                # GitHub CI is reported for PRs that never run locally, such as drafts.
                2: remote_pr(2, head="c" * 40, contexts=[check_run("test")], mergeable="CONFLICTING"),
            },
        }
    )
    data = http.get("/api/prs").json()
    by_number = {p["number"]: p for p in data["prs"]}
    github = by_number[1]["github"]
    assert github["state"] == "failure" and github["current"]
    assert github["summary"] == "1 failed · 2 running · 1 passed"
    assert [(check["name"], check["state"]) for check in github["checks"]] == [
        ("CI / lint", "failure"),
        ("CI / deploy", "running"),
        ("coverage", "running"),
        ("CI / test", "success"),
    ]
    assert github["checks"][2]["url"] == ""
    assert by_number[1]["merge_methods"] == ["squash", "merge"]
    assert by_number[2]["github"]["state"] == "success"
    assert by_number[2]["github"]["mergeable"] == "CONFLICTING"
    assert not by_number[2]["github"]["current"]
    assert by_number[3]["github"] is None
    assert data["github_errors"] == []
    # Cached: the dashboard refreshes far more often than GitHub is asked.
    http.get("/api/prs")
    c.github.pull_request_checks.assert_awaited_once_with("o/r")


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        (check_run("my-ci", status="IN_PROGRESS"), "pending"),
        (check_run("my-ci", conclusion="FAILURE"), "failed"),
        (check_run("optional", conclusion="SKIPPED"), "passed"),
        (check_run("advisory", conclusion="NEUTRAL"), "passed"),
        (check_run("unexpected", conclusion="STALE"), "failed"),
    ],
)
def test_head_check_readiness_includes_local_contexts_and_requires_complete_results(extra, expected):
    node = remote_pr(contexts=[check_run("unit"), extra], isDraft=False)
    result = github_checks(node)
    assert result["head_checks"] == expected
    assert result["draft"] is False
    if extra["name"] == "my-ci":
        assert result["state"] == "success"
    contexts = node["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]
    contexts["totalCount"] += 1
    assert github_checks(node)["head_checks"] != "passed"
    node["commits"]["nodes"][0]["commit"]["oid"] = "f" * 40
    assert github_checks(node)["head_checks"] == "unverified"
    assert (
        github_checks(remote_pr(contexts=[check_run("optional", conclusion="SKIPPED")]))["head_checks"]
        == "no_pass"
    )


def test_github_check_failure_is_reported_and_leaves_local_prs_visible(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"enabled": True, "review": True}).status_code == 200
    c.store.replace_prs("o/r", [pr(1)])
    c.github.pull_request_checks = AsyncMock(side_effect=GitHubError(502, "POST", "graphql"))
    data = http.get("/api/prs").json()
    assert [p["github"] for p in data["prs"]] == [None]
    assert data["github_errors"] == [{"name": "o/r", "error": "GitHub returned HTTP 502 for POST graphql"}]
    assert data["errors"] == []


async def test_pull_request_checks_pages_and_orders_merge_methods(tmp_path):
    github = GitHub(tmp_path / "token")
    pages = [
        {
            "repository": {
                "mergeCommitAllowed": True,
                "squashMergeAllowed": True,
                "rebaseMergeAllowed": False,
                "viewerDefaultMergeMethod": "SQUASH",
                "pullRequests": {
                    "pageInfo": {"hasNextPage": page == 1, "endCursor": "next"},
                    "nodes": [{"number": page}],
                },
            }
        }
        for page in (1, 2)
    ]
    github.graphql = AsyncMock(side_effect=pages)
    result = await github.pull_request_checks("o/r")
    assert result == {"merge_methods": ["squash", "merge"], "prs": {1: {"number": 1}, 2: {"number": 2}}}
    assert [call.args[1]["cursor"] for call in github.graphql.await_args_list] == [None, "next"]
    github.request = AsyncMock(return_value={"errors": [{"message": "private detail"}]})
    del github.graphql
    with pytest.raises(RuntimeError, match="^GitHub GraphQL query failed$"):
        await github.graphql("query", {})


def test_merge_button_merges_the_reviewed_commit_and_reports_refusals(client):
    http, c = client
    body = {"sha": "a" * 40, "method": "squash"}
    c.github.merge = AsyncMock(return_value={"merged": True, "sha": "d" * 40})
    assert http.post("/api/repos/o/r/prs/1/merge", json=body).status_code == 400  # Not enabled.
    assert http.put("/api/repos/o/r", json={"enabled": True, "review": True}).status_code == 200
    c.store.replace_prs("o/r", [pr(1), pr(2)])
    rid = c.store.enqueue("o/r", pr(1), {})
    c.github.pull_request_checks = AsyncMock(return_value={"merge_methods": ["squash"], "prs": {}})
    assert len(http.get("/api/prs").json()["prs"]) == 2
    assert http.post("/api/repos/o/r/prs/1/merge", json={**body, "sha": "main"}).status_code == 422
    assert http.post("/api/repos/o/r/prs/1/merge", json={**body, "method": "force"}).status_code == 422
    assert http.post("/api/repos/o/unknown/prs/1/merge", json=body).status_code == 404
    forged = http.post(
        "/api/repos/o/r/prs/1/merge", json=body, headers={"Origin": "https://evil.example.com"}
    )
    assert forged.status_code == 403
    c.github.merge.assert_not_awaited()

    response = http.post("/api/repos/o/r/prs/1/merge", json=body)
    assert response.status_code == 200 and response.json() == {"merged": True, "sha": "d" * 40}
    c.github.merge.assert_awaited_once_with("o/r", 1, "a" * 40, "squash", interactive=True)
    assert [(r["id"], r["pr_merged"]) for r in http.get("/api/state").json()["runs"]] == [(rid, True)]
    # The merged PR leaves the list at once and GitHub is asked again for the rest.
    assert [p["number"] for p in http.get("/api/prs").json()["prs"]] == [2]
    assert c.github.pull_request_checks.await_count == 2

    for status, expected in ((405, 409), (409, 409), (403, 502), (500, 502)):
        c.github.merge = AsyncMock(side_effect=GitHubError(status, "PUT", "repos/o/r/pulls/2/merge"))
        refused = http.post("/api/repos/o/r/prs/2/merge", json=body)
        assert refused.status_code == expected and refused.json()["detail"]
    c.github.merge = AsyncMock(return_value={"merged": False})
    assert http.post("/api/repos/o/r/prs/2/merge", json=body).status_code == 502
    assert [p["number"] for p in http.get("/api/prs").json()["prs"]] == [2]


def test_pr_pause_requires_dashboard_auth_and_blocks_retries(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"enabled": True, "review": True}).status_code == 200
    c.store.replace_prs("o/r", [pr()])
    rid = c.store.enqueue("o/r", pr(), {})
    pause = "/api/repos/o/r/prs/1/pause"
    assert http.post(pause, headers={"Tailscale-User-Login": ""}).status_code == 403
    assert http.post(pause, headers={"Origin": "https://wrong.example"}).status_code == 403
    assert http.post("/api/repos/o/r/prs/2/pause").status_code == 404
    assert http.post(pause).json() == {
        "paused": True,
        "github_actions_pending": False,
        "github_actions": None,
    }
    c.github.request = AsyncMock()
    c.github.pull_request_checks = AsyncMock(return_value={"merge_methods": [], "prs": {}})
    retry = http.post(f"/api/runs/{rid}/retry")
    assert retry.status_code == 409 and "Resume" in retry.json()["detail"]
    c.github.request.assert_not_awaited()
    assert http.get("/api/prs").json()["prs"][0]["paused"]
    state = http.get("/api/state").json()
    assert state["repos"][0]["prs"][0]["paused"]
    assert state["runs"][0]["pr_paused"] and state["runs"][0]["state"] == "cancelled"
    assert http.get(f"/api/runs/{rid}").json()["pr_paused"]
    assert http.post("/api/repos/o/r/prs/1/resume").json()["paused"] is False
    assert http.get("/api/prs").json()["prs"][0]["paused"] is False


def test_pr_pause_preserves_pending_github_control_until_retry_and_cleanup(client, monkeypatch, caplog):
    http, c = client
    c.store.execute(
        "UPDATE repos SET enabled=1,config=? WHERE name='o/r'",
        (json.dumps({"github_actions_pause": True}),),
    )
    c.store.replace_prs("o/r", [pr()])
    rid = c.store.enqueue("o/r", pr(), {})
    success = {"label_synced": True, "cancellation_requests": 1, "unverified_runs": 0, "errors": []}
    failure = {**success, "label_synced": False, "errors": ["Host refused"]}
    remote = AsyncMock(side_effect=[failure, success, failure, success])
    c.github.pull_request_checks = AsyncMock(return_value={"merge_methods": [], "prs": {}})
    monkeypatch.setattr(c.github, "set_pull_request_actions_paused", remote, raising=False)

    pause = "/api/repos/o/r/prs/1/pause"
    resume = "/api/repos/o/r/prs/1/resume"
    with caplog.at_level("INFO", logger="localci.dashboard"):
        assert http.post(pause).json()["github_actions_pending"]
    assert len(caplog.records) == 1
    event = caplog.records[0]
    assert (event.event_tag, event.event_repo, event.event_pr) == ("pr-pause", "o/r", "1")
    assert event.getMessage() == "Paused local workflows for o/r #1 (GitHub Actions synchronization pending)"
    assert http.get("/api/prs").json()["prs"][0]["github_actions_pending"]
    assert http.get("/api/state").json()["runs"][0]["pr_github_actions_pending"]
    assert http.get(f"/api/runs/{rid}").json()["state"] == "cancelled"
    assert http.post(pause).json()["github_actions_pending"] is False
    c.store.execute("UPDATE repos SET config='{}' WHERE name='o/r'")

    assert http.post(resume).json() == {
        "paused": False,
        "github_actions_pending": True,
        "github_actions": failure,
    }
    row = http.get("/api/prs").json()["prs"][0]
    assert row["paused"] is False and row["github_actions_pending"]
    assert http.post(resume).json()["github_actions_pending"] is False
    assert http.post(resume).json()["github_actions"] is None
    assert [call.kwargs["paused"] for call in remote.await_args_list] == [True, True, False, False]


# ---------------------------------------------------------------- lanes (plan 0001, spec §2, §11)


def lane_rule(**fields):
    return {
        "id": "deps",
        "enabled": True,
        "staging_branch": "dep_test",
        "match": [{"authors": ["dependabot[bot]"]}, {"labels": ["refactor"]}],
        **fields,
    }


def saved_config(c):
    return json.loads(c.store.repo("o/r")["config"])


def test_repo_config_round_trips_lanes_and_keeps_them_for_clients_that_omit_them(client):
    http, c = client
    response = http.put("/api/repos/o/r", json={"watch_only": True, "lanes": [lane_rule()]})
    assert response.status_code == 200
    (stored,) = saved_config(c)["lanes"]
    assert stored["id"] == "deps" and stored["staging_branch"] == "dep_test"
    assert stored["target_branch"] == "" and stored["create_branch"] is True and stored["paused"] is False
    assert stored["match"][1] == {"authors": [], "labels": ["refactor"], "title_regex": "", "head_prefix": ""}
    assert stored["fix"]["deny_paths"] == [".github/workflows/"]
    # Watch-only plus lanes: accepted, and nothing runs locally.
    assert c.store.repo("o/r")["enabled"] == 0 and saved_config(c)["watch_only"] is True
    # A client that does not send lanes (today's repository dialog) keeps them.
    assert http.put("/api/repos/o/r", json={"watch_only": True}).status_code == 200
    assert saved_config(c)["lanes"] == [stored]
    # An explicit empty list removes them.
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": []}).status_code == 200
    assert saved_config(c)["lanes"] == []


@pytest.mark.parametrize(
    ("lanes", "message"),
    [
        (
            [lane_rule(match=[{"title_regex": "^Bump "}])],
            "Title and branch name are written by the pull request's author; add an author or a label",
        ),
        (
            [lane_rule(match=[{}])],
            "A matcher needs at least one of authors, labels, title_regex or head_prefix",
        ),
        ([lane_rule(), lane_rule(staging_branch="other")], "Two lanes use the id deps"),
        ([lane_rule(), lane_rule(id="refactors")], "Two lanes use the staging branch dep_test"),
        (
            [lane_rule(staging_branch="main", target_branch="main")],
            "The staging branch must differ from the target branch",
        ),
        (
            [lane_rule(staging_branch="promote/x")],
            "Staging branch names starting with promote/, lane-fix/ or lane-sync/ are reserved for my-ci",
        ),
        (
            [lane_rule(match=[{"authors": ["a"], "title_regex": "("}])],
            "title_regex is not a valid regular expression",
        ),
        ([lane_rule(fix={"max_attempts": 6})], "Input should be less than or equal to 5"),
        (
            [lane_rule(id=f"l{n}", staging_branch=f"s{n}") for n in range(5)],
            "List should have at most 4 items after validation, not 5",
        ),
    ],
)
def test_repo_config_refuses_invalid_lanes_with_422(client, lanes, message):
    http, c = client
    response = http.put("/api/repos/o/r", json={"watch_only": True, "lanes": lanes})
    assert response.status_code == 422
    assert [error["msg"].removeprefix("Value error, ") for error in response.json()["detail"]] == [message]
    assert "lanes" not in saved_config(c)


def test_lanes_api_shape(client):
    http, c = client
    assert http.get("/api/lanes").json() == {"settings": {"interval_seconds": 60}, "repos": []}
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": [lane_rule()]}).status_code == 200
    c.store.upsert_lane_pr(
        "o/r",
        4,
        lane="deps",
        state="waiting",
        head="a" * 40,
        base="dep_test",
        title="Bump <x>",
        author="dependabot[bot]",
    )
    pass_result = {
        "checked": 5.0,
        "error": "",
        "permission": "",
        "lanes": {"deps": {"error": "", "counts": {"waiting": 1}, "next_promotion": None, "decisions": []}},
    }
    c.store.record_lane_result("o/r", pass_result)
    value = http.get("/api/lanes").json()
    assert value["settings"] == {"interval_seconds": 60}
    (repo,) = value["repos"]
    assert set(repo) == {
        "name",
        "lanes",
        "result",
        "prs",
        "promotions",
        "paused_reasons",
        "left_branches",
        "promote_requested",
        "staging_attempts",
        "fix_spent_today",
    }
    assert repo["left_branches"] == {}
    assert repo["staging_attempts"] == [] and repo["fix_spent_today"] == {"deps": 0.0}
    assert repo["name"] == "o/r" and repo["result"] == pass_result and repo["promotions"] == []
    assert repo["lanes"] == saved_config(c)["lanes"]
    (routed,) = repo["prs"]
    assert routed == {
        "number": 4,
        "lane": "deps",
        "kind": "routed",
        "state": "waiting",
        "reason": "",
        "klass": "",
        "fix_attempts": 0,
        "request": "",
        "head": "a" * 40,
        "base": "dep_test",
        "title": "Bump <x>",
        "author": "dependabot[bot]",
        "created": routed["created"],
        "updated": routed["updated"],
        "attempts": [],
    }
    assert isinstance(routed["created"], float)


def test_lanes_api_lists_only_repositories_with_lanes_and_no_result_as_null(client):
    http, c = client
    c.store.discover(
        [
            {
                "full_name": "o/s",
                "private": True,
                "html_url": "https://github.com/o/s",
                "default_branch": "main",
            }
        ]
    )
    assert http.put("/api/repos/o/s", json={"watch_only": True, "lanes": [lane_rule()]}).status_code == 200
    (repo,) = http.get("/api/lanes").json()["repos"]
    assert repo["name"] == "o/s" and repo["result"] is None and repo["prs"] == []


def test_lane_settings_api(client):
    http, c = client
    assert http.get("/api/lanes/settings").json() == {"interval_seconds": 60}
    for bad in (29, 3601):
        response = http.put("/api/lanes/settings", json={"interval_seconds": bad})
        assert response.status_code == 422
    assert http.put("/api/lanes/settings", json={"interval_seconds": 120}).json() == {"interval_seconds": 120}
    assert c.store.lane_settings() == {"interval_seconds": 120}
    assert http.get("/api/lanes/settings").json() == {"interval_seconds": 120}
    # The same protections as the neighbouring write routes.
    assert (
        http.put(
            "/api/lanes/settings", json={"interval_seconds": 90}, headers={"Origin": "https://evil.test"}
        ).status_code
        == 403
    )
    assert http.get("/api/lanes", headers={"Tailscale-User-Login": "other"}).status_code == 403
    assert http.get("/api/lanes/settings", headers={"Tailscale-User-Login": "other"}).status_code == 403
    assert c.store.lane_settings() == {"interval_seconds": 120}


def test_lanes_api_skips_a_stored_config_that_is_not_an_object(client):
    http, c = client
    c.store.discover(
        [
            {
                "full_name": "a/broken",
                "private": True,
                "html_url": "https://github.com/a/broken",
                "default_branch": "main",
            }
        ]
    )
    c.store.execute("UPDATE repos SET config='null' WHERE name='a/broken'")
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": [lane_rule()]}).status_code == 200
    response = http.get("/api/lanes")
    assert response.status_code == 200
    assert [repo["name"] for repo in response.json()["repos"]] == ["o/r"]


# ---------------------------------------------------------------- promote now (plan 0005, spec §11, D8)

PROMOTE = "/api/repos/o/r/lanes/deps/promote"


def promote_rule(**fields):
    return lane_rule(promote={"enabled": True}, **fields)


def test_promote_now_stores_a_request_and_says_what_happens_next(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": [promote_rule()]}).status_code == 200
    c.github.request = AsyncMock(side_effect=AssertionError("the dashboard never calls GitHub for lanes"))
    response = http.post(PROMOTE)
    assert response.status_code == 200
    assert response.json() == {
        "lane": "deps",
        "requested": True,
        "next": "the next lane pass opens a promotion if dep_test is ahead of its target",
    }
    assert c.store.lane_promotion_requests("o/r") == {"deps"}
    # Asking twice is one request.
    assert http.post(PROMOTE).status_code == 200
    assert c.store.lane_promotion_requests("o/r") == {"deps"}
    c.github.request.assert_not_awaited()
    assert c.store.rows("SELECT * FROM lane_promotions") == []


def test_promote_now_on_a_paused_lane_waits_for_it_to_be_resumed(client):
    http, c = client
    rule = promote_rule(paused=True)
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": [rule]}).status_code == 200
    response = http.post(PROMOTE)
    assert response.status_code == 409
    assert response.json() == {"detail": "Lane deps is paused"}
    assert c.store.lane_promotion_requests("o/r") == set()


def test_promote_now_is_refused_when_the_lane_does_not_promote(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": [lane_rule()]}).status_code == 200
    response = http.post(PROMOTE)
    assert response.status_code == 409
    assert response.json() == {"detail": "Promotion is off for lane deps"}
    assert c.store.lane_promotion_requests("o/r") == set()


def test_promote_now_for_an_unknown_lane_or_repository_is_404(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": [promote_rule()]}).status_code == 200
    missing = http.post("/api/repos/o/r/lanes/other/promote")
    assert missing.status_code == 404 and missing.json() == {"detail": "Unknown lane"}
    unknown = http.post("/api/repos/o/nope/lanes/deps/promote")
    assert unknown.status_code == 404 and unknown.json() == {"detail": "Unknown repository"}
    assert c.store.lane_promotion_requests("o/r") == set()


def test_promote_now_has_the_protections_of_the_neighbouring_write_routes(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": [promote_rule()]}).status_code == 200
    assert http.post(PROMOTE, headers={"Tailscale-User-Login": "other"}).status_code == 403
    assert http.post(PROMOTE, headers={"Tailscale-User-Login": ""}).status_code == 403
    assert http.post(PROMOTE, headers={"Origin": "https://evil.test"}).status_code == 403
    assert c.store.lane_promotion_requests("o/r") == set()


# ---------------------------------------------------------------- an engine pause survives a stale form


def test_a_pause_the_lane_engine_set_survives_saving_a_form_loaded_before_it(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": [promote_rule()]}).status_code == 200
    loaded = saved_config(c)  # the form, opened before the pause
    reason = "staging branch conflicts with main; merge main into it by hand"
    assert c.store.pause_lane("o/r", "deps", reason=reason) is True
    # The stale form is saved: the stored pause stays, the rest of the form is taken.
    stale = {**loaded, "lanes": [{**loaded["lanes"][0], "paused": False, "promote": {"enabled": False}}]}
    assert http.put("/api/repos/o/r", json=stale).status_code == 200
    (lane,) = saved_config(c)["lanes"]
    assert lane["paused"] is True and lane["promote"]["enabled"] is False
    # Only an explicit resume lifts it; a whole-config save never sets it either way.
    assert c.store.resume_lane("o/r", "deps") is True
    assert saved_config(c)["lanes"][0]["paused"] is False
    paused = {**stale, "lanes": [{**stale["lanes"][0], "paused": True}]}
    assert http.put("/api/repos/o/r", json=paused).status_code == 200
    assert saved_config(c)["lanes"][0]["paused"] is False
    # A lane new in the request starts as it is sent.
    added = {
        **stale,
        "lanes": [*stale["lanes"], lane_rule(id="other", staging_branch="other_test", paused=True)],
    }
    assert http.put("/api/repos/o/r", json=added).status_code == 200
    assert [item["paused"] for item in saved_config(c)["lanes"]] == [False, True]


def test_resume_lane_changes_only_that_lanes_pause(client):
    http, c = client
    lanes = [promote_rule(), lane_rule(id="other", staging_branch="other_test", paused=True)]
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": lanes}).status_code == 200
    assert c.store.pause_lane("o/r", "deps", reason="why") is True
    before = saved_config(c)
    assert c.store.resume_lane("o/r", "deps") is True
    after = saved_config(c)
    assert after["lanes"][0]["paused"] is False and after["lanes"][1]["paused"] is True
    after["lanes"][0]["paused"] = True
    assert after == before
    # Resuming a lane that does not exist reports it.
    assert c.store.resume_lane("o/r", "missing") is False


# ---------------------------------------------------------------- lane pause and resume routes


def test_pause_and_resume_routes_round_trip_and_a_config_save_undoes_neither(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": [promote_rule()]}).status_code == 200
    stale = saved_config(c)
    c.github.request = AsyncMock(side_effect=AssertionError("the dashboard never calls GitHub for lanes"))
    response = http.post("/api/repos/o/r/lanes/deps/pause")
    assert response.status_code == 200
    assert response.json() == {"lane": "deps", "paused": True}
    assert saved_config(c)["lanes"][0]["paused"] is True
    (repo,) = http.get("/api/lanes").json()["repos"]
    assert repo["paused_reasons"] == {
        "deps": {"reason": "paused by the operator", "at": pytest.approx(time.time(), abs=60)}
    }
    assert http.put("/api/repos/o/r", json=stale).status_code == 200  # paused: false in the body
    assert saved_config(c)["lanes"][0]["paused"] is True
    assert http.post("/api/repos/o/r/lanes/deps/pause").json() == {"lane": "deps", "paused": True}
    response = http.post("/api/repos/o/r/lanes/deps/resume")
    assert response.status_code == 200
    assert response.json() == {"lane": "deps", "paused": False}
    asked = {**stale, "lanes": [{**stale["lanes"][0], "paused": True}]}
    assert http.put("/api/repos/o/r", json=asked).status_code == 200
    assert saved_config(c)["lanes"][0]["paused"] is False
    assert http.post("/api/repos/o/r/lanes/deps/resume").json() == {"lane": "deps", "paused": False}
    (repo,) = http.get("/api/lanes").json()["repos"]
    assert repo["paused_reasons"] == {}
    c.github.request.assert_not_awaited()


def test_an_operator_pause_keeps_the_reason_the_engine_gave(client):
    http, c = client
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": [promote_rule()]}).status_code == 200
    assert c.store.pause_lane("o/r", "deps", reason="staging branch conflicts with main") is True
    assert http.post("/api/repos/o/r/lanes/deps/pause").status_code == 200
    assert c.store.lane_pause_reasons("o/r")["deps"]["reason"] == "staging branch conflicts with main"


@pytest.mark.parametrize("action", ["pause", "resume"])
def test_pause_and_resume_refuse_an_unknown_lane_or_repository(client, action):
    http, c = client
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": [promote_rule()]}).status_code == 200
    before = saved_config(c)
    unknown = http.post(f"/api/repos/o/r/lanes/nope/{action}")
    assert unknown.status_code == 404 and unknown.json() == {"detail": "Unknown lane"}
    missing = http.post(f"/api/repos/o/missing/lanes/deps/{action}")
    assert missing.status_code == 404 and missing.json() == {"detail": "Unknown repository"}
    assert saved_config(c) == before
    assert c.store.lane_pause_reasons("o/r") == {}


@pytest.mark.parametrize("action", ["pause", "resume"])
def test_pause_and_resume_have_the_protections_of_the_neighbouring_write_routes(client, action):
    http, c = client
    rule = promote_rule(paused=action == "resume")
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": [rule]}).status_code == 200
    before = saved_config(c)
    route = f"/api/repos/o/r/lanes/deps/{action}"
    assert http.post(route, headers={"Tailscale-User-Login": "other"}).status_code == 403
    assert http.post(route, headers={"Tailscale-User-Login": ""}).status_code == 403
    assert http.post(route, headers={"Origin": "https://evil.test"}).status_code == 403
    assert saved_config(c) == before


def test_the_lanes_payload_says_which_lanes_have_a_promote_request_pending(client):
    http, c = client
    lanes = [promote_rule(), lane_rule(id="refactors", staging_branch="ref_test")]
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": lanes}).status_code == 200
    (repo,) = http.get("/api/lanes").json()["repos"]
    assert repo["promote_requested"] == {"deps": False, "refactors": False}
    assert http.post(PROMOTE).status_code == 200
    (repo,) = http.get("/api/lanes").json()["repos"]
    assert repo["promote_requested"] == {"deps": True, "refactors": False}
    assert repo["lanes"] == saved_config(c)["lanes"]
    c.store.consume_lane_promotion_request("o/r", "deps")
    (repo,) = http.get("/api/lanes").json()["repos"]
    assert repo["promote_requested"] == {"deps": False, "refactors": False}


def test_promote_now_checks_promotion_off_before_paused(client):
    http, c = client
    rule = lane_rule(paused=True)  # promotion off and paused
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": [rule]}).status_code == 200
    response = http.post(PROMOTE)
    assert response.status_code == 409
    assert response.json() == {"detail": "Promotion is off for lane deps"}


# ------------------------------------------------------------- lane controls (spec §11)


def lanes_client(client, *, lanes=None):
    """o/r watched, with the example lane and a second lane, and one routed PR per state."""
    http, c = client
    lanes = lanes or [lane_rule(), lane_rule(id="refactors", staging_branch="ref_test")]
    assert http.put("/api/repos/o/r", json={"watch_only": True, "lanes": lanes}).status_code == 200
    for number, state in ((151, "waiting"), (152, "red"), (154, "green"), (155, "parked"), (156, "merged")):
        c.store.upsert_lane_pr(
            "o/r",
            number,
            lane="deps",
            state=state,
            head="a" * 40,
            base="dep_test",
            reason=f"reason of {state}",
            title=f"Bump {number}",
            author="dependabot[bot]",
        )
    c.store.upsert_lane_pr("o/r", 157, lane="deps", state="released", reason="closed")
    c.store.upsert_lane_pr("o/r", 158, lane="refactors", state="parked", base="ref_test")
    c.store.execute("UPDATE lane_prs SET fix_attempts=3 WHERE repo='o/r' AND number IN (155, 158)")
    # Nothing here may reach GitHub: the worker acts on the request at its next pass.
    c.github.request = AsyncMock(side_effect=AssertionError("the dashboard must not call GitHub"))
    c.github.graphql = AsyncMock(side_effect=AssertionError("the dashboard must not call GitHub"))
    return http, c


def lane_row(c, number):
    (row,) = [row for row in c.store.lane_prs("o/r") if row["number"] == number]
    return row


def test_pausing_a_lane_saves_paused_in_the_repository_config_and_nothing_else(client):
    http, c = lanes_client(client)
    before = saved_config(c)
    response = http.post("/api/repos/o/r/lanes/deps/pause")
    assert response.status_code == 200
    assert response.json() == {"lane": "deps", "paused": True}
    after = saved_config(c)
    assert after["lanes"][0]["paused"] is True
    # Only that flag changed: the other lane, the rest of the rule and the config stay.
    after["lanes"][0]["paused"] = False
    assert after == before
    assert c.store.repo("o/r")["enabled"] == 0
    # Routed PRs are left as they were: pausing is not a request on any of them.
    assert {row["number"]: (row["state"], row["request"]) for row in c.store.lane_prs("o/r")}[155] == (
        "parked",
        "",
    )
    c.github.request.assert_not_awaited()


def test_resuming_a_lane_clears_paused(client):
    http, c = lanes_client(client, lanes=[lane_rule(paused=True)])
    response = http.post("/api/repos/o/r/lanes/deps/resume")
    assert response.status_code == 200
    assert response.json() == {"lane": "deps", "paused": False}
    assert saved_config(c)["lanes"][0]["paused"] is False
    # Both are idempotent: the request states the wanted value.
    assert http.post("/api/repos/o/r/lanes/deps/resume").json() == {"lane": "deps", "paused": False}
    assert saved_config(c)["lanes"][0]["paused"] is False


def test_pause_and_resume_reflect_in_the_lanes_payload_at_once(client):
    http, c = lanes_client(client)
    http.post("/api/repos/o/r/lanes/refactors/pause")
    (repo,) = http.get("/api/lanes").json()["repos"]
    assert [(rule["id"], rule["paused"]) for rule in repo["lanes"]] == [("deps", False), ("refactors", True)]


@pytest.mark.parametrize("action", ["pause", "resume", "promote"])
def test_lane_controls_refuse_an_unknown_lane_or_repository(client, action):
    http, c = lanes_client(client)
    before = saved_config(c)
    unknown = http.post(f"/api/repos/o/r/lanes/nope/{action}")
    assert unknown.status_code == 404
    assert unknown.json() == {"detail": "Unknown lane"}
    assert http.post(f"/api/repos/o/missing/lanes/deps/{action}").status_code == 404
    assert saved_config(c) == before


def test_promote_now_is_a_request_and_sends_nothing_to_github(client):
    """Promote now is a stored request (spec §11)."""
    http, c = lanes_client(client, lanes=promoting_lanes())
    before = saved_config(c)
    assert http.post("/api/repos/o/r/lanes/deps/promote").status_code == 200
    assert saved_config(c) == before
    assert lane_row(c, 155)["request"] == ""
    c.github.request.assert_not_awaited()
    c.github.graphql.assert_not_awaited()


def test_retry_sets_the_request_and_nothing_else(client):
    http, c = lanes_client(client)
    before = lane_row(c, 155)
    response = http.post("/api/repos/o/r/lanes/deps/prs/155/retry")
    assert response.status_code == 200
    assert response.json() == {"lane": "deps", "number": 155, "request": "retry"}
    after = lane_row(c, 155)
    assert after["request"] == "retry"
    # The worker clears fix_attempts and takes it out of parked when it consumes the
    # request; the route changes nothing else.
    assert {k: v for k, v in after.items() if k not in ("request", "updated")} == {
        k: v for k, v in before.items() if k not in ("request", "updated")
    }
    assert after["fix_attempts"] == 3 and after["state"] == "parked"
    # The payload shows the pending request; the screen says so until the worker acts.
    (repo,) = http.get("/api/lanes").json()["repos"]
    (routed,) = [row for row in repo["prs"] if row["number"] == 155]
    assert (routed["state"], routed["request"], routed["fix_attempts"]) == ("parked", "retry", 3)
    c.github.request.assert_not_awaited()


def test_release_sets_the_request_and_nothing_else(client):
    http, c = lanes_client(client)
    for number in (151, 152, 154, 155):
        before = lane_row(c, number)
        response = http.post(f"/api/repos/o/r/lanes/deps/prs/{number}/release")
        assert response.status_code == 200
        assert response.json() == {"lane": "deps", "number": number, "request": "release"}
        after = lane_row(c, number)
        assert after["request"] == "release"
        assert (after["state"], after["reason"], after["fix_attempts"], after["base"]) == (
            before["state"],
            before["reason"],
            before["fix_attempts"],
            before["base"],
        )
    c.github.request.assert_not_awaited()


def test_only_a_parked_pr_can_be_retried(client):
    http, c = lanes_client(client)
    for number in (151, 152, 154, 156, 157):
        response = http.post(f"/api/repos/o/r/lanes/deps/prs/{number}/retry")
        assert response.status_code == 409
        assert response.json() == {"detail": "Only a parked pull request can be retried"}
        assert lane_row(c, number)["request"] == ""


def test_a_pr_that_has_left_its_lane_cannot_be_released(client):
    http, c = lanes_client(client)
    for number in (156, 157):
        response = http.post(f"/api/repos/o/r/lanes/deps/prs/{number}/release")
        assert response.status_code == 409
        assert response.json() == {"detail": "This pull request has already left the lane"}
        assert lane_row(c, number)["request"] == ""


@pytest.mark.parametrize("action", ["retry", "release"])
def test_pr_controls_refuse_an_unknown_pr_lane_or_repository(client, action):
    http, c = lanes_client(client)
    missing = http.post(f"/api/repos/o/r/lanes/deps/prs/999/{action}")
    assert missing.status_code == 404
    assert missing.json() == {"detail": "Unknown pull request"}
    # A PR of another lane is not this lane's.
    other = http.post(f"/api/repos/o/r/lanes/deps/prs/158/{action}")
    assert other.status_code == 404
    assert other.json() == {"detail": "Unknown pull request"}
    unknown_lane = http.post(f"/api/repos/o/r/lanes/nope/prs/155/{action}")
    assert unknown_lane.status_code == 404
    assert unknown_lane.json() == {"detail": "Unknown lane"}
    assert http.post(f"/api/repos/o/missing/lanes/deps/prs/155/{action}").status_code == 404
    assert http.post(f"/api/repos/o/r/lanes/deps/prs/0/{action}").status_code == 422
    assert {row["number"]: row["request"] for row in c.store.lane_prs("o/r")} == dict.fromkeys(
        (151, 152, 154, 155, 156, 157, 158), ""
    )


@pytest.mark.parametrize(
    "path",
    [
        "/api/repos/o/r/lanes/deps/pause",
        "/api/repos/o/r/lanes/deps/resume",
        "/api/repos/o/r/lanes/deps/promote",
        "/api/repos/o/r/lanes/deps/prs/155/retry",
        "/api/repos/o/r/lanes/deps/prs/155/release",
    ],
)
def test_lane_writes_are_refused_like_the_neighbouring_write_routes(client, path):
    http, c = lanes_client(client)
    before = (saved_config(c), lane_row(c, 155))
    assert http.post(path, headers={"Tailscale-User-Login": "other"}).status_code == 403
    assert http.post(path, headers={"Tailscale-User-Login": ""}).status_code == 403
    assert http.post(path, headers={"Origin": "https://evil.example.com"}).status_code == 403
    assert (saved_config(c), lane_row(c, 155)) == before


def test_lane_writes_are_not_reachable_with_an_agent_token_alone(client):
    """Agent tokens reach the agent API only; the dashboard routes need the dashboard login."""
    http, c = lanes_client(client)
    response = http.post(
        "/api/repos/o/r/lanes/deps/prs/155/retry",
        headers={"Tailscale-User-Login": "", "Authorization": "Bearer mci_" + "0" * 32 + ".secret"},
    )
    assert response.status_code in (401, 403)
    assert lane_row(c, 155)["request"] == ""


ATTEMPT = "a1" * 16


def add_lane_attempt(c, attempt_id=ATTEMPT, **fields):
    row = {
        "id": attempt_id,
        "repo": "o/r",
        "number": 155,
        "lane": "deps",
        "kind": "fix",
        "head_before": "a" * 40,
        "head_after": "b" * 40,
        "klass": "own",
        "checks": json.dumps(["lint", "unit"]),
        "summary": "Pin <x> to 2.1",
        "outcome": "pushed",
        "cost_usd": 0.42,
        "started": 100.0,
        "finished": 160.0,
        **fields,
    }
    c.store.execute(
        f"INSERT INTO lane_attempts({','.join(row)}) VALUES({','.join('?' * len(row))})",
        tuple(row.values()),
    )
    return row


def test_an_attempt_is_returned_with_its_summary_and_no_log_when_none_was_kept(client):
    http, c = lanes_client(client)
    row = add_lane_attempt(c)
    response = http.get(f"/api/lanes/attempts/{ATTEMPT}")
    assert response.status_code == 200
    body = response.json()
    assert body == {**row, "checks": ["lint", "unit"], "log": ""}
    c.github.request.assert_not_awaited()


def test_an_attempt_log_is_bounded_to_its_end_and_redacted(client):
    http, c = lanes_client(client)
    add_lane_attempt(c)
    for scope, value in (("review", "review-provider-key-value"), ("ci", "ci-only-secret-value")):
        c.store.execute(
            "INSERT INTO secrets VALUES(?,?,?)",
            ("o/r", f"{scope}:FIXTURE_KEY", c.cipher.encrypt(value.encode()).decode()),
        )
    folder = c.root / "lanes" / ATTEMPT
    folder.mkdir(parents=True)
    lines = [f"line {n:06d} of the agent's output" for n in range(12_000)]
    lines[11_990] = "used review-provider-key-value and ci-only-secret-value here"
    (folder / "agent.log").write_text("\n".join(lines) + "\n")
    log = http.get(f"/api/lanes/attempts/{ATTEMPT}").json()["log"]
    assert len(log.encode()) <= 65_536 + 200
    assert log.rstrip("\n").endswith(lines[-1])
    assert "line 000000" not in log
    assert "review-provider-key-value" not in log and "ci-only-secret-value" not in log
    assert "[redacted]" in log


def test_an_attempt_summary_is_redacted_like_its_log(client):
    http, c = lanes_client(client)
    add_lane_attempt(c, summary="Pinned with ci-only-secret-value")
    c.store.execute(
        "INSERT INTO secrets VALUES(?,?,?)",
        ("o/r", "ci:FIXTURE_KEY", c.cipher.encrypt(b"ci-only-secret-value").decode()),
    )
    summary = http.get(f"/api/lanes/attempts/{ATTEMPT}").json()["summary"]
    assert "ci-only-secret-value" not in summary
    assert summary == "Pinned with [redacted]"


def test_an_unknown_attempt_is_404_and_a_path_like_id_reads_no_file(client):
    http, c = lanes_client(client)
    outside = c.root / "lanes" / "secret.log"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("not an attempt")
    add_lane_attempt(c)
    # The route exists and serves a known attempt; only unknown or path-like ids are 404.
    assert http.get(f"/api/lanes/attempts/{ATTEMPT}").status_code == 200
    assert http.get(f"/api/lanes/attempts/{'f' * 32}").status_code == 404
    # Encoded, so the client does not normalise the dot segments away before the route.
    for value in ("..%2Fsecret.log", "%2E%2E", "%2E%2E%2Fsecret.log", "a" * 300):
        response = http.get(f"/api/lanes/attempts/{value}")
        assert response.status_code == 404, value
        assert "not an attempt" not in response.text


def test_the_attempt_route_needs_the_dashboard_login(client):
    http, c = lanes_client(client)
    add_lane_attempt(c)
    assert (
        http.get(f"/api/lanes/attempts/{ATTEMPT}", headers={"Tailscale-User-Login": "other"}).status_code
        == 403
    )


# --------------------------------------------------- a save never changes a lane's pause


def dialog_body(http, name="o/r"):
    """The body the repository dialog sends: the config as /api/state showed it."""
    (repo,) = [repo for repo in http.get("/api/state").json()["repos"] if repo["name"] == name]
    return dict(repo["config"])


def test_a_whole_config_save_keeps_each_lanes_stored_pause(client):
    http, c = lanes_client(client)
    stale = dialog_body(http)  # loaded before the pause, as an open dialog holds it
    assert [lane["paused"] for lane in stale["lanes"]] == [False, False]
    assert http.post("/api/repos/o/r/lanes/deps/pause").status_code == 200
    stale["timeout"] = 6000
    assert http.put("/api/repos/o/r", json=stale).status_code == 200
    after = saved_config(c)
    assert after["timeout"] == 6000
    assert [(lane["id"], lane["paused"]) for lane in after["lanes"]] == [("deps", True), ("refactors", False)]
    # Nor can a request that asks for paused: true pause a lane: only pause and resume do.
    asked = dialog_body(http)
    asked["lanes"] = [{**lane, "paused": not lane["paused"]} for lane in asked["lanes"]]
    assert http.put("/api/repos/o/r", json=asked).status_code == 200
    assert [lane["paused"] for lane in saved_config(c)["lanes"]] == [True, False]
    assert http.post("/api/repos/o/r/lanes/deps/resume").status_code == 200
    assert [lane["paused"] for lane in saved_config(c)["lanes"]] == [False, False]
    assert saved_config(c)["timeout"] == 6000


def test_a_lane_new_in_a_save_starts_with_the_pause_it_is_sent_with(client):
    http, c = lanes_client(client)
    assert http.post("/api/repos/o/r/lanes/deps/pause").status_code == 200
    body = dialog_body(http)
    body["lanes"] = [
        *body["lanes"],
        lane_rule(id="held", staging_branch="held_test", paused=True),
        lane_rule(id="open", staging_branch="open_test", paused=False),
    ]
    assert http.put("/api/repos/o/r", json=body).status_code == 200
    assert [(lane["id"], lane["paused"]) for lane in saved_config(c)["lanes"]] == [
        ("deps", True),
        ("refactors", False),
        ("held", True),
        ("open", False),
    ]


def test_pause_and_resume_are_store_writes_that_change_only_paused(client):
    http, c = lanes_client(client)
    before = saved_config(c)
    assert c.store.pause_lane("o/r", "refactors", reason="the staging branch conflicts with main") is True
    after = saved_config(c)
    assert after["lanes"][1]["paused"] is True
    after["lanes"][1]["paused"] = False
    assert after == before
    assert c.store.pause_lane("o/r", "refactors") is True  # idempotent
    assert c.store.resume_lane("o/r", "refactors") is True
    assert saved_config(c) == before
    assert c.store.resume_lane("o/r", "refactors") is True
    # An unknown lane is reported, and nothing is written.
    assert c.store.pause_lane("o/r", "nope") is False
    assert c.store.resume_lane("o/r", "nope") is False
    assert saved_config(c) == before


@pytest.mark.parametrize("action", ["pause", "resume"])
def test_a_save_that_lands_during_a_pause_or_resume_is_not_lost(client, monkeypatch, action):
    """F2: the pause's read-modify-write is one transaction. A config save that commits
    after the route has looked the lane up, but before the flag is written, is kept; and
    the flag is kept by the save."""
    from localci.agent_operations import persist_repo_config

    http, c = lanes_client(client)
    if action == "resume":
        assert c.store.pause_lane("o/r", "deps") is True
    stale = dialog_body(http)
    original = c.store.repo
    landed: list[int] = []

    def repo_then_a_concurrent_save(name):
        # Every lookup the route makes is raced by a save that commits right after it.
        row = original(name)
        landed.append(4800 + 60 * len(landed))
        persist_repo_config(c, "o/r", {**stale, "timeout": landed[-1]})
        return row

    monkeypatch.setattr(c.store, "repo", repo_then_a_concurrent_save)
    assert http.post(f"/api/repos/o/r/lanes/deps/{action}").status_code == 200
    monkeypatch.setattr(c.store, "repo", original)
    assert len(landed) >= 2
    after = saved_config(c)
    assert after["timeout"] == landed[-1]
    assert after["lanes"][0]["paused"] is (action == "pause")


def test_interleaved_pauses_resumes_and_saves_keep_every_write(client):
    from localci.agent_operations import persist_repo_config

    http, c = lanes_client(client)
    body = dialog_body(http)
    steps = [
        ("pause", "deps"),
        ("save", 600),
        ("pause", "refactors"),
        ("save", 1200),
        ("resume", "deps"),
        ("save", 1800),
        ("resume", "refactors"),
        ("pause", "deps"),
        ("save", 2400),
    ]
    paused = {"deps": False, "refactors": False}
    timeout = body["timeout"]
    for kind, value in steps:
        if kind == "save":
            # Every save carries the stale lanes the dialog loaded first.
            persist_repo_config(c, "o/r", {**body, "timeout": value})
            timeout = value
        else:
            lane = str(value)
            assert getattr(c.store, f"{kind}_lane")("o/r", lane) is True
            paused[lane] = kind == "pause"
        after = saved_config(c)
        assert after["timeout"] == timeout
        assert {lane["id"]: lane["paused"] for lane in after["lanes"]} == paused


def promoting_lanes():
    return [
        lane_rule(promote={"enabled": True, "every_hours": 6}),
        lane_rule(id="refactors", staging_branch="ref_test"),
    ]


def test_promote_now_is_refused_for_a_lane_that_does_not_promote(client):
    http, c = lanes_client(client)
    response = http.post("/api/repos/o/r/lanes/refactors/promote")
    assert response.status_code == 409
    assert response.json() == {"detail": "Promotion is off for lane refactors"}
    assert c.store.lane_promotion_requests("o/r") == set()
    c.github.request.assert_not_awaited()


def test_promote_now_is_refused_for_a_paused_lane(client):
    http, c = lanes_client(client, lanes=promoting_lanes())
    assert c.store.pause_lane("o/r", "deps") is True
    response = http.post("/api/repos/o/r/lanes/deps/promote")
    assert response.status_code == 409
    assert response.json() == {"detail": "Lane deps is paused"}
    assert c.store.lane_promotion_requests("o/r") == set()
    c.github.request.assert_not_awaited()


def test_the_lanes_payload_shows_a_pending_promote_request_with_the_routed_prs(client):
    http, c = lanes_client(client, lanes=promoting_lanes())
    (repo,) = http.get("/api/lanes").json()["repos"]
    assert repo["promote_requested"] == {"deps": False, "refactors": False}
    assert http.post("/api/repos/o/r/lanes/deps/promote").status_code == 200
    (repo,) = http.get("/api/lanes").json()["repos"]
    assert repo["promote_requested"] == {"deps": True, "refactors": False}
    # The lane objects stay the saved rules.
    assert repo["lanes"] == saved_config(c)["lanes"]


# ------------------------------------------- reconciled with the promoter and the diagnoser


def test_promote_now_is_refused_for_a_lane_that_is_off(client):
    http, c = lanes_client(client, lanes=[lane_rule(enabled=False, promote={"enabled": True})])
    response = http.post("/api/repos/o/r/lanes/deps/promote")
    assert response.status_code == 409
    assert response.json() == {"detail": "Lane deps is off"}
    assert c.store.lane_promotion_requests("o/r") == set()
    c.github.request.assert_not_awaited()


@pytest.mark.parametrize(
    ("fields", "detail"),
    [
        ({"enabled": False, "paused": True}, "Lane deps is off"),
        ({"enabled": False, "promote": {"enabled": True}, "paused": True}, "Lane deps is off"),
        ({"paused": True}, "Promotion is off for lane deps"),
        ({"promote": {"enabled": True}, "paused": True}, "Lane deps is paused"),
    ],
    ids=["off-before-promotion-off", "off-before-paused", "promotion-off-before-paused", "paused"],
)
def test_promote_now_refusals_come_in_order(client, fields, detail):
    http, c = lanes_client(client, lanes=[lane_rule(**fields)])
    assert http.post("/api/repos/o/missing/lanes/deps/promote").json() == {"detail": "Unknown repository"}
    assert http.post("/api/repos/o/r/lanes/nope/promote").json() == {"detail": "Unknown lane"}
    response = http.post("/api/repos/o/r/lanes/deps/promote")
    assert response.status_code == 409
    assert response.json() == {"detail": detail}
    assert c.store.lane_promotion_requests("o/r") == set()


def test_the_lanes_payload_carries_fix_attempts_staging_fixes_and_todays_spending(client):
    http, c = lanes_client(client)
    today = time.time()
    # A fix of the staging branch that pushed nothing has no pull request (number 0); one
    # that pushed is attached to its lane-fix pull request.
    refused = add_lane_attempt(
        c,
        "d" * 32,
        number=0,
        kind="base-fix",
        klass="base-wide",
        outcome="refused",
        cost_usd=2.0,
        started=today,
    )
    pushed = add_lane_attempt(
        c,
        "e" * 32,
        number=180,
        kind="base-fix",
        klass="base-wide",
        outcome="pushed",
        cost_usd=2.0,
        started=today,
    )
    add_lane_attempt(c, "f" * 32, number=152, kind="fix", klass="own", cost_usd=2.0, started=today)
    add_lane_attempt(
        c, "9" * 32, number=152, kind="fix", klass="own", cost_usd=2.0, started=today - 2 * 86400
    )
    add_lane_attempt(
        c, "8" * 32, number=0, lane="refactors", kind="base-fix", cost_usd=1.5, started=today + 1
    )
    c.store.upsert_lane_pr(
        "o/r", 180, lane="deps", kind="base-fix", state="waiting", base="dep_test", reason="opened"
    )
    (repo,) = http.get("/api/lanes").json()["repos"]
    by_number = {pr["number"]: pr for pr in repo["prs"]}
    assert by_number[180]["kind"] == "base-fix"
    assert [a["id"] for a in by_number[180]["attempts"]] == [pushed["id"]]
    assert [a["id"] for a in by_number[152]["attempts"]] == ["9" * 32, "f" * 32]
    assert [(a["id"], a["lane"], a["number"]) for a in repo["staging_attempts"]] == [
        (refused["id"], "deps", 0),
        ("8" * 32, "refactors", 0),
    ]
    assert repo["staging_attempts"][0]["checks"] == ["lint", "unit"]
    # Since midnight UTC: the attempt two days ago is not counted.
    assert repo["fix_spent_today"] == {"deps": 6.0, "refactors": 1.5}


def test_the_lanes_payload_carries_each_prs_attempts_and_the_promotions(client):
    http, c = lanes_client(client, lanes=promoting_lanes())
    later = add_lane_attempt(
        c, "b" * 32, number=152, kind="update", klass="behind", started=300.0, finished=None
    )
    first = add_lane_attempt(c, "a" * 32, number=152, kind="rerun", klass="flaky", started=200.0)
    add_lane_attempt(c, "c" * 32, number=999, lane="refactors")  # another PR's attempt
    c.store.open_lane_promotion(
        "o/r",
        lane="deps",
        branch="promote/dep_test-20261208",
        number=170,
        head="d" * 40,
        included=[154, 156],
        created=500.0,
        pr_head="d" * 40,
        base="main",
        reason="checks pending",
        title="Promote dep_test to main",
    )
    (repo,) = http.get("/api/lanes").json()["repos"]
    by_number = {pr["number"]: pr for pr in repo["prs"]}
    assert [a["id"] for a in by_number[152]["attempts"]] == [first["id"], later["id"]]
    (shown,) = [a for a in by_number[152]["attempts"] if a["id"] == first["id"]]
    assert shown == {**{k: v for k, v in first.items() if k != "repo"}, "checks": ["lint", "unit"]}
    assert by_number[151]["attempts"] == []
    assert by_number[170]["kind"] == "promotion" and by_number[170]["attempts"] == []
    (promotion,) = repo["promotions"]
    assert "repo" not in promotion
    assert {
        k: promotion[k] for k in ("lane", "branch", "number", "state", "included", "created", "paused")
    } == {
        "lane": "deps",
        "branch": "promote/dep_test-20261208",
        "number": 170,
        "state": "open",
        "included": [154, 156],
        "created": 500.0,
        "paused": 0,
    }


# ---------------------------------------------------------------- lane rules editor choices


def test_lane_choices_offer_branches_labels_and_recent_authors(client):
    http, c = client
    paths = []

    async def pages(path, **kwargs):
        paths.append((path, kwargs))
        if path.endswith("/branches"):
            return [{"name": "main"}, {"name": "dep_test"}, {"name": "Release"}, {"name": "main"}]
        return [{"name": "refactor"}, {"name": "dependencies"}]

    c.github.pages = pages
    c.github.request = AsyncMock(side_effect=AssertionError("lane choices only read pages"))
    c.store.replace_prs(
        "o/r", [{**pr(1), "user": {"login": "older-dev"}}, {**pr(7), "user": {"login": "dependabot[bot]"}}]
    )
    c.store.upsert_lane_pr(
        "o/r",
        3,
        lane="deps",
        state="merged",
        head="a" * 40,
        base="dep_test",
        title="Bump x",
        author="renovate[bot]",
    )
    value = http.get("/api/repos/o/r/lane-choices").json()
    assert value == {
        "default_branch": "main",
        "branches": ["dep_test", "main", "Release"],
        "labels": ["dependencies", "refactor"],
        "authors": ["dependabot[bot]", "older-dev", "renovate[bot]"],
        "error": "",
    }
    # Bounded reads with the login my-ci already uses; a long list is cut, never refused.
    assert sorted(paths) == [
        ("repos/o/r/branches", {"max_pages": 3, "truncate": True}),
        ("repos/o/r/labels", {"max_pages": 3, "truncate": True}),
    ]


def test_lane_choices_say_why_github_was_not_read_and_still_offer_authors(client):
    http, c = client

    async def pages(path, **kwargs):
        if path.endswith("/labels"):
            raise GitHubError(403, "GET", path)
        return [{"name": "main"}]

    c.github.pages = pages
    c.store.replace_prs("o/r", [{**pr(2), "user": {"login": "octo-dev"}}])
    value = http.get("/api/repos/o/r/lane-choices").json()
    assert value["branches"] == ["main"] and value["labels"] == [] and value["authors"] == ["octo-dev"]
    assert value["error"] == "GitHub returned HTTP 403 for GET repos/o/r/labels"


def test_lane_choices_are_read_only_need_the_dashboard_login_and_a_known_repository(client):
    http, c = client
    c.github.pages = AsyncMock(side_effect=AssertionError("refused before GitHub is read"))
    assert (
        http.get("/api/repos/o/r/lane-choices", headers={"Tailscale-User-Login": "stranger"}).status_code
        == 403
    )
    assert http.get("/api/repos/o/missing/lane-choices").json() == {"detail": "Unknown repository"}
    assert http.post("/api/repos/o/r/lane-choices").status_code == 405
