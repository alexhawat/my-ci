import asyncio
import json
import logging
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from localci.app import create_app
from localci.auto_merge import (
    AutoMergeConfig,
    AutoMerger,
    local_refusal,
    merge_refusal,
    normalize_prefix,
    path_refusal,
    repo_auto_merge,
)
from localci.github import GitHub, GitHubError
from localci.store import Store

HEAD, BASE, OTHER = "a" * 40, "b" * 40, "c" * 40
REPO = "o/r"


def check(name="CI / test", conclusion="SUCCESS", status="COMPLETED"):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion}


def status(context="my-ci", state="SUCCESS"):
    return {"__typename": "StatusContext", "context": context, "state": state}


def node(number=1, *, label="execution-files", checks=None, total=None, **fields):
    contexts = [check(), status()] if checks is None else checks
    value = {
        "number": number,
        "title": f"Plan {number}",
        "isDraft": False,
        "isCrossRepository": False,
        "headRepository": {"nameWithOwner": REPO},
        "baseRefName": "main",
        "headRefName": f"plan-{number}",
        "headRefOid": HEAD,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": None,
        "labels": {"nodes": [{"name": label}] if label else []},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "oid": HEAD,
                        "statusCheckRollup": {
                            "contexts": {
                                "totalCount": len(contexts) if total is None else total,
                                "nodes": contexts,
                            }
                        },
                    }
                }
            ]
        },
    }
    value.update(fields)
    return value


def repository(**fields):
    return {
        "viewerPermission": "ADMIN",
        "mergeCommitAllowed": True,
        "squashMergeAllowed": True,
        "rebaseMergeAllowed": False,
        "defaultBranchRef": {"name": "main", "target": {"oid": BASE}},
        **fields,
    }


CONFIG = AutoMergeConfig(enabled=True).model_dump()


def refusal(pr, **kwargs):
    return merge_refusal(
        pr,
        repo=REPO,
        config=kwargs.pop("config", CONFIG),
        repository=kwargs.pop("repo", repository()),
        **kwargs,
    )


def test_a_green_labelled_same_repository_pr_may_merge():
    assert refusal(node()) is None


@pytest.mark.parametrize(
    ("pr", "reason"),
    [
        (node(isDraft=True), "draft"),
        (node(isCrossRepository=True), "not a same-repository pull request"),
        (node(headRepository={"nameWithOwner": "fork/r"}), "not a same-repository pull request"),
        (node(headRepository=None), "not a same-repository pull request"),
        (node(baseRefName="release"), "targets release, not the default branch main"),
        (node(label="other"), "no execution-files label"),
        (node(label=None), "no execution-files label"),
        (node(headRefOid="x"), "no head commit"),
        (node(headRefOid=OTHER), "no head commit"),  # The checks are for another commit.
        (
            node(checks=[check()] * 100, total=101),
            "more than 100 checks on the head; cannot confirm them all",
        ),
        (node(checks=[]), "no check has passed yet"),
        (node(checks=[check(conclusion="SKIPPED"), check("b", "NEUTRAL")]), "no check has passed yet"),
        (
            node(checks=[check(), check("lint", None, "IN_PROGRESS")]),
            "checks pending or failing: lint pending",
        ),
        (node(checks=[check(), check("lint", None)]), "checks pending or failing: lint pending"),
        (node(checks=[check(), check("lint", "FAILURE")]), "checks pending or failing: lint failure"),
        (node(checks=[check(), check("lint", "CANCELLED")]), "checks pending or failing: lint cancelled"),
        (node(checks=[check(), status(state="PENDING")]), "checks pending or failing: my-ci pending"),
        (node(checks=[check(), status(state=None)]), "checks pending or failing: my-ci pending"),
        (node(checks=[check(), status("mergeCraft review", "ERROR")]), "mergeCraft review error"),
        (
            node(mergeable="UNKNOWN"),
            "GitHub has not worked out whether it can merge yet (UNKNOWN); retrying next interval",
        ),
        (
            node(mergeable=None),
            "GitHub has not worked out whether it can merge yet (UNKNOWN); retrying next interval",
        ),
        (node(mergeable="CONFLICTING"), "GitHub reports it CONFLICTING"),
    ],
)
def test_each_refusal(pr, reason):
    assert reason in refusal(pr)


