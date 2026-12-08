"""The ``merge`` step (spec §1.1, §7.2; plan 0002 D4, D6, W1.3).

A green routed pull request is merged into its lane's staging branch with
``PUT pulls/{n}/merge`` carrying the head the gate passed and the lane's method, and is
recorded ``merged`` only when GitHub reads it back as merged. One merge per lane per pass.
"""

import asyncio

import httpx
import pytest

from localci.auto_merge import merge_error
from localci.github import GitHubError
from tests.lane_fakes import (
    MERGE_SHA,
    REFACTOR_STAGING,
    REPO,
    STAGING,
    LaneGitHub,
    check,
    deps_lane,
    head,
    lane_result,
    make_engine,
    make_store,
    refactor_lane,
    refactor_pr,
    repository,
    rows,
    run_pass,
    seed,
    staged,
    state,
)

IGNORED_REVIEW = [check(), check("mergecraft review", "FAILURE")]
MERGED_FIRST = "#1 merged first; checking again next interval"


def put(number, method="squash", sha=None):
    return ("PUT", f"repos/o/r/pulls/{number}/merge", {"sha": sha or head(number), "merge_method": method})


def delete(number):
    return ("DELETE", f"repos/o/r/git/refs/heads/dependabot/pip/thing-{number}", None)


def two_green(tmp_path, **lane_fields):
    store = make_store(tmp_path, lanes=[deps_lane(**lane_fields)])
    seed(store, 1)
    seed(store, 2)
    github = LaneGitHub([staged(1), staged(2)])
    return store, github


def merge_decision(store, number, lane_id="deps") -> dict:
    (decision,) = [d for d in lane_result(store, lane_id)["decisions"] if d["pr"] == number and "merged" in d]
    return decision


def merged_status(store, number):
    found = store.rows("SELECT merged FROM dashboard_pr_status WHERE repo=? AND number=?", (REPO, number))
    return found[0]["merged"] if found else None


# ---------------------------------------------------------------- done when


def test_done_when_the_first_green_pr_merges_and_the_second_waits_for_the_next_pass(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane(green={"ignore_checks": ["mergecraft review"]})])
    seed(store, 1)
    seed(store, 2)
    store.replace_prs(REPO, [{"number": 1}, {"number": 2}])
    github = LaneGitHub([staged(1, checks=IGNORED_REVIEW), staged(2, checks=IGNORED_REVIEW)])
    woken = []
    asyncio.run(make_engine(store, github, on_merged=lambda: woken.append(True)).run_once())

    assert github.merges() == [put(1)]
    # Recorded merged only after GitHub read it back.
    position = github.requests.index(put(1))
    assert ("GET", "repos/o/r/pulls/1", None) in github.requests[position + 1 :]
    assert state(store, 1) == ("merged", "merged into dep_test")
    assert state(store, 2) == ("green", MERGED_FIRST)
    assert lane_result(store)["counts"] == {"merged": 1, "green": 1}
    # As auto-merge does: the dashboard's open-PR row goes, the merge is recorded, and
    # the controller is woken.
    assert [row["number"] for row in store.rows("SELECT number FROM prs WHERE repo=?", (REPO,))] == [2]
    assert merged_status(store, 1) == 1
    assert woken == [True]
    # The head branch is deleted under auto-merge's rules.
    assert github.deletes() == [delete(1)]
    assert merge_decision(store, 1)["branch"] == "branch dependabot/pip/thing-1 deleted"
    assert merge_decision(store, 1)["merged"] is True

    # The next pass merges the second one.
    github.requests.clear()
    run_pass(store, github)
    assert github.merges() == [put(2)]
    assert state(store, 2) == ("merged", "merged into dep_test")
    # A merged row is not merged or read again.
    github.requests.clear()
    run_pass(store, github)
    assert github.requests == []


@pytest.mark.parametrize(("method", "repo_fields"), [("merge", {}), ("rebase", {"rebaseMergeAllowed": True})])
def test_the_lanes_merge_method_is_sent(tmp_path, method, repo_fields):
    store = make_store(tmp_path, lanes=[deps_lane(merge={"method": method})])
    seed(store, 1)
    github = LaneGitHub([staged(1)], repo=repository(**repo_fields))
    run_pass(store, github)
    assert github.merges() == [put(1, method)]
    assert state(store, 1)[0] == "merged"


