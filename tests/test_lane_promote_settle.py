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
import time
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
    check,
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
# What every reason for a pause the lane engine makes ends with: how to resume.
RESUME = "; then resume the lane with Resume on the Lanes screen or POST /api/repos/o/r/lanes/deps/resume"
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


def ref_patch(branch, sha):
    """A forced update of ``branch`` to ``sha``: the staging reset after squash or rebase."""
    return ("PATCH", f"repos/o/r/git/refs/heads/{branch}", {"sha": sha, "force": True})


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


# ---------------------------------------------------------------- red, not diagnosed


def test_a_red_promotion_is_neither_diagnosed_nor_remedied(tmp_path):
    """The diagnoser (``act``) judges routed pull requests against the staging branch and the
    lane's ignore list; a promotion's gate is the target branch with none, so ``act`` leaves
    it alone: no read of the staging tip or of its check runs, no re-run of an interrupted
    job, no update of a snapshot branch that is behind the target, and no class stored."""
    store, github, clock = opened(tmp_path)
    pr = github.pr(REPO, N)
    github.set_checks(N, [check(), check("e2e", "CANCELLED")])
    github.workflow_runs[(pr["headRefOid"], "e2e")] = (501, 601)
    pr["baseRefOid"] = "0" * 40  # behind the target's tip
    for _ in range(2):
        promote_pass(store, github, clock)
        clock.advance(60)
    row = rows(store)[N]
    assert (row["kind"], row["state"], row["klass"]) == ("promotion", "red", "")
    assert row["reason"] == "checks failing: e2e cancelled"
    assert github.writes() == []
    assert github.branch_check_reads == [] and github.check_run_reads == []
    assert store.rows("SELECT * FROM lane_attempts WHERE repo=? AND number=?", (REPO, N)) == []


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
    assert lane_result(store)["error"] == CONFLICT + RESUME
    row = promotion_row(store)
    assert (row["state"], row["reason"]) == ("merged", CONFLICT + RESUME)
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
    assert github.writes() == [ref_patch(STAGING, PROMOTED), ref_delete()]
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
        f"are open against it: #{against['number']}; reset it by hand{RESUME}"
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
        f"reset it to main by hand{RESUME}"
    )
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == message


def test_a_failed_recreate_is_finished_on_the_next_pass(tmp_path):
    store, github, clock = opened(tmp_path, method="squash")
    github.fail("PATCH", f"git/refs/heads/{STAGING}", GitHubError(502, "PATCH", "repos/o/r/git/refs"))
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    clock.advance(60)
    promote_pass(store, github, clock)
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.branches[REPO][STAGING] == PROMOTED
    assert github.writes().count(ref_patch(STAGING, PROMOTED)) == 2
    assert ref_delete(STAGING) not in github.writes()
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


# ---------------------------------------------------------------- verifier follow-up: the staging reset


def refused_reset(status):
    return (
        f"staging branch {STAGING} could not be reset to main (HTTP {status}): branch protection that "
        f"blocks force pushes to {STAGING} causes this; reset it to main by hand or switch the lane's "
        f"promotion method to merge{RESUME}"
    )


@pytest.mark.parametrize(
    "error",
    [
        GitHubError(422, "PATCH", f"repos/o/r/git/refs/heads/{STAGING}"),
        GitHubError(403, "PATCH", f"repos/o/r/git/refs/heads/{STAGING}"),
        GitHubError(404, "PATCH", f"repos/o/r/git/refs/heads/{STAGING}"),
    ],
    ids=["422", "403", "404"],
)
def test_a_refused_staging_reset_pauses_the_lane_and_still_deletes_the_snapshot(tmp_path, error):
    store, github, clock = opened(tmp_path, method="squash")
    github.fail("PATCH", f"git/refs/heads/{STAGING}", error)
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert github.writes() == [ref_patch(STAGING, PROMOTED), ref_delete()]
    assert github.branches[REPO][STAGING] == STAGING_TIP
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == refused_reset(error.status)
    assert promotion_row(store)["state"] == "merged"
    # Never sent again: the paused lane sends nothing at all.
    github.requests.clear()
    clock.advance(7 * HOUR)
    promote_pass(store, github, clock)
    assert github.requests == []


def test_the_reset_never_deletes_the_staging_branch_or_closes_its_pull_requests(tmp_path):
    store, github, clock = opened(tmp_path, method="squash")
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert ref_delete(STAGING) not in github.writes()
    assert STAGING in github.branches[REPO]
    assert ("GET", f"repos/o/r/pulls?state=open&base={STAGING}&per_page=100&page=1", None) in github.requests