def test_refuses_a_merge_method_the_repository_does_not_allow():
    config = {**CONFIG, "method": "rebase"}
    assert refusal(node(), config=config) == "the repository does not allow rebase merges"


def test_requires_my_ci_result_when_it_runs_checks_here():
    pr = node(checks=[check()])
    assert refusal(pr) is None
    assert refusal(pr, require_my_ci=True) == f"no my-ci result on head {HEAD[:7]} yet"
    assert refusal(node(), require_my_ci=True) is None
    # my-ci's own run evidence is consulted after GitHub's checks.
    assert refusal(node(), require_my_ci=True, local="my-ci's run of this revision is failure") == (
        "my-ci's run of this revision is failure"
    )


def run(state="success", head=HEAD, base=BASE, review=("success", "major")):
    steps = [{"name": "CI", "state": "success"}]
    if review:
        steps.append({"name": "mergeCraft", "state": review[0], "review_failure_threshold": review[1]})
    return {"head": head, "base": base, "state": state, "steps": json.dumps(steps)}


@pytest.mark.parametrize(
    ("latest", "review", "threshold", "reason"),
    [
        (None, False, "major", "my-ci has not run this pull request yet"),
        (run(head=OTHER), False, "major", "my-ci has not finished a run of head aaaaaaa on base bbbbbbb yet"),
        (run(base=OTHER), False, "major", "my-ci has not finished a run of head aaaaaaa on base bbbbbbb yet"),
        (run("running"), False, "major", "my-ci's run of this revision is running"),
        (run("failure"), True, "major", "my-ci's run of this revision is failure"),
        (run(review=None), False, "major", None),
        (run(review=None), True, "major", "my-ci's run of this revision has no mergeCraft review"),
        (run(review=("failure", "major")), True, "major", "mergeCraft review is failure"),
        (run(), True, "major", None),
        # The trusted base's review.skipWhenOnly policy skipped the review: nothing to fail.
        (
            run(review=("skipped", "major"))
            | {
                "steps": json.dumps(
                    [
                        {"name": "CI", "state": "success"},
                        {"name": "mergeCraft", "state": "skipped", "skipped_by_policy": True},
                    ]
                )
            },
            True,
            "minor",
            None,
        ),
        (run(review=("skipped", "major")), True, "major", "mergeCraft review is skipped"),
        (run(review=("success", "trivial")), True, "minor", None),  # Stricter than now: passes.
        (
            run(review=("success", "major")),
            True,
            "minor",
            "mergeCraft review ran with the major threshold; the repository now fails at minor",
        ),
    ],
)
def test_local_run_and_review_outcome(latest, review, threshold, reason):
    assert local_refusal(latest, head=HEAD, base=BASE, review=review, threshold=threshold) == reason


def test_path_prefix():
    assert path_refusal([{"filename": "anything"}], "") is None
    assert path_refusal([{"filename": "execution_files/a.md"}], "execution_files/") is None
    assert path_refusal([], "execution_files/") == "GitHub listed no changed files"
    assert path_refusal(
        [{"filename": "execution_files/a.md"}, {"filename": "README.md"}], "execution_files/"
    ) == ("changes README.md, outside execution_files/")
    # A rename out of the protected tree removes a file outside the prefix.
    moved = {"filename": "execution_files/a.md", "previous_filename": "src/a.py"}
    assert path_refusal([moved], "execution_files/") == "changes src/a.py, outside execution_files/"
    sibling = normalize_prefix("execution_files")
    assert path_refusal([{"filename": "execution_files_other/x"}], sibling) == (
        "changes execution_files_other/x, outside execution_files/"
    )


@pytest.mark.parametrize(
    ("value", "normalized"),
    [
        ("", ""),
        ("  ", ""),
        ("/", ""),
        ("execution_files", "execution_files/"),
        ("./a/b/", "a/b/"),
        ("/a", "a/"),
    ],
)
def test_prefix_normalization(value, normalized):
    assert normalize_prefix(value) == normalized


@pytest.mark.parametrize("value", ["../x", "a/../b", "a//b", "a\\b", "a\nb"])
def test_prefix_rejects_unsafe_paths(value):
    with pytest.raises(ValueError):
        AutoMergeConfig(path_prefix=value)


def test_unreadable_saved_options_are_off():
    assert repo_auto_merge({"auto_merge": {"enabled": True, "method": "octopus"}})["enabled"] is False
    assert repo_auto_merge({}) == AutoMergeConfig().model_dump()


