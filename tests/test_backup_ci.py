import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from localci import backup_ci
from localci.agent_operations import persist_repo_config
from localci.app import RepoConfig
from localci.controller import Controller
from localci.github import GitHubError
from localci.policy import plan

REPO = "example/service"
PR = {
    "state": "open",
    "draft": False,
    "number": 84,
    "head": {"sha": "a" * 40, "ref": "feature", "repo": {"full_name": REPO}},
    "base": {"sha": "b" * 40, "ref": "staging"},
}
CONFIG = {
    "enabled": True,
    "workflows": ["ci/backup.yml"],
    "backup_workflow": "ci.yml",
    "backup_delay_minutes": 1,
}


def run(status="queued", conclusion=None, **changes):
    return {
        "event": "pull_request",
        "id": 15,
        "head_sha": PR["head"]["sha"],
        "head_branch": "feature",
        "pull_requests": [{"number": 84, "base": PR["base"]}],
        "status": status,
        "conclusion": conclusion,
        **changes,
    }


@pytest.mark.parametrize(
    ("runs", "state"),
    [
        ([], "missing"),
        ([run("completed", "failure"), run(id=14)], "failure"),
        ([run("in_progress")], "in_progress"),
        ([run("waiting")], "waiting"),
        ([run()], "queued"),
        ([run(event="push"), run(head_sha="c" * 40)], "missing"),
        ([run(pull_requests=[])], "unconfirmed PR association"),
        ([run(pull_requests=[{"number": 84, "base": {**PR["base"], "sha": "old"}}])], "missing"),
    ],
)
async def test_primary_workflow_evidence(runs, state):
    github = AsyncMock()
    github.request.return_value = {"workflow_runs": runs, "total_count": len(runs)}
    assert await backup_ci.hosted_state(github, REPO, "ci.yml", PR) == state
    github.request.assert_awaited_once_with(
        "GET",
        f"repos/{REPO}/actions/workflows/ci.yml/runs",
        params={"event": "pull_request", "head_sha": PR["head"]["sha"], "per_page": 100, "page": 1},
        timeout=10,
    )


@pytest.mark.parametrize(
    ("code", "state"),
    [(503, "unavailable"), (403, "lookup error (HTTP 403)"), (404, "lookup error (HTTP 404)")],
)
async def test_actions_lookup_errors(code, state):
    github = AsyncMock()
    github.request.side_effect = GitHubError(code, "GET", "/runs")
    assert await backup_ci.hosted_state(github, REPO, "ci.yml", PR) == state


async def test_backup_poll_survives_restart_and_enqueues_once(tmp_path):
    def worker():
        c = Controller(tmp_path)
        c.last_discovery = float("inf")
        c.github.pages = AsyncMock(return_value=[PR])
        c.github.resolve_bases = AsyncMock(return_value=[PR])
        c.github.request = AsyncMock(return_value={"workflow_runs": []})
        c.publish = AsyncMock()
        return c

    c = worker()
    c.store.discover([{"full_name": REPO}])
    persist_repo_config(c, REPO, RepoConfig(**CONFIG))
    await c.poll()
    assert c.store.rows("SELECT id FROM runs") == []
    c.store.execute("UPDATE backup_ci SET since=since-61")
    c.store.close()
    c = worker()
    await c.poll()
    await c.poll()
    [queued] = c.store.rows("SELECT head,base,state,config FROM runs")
    assert (queued["head"], queued["base"], queued["state"]) == (
        PR["head"]["sha"],
        PR["base"]["sha"],
        "queued",
    )
    assert json.loads(queued["config"])["workflows"] == ["ci/backup.yml"]
    # Saving from an older dashboard preserves the standby policy.
    persist_repo_config(c, REPO, RepoConfig(enabled=True, workflows=["ci/backup.yml"]))
    assert json.loads(c.store.repo(REPO)["config"])["backup_workflow"] == "ci.yml"
    c.store.close()


def test_grace_resets_for_recovery_or_a_new_revision(tmp_path):
    c = Controller(tmp_path)

    def observe(state, now, pr=PR):
        return backup_ci.observe(c.store, REPO, pr, CONFIG, state, now=now)

    assert not observe("queued", 10)
    assert not observe("success", 69)
    assert not observe("unavailable", 80)
    assert observe("missing", 140)
    assert not observe("failure", 150)
    assert not observe("queued", 160)
    assert not observe("queued", 230, {**PR, "base": {**PR["base"], "sha": "new"}})
    c.store.close()


def test_example_backup_is_accepted_by_runner():
    result, _ = plan(Path("ci/backup.yml").read_text(), set(), {})
    assert "test" in result["jobs"]