def test_the_reset_re_lists_pull_requests_against_the_staging_branch_just_before_the_write(tmp_path):
    """A pull request opened against the staging branch after this pass's candidate read
    (Dependabot with ``target-branch``, say) still stops the reset."""
    store, github, clock = opened(tmp_path, method="squash")
    github.merge_promotion(N)
    candidates = github.lane_candidates
    late = node(5, login="octo-cat", typename="User", base=STAGING)

    async def read_then_open(repo, **kwargs):
        value = await candidates(repo, **kwargs)
        if late not in github.prs[REPO]:
            github.prs[REPO].append(late)
        return value

    github.lane_candidates = read_then_open
    promote_pass(store, github, clock)
    assert github.writes() == [ref_delete()]
    assert github.branches[REPO][STAGING] == STAGING_TIP
    message = (
        f"staging branch {STAGING} must be reset to main after a squash promotion, but pull requests "
        f"are open against it: #5; reset it by hand{RESUME}"
    )
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == message


def test_a_staging_tip_that_moved_before_a_retried_reset_pauses_the_lane(tmp_path):
    store, github, clock = opened(tmp_path, method="squash")
    github.fail("PATCH", f"git/refs/heads/{STAGING}", GitHubError(502, "PATCH", "repos/o/r/git/refs"))
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert saved_lane(store).get("paused", False) is False
    github.branches[REPO][STAGING] = "7" * 40  # a merge landed before the retry
    github.requests.clear()
    clock.advance(60)
    promote_pass(store, github, clock)
    assert all(r[0] != "PATCH" for r in github.writes())
    assert github.branches[REPO][STAGING] == "7" * 40
    message = (
        f"staging branch {STAGING} has commits the promotion did not include; "
        f"reset it to main by hand{RESUME}"
    )
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == message


def test_a_reset_github_does_not_read_back_pauses_the_lane(tmp_path):
    store, github, clock = opened(tmp_path, method="squash")
    github.ignore_ref_update = True
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert github.writes() == [ref_patch(STAGING, PROMOTED), ref_delete()]
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == (
        f"staging branch {STAGING} is at {STAGING_TIP[:12]} after my-ci reset it to main "
        f"({PROMOTED[:12]}); check it by hand{RESUME}"
    )


async def test_force_update_ref_sends_a_forced_ref_update(tmp_path):
    github = GitHub(tmp_path / "token")
    github.request = AsyncMock(return_value={"ref": f"refs/heads/{STAGING}", "object": {"sha": PROMOTED}})
    await github.force_update_ref(REPO, STAGING, PROMOTED)
    github.request.assert_awaited_once_with(
        "PATCH", f"repos/o/r/git/refs/heads/{STAGING}", json={"sha": PROMOTED, "force": True}
    )


async def test_open_pulls_into_lists_the_open_pull_requests_into_a_branch(tmp_path):
    github = GitHub(tmp_path / "token")
    github.request = AsyncMock(return_value=[{"number": 3}, {"number": 1}])
    assert await github.open_pulls_into(REPO, STAGING) == [3, 1]
    github.request.assert_awaited_once_with(
        "GET", f"repos/o/r/pulls?state=open&base={STAGING}&per_page=100&page=1"
    )


# ---------------------------------------------------------------- verifier follow-up: sync-back refused


@pytest.mark.parametrize("status", [403, 404, 422])
def test_a_refused_sync_back_opens_a_sync_pull_request_instead_of_an_error(tmp_path, status):
    """Superseded by spec §10.5: a permanent refusal of the direct merge is followed by one
    sync pull request; the refusal is not an error and is not sent again."""
    from tests.lane_sync_fakes import SYNC_BRANCH, SYNC_MERGE, refused_then_merged

    store, github, clock = refused_then_merged(tmp_path, status)
    promote_pass(store, github, clock)
    assert github.writes()[:4] == [SYNC, ref_delete(), ref_post(SYNC_BRANCH, STAGING_TIP), SYNC_MERGE]
    assert [r[2]["head"] for r in github.pulls_posts()] == [SYNC_BRANCH]
    row = promotion_row(store)
    assert (row["state"], row["reason"]) == ("merged", "")
    assert lane_result(store)["error"] == ""
    assert saved_lane(store).get("paused", False) is False
    github.requests.clear()
    clock.advance(HOUR)
    promote_pass(store, github, clock)
    assert github.writes() == []