def test_the_merge_carries_the_head_the_gate_passed_not_the_stored_one(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, sha="c" * 40)  # Someone pushed since the last pass.
    github = LaneGitHub([staged(1)])
    run_pass(store, github)
    assert github.merges() == [put(1, sha=head(1))]
    assert rows(store)[1]["head"] == head(1)


def test_a_pr_that_is_not_green_is_never_merged(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="green", reason="ready to merge")  # Green last pass ...
    seed(store, 2)
    seed(store, 3)
    github = LaneGitHub(
        [
            staged(1, checks=[check(), check("lint", "FAILURE")]),  # ... red now.
            staged(2, checks=[check()] * 100, total=101),
            staged(3, mergeable="UNKNOWN"),
        ]
    )
    run_pass(store, github)
    assert github.writes() == []
    assert [rows(store)[n]["state"] for n in (1, 2, 3)] == ["red", "waiting", "waiting"]


# ---------------------------------------------------------------- GitHub's answers


def test_a_moved_head_keeps_it_green_with_the_head_changed_message(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1)
    github = LaneGitHub([staged(1)])
    # Someone pushed between the candidate read and the merge: GitHub answers 409.
    github.merge_errors[1] = [GitHubError(409, "PUT", "repos/o/r/pulls/1/merge")]
    woken = []
    asyncio.run(make_engine(store, github, on_merged=lambda: woken.append(True)).run_once())
    assert state(store, 1) == (
        "green",
        "the head changed before the merge (HTTP 409); checking the new head next interval",
    )
    assert woken == []
    assert github.merges() == [put(1)]
    assert github.deletes() == []
    assert ("GET", "repos/o/r/pulls/1", None) not in github.requests


@pytest.mark.parametrize("status_code", [403, 404, 405, 422])
def test_a_refused_merge_keeps_it_green_with_merge_errors_reason(tmp_path, status_code):
    store, github = two_green(tmp_path)
    exc = GitHubError(status_code, "PUT", "repos/o/r/pulls/1/merge")
    github.merge_errors[1] = [exc]
    run_pass(store, github)
    assert state(store, 1) == ("green", merge_error(exc, REPO))
    assert merge_decision(store, 1)["merged"] is False


def test_the_405_reason_is_merge_errors_text():
    exc = GitHubError(405, "PUT", "repos/o/r/pulls/1/merge")
    assert merge_error(exc, REPO) == (
        "GitHub refused the merge (HTTP 405): branch protection, required reviews or checks, "
        "or the merge method do not allow it"
    )


def test_a_refused_merge_does_not_use_up_the_lanes_merge_for_the_pass(tmp_path):
    """Nothing landed on the staging branch, so the next green PR is still decided on a
    current tip and may merge in the same pass."""
    store, github = two_green(tmp_path)
    github.merge_errors[1] = [GitHubError(405, "PUT", "repos/o/r/pulls/1/merge")]
    run_pass(store, github)
    assert github.merges() == [put(1), put(2)]
    assert state(store, 2) == ("merged", "merged into dep_test")


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (GitHubError(502, "PUT", "repos/o/r/pulls/1/merge"), "GitHub returned HTTP 502 for the merge"),
        (GitHubError(503, "PUT", "repos/o/r/pulls/1/merge"), "GitHub returned HTTP 503 for the merge"),
        (
            GitHubError(429, "PUT", "repos/o/r/pulls/1/merge", retry_after=30.0),
            "GitHub returned HTTP 429 for the merge",
        ),
        (GitHubError(429, "PUT", "repos/o/r/pulls/1/merge"), "GitHub returned HTTP 429 for the merge"),
    ],
    ids=["502", "503", "429-retry-after", "429"],
)
def test_a_transient_merge_failure_is_tried_again_next_pass(tmp_path, exc, reason):
    """Not remembered as a refusal: the next pass sends the merge again."""
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1)
    github = LaneGitHub([staged(1)])
    github.merge_errors[1] = [exc]
    run_pass(store, github)
    assert state(store, 1) == ("green", reason)
    run_pass(store, github)
    assert github.merges() == [put(1), put(1)]
    assert state(store, 1) == ("merged", "merged into dep_test")


