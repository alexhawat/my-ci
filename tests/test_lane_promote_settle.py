"""After a promotion (spec §10.4; plan 0005 D5, D6, W1.3).

Merged with ``method: merge``: ``POST merges {base: staging, head: target}``; 201 and 204
are success, 409 pauses the lane. Merged with squash or rebase: the staging branch is
recreated at the target's tip, but only when nothing would be lost (no pull request open
against it, nothing landed on it since the snapshot); otherwise the lane pauses. Closed
unmerged: recorded ``closed``. The snapshot branch is deleted in all three cases under the
branch-deletion rules of spec §7.2. The only deletion of a branch that is not a snapshot
is the recreate path.
"""

import copy
import json
import logging
from unittest.mock import AsyncMock

import httpx
import pytest

from localci.github import GitHub, GitHubError
from tests.lane_fakes import (
    FIRST_PROMOTION,
    HOUR,
    PROMOTED,
    REPO,
    SNAPSHOT,
    STAGING,
    STAGING_TIP,
    SYNCED,
    T0,
    PromoteGitHub,
    WallClock,
    lane_result,
    make_store,
    merged_row,
    node,
    promote_lane,
    promote_pass,
    promotions,
    rows,
    saved_lane,
    staged,
)
from tests.test_lane_router import PENDING_CHECK

N = FIRST_PROMOTION
SYNC = ("POST", "repos/o/r/merges", {"base": STAGING, "head": "main"})
CONFLICT = "staging branch conflicts with main; merge main into it by hand"
TRANSIENT = [
    GitHubError(502, "POST", "repos/o/r/merges"),
    GitHubError(429, "POST", "repos/o/r/merges", retry_after=30.0),
    GitHubError(403, "POST", "repos/o/r/merges", retry_after=30.0),
    httpx.ReadTimeout("no answer"),
]
TRANSIENT_IDS = ["502", "429", "403-rate-limited", "transport"]


def ref_delete(branch=SNAPSHOT):
    return ("DELETE", f"repos/o/r/git/refs/heads/{branch}", None)