# ---------------------------------------------------------------- verifier follow-up: other endings


def test_a_promotion_merged_into_another_branch_is_released_without_sync_or_reset(tmp_path):
    store, github, clock = opened(tmp_path, method="squash")
    github.pr(REPO, N)["baseRefName"] = "release"
    github.close(N, merged=True)
    promote_pass(store, github, clock)
    assert github.writes() == [ref_delete()]
    reason = "merged into release outside the lane"
    row = promotion_row(store)
    assert (row["state"], row["reason"]) == ("closed", reason)
    assert (rows(store)[N]["state"], rows(store)[N]["reason"]) == ("released", reason)
    assert github.branches[REPO][STAGING] == STAGING_TIP
    assert saved_lane(store).get("paused", False) is False


def test_snapshot_clean_up_retries_on_a_failed_outcome_whatever_its_wording(tmp_path, monkeypatch):
    """The retry is decided by the deletion's outcome, not by the words describing it."""
    from localci import auto_merge, lane_promote

    store, github, clock = opened(tmp_path)
    github.merge_promotion(N)
    real = auto_merge.delete_branch_outcome
    answers = [auto_merge.BranchDeletion("failed", "reworded: GitHub said no")]

    async def flaky(*args, **kwargs):
        return answers.pop(0) if answers else await real(*args, **kwargs)

    monkeypatch.setattr(lane_promote, "delete_branch_outcome", flaky)
    promote_pass(store, github, clock)
    assert SNAPSHOT in github.branches[REPO]
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.promote_branches() == []
    assert github.writes().count(SYNC) == 1


# ---------------------------------------------------------------- third round: pause reasons kept


def test_a_409_from_the_forced_update_pauses_the_lane_and_is_not_retried(tmp_path):
    store, github, clock = opened(tmp_path, method="squash")
    github.fail("PATCH", f"git/refs/heads/{STAGING}", GitHubError(409, "PATCH", "repos/o/r/git/refs"))
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert github.writes() == [ref_patch(STAGING, PROMOTED), ref_delete()]
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == refused_reset(409)


def test_a_pause_reason_is_stored_and_reported_on_every_later_pass(tmp_path):
    """Another lane of the repository keeps passes running: the paused lane's result
    still says why it is paused."""
    from tests.lane_fakes import refactor_lane

    store = make_store(tmp_path, lanes=[promote_lane(method="squash"), refactor_lane()])
    merged_row(store, 1, updated=T0 - HOUR)
    github = PromoteGitHub()
    clock = WallClock()
    promote_pass(store, github, clock)
    assert [p["number"] for p in promotions(store, "open")] == [N]
    github.fail("PATCH", f"git/refs/heads/{STAGING}", GitHubError(422, "PATCH", "repos/o/r/git/refs"))
    github.merge_promotion(N)
    clock.advance(60)
    promote_pass(store, github, clock)
    assert saved_lane(store)["paused"] is True
    assert store.lane_pause_reasons(REPO) == {
        "deps": {"reason": refused_reset(422), "at": pytest.approx(time.time(), abs=60)}
    }
    for _ in range(2):
        clock.advance(60)
        promote_pass(store, github, clock)
        assert lane_result(store)["error"] == refused_reset(422)
    assert store.resume_lane(REPO, "deps") is True
    assert store.lane_pause_reasons(REPO) == {}


def pause_by_sync_conflict(github):
    github.fail("POST", "merges", GitHubError(409, "POST", "repos/o/r/merges"))
    return CONFLICT + RESUME


def pause_by_refused_reset(github):
    github.fail("PATCH", f"git/refs/heads/{STAGING}", GitHubError(422, "PATCH", "repos/o/r/git/refs"))
    return refused_reset(422)


def pause_by_open_pr(github):
    github.prs[REPO].append(node(4, login="octo-cat", typename="User", base=STAGING))
    return (
        f"staging branch {STAGING} must be reset to main after a squash promotion, but pull requests "
        f"are open against it: #4; reset it by hand{RESUME}"
    )


def pause_by_moved_staging(github):
    github.branches[REPO][STAGING] = "7" * 40  # a merge landed after the snapshot
    return f"staging branch {STAGING} has commits the promotion did not include; reset it to main by hand{RESUME}"