def test_an_unanswered_merge_request_that_github_merged_is_merged(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1)
    github = LaneGitHub([staged(1)])
    github.lost_answer.add(1)
    run_pass(store, github)
    assert state(store, 1) == ("merged", "merged into dep_test")
    assert ("GET", "repos/o/r/pulls/1", None) in github.requests[github.requests.index(put(1)) + 1 :]


def test_an_unanswered_merge_request_github_did_not_merge_stays_green(tmp_path):
    store, github = two_green(tmp_path)
    github.merge_errors[1] = [httpx.ConnectError("no route")]
    run_pass(store, github)
    assert state(store, 1) == ("green", "merge requested; GitHub says OPEN")
    # The outcome was unknown when it was sent: no other merge in this lane this pass.
    assert github.merges() == [put(1)]


def test_a_merge_github_accepted_but_did_not_merge_is_not_recorded_merged(tmp_path):
    """A merge queue answers the request without merging; only the read-back counts."""
    store, github = two_green(tmp_path)
    store.replace_prs(REPO, [{"number": 1}, {"number": 2}])
    github.queued.add(1)
    woken = []
    asyncio.run(make_engine(store, github, on_merged=lambda: woken.append(True)).run_once())
    assert state(store, 1) == ("green", "merge requested; GitHub says OPEN")
    assert github.merges() == [put(1)]
    assert state(store, 2)[0] == "green"
    assert woken == [] and github.deletes() == []
    assert len(store.rows("SELECT number FROM prs WHERE repo=?", (REPO,))) == 2
    assert merged_status(store, 1) is None


@pytest.mark.parametrize(
    "exc", [GitHubError(502, "GET", "repos/o/r/pulls/1"), httpx.ReadTimeout("slow")], ids=["502", "timeout"]
)
def test_no_merge_is_recorded_without_a_read_back(tmp_path, exc):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1)
    store.replace_prs(REPO, [{"number": 1}])
    github = LaneGitHub([staged(1)])
    github.read_back_errors[1] = exc
    woken = []
    asyncio.run(make_engine(store, github, on_merged=lambda: woken.append(True)).run_once())
    assert github.merges() == [put(1)]
    assert rows(store)[1]["state"] != "merged"
    assert woken == [] and github.deletes() == []
    assert merged_status(store, 1) is None


# ---------------------------------------------------------------- the head branch


def test_the_branch_is_kept_when_another_open_pr_targets_it(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1)
    other = staged(4, login="someone", typename="User", baseRefName="dependabot/pip/thing-1")
    github = LaneGitHub([staged(1), other])
    run_pass(store, github)
    assert state(store, 1)[0] == "merged"
    assert github.deletes() == []
    assert merge_decision(store, 1)["branch"] == (
        "branch dependabot/pip/thing-1 kept: another open pull request targets it"
    )


def test_the_branch_is_kept_when_it_moved_past_the_merged_head(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1)
    github = LaneGitHub([staged(1)])
    github.branches[REPO]["dependabot/pip/thing-1"] = "c" * 40
    run_pass(store, github)
    assert github.deletes() == []
    assert (
        merge_decision(store, 1)["branch"]
        == "branch dependabot/pip/thing-1 kept: it moved past the merged head"
    )


def test_delete_branch_false_deletes_nothing(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane(merge={"method": "squash", "delete_branch": False})])
    seed(store, 1)
    github = LaneGitHub([staged(1)])
    run_pass(store, github)
    assert state(store, 1)[0] == "merged"
    assert github.deletes() == []
    assert ("GET", "repos/o/r/git/ref/heads/dependabot/pip/thing-1", None) not in github.requests
    assert "branch" not in merge_decision(store, 1)


class BranchGitHub:
    """Just the two calls the branch-deletion function makes."""

    def __init__(self, tip=None, tip_error=None, delete_error=None):
        self.tip, self.tip_error, self.delete_error = tip, tip_error, delete_error
        self.deleted: list[tuple[str, str]] = []

    async def branch_tip(self, repo, branch):
        if self.tip_error:
            raise GitHubError(self.tip_error, "GET", f"repos/{repo}/git/ref/heads/{branch}")
        return self.tip

    async def delete_branch(self, repo, branch):
        if self.delete_error:
            raise GitHubError(self.delete_error, "DELETE", f"repos/{repo}/git/refs/heads/{branch}")
        self.deleted.append((repo, branch))


