from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from localci.github import PR_PAUSE_LABEL, GitHub, GitHubError

REPO = "owner/project"
LABEL_PATH = "repos/owner/project/labels/my-ci%3Apaused"
ISSUE_LABELS = "repos/owner/project/issues/42/labels"
ACTIVE_PATH = "repos/owner/project/actions/runs"
LABEL = {"name": PR_PAUSE_LABEL}
MATCH = {"number": 42, "base": {"repo": {"id": 100}}}


def workflow(run_id, *, event="pull_request", status="in_progress", associations=None):
    return {
        "id": run_id,
        "event": event,
        "status": status,
        "repository": {"id": 100, "full_name": REPO},
        "head_sha": "a" * 40,
        "head_branch": "feature",
        "pull_requests": [MATCH] if associations is None else associations,
    }


@pytest.mark.asyncio
async def test_pause_only_cancels_runs_exclusively_associated_with_target_pr():
    github = GitHub(Path("unused"))
    runs = [
        workflow(1),
        workflow(2, event="pull_request_target", status="waiting"),
        workflow(3, event="push"),
        workflow(4, event="workflow_dispatch"),
        workflow(5, associations=[{"number": 43, "base": {"repo": {"id": 100}}}]),
        workflow(6, associations=[]),  # A matching branch and SHA are insufficient.
        workflow(7, associations=[MATCH, {"number": 43}]),
        workflow(8, associations=[{"number": 42, "base": {"repo": {"full_name": "owner/other"}}}]),
        workflow(9, status="completed"),
        workflow(10, associations=[{"number": 42, "base": {"repo": {"id": 200}}}]),
    ]
    cancellations = []

    def request(method, path, **kwargs):
        if method == "GET" and path == LABEL_PATH:
            return LABEL
        if method == "POST" and path == ISSUE_LABELS:
            assert kwargs["json"] == {"labels": [PR_PAUSE_LABEL]}
            return [LABEL]
        if method == "GET" and path.startswith(ACTIVE_PATH + "?"):
            return {"workflow_runs": runs}
        if method == "POST" and path.endswith("/cancel"):
            cancellations.append(path)
            return None
        raise AssertionError((method, path))

    github.request = AsyncMock(side_effect=request)
    result = await github.set_pull_request_actions_paused(REPO, 42, paused=True)
    assert result == {"label_synced": True, "cancellation_requests": 2, "unverified_runs": 2, "errors": []}
    assert cancellations == [f"{ACTIVE_PATH}/1/cancel", f"{ACTIVE_PATH}/2/cancel"]


@pytest.mark.asyncio
async def test_pause_reports_partial_errors_and_distinguishes_completed_cancel_race():
    github = GitHub(Path("unused"))

    def request(method, path, **kwargs):
        if path == LABEL_PATH:
            raise GitHubError(404, method, path)
        if "status=in_progress" in path:
            return {"workflow_runs": [workflow(1), workflow(2), workflow(3)]}
        if "status=waiting" in path:
            raise GitHubError(403, method, path)
        if path.startswith(ACTIVE_PATH + "?"):
            return {"workflow_runs": []}
        if path == f"{ACTIVE_PATH}/2/cancel":
            raise GitHubError(403, method, path)
        if path == f"{ACTIVE_PATH}/3/cancel":
            raise GitHubError(409, method, path)
        if path == f"{ACTIVE_PATH}/3":
            return workflow(3, status="completed")
        if path == f"{ACTIVE_PATH}/1/cancel":
            return None
        raise AssertionError((method, path))

    github.request = AsyncMock(side_effect=request)
    result = await github.set_pull_request_actions_paused(REPO, 42, paused=True)
    assert not result["label_synced"]
    assert result["cancellation_requests"] == 1
    assert result["errors"] == [
        "Create the my-ci:paused label on GitHub before pausing.",
        "Could not list all waiting GitHub workflow runs (GitHub HTTP 403).",
        "Could not cancel GitHub workflow run 2 (GitHub HTTP 403).",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("labels", [[], [LABEL], None])
async def test_repeated_resume_requires_confirmed_absence_and_does_not_cancel_or_dispatch(labels):
    github = GitHub(Path("unused"))

    def request(method, path, **kwargs):
        if method == "DELETE" and path == f"{ISSUE_LABELS}/my-ci%3Apaused":
            raise GitHubError(404, method, path)
        if method == "GET" and path == "repos/owner/project/pulls/42":
            return {"labels": labels}
        raise AssertionError((method, path))

    github.request = AsyncMock(side_effect=request)
    result = await github.set_pull_request_actions_paused(REPO, 42, paused=False)
    assert result["label_synced"] == (labels == [])
    assert bool(result["errors"]) == (labels != [])
    assert result["cancellation_requests"] == 0
    assert github.request.call_count == 2


@pytest.mark.asyncio
async def test_lists_all_pages_before_cancelling_and_duplicates_become_one_request():
    github = GitHub(Path("unused"))
    paths = []

    def request(method, path, **kwargs):
        paths.append(path)
        if path == LABEL_PATH:
            return LABEL
        if path == ISSUE_LABELS:
            return [LABEL]
        if "status=in_progress" in path and "&page=1" in path:
            unrelated = workflow(9, event="push")
            return {"workflow_runs": [workflow(1), *([unrelated] * 99)]}
        if "status=in_progress" in path and "&page=2" in path:
            return {"workflow_runs": [workflow(1), workflow(2)]}
        if path.startswith(ACTIVE_PATH + "?"):
            return {"workflow_runs": []}
        if method == "POST" and path.endswith("/cancel"):
            return None
        raise AssertionError((method, path))

    github.request = AsyncMock(side_effect=request)
    result = await github.set_pull_request_actions_paused(REPO, 42, paused=True)
    assert result == {"label_synced": True, "cancellation_requests": 2, "unverified_runs": 0, "errors": []}
    assert paths[-2:] == [f"{ACTIVE_PATH}/1/cancel", f"{ACTIVE_PATH}/2/cancel"]


def test_config_updates_preserve_github_pause_opt_in_when_omitted(tmp_path):
    import json

    from localci.agent_operations import persist_repo_config
    from localci.controller import Controller

    controller = Controller(tmp_path)
    controller.store.discover([{"full_name": REPO}])
    persist_repo_config(controller, REPO, {"github_actions_pause": True})
    persist_repo_config(controller, REPO, {"watch_only": True})
    assert json.loads(controller.store.repo(REPO)["config"])["github_actions_pause"] is True
    persist_repo_config(controller, REPO, {"watch_only": True, "github_actions_pause": False})
    assert json.loads(controller.store.repo(REPO)["config"])["github_actions_pause"] is False
