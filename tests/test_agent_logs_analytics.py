import json
import time

import pytest
from fastapi.testclient import TestClient
from test_agent_access import _MCP_INIT, agent_headers, mcp_call, mcp_headers

from localci.agent_diagnostics import MAX_LOG_BYTES, read_run_log
from localci.agent_service import AgentService
from localci.app import create_app
from localci.runner import redaction_values
from localci.timing_analytics import persist_run_timings

SECRET = "super-secret-ci-token-value-here"


def _pr(number=1):
    return {
        "number": number,
        "title": "test",
        "head": {"sha": "a" * 40, "ref": "feature"},
        "base": {"sha": "b" * 40, "ref": "main"},
        "user": {"login": "dev"},
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.save_integrations({"mergecraft": True, "agent_access": True})
    controller.store.discover(
        [
            {
                "full_name": "o/r",
                "private": True,
                "html_url": "https://github.com/o/r",
                "default_branch": "main",
            },
            {
                "full_name": "other/repo",
                "private": True,
                "html_url": "https://github.com/other/repo",
                "default_branch": "main",
            },
        ]
    )
    for name in ("o/r", "other/repo"):
        controller.store.execute(
            "UPDATE repos SET enabled=1,config=? WHERE name=?",
            (json.dumps({"enabled": True, "workflows": [".github/workflows/ci.yml"], "review": False}), name),
        )
    from localci.agent_tokens import token_store_from_controller

    token_store = token_store_from_controller(controller)
    raw, _ = token_store.create("diag", ["read"])
    read_only, _ = token_store.create("read-only", ["read"])
    with TestClient(
        app,
        headers={
            "Tailscale-User-Login": "owner@example.com",
            "Origin": controller.base_url,
            **agent_headers(raw),
        },
    ) as http:
        yield http, controller, raw, read_only, token_store


def _write_log(root, run_id: str, text: str) -> None:
    directory = root / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{run_id}.log").write_text(text)


def _insert_run(
    store,
    *,
    repo="o/r",
    number=1,
    state="success",
    created=None,
    started=None,
    finished=None,
    steps=None,
):
    created = created or time.time()
    started = started if started is not None else created + 10
    finished = finished if finished is not None else started + 100
    rid = store.enqueue(repo, _pr(number=number), {"workflows": []})
    assert rid is not None
    store.execute(
        "UPDATE runs SET state=?,created=?,started=?,finished=?,steps=? WHERE id=?",
        (state, created, started, finished, json.dumps(steps or []), rid),
    )
    store.execute(
        "INSERT OR IGNORE INTO run_usage(run_id,repo,created,duration_seconds,state) VALUES(?,?,?,?,?)",
        (rid, repo, created, max(0.0, finished - started), state),
    )
    store.execute(
        "UPDATE run_usage SET duration_seconds=?,state=? WHERE run_id=?",
        (max(0.0, finished - started), state, rid),
    )
    return rid


def test_get_run_log_pagination_and_tail(env, tmp_path):
    http, controller, raw, read_only, token_store = env
    rid = controller.store.enqueue("o/r", _pr(), {"workflows": []})
    body = ("line-start\n" + "x" * 5000 + "\nline-end\n").encode()
    _write_log(controller.root, rid, body.decode())

    page = http.get(f"/api/agent/v1/runs/{rid}/logs", params={"offset": 0, "limit": 100}).json()
    assert page["offset"] == 0
    assert page["returned_bytes"] > 0
    assert page["truncated_at_end"] is True
    assert "line-start" in page["content"]

    tail = http.get(f"/api/agent/v1/runs/{rid}/logs", params={"tail": 200, "limit": 500}).json()
    assert "line-end" in tail["content"]
    assert "line-start" not in tail["content"]
    assert tail["truncated_at_start"] is True


@pytest.mark.parametrize("stamp", ["", "2026-12-29T11:23:42.212+00:00 "])
def test_get_run_log_step_filter_and_bounds(env, tmp_path, stamp):
    http, controller, raw, read_only, token_store = env
    rid = controller.store.enqueue("o/r", _pr(), {"workflows": []})
    text = "\n--- .github/workflows/ci.yml ---\nworkflow body\n--- mergeCraft ---\nreview body\n"
    _write_log(controller.root, rid, "".join(stamp + line for line in text.splitlines(keepends=True)))

    step = http.get(
        f"/api/agent/v1/runs/{rid}/logs",
        params={"step": ".github/workflows/ci.yml", "limit": MAX_LOG_BYTES},
    ).json()
    assert step["step_found"] is True
    assert "workflow body" in step["content"]
    assert "review body" not in step["content"]

    missing = http.get(f"/api/agent/v1/runs/{rid}/logs", params={"step": "missing.yml"}).json()
    assert missing["step_found"] is False
    assert missing["content"] == ""

    assert http.get(f"/api/agent/v1/runs/{rid}/logs", params={"offset": -1}).status_code == 422


def test_get_run_log_redacts_secrets(env, tmp_path):
    http, controller, raw, read_only, token_store = env
    controller.store.execute(
        "INSERT INTO secrets VALUES(?,?,?)",
        ("o/r", "ci:TOKEN", controller.cipher.encrypt(SECRET.encode()).decode()),
    )
    rid = controller.store.enqueue("o/r", _pr(), {"workflows": []})
    _write_log(controller.root, rid, f"export TOKEN={SECRET}\n")

    payload = http.get(f"/api/agent/v1/runs/{rid}/logs").json()
    assert SECRET not in payload["content"]
    assert "[redacted]" in payload["content"]
    assert str(controller.root) not in payload["content"]


@pytest.mark.parametrize("step", [None, "ci.yml"])
def test_paging_returns_every_line_and_never_part_of_a_secret(env, step):
    http, controller, *_ = env
    controller.store.execute(
        "INSERT INTO secrets VALUES(?,?,?)",
        ("o/r", "ci:TOKEN", controller.cipher.encrypt(SECRET.encode()).decode()),
    )
    rid = controller.store.enqueue("o/r", _pr(), {"workflows": []})
    lines = [f"line {n} {SECRET if n % 3 == 0 else 'plain'}" for n in range(40)]
    _write_log(controller.root, rid, "--- ci.yml ---\n" + "\n".join(lines) + "\n")
    expected = "\n".join(lines).replace(SECRET, "[redacted]") + "\n"
    for limit in range(60, 110):
        text, offset = "", 0
        while offset is not None:
            page = read_run_log(controller, rid, offset=offset, limit=limit, step=step)
            text += page["content"]
            assert page["next_offset"] is None or page["next_offset"] > offset
            offset = page["next_offset"]
        assert text.removeprefix("--- ci.yml ---\n") == expected
    # Any offset, not only the ones the server hands out.
    for offset in range(200):
        content = read_run_log(controller, rid, offset=offset, limit=90)["content"]
        assert SECRET[:6] not in content and SECRET[-6:] not in content


def test_a_line_longer_than_the_limit_is_noted_and_paging_goes_on(env):
    _, controller, *_ = env
    rid = controller.store.enqueue("o/r", _pr(), {"workflows": []})
    _write_log(controller.root, rid, "first\n" + "x" * 500 + "\nlast\n")
    text, offset = "", 0
    while offset is not None:
        page = read_run_log(controller, rid, offset=offset, limit=100)
        text, offset = text + page["content"], page["next_offset"]
    assert text.startswith("first\n") and text.endswith("last\n")
    assert "omitted" in text and "xx" not in text


@pytest.mark.parametrize("step", [None, "ci.yml"])
def test_paging_retries_a_normal_line_after_an_oversized_one(env, step):
    _, controller, *_ = env
    rid = controller.store.enqueue("o/r", _pr(), {"workflows": []})
    # The second window ends four bytes into the first normal line.
    header = "--- ci.yml ---\n" if step else ""
    following = "normal line\nlast line\n"
    _write_log(controller.root, rid, header + "x" * 195 + "\n" + following)
    offset, text = 0, ""
    while offset is not None:
        page = read_run_log(controller, rid, offset=offset, limit=100, step=step)
        assert page["next_offset"] is None or page["next_offset"] > offset
        offset = page["next_offset"]
        text += page["content"]
    assert text.endswith(following)
    assert text.count("normal line") == 1
    assert "omitted" in text and "xx" not in text


def test_get_run_log_missing_run(env):
    http, controller, raw, read_only, token_store = env
    assert http.get("/api/agent/v1/runs/" + "a" * 32 + "/logs").status_code == 404
    assert http.get("/api/agent/v1/runs/not-a-run/logs").status_code == 404


def test_timing_stats_and_slowest_steps(env):
    http, controller, raw, read_only, token_store = env
    now = time.time()
    steps_fast = [
        {"name": "fast.yml", "state": "success", "started": 100.0, "finished": 110.0},
        {"name": "slow.yml", "state": "success", "started": 100.0, "finished": 400.0},
    ]
    steps_slow = [
        {"name": "slow.yml", "state": "success", "started": 200.0, "finished": 500.0},
    ]
    _insert_run(
        controller.store,
        repo="o/r",
        number=1,
        state="success",
        created=now - 3600,
        started=now - 3500,
        finished=now - 3400,
        steps=steps_fast,
    )
    _insert_run(
        controller.store,
        repo="o/r",
        number=2,
        state="failure",
        created=now - 7200,
        started=now - 7100,
        finished=now - 7000,
        steps=steps_slow,
    )
    _insert_run(
        controller.store,
        repo="other/repo",
        number=1,
        state="success",
        created=now - 1800,
        started=now - 1700,
        finished=now - 1600,
        steps=steps_fast,
    )

    timing = http.get("/api/agent/v1/analytics/timing", params={"days": 30}).json()
    assert timing["runs"] == 3
    assert timing["duration"]["count"] == 3
    assert timing["queue"]["p50_seconds"] is not None
    assert timing["rates"]["finished_runs"] == 3
    assert timing["rates"]["passed"] == 2
    assert timing["rates"]["failed"] == 1
    assert {entry["repo"] for entry in timing["repositories"]} == {"o/r", "other/repo"}

    scoped = http.get("/api/agent/v1/analytics/timing", params={"repo": "o/r", "days": 7}).json()
    assert scoped["repo"] == "o/r"
    assert scoped["runs"] == 2

    slow = http.get("/api/agent/v1/analytics/slowest-steps", params={"days": 30, "limit": 2}).json()
    assert slow["steps"][0]["step"] == "slow.yml"
    assert slow["steps"][0]["p95_seconds"] >= slow["steps"][-1]["p95_seconds"]


def test_slowest_steps_excludes_skipped_and_blocked_timings(env):
    http, controller, *_ = env
    _insert_run(
        controller.store,
        steps=[
            {"name": "build", "state": "success", "started": 10, "finished": 15},
            {"name": "build", "state": "skipped", "started": 10, "finished": 500},
            {"name": "deploy", "state": "blocked", "started": 10, "finished": 600},
            {"name": "pending", "state": "queued", "started": 10, "finished": 600},
            {"name": "omitted", "state": "not run", "started": 10, "finished": 600},
            {"name": "policy", "skipped_by_policy": True, "started": 10, "finished": 600},
            {"name": "unstarted", "never_started": True, "started": 10, "finished": 600},
            {"name": "test", "state": "failure", "started": 10, "finished": 18},
        ],
    )
    response = http.get("/api/agent/v1/analytics/slowest-steps")
    assert response.json()["steps"] == [
        {"step": "test", "samples": 1, "total_seconds": 8, "p95_seconds": 8},
        {"step": "build", "samples": 1, "total_seconds": 5, "p95_seconds": 5},
    ]


@pytest.mark.parametrize(
    ("path", "tool"), [("timing", "get_timing_stats"), ("slowest-steps", "get_slowest_steps")]
)
def test_agent_timing_includes_pruned_runs_once(env, path, tool):
    http, controller, token, *_ = env
    store = controller.store
    now = time.time()
    for number, (age, repo) in enumerate([(2, "o/r"), (21, "o/r"), (60, "o/r"), (21, "other/repo")], 1):
        created = now - age * 86400
        rid = _insert_run(
            store,
            repo=repo,
            number=number,
            state="failure" if age == 21 else "success",
            created=created,
            started=created + age,
            finished=created + age * 3,
            steps=[{"name": "build", "state": "success", "started": 0, "finished": age}],
        )
        with store.connect() as db:
            persist_run_timings(db, rid)

    url = f"/api/agent/v1/analytics/{path}"
    short = http.get(url, params={"repo": "o/r", "days": 14}).json()
    default = http.get(url, params={"repo": "o/r"}).json()
    full = http.get(url, params={"repo": "o/r", "days": 90}).json()
    assert default["days"] == 30
    if path == "timing":
        assert (short["runs"], default["runs"], full["runs"]) == (1, 2, 3)
        assert default["rates"]["failed"] == 1
        assert default["duration"]["p50_seconds"] == 23
        assert default["queue"]["p50_seconds"] == 11.5
    else:
        assert [x["steps"][0]["samples"] for x in (short, default, full)] == [1, 2, 3]
        assert full["steps"][0]["total_seconds"] == 83

    store.prune_history(now, now - 14 * 86400)
    assert len(store.rows("SELECT id FROM runs")) == 1
    for params, expected in [({"repo": "o/r"}, default), ({"repo": "o/r", "days": 90}, full)]:
        assert http.get(url, params=params).json() == expected
        result = mcp_call(http, controller, token, tool, params)
        assert not result.get("isError"), result
        assert json.loads(result["content"][0]["text"]) == expected
    assert http.get(url, params={"days": 91}).status_code == 400
    assert mcp_call(http, controller, token, tool, {"days": 91}).get("isError")


def test_timing_empty_window(env):
    http, controller, raw, read_only, token_store = env
    timing = http.get("/api/agent/v1/analytics/timing", params={"days": 30}).json()
    assert timing["runs"] == 0
    assert timing["duration"]["count"] == 0
    assert timing["rates"]["pass_rate"] is None
    slow = http.get("/api/agent/v1/analytics/slowest-steps").json()
    assert slow["steps"] == []


def test_scope_and_auth_for_new_routes(env, tmp_path, monkeypatch):
    http, controller, raw, read_only, token_store = env
    rid = controller.store.enqueue("o/r", _pr(), {"workflows": []})
    assert http.get(f"/api/agent/v1/runs/{rid}/logs", headers=agent_headers(read_only)).status_code == 200
    assert http.get("/api/agent/v1/analytics/timing", headers=agent_headers(read_only)).status_code == 200
    assert (
        http.get("/api/agent/v1/analytics/slowest-steps", headers=agent_headers(read_only)).status_code == 200
    )
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path / "auth-check", background=False)
    app.state.controller.store.save_integrations({"agent_access": True})
    with TestClient(app) as anonymous:
        assert anonymous.get("/api/agent/v1/analytics/timing").status_code == 401


def test_mcp_exposes_new_tools(env):
    http, controller, raw, read_only, token_store = env
    headers = mcp_headers(controller, raw)
    assert http.post("/agent/mcp/", json=_MCP_INIT, headers=headers).status_code == 200
    tools = http.post(
        "/agent/mcp/",
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        headers=headers,
    ).json()["result"]["tools"]
    names = {tool["name"] for tool in tools}
    assert {"get_run_log", "get_timing_stats", "get_slowest_steps"}.issubset(names)


def test_service_read_run_log_direct(env):
    http, controller, raw, read_only, token_store = env
    rid = controller.store.enqueue("o/r", _pr(), {"workflows": []})
    _write_log(controller.root, rid, "plain\n")
    svc = AgentService(controller, frozenset({"read"}))
    assert svc.get_run_log(rid)["content"] == "plain\n"
    values = redaction_values(controller.secrets("o/r", "ci"), controller.secrets("o/r", "review"))
    payload = read_run_log(controller, rid, tail=10)
    assert "[redacted]" not in payload["content"] or not values
