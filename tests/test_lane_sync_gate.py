"""The sync pull request's gate, merge and settlement (spec §10.5).

The sync pull request (``kind = sync``) is judged by the lane's own ``green`` rules,
``ignore_checks`` included, and merged with a merge commit whatever the lane's merge
method. It is never diagnosed, re-run, updated or fixed: a red or conflicting sync pauses
the lane and names it. Merged or closed by someone else, it is settled and its snapshot
deleted. Only the ``lane-sync/`` branch the engine stored is ever deleted.
"""

import json

import pytest

from localci.github import GitHubError
from tests.lane_fakes import (
    MY_CI,
    REPO,
    SNAPSHOT,
    STAGING,
    lane_result,
    make_store,
    promote_pass,
    rows,
    saved_lane,
    staged,
)
from tests.lane_sync_fakes import (
    DIRECT,
    HOUR,
    RESUME,
    SYNC_BRANCH,
    SYNC_HEAD,
    SYNC_PR,
    SyncGitHub,
    WallClock,
    merge_put,
    promoted,
    ref_delete,
    refused_then_merged,
    set_promote,
    sync_lane,
    sync_open,
    work,
)
from tests.lane_sync_fakes import (
    N as N_PROMOTION,
)
from tests.test_lane_router import check


def red_reason(reason: str) -> str:
    return (
        f"sync pull request #{SYNC_PR} into {STAGING} cannot be merged: {reason}; bring {STAGING} level "
        f"with main by hand, or close #{SYNC_PR}{RESUME}"
    )


# ---------------------------------------------------------------- green and merged


def test_a_sync_is_green_by_the_lanes_rules_with_its_ignored_checks(tmp_path):
    store, github, clock = sync_open(tmp_path, green={"ignore_checks": ["flaky"]})
    github.set_checks(SYNC_PR, [check(), check("flaky", "FAILURE")])
    promote_pass(store, github, clock)
    assert github.writes() == [merge_put(), ref_delete(SYNC_BRANCH)]
    assert rows(store)[SYNC_PR]["state"] == "merged"


def test_a_check_the_lane_does_not_ignore_keeps_the_sync_from_merging(tmp_path):
    store, github, clock = sync_open(tmp_path)
    github.set_checks(SYNC_PR, [check(), check("flaky", "FAILURE")])
    promote_pass(store, github, clock)
    assert github.merges() == []
    assert rows(store)[SYNC_PR]["state"] == "red"


def test_a_sync_is_merged_with_a_merge_commit_when_the_lane_squashes(tmp_path):
    store, github, clock = sync_open(tmp_path)
    assert saved_lane(store).get("merge", {}).get("method", "squash") == "squash"
    github.set_checks(SYNC_PR, [check()])
    promote_pass(store, github, clock)
    assert github.merges() == [merge_put(method="merge")]


def test_a_sync_is_merged_with_a_merge_commit_when_the_lane_rebases(tmp_path):
    store, github, clock = sync_open(tmp_path, merge={"method": "rebase", "delete_branch": True})
    github.repos[REPO]["rebaseMergeAllowed"] = True
    github.set_checks(SYNC_PR, [check()])
    promote_pass(store, github, clock)
    assert github.merges() == [merge_put(method="merge")]


def test_without_merge_commits_the_lane_shows_an_error_and_opens_nothing(tmp_path):
    store, github, clock = refused_then_merged(tmp_path)
    github.repos[REPO]["mergeCommitAllowed"] = False
    promote_pass(store, github, clock)
    assert github.writes() == [DIRECT, ref_delete(SNAPSHOT)]
    message = (
        f"a sync pull request into {STAGING} needs merge commits, which the repository does not allow; "
        f"allow merge commits, or merge main into {STAGING} by hand"
    )
    assert lane_result(store)["error"] == message
    github.requests.clear()
    clock.advance(HOUR)
    promote_pass(store, github, clock)
    assert github.writes() == []
    assert lane_result(store)["error"] == message
    # Allowed again: the stored need is acted on.
    github.repos[REPO]["mergeCommitAllowed"] = True
    clock.advance(60)
    promote_pass(store, github, clock)
    assert [r[2]["head"] for r in github.pulls_posts()] == [SYNC_BRANCH]


# ---------------------------------------------------------------- red: pause, never fix


def assert_never_remedied(store, github):
    assert not [r for r in github.requests if r[1].endswith(("/rerun-failed-jobs", "/update-branch"))]
    assert github.branch_check_reads == [] and github.check_run_reads == []
    assert store.rows("SELECT * FROM lane_attempts WHERE repo=? AND number=?", (REPO, SYNC_PR)) == []
    assert rows(store)[SYNC_PR]["klass"] == ""