@pytest.mark.parametrize(
    ("pr_fields", "bases", "github", "note", "deleted"),
    [
        ({}, set(), BranchGitHub(tip=head(1)), "branch feature deleted", True),
        (
            {"headRefName": "main"},
            set(),
            BranchGitHub(tip=head(1)),
            "branch kept: it is the default branch",
            False,
        ),
        (
            {"headRefName": ""},
            set(),
            BranchGitHub(tip=head(1)),
            "branch kept: it is the default branch",
            False,
        ),
        (
            {},
            {"feature"},
            BranchGitHub(tip=head(1)),
            "branch feature kept: another open pull request targets it",
            False,
        ),
        ({}, set(), BranchGitHub(tip="c" * 40), "branch feature kept: it moved past the merged head", False),
        ({}, set(), BranchGitHub(tip_error=404), "branch feature already deleted", False),
        ({}, set(), BranchGitHub(tip_error=502), "branch feature kept: GitHub returned HTTP 502", False),
        ({}, set(), BranchGitHub(tip=head(1), delete_error=422), "branch feature already deleted", False),
        (
            {},
            set(),
            BranchGitHub(tip=head(1), delete_error=403),
            "branch feature kept: GitHub returned HTTP 403",
            False,
        ),
    ],
    ids=[
        "deleted",
        "default-branch",
        "no-name",
        "targeted",
        "moved",
        "gone",
        "tip-error",
        "delete-gone",
        "delete-refused",
    ],
)
async def test_the_shared_branch_deletion_rules(pr_fields, bases, github, note, deleted):
    """The rules ``AutoMerger.delete_branch`` applied, moved to one module function both
    loops call: ``delete_merged_branch(github, repo, pr, repository, bases)``."""
    from localci.auto_merge import delete_merged_branch

    pr = {"headRefName": "feature", "headRefOid": head(1), **pr_fields}
    assert await delete_merged_branch(github, REPO, pr, repository(), bases) == note
    assert github.deleted == ([(REPO, "feature")] if deleted else [])


# ---------------------------------------------------------------- lanes in one repository


def test_a_paused_lane_merges_nothing_while_the_active_lane_beside_it_merges(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane(paused=True), refactor_lane()])
    seed(store, 1, state="green", reason="ready to merge")
    seed(store, 3, lane_id="refactor", base=REFACTOR_STAGING)
    github = LaneGitHub([staged(1), refactor_pr(3)])
    run_pass(store, github)
    assert github.merges() == [put(3)]
    assert state(store, 1) == ("green", "ready to merge")
    assert state(store, 3) == ("merged", "merged into ref_test")


def test_a_paused_lane_alone_merges_nothing(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane(paused=True)])
    seed(store, 1, state="green", reason="ready to merge")
    github = LaneGitHub([staged(1)])
    run_pass(store, github)
    assert github.candidate_reads == [] and github.requests == []
    assert state(store, 1) == ("green", "ready to merge")


def test_each_lane_merges_at_most_one_pr_per_pass(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane(), refactor_lane()])
    for number in (1, 2):
        seed(store, number)
    for number in (3, 4):
        seed(store, number, lane_id="refactor", base=REFACTOR_STAGING)
    github = LaneGitHub([staged(1), staged(2), refactor_pr(3), refactor_pr(4)])
    run_pass(store, github)
    assert github.merges() == [put(1), put(3)]
    assert state(store, 2) == ("green", MERGED_FIRST)
    assert state(store, 4) == ("green", "#3 merged first; checking again next interval")
    assert lane_result(store, "refactor")["counts"] == {"merged": 1, "green": 1}


def test_two_green_prs_merge_on_consecutive_passes_never_in_one(tmp_path):
    store, github = two_green(tmp_path)
    run_pass(store, github)
    assert github.merges() == [put(1)]
    run_pass(store, github)
    assert github.merges() == [put(1), put(2)]
    assert github.branches[REPO][STAGING] == MERGE_SHA


