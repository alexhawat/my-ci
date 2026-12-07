"""The gate of an open promotion pull request (spec §7.1, §10.3; plan 0005 D4, W1.4).

A promotion is judged by the same gate as a routed pull request, with the target branch as
base, an empty ignore list and the promotion's merge method. The engine merges it only when
``promote.auto_merge`` is true, at the head the gate passed and with the promotion method;
otherwise a green promotion waits for the operator.
"""

import copy
import json

import pytest

from localci.auto_merge import merge_error
from localci.github import GitHubError
from tests.lane_fakes import (
    BASE_MAIN,
    FIRST_PROMOTION,
    HOUR,
    REPO,
    SNAPSHOT,
    STAGING,
    STAGING_TIP,
    T0,
    PromoteGitHub,
    WallClock,
    check,
    make_store,
    merged_row,
    promote_pass,
    promotions,
    repository,
    rows,
    state,
    status,
)
from tests.lane_fakes import deps_lane as base_lane

N = FIRST_PROMOTION
REVIEW = "mergecraft review"
READY = "ready; waiting for the operator to merge"
SYNC = ("POST", "repos/o/r/merges", {"base": STAGING, "head": "main"})


def put(sha=STAGING_TIP, method="merge"):
    return ("PUT", f"repos/o/r/pulls/{N}/merge", {"sha": sha, "merge_method": method})


def ref_delete(branch=SNAPSHOT):
    return ("DELETE", f"repos/o/r/git/refs/heads/{branch}", None)


def lane(**promote):
    # The lane merges routed PRs with squash and ignores the review check on them.
    return base_lane(
        green={"ignore_checks": [REVIEW]},
        merge={"method": "squash"},
        promote={"enabled": True, **promote},
    )


def opened(tmp_path, *, repo=None, **promote):
    store = make_store(tmp_path, lanes=[lane(**promote)])
    merged_row(store, 1, updated=T0 - HOUR)
    github = PromoteGitHub(repo=copy.deepcopy(repo) if repo else None)
    clock = WallClock()
    promote_pass(store, github, clock)
    assert [p["number"] for p in promotions(store, "open")] == [N]
    github.requests.clear()
    clock.advance(60)
    return store, github, clock


def test_a_promotion_does_not_ignore_the_checks_the_lane_ignores(tmp_path):
    store, github, clock = opened(tmp_path, auto_merge=True)
    github.set_checks(N, [check(), check(REVIEW, "FAILURE")])
    promote_pass(store, github, clock)
    assert state(store, N) == ("red", f"checks failing: {REVIEW} failure")
    assert github.writes() == []


def test_a_promotion_with_only_ignored_names_passing_is_judged_on_them(tmp_path):
    store, github, clock = opened(tmp_path)
    github.set_checks(N, [check(REVIEW)])
    promote_pass(store, github, clock)
    # The review passed and counts: nothing is ignored, so the promotion is green.
    assert state(store, N) == ("green", READY)


def test_a_green_promotion_without_auto_merge_waits_for_the_operator(tmp_path):
    store, github, clock = opened(tmp_path)
    github.set_checks(N, [check(), check(REVIEW)])
    for _ in range(3):
        promote_pass(store, github, clock)
        clock.advance(HOUR)
        assert state(store, N) == ("green", READY)
    assert github.writes() == []
    assert promotions(store, "open")[0]["number"] == N


def test_with_auto_merge_it_merges_at_the_gated_head_with_the_promotion_method(tmp_path):
    store, github, clock = opened(tmp_path, auto_merge=True)
    github.set_checks(N, [check(), check(REVIEW)])
    promote_pass(store, github, clock)
    clock.advance(60)
    promote_pass(store, github, clock)
    # Merged with the promotion's method (merge), not the lane's (squash); then settled.
    assert github.writes() == [put(), SYNC, ref_delete()]
    assert state(store, N) == ("merged", "merged into main")
    assert promotions(store)[-1]["state"] == "merged"