class FakeGitHub:
    def __init__(self, prs, *, repo=None, after=None, tip=HEAD, files=None):
        self.prs, self.repo = prs, repo or repository()
        self.after = (
            after if after is not None else {"state": "closed", "merged": True, "merge_commit_sha": "d" * 40}
        )
        self.tip, self.files = tip, files or []
        self.candidates = AsyncMock(side_effect=lambda name: (self.repo, self.prs))
        self.merge = AsyncMock(return_value={"merged": True})
        self.deleted: list[tuple[str, str]] = []
        self.requests: list[tuple[str, str]] = []

    async def auto_merge_candidates(self, name):
        return await self.candidates(name)

    async def request(self, method, path, **kwargs):
        self.requests.append((method, path))
        return self.after

    async def pages(self, path, **kwargs):
        self.requests.append(("GET", path))
        return self.files

    async def branch_tip(self, name, branch):
        if self.tip is None:
            raise GitHubError(404, "GET", f"repos/{name}/git/ref/heads/{branch}")
        return self.tip

    async def delete_branch(self, name, branch):
        self.deleted.append((name, branch))


def make_store(tmp_path, *, enabled=False, auto_merge=None, **config):
    store = Store(tmp_path / "localci.db")
    store.discover(
        [{"full_name": REPO, "private": True, "html_url": "https://github.com/o/r", "default_branch": "main"}]
    )
    saved = {"watch_only": not enabled, "auto_merge": {"enabled": True, **(auto_merge or {})}, **config}
    store.execute("UPDATE repos SET enabled=?,config=? WHERE name=?", (int(enabled), json.dumps(saved), REPO))
    return store


def result(store):
    return store.auto_merge_results()[REPO]


def test_merges_the_pinned_head_reads_it_back_and_deletes_the_branch(tmp_path):
    store = make_store(tmp_path)
    store.replace_prs(REPO, [{"number": 1}])
    github = FakeGitHub([node(1), node(2, label="other")])
    merged = []
    asyncio.run(AutoMerger(store, github, on_merged=lambda: merged.append(True)).run_once())
    github.merge.assert_awaited_once_with(REPO, 1, HEAD, "merge")
    assert ("GET", "repos/o/r/pulls/1") in github.requests  # Read back after the merge.
    assert github.deleted == [(REPO, "plan-1")]
    assert merged == [True]
    value = result(store)
    assert value["decisions"] == [
        {
            "pr": 1,
            "title": "Plan 1",
            "head": HEAD,
            "merged": True,
            "requested": True,
            "reason": "merged",
            "merge": "d" * 40,
            "branch": "branch plan-1 deleted",
        }
    ]
    assert value["unlabelled"] == 1 and value["error"] == ""
    assert store.rows("SELECT * FROM prs") == []
    assert (
        store.rows("SELECT merged FROM dashboard_pr_status WHERE repo=? AND number=1", (REPO,))[0]["merged"]
        == 1
    )


def test_merge_method_and_kept_branch(tmp_path):
    store = make_store(tmp_path, auto_merge={"method": "squash", "delete_branch": False})
    github = FakeGitHub([node(1)])
    asyncio.run(AutoMerger(store, github).run_once())
    github.merge.assert_awaited_once_with(REPO, 1, HEAD, "squash")
    assert github.deleted == [] and "branch" not in result(store)["decisions"][0]


@pytest.mark.parametrize(
    ("prs", "tip", "note"),
    [
        (
            [node(1), node(2, label=None, baseRefName="plan-1")],
            HEAD,
            "branch plan-1 kept: another open pull request targets it",
        ),
        ([node(1)], OTHER, "branch plan-1 kept: it moved past the merged head"),
        ([node(1)], None, "branch plan-1 already deleted"),
    ],
)
def test_branch_is_kept_when_deleting_it_is_unsafe(tmp_path, prs, tip, note):
    store = make_store(tmp_path)
    github = FakeGitHub(prs, tip=tip)
    asyncio.run(AutoMerger(store, github).run_once())
    assert github.deleted == []
    assert result(store)["decisions"][0]["branch"] == note


