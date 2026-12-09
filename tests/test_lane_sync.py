"""Bringing the staging branch level through a pull request (spec §10.5).

After a promotion merged with ``promote.method: merge``, the direct ``POST merges`` stays the
first attempt. When the staging branch's rules refuse it permanently (403, 404 or 422 that
is not a rate limit), my-ci creates ``lane-sync/<staging>-<YYYYMMDD-HHMM>`` (UTC) at the
staging branch's tip, merges the target into it and opens one pull request from it into
the staging branch (more in ``tests/test_lane_sync_staging_tip.py``). A 409 still
pauses the lane; a transient failure is retried and opens nothing. Every pass runs on a new
engine object over the same store, as after a worker restart.
"""

import time

import httpx
import pytest

from localci.github import GitHubError
from tests.lane_fakes import (
    PROMOTED,
    REPO,
    SNAPSHOT,
    STAGING,
    STAGING_TIP,
    WallClock,
    lane_result,
    promote_pass,
    promotions,
    rows,
    saved_lane,
)
from tests.lane_sync_fakes import (
    DIRECT,
    HOUR,
    RESUME,
    SYNC_BRANCH,
    SYNC_HEAD,
    SYNC_MERGE,
    SYNC_PR,
    N,
    merge_put,
    promoted,
    ref_delete,
    ref_post,
    refused_then_merged,
    work,
)
from tests.test_lane_router import check

CONFLICT = "staging branch conflicts with main; merge main into it by hand"


def pulls_post(github) -> tuple:
    (post,) = github.pulls_posts()
    return post


# ---------------------------------------------------------------- done when


def test_done_when_a_refused_direct_merge_is_followed_by_one_sync_pull_request(tmp_path):
    store, github, clock = refused_then_merged(tmp_path, 422)
    promote_pass(store, github, clock)
    writes = github.writes()
    assert writes[:4] == [DIRECT, ref_delete(SNAPSHOT), ref_post(SYNC_BRANCH, STAGING_TIP), SYNC_MERGE]
    assert [r[:2] for r in writes[4:]] == [("POST", "repos/o/r/pulls")]
    post = writes[4][2]
    assert (post["head"], post["base"]) == (SYNC_BRANCH, STAGING)
    assert post["title"] == f"chore(deps): bring {STAGING} level with main"
    assert SYNC_BRANCH in post["body"] and PROMOTED in post["body"]
    # Each write was read back before the next.
    requests = [r[:2] for r in github.requests]
    created = requests.index(("POST", "repos/o/r/git/refs"))
    assert ("GET", f"repos/o/r/git/ref/heads/{SYNC_BRANCH}") in requests[created + 1 :]
    opened_at = requests.index(("POST", "repos/o/r/pulls"))
    assert ("GET", f"repos/o/r/pulls/{SYNC_PR}") in requests[opened_at + 1 :]
    row = rows(store)[SYNC_PR]
    assert (row["kind"], row["state"], row["base"], row["head"]) == ("sync", "waiting", STAGING, SYNC_HEAD)
    assert row["lane"] == "deps"
    # The refused direct merge leaves no error behind; the promotion is settled.
    assert lane_result(store)["error"] == ""
    assert promotions(store)[0]["state"] == "merged"
    assert promotions(store)[0]["reason"] == ""
    assert saved_lane(store).get("paused", False) is False

    # Checks still running: nothing more is sent, however many passes.
    github.requests.clear()
    for _ in range(3):
        clock.advance(HOUR)
        promote_pass(store, github, clock)
    assert github.writes() == []
    assert rows(store)[SYNC_PR]["state"] == "waiting"

    # Green: one merge with a merge commit at the head the gate passed, a read-back, and
    # the deletion of the lane-sync branch only.
    github.set_checks(SYNC_PR, [check()])
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.writes() == [merge_put(), ref_delete(SYNC_BRANCH)]
    requests = [r[:2] for r in github.requests]
    merged_at = requests.index(("PUT", f"repos/o/r/pulls/{SYNC_PR}/merge"))
    assert ("GET", f"repos/o/r/pulls/{SYNC_PR}") in requests[merged_at + 1 :]
    assert (rows(store)[SYNC_PR]["state"], rows(store)[SYNC_PR]["reason"]) == (
        "merged",
        f"merged into {STAGING}",
    )
    assert github.sync_branches() == []
    assert {"main", STAGING} <= set(github.branches[REPO])
    assert work(store)["sync"] == {}
    assert lane_result(store)["error"] == ""

    # Done: nothing more.
    github.requests.clear()
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.writes() == []