def test_the_worker_wakes_the_controller_after_a_lane_merge(tmp_path, monkeypatch):
    from localci import lane_engine, worker

    started = []
    running = asyncio.Event()

    async def loop(self):
        started.append(self)
        running.set()
        await asyncio.Event().wait()

    async def idle(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(lane_engine.LaneEngine, "loop", loop)
    monkeypatch.setattr(worker.AutoMerger, "loop", idle)
    for name in ("monitor", "worker", "heartbeat", "index_legacy_logs"):
        monkeypatch.setattr(worker.Controller, name, idle)

    async def serve():
        stop = asyncio.Event()
        task = asyncio.create_task(worker.serve(tmp_path, stop))
        await asyncio.wait_for(running.wait(), 10)
        stop.set()
        await task

    asyncio.run(serve())
    (engine,) = started
    assert callable(engine.on_merged)
    assert getattr(engine.on_merged, "__name__", "") == "set"


# ---------------------------------------------------------------- WV follow-ups: L1, L4, N1


def test_a_merge_whose_read_back_failed_gets_the_merge_bookkeeping_when_found_merged(tmp_path):
    """L1: the merge request went out and GitHub merged, but the read-back failed. The
    next pass (a new engine, as after a restart) finds it merged and does what a merge
    read back at once does: deletes the head branch, removes the open-PR row, records the
    dashboard status and wakes the controller, exactly once."""
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1)
    store.replace_prs(REPO, [{"number": 1}])
    github = LaneGitHub([staged(1)])
    github.read_back_errors[1] = GitHubError(502, "GET", "repos/o/r/pulls/1")
    woken = []
    asyncio.run(make_engine(store, github, on_merged=lambda: woken.append(True)).run_once())
    assert github.merges() == [put(1)]
    assert state(store, 1)[0] == "green"
    assert woken == [] and github.deletes() == []

    del github.read_back_errors[1]
    github.requests.clear()
    asyncio.run(make_engine(store, github, on_merged=lambda: woken.append(True)).run_once())
    assert github.merges() == []
    assert state(store, 1) == ("merged", "merged into dep_test")
    assert github.deletes() == [delete(1)]
    assert store.rows("SELECT number FROM prs WHERE repo=?", (REPO,)) == []
    assert merged_status(store, 1) == 1
    assert woken == [True]
    assert merge_decision(store, 1)["branch"] == "branch dependabot/pip/thing-1 deleted"

    github.requests.clear()
    asyncio.run(make_engine(store, github, on_merged=lambda: woken.append(True)).run_once())
    assert github.requests == [] and woken == [True]


def test_a_pr_merged_by_someone_else_gets_no_lane_bookkeeping(tmp_path):
    """L1 only covers the lane's own merge request: a pull request a person merged into
    the staging branch is recorded ``merged``, and its branch is not the lane's to delete."""
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="green", reason="ready to merge")
    github = LaneGitHub([staged(1)])
    github.close(1, merged=True)
    woken = []
    asyncio.run(make_engine(store, github, on_merged=lambda: woken.append(True)).run_once())
    assert state(store, 1) == ("merged", "merged into dep_test")
    assert github.deletes() == [] and woken == []


def test_a_merge_request_github_refused_leaves_no_marker_behind(tmp_path):
    """L1: the marker that a merge request went out is dropped when GitHub refuses it, so
    a later merge by someone else gets no lane bookkeeping."""
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1)
    github = LaneGitHub([staged(1)])
    github.merge_errors[1] = [GitHubError(405, "PUT", "repos/o/r/pulls/1/merge")]
    run_pass(store, github)
    assert state(store, 1)[0] == "green"
    github.close(1, merged=True)
    woken = []
    asyncio.run(make_engine(store, github, on_merged=lambda: woken.append(True)).run_once())
    assert state(store, 1) == ("merged", "merged into dep_test")
    assert github.deletes() == [] and woken == []


class RebasedGitHub(LaneGitHub):
    """Someone changes the base of #1 to ``main`` between the candidate read and the merge."""

    async def request(self, method, path, *, credential=None, **kwargs):
        if method == "PUT" and path == "repos/o/r/pulls/1/merge":
            pr = self.pr(REPO, 1)
            self.prs[REPO][self.prs[REPO].index(pr)] = {**pr, "baseRefName": "main"}
        return await super().request(method, path, credential=credential, **kwargs)