def test_a_red_sync_pauses_the_lane_naming_it_and_is_never_re_run_or_updated(tmp_path):
    store, github, clock = sync_open(tmp_path)
    pr = github.pr(REPO, SYNC_PR)
    github.set_checks(SYNC_PR, [check(), check("e2e", "CANCELLED")])
    github.workflow_runs[(pr["headRefOid"], "e2e")] = (501, 601)  # re-runnable, were it routed
    pr["baseRefOid"] = "0" * 40  # behind the staging tip, were it routed
    promote_pass(store, github, clock)
    assert github.writes() == []
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == red_reason("checks failing: e2e cancelled")
    assert_never_remedied(store, github)
    # Resumed without a fix: paused again, still nothing sent.
    store.resume_lane(REPO, "deps")
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.writes() == []
    assert saved_lane(store)["paused"] is True
    assert_never_remedied(store, github)


def test_a_conflicting_sync_pauses_the_lane_naming_it(tmp_path):
    store, github, clock = sync_open(tmp_path)
    github.set_checks(SYNC_PR, [check()])
    github.pr(REPO, SYNC_PR)["mergeable"] = "CONFLICTING"
    promote_pass(store, github, clock)
    assert github.writes() == []
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == red_reason("GitHub reports it CONFLICTING")
    assert_never_remedied(store, github)


def test_a_sync_whose_head_moved_is_never_merged(tmp_path):
    store, github, clock = sync_open(tmp_path)
    github.set_checks(SYNC_PR, [check()], sha="4" * 40)
    github.branches[REPO][SYNC_BRANCH] = "4" * 40
    promote_pass(store, github, clock)
    assert github.merges() == []
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == red_reason(
        f"its head moved off {SYNC_HEAD[:12]}, the commit my-ci opened it at"
    )


# ---------------------------------------------------------------- settled by someone else


def test_a_sync_merged_by_someone_else_is_settled_and_its_snapshot_deleted(tmp_path):
    store, github, clock = sync_open(tmp_path)
    github.close_sync(merged=True)
    promote_pass(store, github, clock)
    assert github.writes() == [ref_delete(SYNC_BRANCH)]
    assert (rows(store)[SYNC_PR]["state"], rows(store)[SYNC_PR]["reason"]) == (
        "merged",
        f"merged into {STAGING}",
    )
    assert work(store)["sync"] == {}
    github.requests.clear()
    clock.advance(HOUR)
    promote_pass(store, github, clock)
    assert github.writes() == []


def test_a_sync_closed_by_someone_else_is_settled_and_not_opened_again(tmp_path):
    store, github, clock = sync_open(tmp_path)
    github.close_sync(merged=False)
    promote_pass(store, github, clock)
    assert github.writes() == [ref_delete(SYNC_BRANCH)]
    assert (rows(store)[SYNC_PR]["state"], rows(store)[SYNC_PR]["reason"]) == ("released", "closed")
    assert work(store)["sync"] == {}
    github.requests.clear()
    for _ in range(2):
        clock.advance(HOUR)
        promote_pass(store, github, clock)
    assert github.writes() == []


# ---------------------------------------------------------------- branches


def test_only_the_lane_sync_branch_the_engine_stored_is_ever_deleted(tmp_path):
    store, github, clock = refused_then_merged(tmp_path)
    github.branches[REPO]["lane-sync/dep_test-other"] = "4" * 40
    promote_pass(store, github, clock)
    github.set_checks(SYNC_PR, [check()])
    for _ in range(3):
        clock.advance(60)
        promote_pass(store, github, clock)
    deleted = {r[1].removeprefix("repos/o/r/git/refs/heads/") for r in github.deletes()}
    assert deleted == {SNAPSHOT, SYNC_BRANCH}
    assert github.branches[REPO]["lane-sync/dep_test-other"] == "4" * 40


def test_a_pr_from_a_lane_sync_branch_is_never_routed(tmp_path):
    store = make_store(tmp_path, lanes=[sync_lane()])
    pr = staged(
        8,
        login=MY_CI,
        typename="User",
        labels=("refactor",),
        baseRefName="main",
        headRefName="lane-sync/dep_test-20261207-0001",
    )
    github = SyncGitHub([pr], ahead=0)
    config = json.loads(store.repo(REPO)["config"])
    config["lanes"][0]["match"] = [{"labels": ["refactor"]}]
    store.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps(config), REPO))
    promote_pass(store, github, WallClock())
    assert github.writes() == []
    assert 8 not in rows(store)


# ---------------------------------------------------------------- failing checks alone, refused merges


def test_a_sync_whose_only_check_failed_is_red_and_pauses_the_lane(tmp_path):
    store, github, clock = sync_open(tmp_path)
    github.set_checks(SYNC_PR, [check(conclusion="FAILURE")])
    promote_pass(store, github, clock)
    assert github.writes() == []
    assert rows(store)[SYNC_PR]["state"] == "red"
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == red_reason("checks failing: CI / test failure")
    assert_never_remedied(store, github)