def test_the_target_branch_is_never_a_pull_request_head_nor_deleted(tmp_path):
    store, github, clock = refused_then_merged(tmp_path)
    promote_pass(store, github, clock)
    github.set_checks(SYNC_PR, [check()])
    for _ in range(3):
        clock.advance(60)
        promote_pass(store, github, clock)
    heads = [r[2]["head"] for r in github.pulls_posts()]
    assert heads == [SYNC_BRANCH]
    assert all(not r[1].endswith(("/heads/main", f"/heads/{STAGING}")) for r in github.deletes())


# ---------------------------------------------------------------- the direct merge stays first


def test_a_conflicting_direct_merge_still_pauses_the_lane_and_opens_nothing(tmp_path):
    store, github, clock = refused_then_merged(tmp_path, 409)
    promote_pass(store, github, clock)
    assert github.writes() == [DIRECT, ref_delete(SNAPSHOT)]
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == CONFLICT + RESUME
    assert github.sync_branches() == [] and github.pulls_posts() == []
    assert work(store)["sync"] == {}
    # Resumed without a fix: still no sync pull request.
    store.resume_lane(REPO, "deps")
    github.requests.clear()
    clock.advance(HOUR)
    promote_pass(store, github, clock)
    assert github.sync_branches() == [] and github.pulls_posts() == []


@pytest.mark.parametrize(
    "error",
    [
        GitHubError(502, "POST", "repos/o/r/merges"),
        GitHubError(429, "POST", "repos/o/r/merges", retry_after=30.0),
        GitHubError(403, "POST", "repos/o/r/merges", retry_after=30.0),
        httpx.ReadTimeout("no answer"),
    ],
    ids=["502", "429", "403-rate-limited", "transport"],
)
def test_a_transient_direct_merge_failure_is_retried_and_opens_nothing(tmp_path, error):
    store, github, clock = promoted(tmp_path)
    github.fail("POST", "merges", error)
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert github.writes() == [DIRECT]
    assert github.sync_branches() == [] and github.pulls_posts() == []
    assert work(store)["sync"] == {}
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.writes() == [DIRECT, DIRECT, ref_delete(SNAPSHOT)]
    assert github.sync_branches() == [] and github.pulls_posts() == []
    assert work(store)["sync"] == {}
    assert lane_result(store)["error"] == ""


def test_nothing_behind_opens_nothing_and_clears_the_need(tmp_path):
    store, github, clock = refused_then_merged(tmp_path)
    github.behind[STAGING] = 0  # the staging branch already has everything the target has
    promote_pass(store, github, clock)
    assert github.writes() == [DIRECT, ref_delete(SNAPSHOT)]
    assert work(store)["sync"] == {}
    assert lane_result(store)["error"] == ""
    github.requests.clear()
    clock.advance(HOUR)
    promote_pass(store, github, clock)
    assert github.writes() == []


# ---------------------------------------------------------------- the snapshot's name