def test_a_merge_github_reads_back_into_another_base_is_released_not_merged(tmp_path):
    """L4: the read-back must show the staging branch as the base before ``merged``."""
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1)
    github = RebasedGitHub([staged(1)])
    run_pass(store, github)
    assert github.merges() == [put(1)]
    assert state(store, 1) == ("released", "merged into main outside the lane")
    assert github.deletes() == []
    assert ("GET", "repos/o/r/git/ref/heads/dependabot/pip/thing-1", None) not in github.requests
    assert merge_decision(store, 1)["merged"] is False
    assert merged_status(store, 1) == 1


def test_a_lost_read_back_of_a_merge_into_another_base_is_released_later(tmp_path):
    """L1 with L4: the next pass records the truth and deletes nothing."""
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1)
    github = RebasedGitHub([staged(1)])
    github.read_back_errors[1] = GitHubError(502, "GET", "repos/o/r/pulls/1")
    run_pass(store, github)
    assert state(store, 1)[0] == "green"
    del github.read_back_errors[1]
    run_pass(store, github)
    assert state(store, 1) == ("released", "merged into main outside the lane")
    assert github.deletes() == []


class BrokenTipGitHub(LaneGitHub):
    """Reading the head branch of #1 raises something that is not a GitHub answer."""

    async def branch_tip(self, repo, branch):
        if branch == "dependabot/pip/thing-1":
            raise RuntimeError("GitHub did not report a commit for the branch")
        return await super().branch_tip(repo, branch)


def test_an_error_deleting_the_branch_after_a_merge_does_not_fail_the_pass(tmp_path):
    """N1: the merge stands, the bookkeeping runs, the error is in the lane's decisions,
    and the repository's other lane still merges in the same pass."""
    store = make_store(tmp_path, lanes=[deps_lane(), refactor_lane()])
    seed(store, 1)
    seed(store, 3, lane_id="refactor", base=REFACTOR_STAGING)
    store.replace_prs(REPO, [{"number": 1}, {"number": 3}])
    github = BrokenTipGitHub([staged(1), refactor_pr(3)])
    woken = []
    asyncio.run(make_engine(store, github, on_merged=lambda: woken.append(True)).run_once())
    assert github.merges() == [put(1), put(3)]
    assert state(store, 1) == ("merged", "merged into dep_test")
    assert state(store, 3) == ("merged", f"merged into {REFACTOR_STAGING}")
    assert store.lane_results()[REPO]["error"] == ""
    assert merge_decision(store, 1)["branch"] == (
        "branch dependabot/pip/thing-1 kept: deleting it failed (RuntimeError)"
    )
    assert merged_status(store, 1) == 1
    assert woken == [True, True]


# ---------------------------------------------------------------- the deletion's outcome, structured


@pytest.mark.parametrize(
    ("pr_fields", "bases", "github", "outcome"),
    [
        ({}, set(), BranchGitHub(tip=head(1)), "deleted"),
        ({"headRefName": "main"}, set(), BranchGitHub(tip=head(1)), "kept"),
        ({}, {"feature"}, BranchGitHub(tip=head(1)), "kept"),
        ({}, set(), BranchGitHub(tip="c" * 40), "kept"),
        ({}, set(), BranchGitHub(tip_error=404), "deleted"),
        ({}, set(), BranchGitHub(tip_error=502), "failed"),
        ({}, set(), BranchGitHub(tip=head(1), delete_error=422), "deleted"),
        ({}, set(), BranchGitHub(tip=head(1), delete_error=403), "failed"),
    ],
    ids=[
        "deleted",
        "default-branch",
        "targeted",
        "moved",
        "gone",
        "tip-error",
        "delete-gone",
        "delete-refused",
    ],
)
async def test_the_branch_deletion_outcome_is_structured_and_worded_as_before(
    pr_fields, bases, github, outcome
):
    """``delete_branch_outcome`` gives the kind of outcome beside the words
    ``delete_merged_branch`` returns, so a caller never parses the words."""
    from localci.auto_merge import delete_branch_outcome, delete_merged_branch

    pr = {"headRefName": "feature", "headRefOid": head(1), **pr_fields}
    result = await delete_branch_outcome(github, REPO, pr, repository(), bases)
    assert result.outcome == outcome
    github.deleted.clear()
    assert result.message == await delete_merged_branch(github, REPO, pr, repository(), bases)