def test_a_routed_pull_request_whose_only_check_failed_is_still_judged_as_before(tmp_path):
    from tests.lane_fakes import seed, track_pass

    store = make_store(tmp_path, lanes=[sync_lane()])
    seed(store, 3)
    github = SyncGitHub([staged(3, checks=[check(conclusion="FAILURE")])])
    track_pass(store, github)
    assert rows(store)[3]["state"] == "waiting"


@pytest.mark.parametrize("status", [405, 403, 422])
def test_a_permanently_refused_sync_merge_pauses_the_lane_once(tmp_path, status):
    from localci.auto_merge import merge_error

    store, github, clock = sync_open(tmp_path)
    github.set_checks(SYNC_PR, [check()])
    error = GitHubError(status, "PUT", f"repos/o/r/pulls/{SYNC_PR}/merge")
    github.merge_errors[SYNC_PR] = [error, error, error]
    for _ in range(3):
        promote_pass(store, github, clock)
        clock.advance(60)
    assert github.merges() == [merge_put()]
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == red_reason(merge_error(error, REPO))


@pytest.mark.parametrize(
    "error",
    [
        GitHubError(502, "PUT", f"repos/o/r/pulls/{SYNC_PR}/merge"),
        GitHubError(403, "PUT", f"repos/o/r/pulls/{SYNC_PR}/merge", retry_after=30.0),
    ],
    ids=["502", "403-rate-limited"],
)
def test_a_transient_sync_merge_failure_is_retried(tmp_path, error):
    store, github, clock = sync_open(tmp_path)
    github.set_checks(SYNC_PR, [check()])
    github.merge_errors[SYNC_PR] = [error]
    promote_pass(store, github, clock)
    assert saved_lane(store).get("paused", False) is False
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.merges() == [merge_put(), merge_put()]
    assert rows(store)[SYNC_PR]["state"] == "merged"


# ---------------------------------------------------------------- seams with the fixer and branch rules


def test_no_fix_attempt_starts_for_a_red_sync_pull_request(tmp_path):
    from unittest.mock import MagicMock

    fixer = MagicMock()
    fixer.credentials.return_value = {"OPENAI_API_KEY": "fixture-only-value"}
    fixer.redaction.return_value = []
    store, github, clock = sync_open(tmp_path, lane=sync_lane() | {"fix": {"enabled": True}})
    github.set_checks(SYNC_PR, [check(), check("lint", "FAILURE")])
    promote_pass(store, github, clock, fixer=fixer)
    assert fixer.mock_calls == []
    assert store.rows("SELECT * FROM lane_attempts WHERE repo=?", (REPO,)) == []
    assert rows(store)[SYNC_PR]["state"] == "red"
    assert saved_lane(store)["paused"] is True
    assert not [r for r in github.writes() if "lane-fix/" in json.dumps(r)]


def test_a_stored_clean_up_never_deletes_a_lanes_staging_or_target_branch(tmp_path):
    from tests.lane_fakes import BASE_MAIN, STAGING_TIP

    store = make_store(tmp_path, lanes=[sync_lane()])
    store.save_lane_promotion_work(
        REPO,
        {
            "pending": {},
            "cleanup": {
                STAGING: {"lane": "deps", "head": STAGING_TIP},
                "main": {"lane": "deps", "head": BASE_MAIN},
            },
            "reset": {},
            "sync": {},
        },
    )
    github = SyncGitHub(ahead=0)
    promote_pass(store, github, WallClock())
    assert github.deletes() == []
    assert {STAGING, "main"} <= set(github.branches[REPO])


# ---------------------------------------------------------------- a 405 GitHub asks to retry


def test_a_sync_merge_405_github_asks_to_retry_is_retried_not_paused(tmp_path):
    store, github, clock = sync_open(tmp_path)
    github.set_checks(SYNC_PR, [check()])
    github.merge_errors[SYNC_PR] = [
        GitHubError(405, "PUT", f"repos/o/r/pulls/{SYNC_PR}/merge", retryable=True)
    ]
    promote_pass(store, github, clock)
    assert saved_lane(store).get("paused", False) is False
    assert rows(store)[SYNC_PR]["state"] == "green"
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.merges() == [merge_put(), merge_put()]
    assert rows(store)[SYNC_PR]["state"] == "merged"


# ---------------------------------------------------------------- promotion turned off, lane paused

# What the lane says while a stored need to bring the staging branch level waits for promotion.
SYNC_WAITS = (
    f"{STAGING} is behind main after a promotion; the sync pull request that brings it level opens "
    f"once promotion is on again for this lane, or merge main into {STAGING} by hand"
)