def ref_post(branch, sha):
    return ("POST", "repos/o/r/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})


def opened(tmp_path, *, prs=(), **promote):
    """A lane whose promotion #100 is open (opened by an earlier pass at T0)."""
    store = make_store(tmp_path, lanes=[promote_lane(**promote)])
    merged_row(store, 1, updated=T0 - HOUR)
    github = PromoteGitHub(copy.deepcopy(list(prs)))
    clock = WallClock()
    promote_pass(store, github, clock)
    assert [p["number"] for p in promotions(store, "open")] == [N]
    github.requests.clear()
    clock.advance(60)
    return store, github, clock


def promotion_row(store) -> dict:
    (row,) = [p for p in promotions(store) if p["number"] == N]
    return row


def config(store) -> dict:
    return json.loads(store.repo(REPO)["config"])


# ---------------------------------------------------------------- merged, method merge


@pytest.mark.parametrize("status", [201, 204])
def test_a_merged_promotion_brings_the_staging_branch_level_and_deletes_the_snapshot(tmp_path, status):
    store, github, clock = opened(tmp_path)
    github.merges_status = status
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert github.writes() == [SYNC, ref_delete()]
    row = promotion_row(store)
    assert (row["state"], row["finished"]) == ("merged", clock.now)
    assert (rows(store)[N]["state"], rows(store)[N]["reason"]) == ("merged", "merged into main")
    assert saved_lane(store).get("paused", False) is False
    assert lane_result(store)["error"] == ""
    # Nothing more to do on later passes.
    github.requests.clear()
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.writes() == []


def test_a_conflicting_sync_back_pauses_the_lane_and_still_deletes_the_snapshot(tmp_path):
    store, github, clock = opened(tmp_path)
    before = config(store)
    github.fail("POST", "merges", GitHubError(409, "POST", "repos/o/r/merges"))
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert github.writes() == [SYNC, ref_delete()]
    assert saved_lane(store)["paused"] is True
    after = config(store)
    for value in (before, after):
        for item in value["lanes"]:
            item.pop("paused", None)
    assert after == before  # only the lane's paused flag changed
    assert lane_result(store)["error"] == CONFLICT
    row = promotion_row(store)
    assert (row["state"], row["reason"]) == ("merged", CONFLICT)
    # A paused lane does nothing at all.
    github.requests.clear()
    reads = len(github.candidate_reads)
    clock.advance(7 * HOUR)
    promote_pass(store, github, clock)
    assert github.requests == [] and len(github.candidate_reads) == reads


@pytest.mark.parametrize("error", TRANSIENT, ids=TRANSIENT_IDS)
def test_a_transient_sync_back_failure_is_retried_and_opens_nothing_meanwhile(tmp_path, error):
    store, github, clock = opened(tmp_path)
    github.fail("POST", "merges", error)
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert github.writes() == [SYNC]
    assert promotion_row(store)["state"] == "open"
    assert SNAPSHOT in github.branches[REPO]
    assert saved_lane(store).get("paused", False) is False
    clock.advance(7 * HOUR)  # the interval passed: still no second promotion
    promote_pass(store, github, clock)
    assert github.writes() == [SYNC, SYNC, ref_delete()]
    assert promotion_row(store)["state"] == "merged"
    assert len(promotions(store)) == 1


def test_a_transient_failure_deleting_the_snapshot_is_retried_without_a_second_sync(tmp_path):
    store, github, clock = opened(tmp_path)
    github.fail("DELETE", f"git/refs/heads/{SNAPSHOT}", GitHubError(502, "DELETE", "repos/o/r/git/refs"))
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert github.writes()[:2] == [SYNC, ref_delete()]
    clock.advance(60)
    promote_pass(store, github, clock)
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.writes().count(SYNC) == 1
    assert all(r in (SYNC, ref_delete()) for r in github.writes())
    assert github.promote_branches() == []
    assert promotion_row(store)["state"] == "merged"


def test_a_failed_read_of_the_closed_promotion_changes_nothing(tmp_path):
    store, github, clock = opened(tmp_path)
    github.merge_promotion(N)
    github.fail("GET", f"pulls/{N}", GitHubError(502, "GET", f"repos/o/r/pulls/{N}"))
    promote_pass(store, github, clock)
    assert github.writes() == []
    assert promotion_row(store)["state"] == "open"


# ---------------------------------------------------------------- merged, squash or rebase (D6)


@pytest.mark.parametrize("method", ["squash", "rebase"])
def test_a_squashed_promotion_recreates_the_staging_branch_at_the_target_tip(tmp_path, method, caplog):
    store, github, clock = opened(tmp_path, method=method)
    github.merge_promotion(N)
    with caplog.at_level(logging.WARNING, logger="localci"):
        promote_pass(store, github, clock)
    assert github.writes() == [ref_delete(STAGING), ref_post(STAGING, PROMOTED), ref_delete()]
    assert github.branches[REPO][STAGING] == PROMOTED
    assert promotion_row(store)["state"] == "merged"
    assert saved_lane(store).get("paused", False) is False
    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING
        and STAGING_TIP[:12] in r.getMessage()
        and PROMOTED[:12] in r.getMessage()
    ]
    assert warnings, "the reset is logged at warning level naming both commits"
    assert all(r.name.startswith("localci") for r in warnings)


@pytest.mark.parametrize(
    "against",
    [
        staged(3, checks=[PENDING_CHECK]),  # routed by the lane, still running
        node(4, login="octo-cat", typename="User", base=STAGING),  # someone else's
    ],
    ids=["routed", "not-routed"],
)
def test_a_squashed_promotion_never_resets_a_branch_with_open_prs_against_it(tmp_path, against):
    store, github, clock = opened(tmp_path, method="squash", prs=[against])
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert github.writes() == [ref_delete()]  # the snapshot only
    assert github.branches[REPO][STAGING] == STAGING_TIP
    assert github.pr(REPO, against["number"])  # still open
    message = (
        f"staging branch {STAGING} must be reset to main after a squash promotion, but pull requests "
        f"are open against it: #{against['number']}; reset it by hand, then resume the lane"
    )
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == message
    assert (promotion_row(store)["state"], promotion_row(store)["reason"]) == ("merged", message)