def test_the_sync_stamp_is_utc(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        store, github, clock = refused_then_merged(tmp_path)
        promote_pass(store, github, clock)  # 12:02 UTC, 04:02 local
        assert ref_post(SYNC_BRANCH, STAGING_TIP) in github.writes()
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


@pytest.mark.parametrize("status", [422, 409])
def test_a_sync_stamp_collision_takes_the_next_name_and_leaves_the_other_branch_alone(tmp_path, status):
    store, github, clock = refused_then_merged(tmp_path)
    github.ref_exists_status = status
    github.branches[REPO][SYNC_BRANCH] = "4" * 40
    promote_pass(store, github, clock)
    (pr,) = github.sync_prs()
    assert pr["headRefName"] == f"{SYNC_BRANCH}-2"
    assert github.branches[REPO][SYNC_BRANCH] == "4" * 40
    assert github.branches[REPO][f"{SYNC_BRANCH}-2"] == SYNC_HEAD
    assert ref_delete(SYNC_BRANCH) not in github.writes()


# ---------------------------------------------------------------- refusals, lost answers, restarts


def test_a_refused_sync_pull_request_deletes_its_snapshot_and_is_recorded_once(tmp_path):
    store, github, clock = refused_then_merged(tmp_path)
    github.fail("POST", "pulls", GitHubError(422, "POST", "repos/o/r/pulls"))
    promote_pass(store, github, clock)
    assert github.writes()[-1] == ref_delete(SYNC_BRANCH)
    assert len(github.pulls_posts()) == 1
    assert github.sync_branches() == []
    message = (
        f"GitHub refused to open the sync pull request from {SYNC_BRANCH} into {STAGING} (HTTP 422); "
        f"merge main into {STAGING} by hand"
    )
    assert lane_result(store)["error"] == message
    assert saved_lane(store).get("paused", False) is False
    # Not sent again; the reason stays shown.
    github.requests.clear()
    for _ in range(3):
        clock.advance(HOUR)
        promote_pass(store, github, clock)
        assert github.writes() == []
        assert lane_result(store)["error"] == message


@pytest.mark.parametrize(
    ("method", "prefix", "error", "after"),
    [
        ("POST", "pulls", httpx.ReadTimeout("no answer"), True),
        ("POST", "pulls", GitHubError(502, "POST", "repos/o/r/pulls"), True),
        ("GET", f"pulls/{SYNC_PR}", GitHubError(502, "GET", f"repos/o/r/pulls/{SYNC_PR}"), False),
    ],
    ids=["answer-lost", "502-after-opening", "read-back-failed"],
)
def test_a_sync_pull_request_whose_answer_was_lost_is_adopted_never_opened_twice(
    tmp_path, method, prefix, error, after
):
    store, github, clock = refused_then_merged(tmp_path)
    github.fail(method, prefix, error, after=after)
    promote_pass(store, github, clock)
    assert SYNC_PR not in rows(store)
    for _ in range(3):
        clock.advance(60)
        promote_pass(store, github, clock)
    assert len(github.pulls_posts()) == 1
    assert [pr["number"] for pr in github.sync_prs()] == [SYNC_PR]
    assert (rows(store)[SYNC_PR]["kind"], rows(store)[SYNC_PR]["state"]) == ("sync", "waiting")
    assert github.sync_branches() == [SYNC_BRANCH]


@pytest.mark.parametrize(
    ("method", "prefix", "error", "after"),
    [
        ("POST", "git/refs", GitHubError(502, "POST", "repos/o/r/git/refs"), False),
        ("POST", "git/refs", httpx.ReadTimeout("no answer"), True),
        ("GET", f"git/ref/heads/{SYNC_BRANCH}", GitHubError(502, "GET", "repos/o/r/git/ref"), False),
    ],
    ids=["create-502", "create-answer-lost", "read-back-502"],
)
def test_an_engine_restart_mid_open_ends_with_exactly_one_sync_pull_request(
    tmp_path, method, prefix, error, after
):
    store, github, clock = refused_then_merged(tmp_path)
    github.fail(method, prefix, error, after=after)
    promote_pass(store, github, clock)  # the worker stops after this pass
    for _ in range(3):
        clock.advance(60)
        promote_pass(store, github, clock)  # a new engine object each time
    creations = [r for r in github.writes() if r[:2] == ("POST", "repos/o/r/git/refs")]
    assert {r[2]["ref"] for r in creations} == {f"refs/heads/{SYNC_BRANCH}"}
    assert len(github.pulls_posts()) == 1
    assert [pr["headRefName"] for pr in github.sync_prs()] == [SYNC_BRANCH]
    assert [row["number"] for row in rows(store).values() if row["kind"] == "sync"] == [SYNC_PR]


def test_a_lost_sync_pull_request_is_adopted_only_from_the_stored_branch(tmp_path):
    """A pull request into the staging branch from some other ``lane-sync/`` branch is not
    my-ci's: it is neither adopted nor routed, and my-ci opens its own."""
    from tests.lane_fakes import MY_CI, staged

    store, github, clock = refused_then_merged(tmp_path)
    foreign = staged(
        7,
        login=MY_CI,
        typename="User",
        baseRefName=STAGING,
        headRefName="lane-sync/dep_test-other",
        sha="4" * 40,
    )
    github.prs[REPO].append(foreign)
    github.branches[REPO]["lane-sync/dep_test-other"] = "4" * 40
    promote_pass(store, github, clock)
    assert 7 not in rows(store)
    assert pulls_post(github)[2]["head"] == SYNC_BRANCH
    assert github.branches[REPO]["lane-sync/dep_test-other"] == "4" * 40


def test_the_sync_pass_uses_the_injected_wall_clock(tmp_path):
    store, github, _ = refused_then_merged(tmp_path)
    promote_pass(store, github, WallClock(1796648400.0))  # 2026-12-07 13:00 UTC
    assert ref_post("lane-sync/dep_test-20261207-1300", STAGING_TIP) in github.writes()


# ---------------------------------------------------------------- adoption is only of my-ci's own head


def test_a_fork_pull_request_from_a_branch_of_the_stored_name_is_never_adopted(tmp_path):
    from tests.lane_sync_fakes import fork_pr

    store, github, clock = refused_then_merged(tmp_path)
    github.fail("POST", "pulls", GitHubError(502, "POST", "repos/o/r/pulls"))  # before GitHub acts
    promote_pass(store, github, clock)
    assert github.sync_prs() == []
    github.prs[REPO].append(fork_pr(7, SYNC_BRANCH, STAGING, sha=SYNC_HEAD))
    clock.advance(60)
    promote_pass(store, github, clock)
    assert 7 not in rows(store)
    own = [pr["number"] for pr in github.sync_prs() if not pr.get("isCrossRepository")]
    assert own == [SYNC_PR]
    assert work(store)["sync"]["deps"]["number"] == SYNC_PR
    assert (rows(store)[SYNC_PR]["kind"], rows(store)[SYNC_PR]["head"]) == ("sync", SYNC_HEAD)


def test_a_pull_request_from_the_stored_branch_at_another_commit_is_never_adopted(tmp_path):
    from tests.lane_fakes import staged

    store, github, clock = refused_then_merged(tmp_path)
    github.fail("POST", "pulls", GitHubError(502, "POST", "repos/o/r/pulls"))
    promote_pass(store, github, clock)
    # Someone pushed to the snapshot and opened a pull request from it.
    github.branches[REPO][SYNC_BRANCH] = "4" * 40
    github.prs[REPO].append(
        staged(
            7, login="octo-cat", typename="User", baseRefName=STAGING, headRefName=SYNC_BRANCH, sha="4" * 40
        )
    )
    clock.advance(60)
    promote_pass(store, github, clock)
    assert 7 not in rows(store)
    assert saved_lane(store).get("paused", False) is False
    (post,) = [r for r in github.pulls_posts() if r[2]["head"] != SYNC_BRANCH]
    assert post[2]["head"] == f"{SYNC_BRANCH}-2"
    assert github.branches[REPO][SYNC_BRANCH] == "4" * 40


# ---------------------------------------------------------------- no promotion of merge history alone


def test_no_promotion_opens_when_the_staging_branch_differs_only_by_merge_history(tmp_path):
    store, github, clock = refused_then_merged(tmp_path)
    promote_pass(store, github, clock)
    github.set_checks(SYNC_PR, [check()])
    clock.advance(60)
    promote_pass(store, github, clock)
    assert rows(store)[SYNC_PR]["state"] == "merged"
    github.history_only.add(STAGING)  # its only commits ahead are merges of the target
    github.requests.clear()
    for _ in range(2):
        clock.advance(7 * HOUR)
        promote_pass(store, github, clock)
    assert github.writes() == []
    assert len(promotions(store)) == 1
    assert lane_result(store)["next_promotion"] is None


# ---------------------------------------------------------------- public repository hygiene


def test_product_code_names_no_plan_ids():
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parent.parent / "localci"
    hits = [
        f"{path.name}:{number}"
        for path in sorted(root.glob("*.py"))
        for number, text in enumerate(path.read_text().splitlines(), 1)
        if re.search(r"\bplan (D\d+|\d{4})\b", text)
    ]
    assert hits == []


def test_a_pull_request_left_alone_on_a_moved_snapshot_is_named_on_my_cis_own_sync(tmp_path):
    """my-ci opened #101, its answer was lost, and someone pushed to the snapshot before the
    next pass: #101 is not adopted, and the sync my-ci opens instead says so."""
    store, github, clock = refused_then_merged(tmp_path)
    github.fail("POST", "pulls", httpx.ReadTimeout("no answer"), after=True)
    promote_pass(store, github, clock)
    github.branches[REPO][SYNC_BRANCH] = "4" * 40
    github.set_checks(SYNC_PR, [check()], sha="4" * 40)
    clock.advance(60)
    promote_pass(store, github, clock)
    assert SYNC_PR not in rows(store)
    (own,) = [row for row in rows(store).values() if row["kind"] == "sync"]
    assert f"#{SYNC_PR}" in own["reason"] and SYNC_BRANCH in own["reason"]
    assert "moved" in own["reason"]