def test_auto_merge_uses_the_head_the_gate_passed_not_the_snapshot(tmp_path):
    store, github, clock = opened(tmp_path, auto_merge=True)
    pushed = "8" * 40  # a fix pushed to the snapshot branch since it was opened
    github.branches[REPO][SNAPSHOT] = pushed
    github.set_checks(N, [check(), check(REVIEW)], sha=pushed)
    promote_pass(store, github, clock)
    assert github.writes()[0] == put(sha=pushed)
    assert rows(store)[N]["head"] == pushed


@pytest.mark.parametrize(
    "checks",
    [
        [check(conclusion=None, status="IN_PROGRESS")],
        [check(), check("e2e", "FAILURE")],
    ],
    ids=["pending", "failing"],
)
def test_auto_merge_never_merges_a_promotion_that_is_not_green(tmp_path, checks):
    store, github, clock = opened(tmp_path, auto_merge=True)
    github.set_checks(N, checks)
    promote_pass(store, github, clock)
    assert github.writes() == []
    assert state(store, N)[0] in ("waiting", "red")


def test_the_promotion_method_must_be_allowed_by_the_repository(tmp_path):
    store, github, clock = opened(
        tmp_path, auto_merge=True, method="rebase", repo=repository(rebaseMergeAllowed=False)
    )
    github.set_checks(N, [check(), check(REVIEW)])
    promote_pass(store, github, clock)
    assert state(store, N) == ("waiting", "the repository does not allow rebase merges")
    assert github.writes() == []


def test_a_refused_auto_merge_keeps_the_promotion_open(tmp_path):
    store, github, clock = opened(tmp_path, auto_merge=True)
    github.set_checks(N, [check(), check(REVIEW)])
    error = GitHubError(405, "PUT", f"repos/o/r/pulls/{N}/merge")
    github.merge_errors[N] = [error]
    promote_pass(store, github, clock)
    assert github.writes() == [put()]
    assert state(store, N) == ("green", merge_error(error, REPO))
    assert promotions(store, "open")[0]["number"] == N
    assert SNAPSHOT in github.branches[REPO]


# ---------------------------------------------------------------- verifier follow-up: a repository my-ci runs


def run_promotion(store, *, base, head=STAGING_TIP):
    """my-ci's own run of the promotion pull request, passed."""
    pr = {
        "number": N,
        "title": "chore(deps): promote dep_test (1 pull request)",
        "state": "open",
        "draft": False,
        "head": {"sha": head, "ref": SNAPSHOT, "repo": {"full_name": REPO}},
        "base": {"sha": base, "ref": "main", "repo": {"full_name": REPO}},
        "user": {"login": "my-ci-bot"},
    }
    rid = store.enqueue(REPO, pr, {})
    store.execute(
        "UPDATE runs SET state='success',steps=? WHERE id=?",
        (json.dumps([{"name": "CI", "state": "success"}]), rid),
    )


def test_a_promotion_on_a_repository_my_ci_runs_needs_its_own_run_on_the_target_tip(tmp_path):
    store = make_store(tmp_path, lanes=[lane()], enabled=True, watch_only=False)
    merged_row(store, 1, updated=T0 - HOUR)
    github = PromoteGitHub()
    clock = WallClock()
    promote_pass(store, github, clock)
    assert [p["number"] for p in promotions(store, "open")] == [N]
    github.set_checks(N, [check(), status()])
    github.requests.clear()
    clock.advance(60)
    promote_pass(store, github, clock)
    assert state(store, N) == ("waiting", "my-ci has not run this pull request yet")
    run_promotion(store, base="a" * 40)  # an older tip of the target branch
    clock.advance(60)
    promote_pass(store, github, clock)
    assert state(store, N) == (
        "waiting",
        f"my-ci has not finished a run of head {STAGING_TIP[:7]} on base {BASE_MAIN[:7]} yet",
    )
    run_promotion(store, base=BASE_MAIN)
    clock.advance(60)
    promote_pass(store, github, clock)
    assert state(store, N) == ("green", READY)
    assert github.writes() == []