def test_a_squashed_promotion_never_drops_commits_merged_after_the_snapshot(tmp_path):
    store, github, clock = opened(tmp_path, method="squash")
    github.branches[REPO][STAGING] = "7" * 40  # a third merge landed after the snapshot
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert github.writes() == [ref_delete()]
    assert github.branches[REPO][STAGING] == "7" * 40
    message = (
        f"staging branch {STAGING} has commits the promotion did not include; "
        "reset it to main by hand, then resume the lane"
    )
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == message


def test_a_failed_recreate_is_finished_on_the_next_pass(tmp_path):
    store, github, clock = opened(tmp_path, method="squash")
    github.fail("POST", "git/refs", GitHubError(502, "POST", "repos/o/r/git/refs"))
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    clock.advance(60)
    promote_pass(store, github, clock)
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.branches[REPO][STAGING] == PROMOTED
    assert github.writes().count(ref_delete(STAGING)) == 1
    assert {r[1] for r in github.deletes()} <= {
        f"repos/o/r/git/refs/heads/{STAGING}",
        f"repos/o/r/git/refs/heads/{SNAPSHOT}",
    }
    assert github.promote_branches() == []
    assert promotion_row(store)["state"] == "merged"
    assert saved_lane(store).get("paused", False) is False


# ---------------------------------------------------------------- closed unmerged, the branch rules


def test_a_closed_promotion_is_recorded_and_the_next_is_due_after_the_interval(tmp_path):
    store, github, clock = opened(tmp_path)
    github.close(N)
    promote_pass(store, github, clock)
    assert github.writes() == [ref_delete()]
    row = promotion_row(store)
    assert (row["state"], row["reason"], row["finished"]) == ("closed", "closed without merging", clock.now)
    assert (rows(store)[N]["state"], rows(store)[N]["reason"]) == ("released", "closed")
    assert lane_result(store)["next_promotion"] == T0 + 6 * HOUR
    github.requests.clear()
    clock.now = T0 + 6 * HOUR - 60
    promote_pass(store, github, clock)
    assert github.writes() == []
    clock.now = T0 + 6 * HOUR
    promote_pass(store, github, clock)
    assert github.writes()[0] == ref_post("promote/dep_test-20261207-1801", STAGING_TIP)
    assert len(promotions(store, "open")) == 1


def test_a_snapshot_branch_that_moved_past_the_promotions_head_is_kept(tmp_path):
    store, github, clock = opened(tmp_path)
    github.merge_promotion(N)
    github.branches[REPO][SNAPSHOT] = "6" * 40
    promote_pass(store, github, clock)
    assert github.writes() == [SYNC]
    assert github.branches[REPO][SNAPSHOT] == "6" * 40
    assert promotion_row(store)["state"] == "merged"


def test_only_snapshot_branches_are_ever_deleted_in_a_merge_cycle(tmp_path):
    store, github, clock = opened(tmp_path)
    github.merge_promotion(N)
    for _ in range(3):
        promote_pass(store, github, clock)
        clock.advance(7 * HOUR)
    assert github.deletes()
    assert all(r[1].startswith("repos/o/r/git/refs/heads/promote/") for r in github.deletes())


# ---------------------------------------------------------------- GitHub helper


async def test_merge_branches_posts_base_and_head(tmp_path):
    github = GitHub(tmp_path / "token")
    github.request = AsyncMock(return_value={"sha": SYNCED})
    assert await github.merge_branches(REPO, STAGING, "main") == {"sha": SYNCED}
    github.request.assert_awaited_once_with(
        "POST", "repos/o/r/merges", json={"base": STAGING, "head": "main"}
    )
    github.request = AsyncMock(return_value=None)  # 204: nothing to merge
    assert await github.merge_branches(REPO, STAGING, "main") is None
    github.request = AsyncMock(side_effect=GitHubError(409, "POST", "repos/o/r/merges"))
    with pytest.raises(GitHubError) as caught:
        await github.merge_branches(REPO, STAGING, "main")
    assert str(caught.value) == "GitHub returned HTTP 409 for POST repos/o/r/merges"