def test_an_enqueued_merge_stays_open(tmp_path):
    store = make_store(tmp_path)
    store.replace_prs(REPO, [{"number": 1}])
    github = FakeGitHub([node(1)], after={"state": "open", "merged": False})
    merged = []
    asyncio.run(AutoMerger(store, github, on_merged=lambda: merged.append(True)).run_once())
    github.merge.assert_awaited_once()
    decision = result(store)["decisions"][0]
    assert decision["merged"] is False
    assert decision["reason"] == "not merged: merge requested; GitHub says OPEN"
    assert github.deleted == [] and merged == []
    assert len(store.rows("SELECT * FROM prs")) == 1
    assert store.rows("SELECT * FROM dashboard_pr_status") == []


def test_an_unanswered_merge_request_is_decided_by_github_state(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)])
    github.merge.side_effect = RuntimeError("timeout")
    asyncio.run(AutoMerger(store, github).run_once())
    assert result(store)["decisions"][0]["merged"] is True


def test_refusals_never_merge_and_are_logged_once(tmp_path, caplog):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1, mergeable="UNKNOWN")])
    merger = AutoMerger(store, github)
    with caplog.at_level(logging.INFO, logger="localci.auto_merge"):
        asyncio.run(merger.run_once())
        asyncio.run(merger.run_once())
    github.merge.assert_not_awaited()
    reason = (
        "not merged: GitHub has not worked out whether it can merge yet (UNKNOWN); retrying next interval"
    )
    assert result(store)["decisions"][0]["reason"] == reason
    logged = [r for r in caplog.records if "not merged" in r.getMessage()]
    assert len(logged) == 1 and logged[0].getMessage() == f"Auto-merge o/r #1 {reason}"
    assert logged[0].event_tag == "auto-merge" and logged[0].event_pr == "1"


def test_path_prefix_reads_every_changed_file(tmp_path):
    store = make_store(tmp_path, auto_merge={"path_prefix": "execution_files/"})
    github = FakeGitHub([node(1)], files=[{"filename": "execution_files/a.md"}, {"filename": "Makefile"}])
    asyncio.run(AutoMerger(store, github).run_once())
    github.merge.assert_not_awaited()
    assert ("GET", "repos/o/r/pulls/1/files") in github.requests
    assert result(store)["decisions"][0]["reason"] == "not merged: changes Makefile, outside execution_files/"
    github.files = [{"filename": "execution_files/a.md"}]
    asyncio.run(AutoMerger(store, github).run_once())
    github.merge.assert_awaited_once()


def test_disabled_and_unserved_repositories_are_skipped(tmp_path):
    store = make_store(tmp_path, auto_merge={"enabled": False})
    github = FakeGitHub([node(1)])
    asyncio.run(AutoMerger(store, github).run_once())
    github.candidates.assert_not_awaited()
    # Auto-merge on, but my-ci neither runs nor watches the repository.
    store.execute(
        "UPDATE repos SET config=? WHERE name=?", (json.dumps({"auto_merge": {"enabled": True}}), REPO)
    )
    asyncio.run(AutoMerger(store, github).run_once())
    github.candidates.assert_not_awaited()
    github.merge.assert_not_awaited()
    assert store.auto_merge_results() == {}


def test_missing_merge_permission_is_named(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)], repo=repository(viewerPermission="READ"))
    asyncio.run(AutoMerger(store, github).run_once())
    github.merge.assert_not_awaited()
    value = result(store)
    assert "Contents: Read and write" in value["error"] and "GitHub reports READ access" in value["error"]
    assert value["permission"] == value["error"]

    github = FakeGitHub([node(1)])
    github.merge.side_effect = GitHubError(403, "PUT", "repos/o/r/pulls/1/merge")
    asyncio.run(AutoMerger(store, github).run_once())
    value = result(store)
    reason = value["decisions"][0]["reason"]
    assert reason.startswith("not merged: GitHub refused the merge (HTTP 403)")
    assert "Contents: Read and write" in reason and "repo scope" in reason
    assert value["permission"] == reason
    assert ("GET", "repos/o/r/pulls/1") not in github.requests


def test_head_moved_before_merge(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1)])
    github.merge.side_effect = GitHubError(409, "PUT", "repos/o/r/pulls/1/merge")
    asyncio.run(AutoMerger(store, github).run_once())
    assert "head changed before the merge" in result(store)["decisions"][0]["reason"]