@pytest.mark.parametrize(
    ("method", "cause"),
    [
        ("merge", pause_by_sync_conflict),
        ("squash", pause_by_refused_reset),
        ("squash", pause_by_open_pr),
        ("squash", pause_by_moved_staging),
    ],
    ids=["sync-back-409", "reset-refused", "reset-open-prs", "reset-staging-moved"],
)
def test_resume_clears_the_pause_reason_from_the_lane_error(tmp_path, method, cause):
    """A pause reason is the lane's error only while the lane is paused: after Resume the
    lane no longer tells the operator to resume it, on that pass or any later one."""
    store, github, clock = opened(tmp_path, method=method)
    message = cause(github)
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == message
    if method != "merge":
        # A pending reset survives the pause: the operator fixes the branch first.
        github.branches[REPO][STAGING] = PROMOTED
        for pr in list(github.prs[REPO]):
            if pr["baseRefName"] == STAGING:
                github.close(pr["number"])
    assert store.resume_lane(REPO, "deps") is True
    for _ in range(2):
        clock.advance(60)
        promote_pass(store, github, clock)
        assert saved_lane(store).get("paused", False) is False
        assert lane_result(store)["error"] == ""
    # The promotion keeps why it ended.
    assert promotion_row(store)["state"] == "merged"


@pytest.mark.parametrize("status", [403, 404, 422])
def test_the_next_promotion_waits_for_the_sync_pull_request(tmp_path, status):
    """Superseded by spec §10.5: while the sync pull request is open no promotion opens;
    once it merged, the next one does after the interval."""
    from tests.lane_sync_fakes import SYNC_PR, refused_then_merged

    store, github, clock = refused_then_merged(tmp_path, status)
    promote_pass(store, github, clock)
    github.branches[REPO][STAGING] = "7" * 40
    merged_row(store, 3, updated=clock.now)
    clock.now = T0 + 6 * HOUR
    promote_pass(store, github, clock)
    assert promotions(store, "open") == []
    github.close_sync(SYNC_PR, merged=True)
    clock.advance(60)
    promote_pass(store, github, clock)
    assert len(promotions(store, "open")) == 1
    assert lane_result(store)["error"] == ""


# ---------------------------------------------------------------- a pending reset survives a pause


def pause_by_unread_reset(github):
    github.ignore_ref_update = True
    return (
        f"staging branch {STAGING} is at {STAGING_TIP[:12]} after my-ci reset it to main "
        f"({PROMOTED[:12]}); check it by hand{RESUME}"
    )


RESET_CAUSES = [pause_by_refused_reset, pause_by_moved_staging, pause_by_open_pr, pause_by_unread_reset]
RESET_IDS = ["refused", "tip-moved", "open-pr", "read-back-mismatch"]


@pytest.mark.parametrize("cause", RESET_CAUSES, ids=RESET_IDS)
def test_resume_without_fixing_the_branch_pauses_the_lane_again(tmp_path, cause):
    """A reset left undone by a pause stays pending: the first pass after Resume performs
    the guarded reset or pauses again, sending at most the one guarded write."""
    store, github, clock = opened(tmp_path, method="squash")
    message = cause(github)
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == message
    assert store.lane_promotion_work(REPO)["reset"] != {}
    if cause is pause_by_refused_reset:
        cause(github)  # GitHub still refuses the forced update
    assert store.resume_lane(REPO, "deps") is True
    github.requests.clear()
    clock.advance(60)
    promote_pass(store, github, clock)
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == message
    assert len(github.writes()) <= 1
    assert all(r == ref_patch(STAGING, PROMOTED) for r in github.writes())
    assert store.lane_promotion_work(REPO)["reset"] != {}


@pytest.mark.parametrize("cause", RESET_CAUSES, ids=RESET_IDS)
def test_resume_after_the_operator_reset_the_branch_clears_the_pending_reset(tmp_path, cause):
    store, github, clock = opened(tmp_path, method="squash")
    cause(github)
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert saved_lane(store)["paused"] is True
    # The operator resets the staging branch to the target by hand and closes what was open.
    github.ignore_ref_update = False
    github.branches[REPO][STAGING] = PROMOTED
    for pr in list(github.prs[REPO]):
        if pr["baseRefName"] == STAGING:
            github.close(pr["number"])
    assert store.resume_lane(REPO, "deps") is True
    github.requests.clear()
    for _ in range(2):
        clock.advance(60)
        promote_pass(store, github, clock)
        assert github.writes() == []
        assert saved_lane(store).get("paused", False) is False
        assert lane_result(store)["error"] == ""
    assert store.lane_promotion_work(REPO)["reset"] == {}