def promotion_turned_off(tmp_path, **kwargs):
    """``sync_open``, then the operator turns promotion off for the lane."""
    store, github, clock = sync_open(tmp_path, **kwargs)
    set_promote(store, enabled=False)
    return store, github, clock


def assert_nothing_opened(store, github, clock, passes=3):
    """Later passes, hours apart, open no sync and no promotion and write nothing."""
    github.requests.clear()
    for _ in range(passes):
        clock.advance(7 * HOUR)
        promote_pass(store, github, clock)
    assert github.writes() == []
    assert [row["number"] for row in rows(store).values() if row["kind"] in ("sync", "promotion")] == [
        N_PROMOTION,
        SYNC_PR,
    ]


def test_a_sync_merged_by_someone_while_promotion_is_off_is_settled(tmp_path):
    store, github, clock = promotion_turned_off(tmp_path)
    github.close_sync(merged=True)
    promote_pass(store, github, clock)
    assert github.writes() == [ref_delete(SYNC_BRANCH)]
    assert (rows(store)[SYNC_PR]["state"], rows(store)[SYNC_PR]["reason"]) == (
        "merged",
        f"merged into {STAGING}",
    )
    assert work(store)["sync"] == {} and work(store)["cleanup"] == {}
    assert lane_result(store)["error"] == ""
    assert_nothing_opened(store, github, clock)


def test_a_sync_closed_by_someone_while_promotion_is_off_is_settled_and_not_opened_again(tmp_path):
    store, github, clock = promotion_turned_off(tmp_path)
    github.close_sync(merged=False)
    promote_pass(store, github, clock)
    assert github.writes() == [ref_delete(SYNC_BRANCH)]
    assert (rows(store)[SYNC_PR]["state"], rows(store)[SYNC_PR]["reason"]) == ("released", "closed")
    assert work(store)["sync"] == {}
    assert_nothing_opened(store, github, clock)


def test_a_sync_my_ci_merges_while_promotion_is_off_drops_the_need_and_its_snapshot(tmp_path):
    store, github, clock = promotion_turned_off(tmp_path)
    github.set_checks(SYNC_PR, [check()])
    promote_pass(store, github, clock)
    assert github.writes() == [merge_put(), ref_delete(SYNC_BRANCH)]
    assert rows(store)[SYNC_PR]["state"] == "merged"
    assert work(store)["sync"] == {}
    assert_nothing_opened(store, github, clock)


def test_a_red_sync_still_pauses_the_lane_while_promotion_is_off(tmp_path):
    store, github, clock = promotion_turned_off(tmp_path)
    github.set_checks(SYNC_PR, [check(), check("e2e", "FAILURE")])
    promote_pass(store, github, clock)
    assert github.writes() == []
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == red_reason("checks failing: e2e failure")


def test_a_sync_closed_while_the_lane_is_paused_is_left_until_resume(tmp_path):
    """Pausing holds every write of the lane, its sync and promotion included: the sync is
    settled by the first pass after Resume, whether or not promotion is on."""
    store, github, clock = promotion_turned_off(tmp_path)
    assert store.pause_lane(REPO, "deps", reason="paused by the operator") is True
    github.close_sync(merged=False)
    for _ in range(2):
        promote_pass(store, github, clock)
        clock.advance(HOUR)
    assert github.writes() == []
    assert rows(store)[SYNC_PR]["state"] == "waiting"
    assert work(store)["sync"]["deps"]["number"] == SYNC_PR
    assert store.resume_lane(REPO, "deps") is True
    promote_pass(store, github, clock)
    assert github.writes() == [ref_delete(SYNC_BRANCH)]
    assert rows(store)[SYNC_PR]["state"] == "released"
    assert work(store)["sync"] == {}


def test_a_refused_sync_back_while_promotion_is_off_waits_for_promotion_and_says_so(tmp_path):
    store, github, clock = promoted(tmp_path)
    set_promote(store, enabled=False)
    github.refuse_direct_merge()
    github.merge_promotion(N_PROMOTION)
    promote_pass(store, github, clock)
    # The promotion is settled as with promotion on, but no sync pull request is opened.
    assert github.writes() == [DIRECT, ref_delete(SNAPSHOT)]
    assert rows(store)[N_PROMOTION]["state"] == "merged"
    assert github.sync_prs() == [] and github.sync_branches() == []
    assert "number" not in work(store)["sync"]["deps"]
    assert lane_result(store)["error"] == SYNC_WAITS
    github.requests.clear()
    clock.advance(7 * HOUR)
    promote_pass(store, github, clock)
    assert github.writes() == []
    assert lane_result(store)["error"] == SYNC_WAITS
    # Promotion on again: the stored need is acted on.
    set_promote(store, enabled=True)
    clock.advance(60)
    promote_pass(store, github, clock)
    (opened,) = github.pulls_posts()
    assert opened[2]["head"].startswith("lane-sync/") and opened[2]["base"] == STAGING