def test_github_failure_is_recorded(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([])
    github.candidates.side_effect = RuntimeError("GitHub GraphQL query failed")
    asyncio.run(AutoMerger(store, github).run_once())
    assert result(store)["error"] == "Could not check pull requests: GitHub GraphQL query failed"


def rest_pr(number=1):
    return {
        "number": number,
        "title": "t",
        "state": "open",
        "draft": False,
        "head": {"sha": HEAD, "ref": f"plan-{number}", "repo": {"full_name": REPO}},
        "base": {"sha": BASE, "ref": "main", "repo": {"full_name": REPO}},
        "user": {"login": "o"},
    }


def test_repository_that_runs_here_needs_its_own_passing_run_and_review(tmp_path):
    store = make_store(tmp_path, enabled=True, review=True, workflows=[".github/workflows/ci.yml"])
    github = FakeGitHub([node(1)])
    asyncio.run(AutoMerger(store, github).run_once())
    assert result(store)["decisions"][0]["reason"] == "not merged: my-ci has not run this pull request yet"
    rid = store.enqueue(REPO, rest_pr(), {})
    steps = [
        {"name": "CI", "state": "success"},
        {"name": "mergeCraft", "state": "failure", "review_failure_threshold": "major"},
    ]
    store.execute("UPDATE runs SET state='success',steps=? WHERE id=?", (json.dumps(steps), rid))
    asyncio.run(AutoMerger(store, github).run_once())
    assert result(store)["decisions"][0]["reason"] == "not merged: mergeCraft review is failure"
    github.merge.assert_not_awaited()
    steps[1]["state"] = "success"
    store.execute("UPDATE runs SET steps=? WHERE id=?", (json.dumps(steps), rid))
    asyncio.run(AutoMerger(store, github).run_once())
    github.merge.assert_awaited_once_with(REPO, 1, HEAD, "merge")


def test_the_interval_is_honoured(tmp_path):
    store = make_store(tmp_path)
    now = [1000.0]
    merger = AutoMerger(store, FakeGitHub([]), clock=lambda: now[0])
    merger.run_once = AsyncMock()

    async def ticks():
        results = []
        for at in (1000, 1030, 1059.9, 1060, 1100):
            now[0] = at
            results.append(await merger.tick())
        store.save_auto_merge_settings({"interval_seconds": 120})
        for at in (1170, 1180):
            now[0] = at
            results.append(await merger.tick())
        return results

    assert asyncio.run(ticks()) == [True, False, False, True, False, False, True]
    assert merger.run_once.await_count == 3


def test_loop_survives_a_failed_pass(tmp_path):
    store = make_store(tmp_path)
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    merger = AutoMerger(store, FakeGitHub([]), sleep=sleep)
    merger.tick = AsyncMock(side_effect=[RuntimeError("boom"), False])
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(merger.loop())
    assert sleeps == [1, 1] and merger.tick.await_count == 2


async def test_candidates_page_through_every_open_pull_request(tmp_path):
    github = GitHub(tmp_path / "token")
    page = lambda n, more: {  # noqa: E731
        "repository": {
            **repository(),
            "pullRequests": {"pageInfo": {"hasNextPage": more, "endCursor": f"c{n}"}, "nodes": [node(n)]},
        }
    }
    github.graphql = AsyncMock(side_effect=[page(1, True), page(2, False)])
    repo, prs = await github.auto_merge_candidates(REPO)
    assert [p["number"] for p in prs] == [1, 2] and "pullRequests" not in repo
    assert [c.args[1]["cursor"] for c in github.graphql.await_args_list] == [None, "c1"]
    github.graphql = AsyncMock(return_value=page(3, True))
    with pytest.raises(RuntimeError, match="refusing a partial list"):
        await github.auto_merge_candidates(REPO, max_pages=2)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.discover(
        [{"full_name": REPO, "private": True, "html_url": "https://github.com/o/r", "default_branch": "main"}]
    )
    with TestClient(
        app, headers={"Tailscale-User-Login": "owner@example.com", "Origin": controller.base_url}
    ) as http:
        yield http, controller


def test_settings_api(client):
    http, c = client
    saved = {
        "enabled": True,
        "label": "execution-files",
        "path_prefix": "execution_files",
        "method": "squash",
    }
    assert http.put(f"/api/repos/{REPO}", json={"watch_only": True, "auto_merge": saved}).status_code == 200
    config = json.loads(c.store.repo(REPO)["config"])["auto_merge"]
    assert config == {**saved, "path_prefix": "execution_files/", "delete_branch": True}
    # A client that does not send auto-merge options keeps them.
    assert http.put(f"/api/repos/{REPO}", json={"watch_only": True}).status_code == 200
    assert json.loads(c.store.repo(REPO)["config"])["auto_merge"] == config
    bad = {"watch_only": True, "auto_merge": {"enabled": True, "path_prefix": "../etc"}}
    assert http.put(f"/api/repos/{REPO}", json=bad).status_code == 422
    assert http.put(f"/api/repos/{REPO}", json={"auto_merge": {"method": "octopus"}}).status_code == 422

    assert http.get("/api/auto-merge").json() == {"settings": {"interval_seconds": 60}, "results": {}}
    assert http.put("/api/auto-merge", json={"interval_seconds": 5}).status_code == 422
    assert http.put("/api/auto-merge", json={"interval_seconds": 120}).json()["settings"] == {
        "interval_seconds": 120
    }
    assert c.store.auto_merge_settings() == {"interval_seconds": 120}

    c.store.record_auto_merge_result(REPO, {"checked": 1.0, "decisions": [], "unlabelled": 0, "error": ""})
    repo = next(r for r in http.get("/api/state").json()["repos"] if r["name"] == REPO)
    assert repo["auto_merge_result"]["checked"] == 1.0
    assert repo["config"]["auto_merge"]["enabled"] is True


def test_worker_runs_the_auto_merge_loop(tmp_path, monkeypatch):
    from localci import worker

    started = []
    running = asyncio.Event()

    async def loop(self):
        started.append(self)
        running.set()
        await asyncio.Event().wait()

    async def idle(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(worker.AutoMerger, "loop", loop)
    for name in ("monitor", "worker", "heartbeat", "index_legacy_logs"):
        monkeypatch.setattr(worker.Controller, name, idle)

    async def serve():
        stop = asyncio.Event()
        task = asyncio.create_task(worker.serve(tmp_path, stop))
        await asyncio.wait_for(running.wait(), 10)
        stop.set()
        await task

    asyncio.run(serve())
    assert len(started) == 1


def test_one_merge_per_repository_per_pass(tmp_path):
    store = make_store(tmp_path)
    github = FakeGitHub([node(1), node(2)])
    asyncio.run(AutoMerger(store, github).run_once())
    github.merge.assert_awaited_once_with(REPO, 1, HEAD, "merge")
    later = result(store)["decisions"][1]
    assert later["pr"] == 2 and later["merged"] is False
    assert later["reason"] == "not merged: #1 merged first; checking again next interval"
    # A merge GitHub only queued also moves on to the next interval.
    github = FakeGitHub([node(1), node(2)], after={"state": "open", "merged": False})
    asyncio.run(AutoMerger(store, github).run_once())
    assert github.merge.await_count == 1


def test_auto_merge_accepts_a_review_skipped_by_trusted_base_policy(tmp_path):
    store = make_store(
        tmp_path, enabled=True, review=True, ci_requires_review=True, workflows=[".github/workflows/ci.yml"]
    )
    rid = store.enqueue(REPO, rest_pr(), {})
    policy = {
        "name": "mergeCraft",
        "state": "skipped",
        "message": "Review skipped by trusted base policy",
        "skipped_by_policy": True,
    }
    steps = [{"name": "Checkout", "state": "success"}, {"name": "ci.yml", "state": "success"}, policy]
    store.execute("UPDATE runs SET state='success',steps=? WHERE id=?", (json.dumps(steps), rid))
    github = FakeGitHub([node(1)])
    asyncio.run(AutoMerger(store, github).run_once())
    github.merge.assert_awaited_once_with(REPO, 1, HEAD, "merge")
    assert result(store)["decisions"][0]["merged"] is True
    # Any other skip is not a passing review.
    del policy["skipped_by_policy"]
    store.execute("UPDATE runs SET steps=? WHERE id=?", (json.dumps(steps), rid))
    github = FakeGitHub([node(1)])
    asyncio.run(AutoMerger(store, github).run_once())
    github.merge.assert_not_awaited()
    assert result(store)["decisions"][0]["reason"] == "not merged: mergeCraft review is skipped"