def test_no_routed_pull_request_is_merged_while_a_reset_is_pending(tmp_path):
    store, github, clock = opened(tmp_path, method="squash")
    pause_by_refused_reset(github)
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert saved_lane(store)["paused"] is True
    green = staged(3)
    github.prs[REPO].append(green)
    github.branches[REPO][green["headRefName"]] = green["headRefOid"]
    store.upsert_lane_pr(REPO, 3, lane="deps", state="waiting", head=green["headRefOid"], base=STAGING)
    assert store.resume_lane(REPO, "deps") is True
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.merges() == []
    assert saved_lane(store)["paused"] is True
    assert github.branches[REPO][STAGING] == STAGING_TIP


def set_promote(store, **promote):
    saved = config(store)
    saved["lanes"][0]["promote"].update(promote)
    store.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps(saved), REPO))


def green_routed(store, github, number=3):
    pr = staged(number)
    github.prs[REPO].append(pr)
    github.branches[REPO][pr["headRefName"]] = pr["headRefOid"]
    store.upsert_lane_pr(REPO, number, lane="deps", state="waiting", head=pr["headRefOid"], base=STAGING)


def test_a_pending_reset_done_by_hand_is_cleared_after_promotion_was_turned_off(tmp_path):
    store, github, clock = opened(tmp_path, method="squash")
    pause_by_moved_staging(github)
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert saved_lane(store)["paused"] is True
    github.branches[REPO][STAGING] = PROMOTED  # reset by hand
    set_promote(store, enabled=False)
    assert store.resume_lane(REPO, "deps") is True
    green_routed(store, github)
    for _ in range(2):
        clock.advance(60)
        promote_pass(store, github, clock)
    assert rows(store)[3]["state"] == "merged"
    assert store.lane_promotion_work(REPO)["reset"] == {}
    assert saved_lane(store).get("paused", False) is False
    assert all(r[0] != "PATCH" for r in github.writes())


def test_a_pending_reset_still_pauses_the_lane_after_promotion_was_turned_off(tmp_path):
    store, github, clock = opened(tmp_path, method="squash")
    message = pause_by_moved_staging(github)
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    set_promote(store, enabled=False)
    assert store.resume_lane(REPO, "deps") is True
    green_routed(store, github)
    github.requests.clear()
    clock.advance(60)
    promote_pass(store, github, clock)
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == message
    assert github.merges() == []
    assert github.writes() == []


def test_a_promotion_closed_while_promotion_is_off_is_settled_and_none_opens(tmp_path):
    store, github, clock = opened(tmp_path)
    set_promote(store, enabled=False)
    github.close(N)
    promote_pass(store, github, clock)
    assert github.writes() == [ref_delete()]
    assert (promotion_row(store)["state"], promotion_row(store)["reason"]) == (
        "closed",
        "closed without merging",
    )
    assert (rows(store)[N]["state"], rows(store)[N]["reason"]) == ("released", "closed")
    assert store.lane_promotion_work(REPO)["cleanup"] == {}
    github.requests.clear()
    for _ in range(3):
        clock.advance(7 * HOUR)
        promote_pass(store, github, clock)
    assert github.writes() == [] and promotions(store, "open") == []


def test_a_promotion_merged_while_promotion_is_off_is_synced_back_and_none_opens(tmp_path):
    store, github, clock = opened(tmp_path)
    set_promote(store, enabled=False)
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert github.writes() == [SYNC, ref_delete()]
    assert promotion_row(store)["state"] == "merged"
    assert (rows(store)[N]["state"], rows(store)[N]["reason"]) == ("merged", "merged into main")
    assert lane_result(store)["error"] == ""
    github.requests.clear()
    for _ in range(3):
        clock.advance(7 * HOUR)
        promote_pass(store, github, clock)
    assert github.writes() == [] and promotions(store, "open") == []


def test_a_promotion_merged_while_the_lane_is_paused_is_settled_after_resume(tmp_path):
    store, github, clock = opened(tmp_path)
    assert store.pause_lane(REPO, "deps", reason="paused by the operator") is True
    github.merge_promotion(N)
    promote_pass(store, github, clock)
    assert github.writes() == []
    assert promotion_row(store)["state"] == "open"
    assert store.resume_lane(REPO, "deps") is True
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.writes() == [SYNC, ref_delete()]
    assert promotion_row(store)["state"] == "merged"
