"""A sync pull request is built on the staging branch's tip (spec §10.5).

my-ci creates ``lane-sync/<staging>-<YYYYMMDD-HHMM>`` at the staging branch's tip and merges
the target into it on GitHub (``POST merges``, the target's commit as ``head``), so the pull
request's head contains the staging tip: it opens up to date with its base, even when the
staging branch's rules require branches to be up to date. These tests run on
:class:`tests.lane_sync_fakes.GraphGitHub`, which answers comparisons, merges and the
"behind" check from a commit graph as GitHub computes them. Every pass runs on a new engine
object over the same store, as after a worker restart; nothing reaches the network.
"""

import httpx
import pytest

from localci.github import GitHubError
from tests.lane_fakes import (
    REPO,
    SNAPSHOT,
    STAGING,
    STAGING_TIP,
    lane_result,
    promote_pass,
    promotions,
    rows,
    saved_lane,
    staged,
)
from tests.lane_sync_fakes import (
    DIRECT,
    HOUR,
    RESUME,
    SYNC_BRANCH,
    SYNC_PR,
    GraphGitHub,
    N,
    fork_pr,
    merge_put,
    promoted,
    ref_delete,
    ref_post,
    work,
)
from tests.test_lane_router import check

SYNC_CONFLICT = (
    f"staging branch {STAGING} conflicts with main, so no sync pull request can bring it level; "
    f"merge main into {STAGING} by hand"
)


def sync_merge(head: str, branch: str = SYNC_BRANCH) -> tuple:
    return ("POST", "repos/o/r/merges", {"base": branch, "head": head})


def graph_promoted(tmp_path, **kwargs):
    store, github, clock = promoted(tmp_path, fake=GraphGitHub, **kwargs)
    assert isinstance(github, GraphGitHub)
    return store, github, clock


def refused(tmp_path, **kwargs):
    """Promotion #100 merged on GitHub; the staging branch's rules refuse the direct merge."""
    store, github, clock = graph_promoted(tmp_path, **kwargs)
    github.refuse_direct_merge(422)
    github.merge_promotion(N)
    return store, github, clock


def pulls_posts(github) -> list[dict]:
    return [r[2] for r in github.pulls_posts()]


def only_sync(github) -> dict:
    (pr,) = github.sync_prs()
    return pr


def merge_green(store, github, clock, number=SYNC_PR, passes=1):
    github.set_checks(number, [check()])
    for _ in range(passes):
        clock.advance(60)
        promote_pass(store, github, clock)


# ---------------------------------------------------------------- built on the staging tip


def test_the_sync_branch_starts_at_the_staging_tip_and_the_target_is_merged_into_it(tmp_path):
    store, github, clock = refused(tmp_path)
    target = github.branches[REPO]["main"]
    promote_pass(store, github, clock)
    writes = github.writes()
    assert writes[:4] == [
        DIRECT,
        ref_delete(SNAPSHOT),
        ref_post(SYNC_BRANCH, STAGING_TIP),
        sync_merge(target),
    ]
    assert [r[:2] for r in writes[4:]] == [("POST", "repos/o/r/pulls")]
    pr = only_sync(github)
    head = pr["headRefOid"]
    # The head is GitHub's merge commit: the staging tip first, the target's commit second.
    assert github.parents[head] == [STAGING_TIP, target]
    assert github.branches[REPO][SYNC_BRANCH] == head
    assert not github.behind_base(SYNC_PR)
    # The stored row, the need and the body all name the merge commit.
    row = rows(store)[SYNC_PR]
    assert (row["kind"], row["state"], row["head"], row["base"]) == ("sync", "waiting", head, STAGING)
    assert work(store)["sync"]["deps"]["sha"] == head
    body = pulls_posts(github)[0]["body"]
    assert SYNC_BRANCH in body and head in body and target in body and STAGING_TIP in body
    assert lane_result(store)["error"] == ""


def test_a_routed_merge_after_the_promotion_snapshot_still_gives_an_up_to_date_sync(tmp_path):
    """A routed pull request merged into the staging branch between the promotion's snapshot
    and the sync: a sync built from the target alone would be behind its base and refused
    under a rule that requires branches to be up to date."""
    store, github, clock = refused(tmp_path)
    routed = github.land(STAGING, "pr-2")
    promote_pass(store, github, clock)
    pr = only_sync(github)
    assert github.contains(pr["headRefOid"], routed)
    assert not github.behind_base(SYNC_PR)
    merge_green(store, github, clock)
    assert github.merges() == [merge_put(sha=pr["headRefOid"])]
    assert rows(store)[SYNC_PR]["state"] == "merged"
    assert saved_lane(store).get("paused", False) is False
    staging = github.branches[REPO][STAGING]
    assert github.contains(staging, github.branches[REPO]["main"]) and github.contains(staging, routed)
    assert github.sync_branches() == []
    assert work(store)["sync"] == {}
    assert lane_result(store)["error"] == ""


def test_a_staging_branch_with_an_earlier_sync_merge_gets_an_up_to_date_sync_on_promote_now(tmp_path):
    """The shape seen on a real repository: the staging branch holds an earlier sync's
    merge commit and a routed change the target lacks, the target moved through ordinary
    pull requests, and a promote-now brings the staging branch level first."""
    store, github, clock = refused(tmp_path)
    promote_pass(store, github, clock)
    merge_green(store, github, clock)
    assert rows(store)[SYNC_PR]["state"] == "merged"
    assert github.parents[github.branches[REPO][STAGING]][1] == only_sync_head(store)
    # The target moves without the staging branch; a routed change lands on the staging branch.
    github.land("main", "hotfix")
    routed = github.land(STAGING, "pr-2")
    github.requests.clear()
    store.request_lane_promotion(REPO, "deps")
    github.refuse_direct_merge(422)
    clock.advance(60)
    promote_pass(store, github, clock)
    second = only_sync(github)
    assert second["headRefName"].startswith("lane-sync/dep_test-")
    assert github.contains(second["headRefOid"], routed)
    assert not github.behind_base(second["number"])
    # One CI round: green once, merged once, never updated, the lane never paused.
    merge_green(store, github, clock, number=second["number"])
    assert [r for r in github.writes() if "update-branch" in r[1]] == []
    assert github.merges() == [merge_put(second["number"], sha=second["headRefOid"])]
    assert rows(store)[second["number"]]["state"] == "merged"
    assert saved_lane(store).get("paused", False) is False
    # Level now: the promotion the operator asked for opens.
    clock.advance(60)
    promote_pass(store, github, clock)
    assert len(promotions(store, "open")) == 1
    assert store.lane_promotion_requests(REPO) == set()


def only_sync_head(store) -> str:
    return rows(store)[SYNC_PR]["head"]


# ---------------------------------------------------------------- nothing to merge, conflicts, refusals


def test_nothing_to_merge_deletes_the_sync_branch_and_drops_the_need(tmp_path):
    """The staging branch got the target by hand after my-ci compared them: GitHub answers
    the merge with HTTP 204, and no pull request is needed."""
    store, github, clock = refused(tmp_path)
    target = github.branches[REPO]["main"]
    # Someone merges the target into the staging branch by hand right after my-ci compared.
    github.after("GET", "compare/", lambda: github.merge_into(STAGING, target))
    promote_pass(store, github, clock)
    staging = github.branches[REPO][STAGING]
    assert sync_merge(target) in github.writes()
    assert ref_post(SYNC_BRANCH, staging) in github.writes()
    assert github.writes()[-1] == ref_delete(SYNC_BRANCH)
    assert github.pulls_posts() == []
    assert github.sync_branches() == []
    assert work(store)["sync"] == {}
    assert lane_result(store)["error"] == ""
    assert saved_lane(store).get("paused", False) is False
    github.requests.clear()
    for _ in range(2):
        clock.advance(HOUR)
        promote_pass(store, github, clock)
    assert [r for r in github.writes() if r[0] == "POST" and r[1].endswith(("git/refs", "pulls"))] == []


def conflicting(tmp_path):
    """The staging branch and the target changed the same thing differently."""
    store, github, clock = graph_promoted(tmp_path)
    github.close(N)  # the open promotion is closed unmerged; the lane promotes on request
    clock.advance(60)
    promote_pass(store, github, clock)
    github.conflicts.append(frozenset({"config=a", "config=b"}))
    github.land(STAGING, "config=a")
    github.land("main", "config=b")
    store.request_lane_promotion(REPO, "deps")
    github.refuse_direct_merge(422)
    github.requests.clear()
    return store, github, clock


def test_a_conflict_pauses_the_lane_naming_both_branches_and_leaves_no_sync_branch(tmp_path):
    store, github, clock = conflicting(tmp_path)
    target = github.branches[REPO]["main"]
    clock.advance(60)
    promote_pass(store, github, clock)
    branch = next(r[2]["ref"] for r in github.writes() if r[1].endswith("git/refs")).removeprefix(
        "refs/heads/"
    )
    assert sync_merge(target, branch) in github.writes()
    assert github.writes()[-1] == ref_delete(branch)
    assert github.sync_branches() == [] and github.pulls_posts() == []
    assert saved_lane(store)["paused"] is True
    reason = SYNC_CONFLICT + RESUME
    assert lane_result(store)["error"] == reason
    assert store.lane_pause_reasons(REPO)["deps"]["reason"] == reason
    # The need stays, without a branch: a Resume tries again.
    assert work(store)["sync"]["deps"].get("branch") is None
    assert work(store)["sync"]["deps"]["target"] == "main"
    # Paused: nothing is sent, the branch is not made again.
    github.requests.clear()
    for _ in range(3):
        clock.advance(HOUR)
        promote_pass(store, github, clock)
    assert github.writes() == []


def test_resuming_with_the_conflict_unresolved_pauses_again_and_opens_no_promotion(tmp_path):
    store, github, clock = conflicting(tmp_path)
    clock.advance(60)
    promote_pass(store, github, clock)
    for _ in range(2):
        store.resume_lane(REPO, "deps")
        clock.advance(7 * HOUR)
        promote_pass(store, github, clock)
        assert saved_lane(store)["paused"] is True
        assert lane_result(store)["error"] == SYNC_CONFLICT + RESUME
        assert promotions(store, "open") == []
        assert github.sync_branches() == [] and github.pulls_posts() == []
    # Resolved by hand: the staging branch has the target, and the lane goes on.
    github.merge_into(STAGING, github.branches[REPO]["main"])
    store.resume_lane(REPO, "deps")
    clock.advance(60)
    promote_pass(store, github, clock)
    assert saved_lane(store).get("paused", False) is False
    assert "deps" not in work(store)["sync"]
    assert github.sync_branches() == [] and github.sync_prs() == []
    assert len(promotions(store, "open")) == 1  # the promote-now it was waiting for


def test_the_conflict_reason_reaches_the_lanes_screen(tmp_path):
    from localci.lane_operations import lanes_payload

    store, github, clock = conflicting(tmp_path)
    clock.advance(60)
    promote_pass(store, github, clock)
    (repo,) = [item for item in lanes_payload(store)["repos"] if item["name"] == REPO]
    assert repo["paused_reasons"]["deps"]["reason"] == SYNC_CONFLICT + RESUME


@pytest.mark.parametrize("status", [422, 404])
def test_a_refused_merge_into_the_sync_branch_is_recorded_once_and_deletes_the_branch(tmp_path, status):
    store, github, clock = refused(tmp_path)
    github.fail("POST", "merges", GitHubError(status, "POST", "repos/o/r/merges"))  # after the direct one
    promote_pass(store, github, clock)
    message = (
        f"GitHub refused to merge main into the sync branch {SYNC_BRANCH} (HTTP {status}); "
        f"merge main into {STAGING} by hand"
    )
    assert lane_result(store)["error"] == message
    assert github.writes()[-1] == ref_delete(SYNC_BRANCH)
    assert github.sync_branches() == [] and github.pulls_posts() == []
    assert saved_lane(store).get("paused", False) is False
    github.requests.clear()
    for _ in range(3):
        clock.advance(HOUR)
        promote_pass(store, github, clock)
        assert github.writes() == []
        assert lane_result(store)["error"] == message


# ---------------------------------------------------------------- a pass that stops part-way


@pytest.mark.parametrize(
    "error",
    [
        GitHubError(502, "POST", "repos/o/r/merges"),
        GitHubError(405, "POST", "repos/o/r/merges", retryable=True),
        GitHubError(403, "POST", "repos/o/r/merges", retry_after=30.0),
        httpx.ReadTimeout("no answer"),
    ],
    ids=["502", "405-retry", "403-rate-limited", "transport"],
)
def test_a_merge_that_failed_before_github_acted_is_sent_again_on_the_next_pass(tmp_path, error):
    store, github, clock = refused(tmp_path)
    target = github.branches[REPO]["main"]
    github.fail("POST", "merges", error)  # the sync branch's merge, after the refused direct one
    promote_pass(store, github, clock)  # the branch exists at the staging tip; the merge failed
    assert github.branches[REPO][SYNC_BRANCH] == STAGING_TIP
    assert github.pulls_posts() == []
    assert work(store)["sync"]["deps"]["branch"] == SYNC_BRANCH
    for _ in range(2):
        clock.advance(60)
        promote_pass(store, github, clock)
    creations = [r for r in github.writes() if r[1].endswith("git/refs")]
    assert creations == [ref_post(SYNC_BRANCH, STAGING_TIP)]
    assert github.writes().count(sync_merge(target)) == 2
    pr = only_sync(github)
    assert pr["headRefName"] == SYNC_BRANCH
    assert github.parents[pr["headRefOid"]] == [STAGING_TIP, target]
    assert len(github.pulls_posts()) == 1
    assert rows(store)[SYNC_PR]["head"] == pr["headRefOid"]


def test_a_merge_whose_answer_arrived_but_whose_read_back_failed_is_taken_up(tmp_path):
    """GitHub's answer names the merge commit, which my-ci stores: the next pass finds the
    branch at that commit and goes on."""
    store, github, clock = refused(tmp_path)
    target = github.branches[REPO]["main"]
    error = GitHubError(502, "GET", "repos/o/r/git/ref")
    github.after("POST", "merges", lambda: github.fail("GET", f"git/ref/heads/{SYNC_BRANCH}", error))
    promote_pass(store, github, clock)
    assert github.pulls_posts() == []
    merged = github.branches[REPO][SYNC_BRANCH]
    assert github.parents[merged] == [STAGING_TIP, target]
    for _ in range(2):
        clock.advance(60)
        promote_pass(store, github, clock)
    assert github.writes().count(sync_merge(target)) == 1
    assert only_sync(github)["headRefOid"] == merged
    assert len(github.pulls_posts()) == 1
    assert rows(store)[SYNC_PR]["head"] == merged
    assert github.made == 2  # the promotion's merge commit and the sync's: no other merge


@pytest.mark.parametrize(
    "error",
    [httpx.ReadTimeout("no answer"), GitHubError(502, "POST", "repos/o/r/merges")],
    ids=["answer-lost", "502-after-merging"],
)
def test_a_merge_whose_answer_was_lost_is_never_adopted(tmp_path, error):
    """my-ci cannot tell GitHub's merge from a commit someone pushed with the same parents,
    so a branch whose answer was lost is left alone and a fresh one is built."""
    store, github, clock = refused(tmp_path)
    target = github.branches[REPO]["main"]
    github.fail("POST", "merges", error, after=True)  # GitHub merged; the answer is lost
    promote_pass(store, github, clock)
    unproven = github.branches[REPO][SYNC_BRANCH]
    assert github.parents[unproven] == [STAGING_TIP, target]
    clock.advance(60)
    promote_pass(store, github, clock)
    pr = only_sync(github)
    assert pr["headRefName"] == f"{SYNC_BRANCH}-2"
    assert github.parents[pr["headRefOid"]] == [STAGING_TIP, target]
    assert github.branches[REPO][SYNC_BRANCH] == unproven  # left alone, never deleted
    assert ref_delete(SYNC_BRANCH) not in github.writes()
    assert SYNC_BRANCH in lane_result(store)["error"] or SYNC_BRANCH in rows(store)[pr["number"]]["reason"]
    assert [p["head"] for p in pulls_posts(github)] == [f"{SYNC_BRANCH}-2"]


def lost_merge(tmp_path):
    """The sync branch exists at the staging tip; the merge of the target into it failed
    before GitHub acted, so it is still pending."""
    store, github, clock = refused(tmp_path)
    github.fail("POST", "merges", GitHubError(502, "POST", "repos/o/r/merges"))
    promote_pass(store, github, clock)
    entry = work(store)["sync"]["deps"]
    assert entry["merging"] == github.branches[REPO]["main"] and entry["sha"] == STAGING_TIP
    return store, github, clock


def test_a_pushed_commit_with_the_merges_parents_and_another_tree_is_never_adopted(tmp_path):
    store, github, clock = lost_merge(tmp_path)
    target = github.branches[REPO]["main"]
    honest = github.trees[STAGING_TIP] | github.trees[target]
    forged = github.push(SYNC_BRANCH, [STAGING_TIP, target], honest | {"backdoor"})
    for _ in range(3):
        clock.advance(60)
        promote_pass(store, github, clock)
    assert all(p["head"] != SYNC_BRANCH for p in pulls_posts(github))
    pr = only_sync(github)
    assert pr["headRefOid"] != forged and "backdoor" not in github.trees[pr["headRefOid"]]
    assert github.branches[REPO][SYNC_BRANCH] == forged
    merge_green(store, github, clock, number=pr["number"])
    assert rows(store)[pr["number"]]["state"] == "merged"
    assert "backdoor" not in github.trees[github.branches[REPO][STAGING]]


def test_the_target_commit_pushed_onto_the_sync_branch_is_never_adopted(tmp_path):
    store, github, clock = lost_merge(tmp_path)
    target = github.branches[REPO]["main"]
    github.branches[REPO][SYNC_BRANCH] = target  # someone else moved it there
    clock.advance(60)
    promote_pass(store, github, clock)
    pr = only_sync(github)
    assert pr["headRefName"] == f"{SYNC_BRANCH}-2"
    assert github.branches[REPO][SYNC_BRANCH] == target
    assert not github.behind_base(pr["number"])


def test_a_sync_branch_reset_to_the_staging_tip_after_a_lost_answer_never_drops_the_target(tmp_path):
    """The second merge (of a staging tip that moved) got no answer, then someone reset the
    branch to that staging tip: taking it up would lose the target's merge."""
    store, github, clock = refused(tmp_path)
    moved: list[str] = []

    def land_and_lose():
        moved.append(github.land(STAGING, "pr-2"))
        github.fail("POST", "merges", httpx.ReadTimeout("no answer"), after=True)

    github.after("POST", "merges", land_and_lose)
    promote_pass(store, github, clock)
    assert github.sync_prs() == []
    github.branches[REPO][SYNC_BRANCH] = moved[0]
    clock.advance(60)
    promote_pass(store, github, clock)
    pr = only_sync(github)
    assert pr["headRefName"] == f"{SYNC_BRANCH}-2"
    assert github.contains(pr["headRefOid"], github.branches[REPO]["main"])
    assert not github.behind_base(pr["number"])
    assert "refused" not in work(store)["sync"]["deps"]


@pytest.mark.parametrize(
    "error",
    [httpx.ReadTimeout("no answer"), GitHubError(502, "POST", "repos/o/r/pulls")],
    ids=["answer-lost", "502"],
)
def test_a_pass_stopping_after_the_merge_before_the_pull_request_opens_it_next_pass(tmp_path, error):
    store, github, clock = refused(tmp_path)
    github.fail("POST", "pulls", error)
    promote_pass(store, github, clock)
    merged = github.branches[REPO][SYNC_BRANCH]
    assert github.sync_prs() == []
    clock.advance(60)
    promote_pass(store, github, clock)
    assert only_sync(github)["headRefOid"] == merged
    assert [r[1] for r in github.writes()].count("repos/o/r/merges") == 2  # the direct one and the sync's


def test_no_pull_request_is_ever_opened_from_a_branch_that_is_just_the_staging_tip(tmp_path):
    store, github, clock = refused(tmp_path)
    github.fail("POST", "merges", GitHubError(502, "POST", "repos/o/r/merges"))
    promote_pass(store, github, clock)
    github.fail("POST", "merges", GitHubError(503, "POST", "repos/o/r/merges"))
    for _ in range(3):
        clock.advance(60)
        promote_pass(store, github, clock)
    for post in pulls_posts(github):
        assert post["head"] == SYNC_BRANCH
    pr = only_sync(github)
    assert pr["headRefOid"] != STAGING_TIP
    assert len(github.pulls_posts()) == 1


def test_a_sync_branch_someone_pushed_to_before_the_merge_is_left_alone(tmp_path):
    store, github, clock = refused(tmp_path)
    github.fail("POST", "merges", GitHubError(502, "POST", "repos/o/r/merges"))
    promote_pass(store, github, clock)
    pushed = github.land(SYNC_BRANCH, "someone-else")
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.branches[REPO][SYNC_BRANCH] == pushed
    assert ref_delete(SYNC_BRANCH) not in github.writes()
    pr = only_sync(github)  # a new branch, opened in the same pass
    assert pr["headRefName"] == f"{SYNC_BRANCH}-2"
    assert not github.behind_base(pr["number"])
    assert "moved" in rows(store)[pr["number"]]["reason"]


# ---------------------------------------------------------------- the staging branch moving mid-way


def test_a_staging_tip_that_moved_before_the_pull_request_opens_is_merged_in_too(tmp_path):
    """A routed pull request merged while the sync branch was being made: the branch takes
    the new staging tip as well, so the pull request still opens up to date."""
    store, github, clock = refused(tmp_path)
    moved: list[str] = []
    # A routed pull request lands on the staging branch right after the target's merge.
    github.after("POST", "merges", lambda: moved.append(github.land(STAGING, "pr-2")))
    promote_pass(store, github, clock)
    pr = only_sync(github)
    assert github.contains(pr["headRefOid"], moved[0])
    assert not github.behind_base(SYNC_PR)
    assert sync_merge(moved[0]) in github.writes()
    merge_green(store, github, clock)
    assert rows(store)[SYNC_PR]["state"] == "merged"
    assert saved_lane(store).get("paused", False) is False


def test_a_staging_tip_that_moved_across_passes_before_the_merge_is_merged_in_too(tmp_path):
    store, github, clock = refused(tmp_path)
    github.fail("POST", "merges", GitHubError(502, "POST", "repos/o/r/merges"))
    promote_pass(store, github, clock)
    routed = github.land(STAGING, "pr-2")
    clock.advance(60)
    promote_pass(store, github, clock)
    pr = only_sync(github)
    assert github.contains(pr["headRefOid"], routed)
    assert not github.behind_base(SYNC_PR)


def close_pull(number) -> tuple:
    return ("PATCH", f"repos/o/r/pulls/{number}", {"state": "closed"})


def test_a_sync_left_behind_by_a_merge_into_staging_is_closed_and_built_again(tmp_path):
    """Once open, a sync pull request is never updated. A merge into the staging branch while
    its checks run leaves it behind, and GitHub refuses to merge it under a rule that
    requires branches to be up to date: my-ci closes it, deletes its branch and opens a new
    one on the new staging tip, instead of pausing the lane."""
    store, github, clock = refused(tmp_path)
    promote_pass(store, github, clock)
    routed = github.land(STAGING, "pr-2")
    assert github.behind_base(SYNC_PR)
    github.requests.clear()
    merge_green(store, github, clock)
    assert close_pull(SYNC_PR) in github.writes()
    assert ref_delete(SYNC_BRANCH) in github.writes()
    assert [r for r in github.writes() if "update-branch" in r[1]] == []
    assert rows(store)[SYNC_PR]["state"] == "released"
    assert saved_lane(store).get("paused", False) is False
    clock.advance(60)
    promote_pass(store, github, clock)
    second = only_sync(github)
    assert second["number"] != SYNC_PR
    assert github.contains(second["headRefOid"], routed)
    assert not github.behind_base(second["number"])
    merge_green(store, github, clock, number=second["number"])
    assert rows(store)[second["number"]]["state"] == "merged"
    assert saved_lane(store).get("paused", False) is False
    assert github.contains(github.branches[REPO][STAGING], github.branches[REPO]["main"])
    assert github.sync_branches() == []


def test_a_sync_that_keeps_falling_behind_pauses_the_lane_after_two_rebuilds(tmp_path):
    store, github, clock = refused(tmp_path)
    promote_pass(store, github, clock)
    closed: list[int] = []
    for round_ in range(3):
        (pr,) = github.sync_prs()
        github.land(STAGING, f"pr-{round_ + 2}")
        merge_green(store, github, clock, number=pr["number"])
        if round_ < 2:
            assert close_pull(pr["number"]) in github.writes()
            closed.append(pr["number"])
            clock.advance(60)
            promote_pass(store, github, clock)
    (last,) = github.sync_prs()
    assert last["number"] not in closed and len(closed) == 2
    assert close_pull(last["number"]) not in github.writes()
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"] == (
        f"sync pull request #{last['number']} into {STAGING} fell behind {STAGING} 3 times while its "
        f"checks ran, because pull requests keep merging into {STAGING}; merge main into {STAGING} "
        f"by hand and close #{last['number']}" + RESUME
    )
    # The operator does that; Resume settles it and the lane goes on.
    github.merge_into(STAGING, github.branches[REPO]["main"])
    github.close_sync(last["number"])
    store.resume_lane(REPO, "deps")
    clock.advance(60)
    promote_pass(store, github, clock)
    assert saved_lane(store).get("paused", False) is False
    assert "deps" not in work(store)["sync"]


def test_a_red_sync_whose_checks_failed_still_pauses_and_is_not_rebuilt(tmp_path):
    store, github, clock = refused(tmp_path)
    promote_pass(store, github, clock)
    github.land(STAGING, "pr-2")
    github.set_checks(SYNC_PR, [check(conclusion="FAILURE")])
    clock.advance(60)
    promote_pass(store, github, clock)
    assert saved_lane(store)["paused"] is True
    assert close_pull(SYNC_PR) not in github.writes()


def test_a_second_merge_github_refuses_stays_shown_and_opens_no_promotion_that_pass(tmp_path):
    store, github, clock = lost_merge(tmp_path)  # the sync is finished on a later pass
    clock.advance(7 * HOUR)  # a promotion would be due once the staging branch has news

    def land_and_refuse():
        github.land(STAGING, "pr-2")
        github.fail("POST", "merges", GitHubError(422, "POST", "repos/o/r/merges"))

    github.after("POST", "merges", land_and_refuse)
    promote_pass(store, github, clock)
    assert lane_result(store)["error"].startswith("GitHub refused to merge ")
    assert promotions(store, "open") == []
    assert github.sync_branches() == []


def test_without_the_up_to_date_rule_a_sync_behind_its_base_still_merges_correctly(tmp_path):
    store, github, clock = refused(tmp_path)
    github.strict = False
    promote_pass(store, github, clock)
    routed = github.land(STAGING, "pr-2")
    merge_green(store, github, clock)
    assert rows(store)[SYNC_PR]["state"] == "merged"
    staging = github.branches[REPO][STAGING]
    assert github.contains(staging, routed) and github.contains(staging, github.branches[REPO]["main"])


# ---------------------------------------------------------------- adoption


def test_a_fork_pull_request_at_the_merge_commit_is_never_adopted(tmp_path):
    store, github, clock = refused(tmp_path)
    github.fail("POST", "pulls", GitHubError(502, "POST", "repos/o/r/pulls"))
    promote_pass(store, github, clock)
    merged = github.branches[REPO][SYNC_BRANCH]
    github.prs[REPO].append(fork_pr(7, SYNC_BRANCH, STAGING, sha=merged))
    clock.advance(60)
    promote_pass(store, github, clock)
    assert 7 not in rows(store)
    own = [pr["number"] for pr in github.sync_prs() if not pr.get("isCrossRepository")]
    assert own == [SYNC_PR]
    assert rows(store)[SYNC_PR]["head"] == merged


def test_a_pull_request_from_the_sync_branch_at_another_commit_is_never_adopted(tmp_path):
    store, github, clock = refused(tmp_path)
    github.fail("POST", "pulls", GitHubError(502, "POST", "repos/o/r/pulls"))
    promote_pass(store, github, clock)
    other = github.land(SYNC_BRANCH, "someone-else")
    github.prs[REPO].append(
        staged(7, login="octo-cat", typename="User", baseRefName=STAGING, headRefName=SYNC_BRANCH, sha=other)
    )
    clock.advance(60)
    promote_pass(store, github, clock)
    assert 7 not in rows(store)
    assert github.branches[REPO][SYNC_BRANCH] == other
    (post,) = [p for p in pulls_posts(github) if p["head"] != SYNC_BRANCH]
    assert post["head"] == f"{SYNC_BRANCH}-2"


def test_a_sync_opened_by_an_earlier_version_from_the_target_tip_is_replaced(tmp_path):
    """A stored sync that an earlier version had begun from the target's tip, without a pull
    request yet: its branch is deleted and a sync built on the staging tip opens instead."""
    store, github, clock = graph_promoted(tmp_path)
    github.merge_promotion(N)
    store.execute("UPDATE lane_promotions SET state='merged', finished=? WHERE repo=?", (clock(), REPO))
    target = github.branches[REPO]["main"]
    github.branches[REPO][SYNC_BRANCH] = target
    entry = {"target": "main", "created": clock(), "branch": SYNC_BRANCH, "sha": target}
    saved = {"pending": {}, "cleanup": {}, "reset": {}, "sync": {"deps": entry}}
    store.save_lane_promotion_work(REPO, saved)
    promote_pass(store, github, clock)
    assert ref_delete(SYNC_BRANCH) in github.writes()
    pr = only_sync(github)
    assert pr["headRefName"] == f"{SYNC_BRANCH}-2" or pr["headRefName"] == SYNC_BRANCH
    assert pr["headRefOid"] != target
    assert not github.behind_base(pr["number"])


def test_a_sync_pull_request_an_earlier_version_opened_from_the_target_is_rebuilt_when_behind(tmp_path):
    """Taken up as before; once GitHub refuses it as behind the staging branch, it is closed
    and replaced by one built on the staging tip, without pausing the lane."""
    from tests.lane_fakes import MY_CI

    store, github, clock = graph_promoted(tmp_path)
    github.merge_promotion(N)
    store.execute("UPDATE lane_promotions SET state='merged', finished=? WHERE repo=?", (clock(), REPO))
    routed = github.land(STAGING, "pr-2")
    target = github.branches[REPO]["main"]
    github.branches[REPO][SYNC_BRANCH] = target
    old = staged(7, login=MY_CI, typename="User", baseRefName=STAGING, headRefName=SYNC_BRANCH, sha=target)
    github.prs[REPO].append(old)
    entry = {"target": "main", "created": clock(), "branch": SYNC_BRANCH, "sha": target}
    store.save_lane_promotion_work(REPO, {"pending": {}, "cleanup": {}, "reset": {}, "sync": {"deps": entry}})
    promote_pass(store, github, clock)
    assert rows(store)[7]["kind"] == "sync"
    assert github.behind_base(7)
    merge_green(store, github, clock, number=7)
    assert rows(store)[7]["state"] == "released"
    assert saved_lane(store).get("paused", False) is False
    clock.advance(60)
    promote_pass(store, github, clock)
    new = only_sync(github)
    assert github.contains(new["headRefOid"], routed) and not github.behind_base(new["number"])


# ---------------------------------------------------------------- no promotion and sync loop


def test_a_merged_sync_built_on_the_staging_tip_never_starts_a_promotion_or_another_sync(tmp_path):
    store, github, clock = refused(tmp_path)
    routed = github.land(STAGING, "pr-2")
    promote_pass(store, github, clock)
    merge_green(store, github, clock)
    assert rows(store)[SYNC_PR]["state"] == "merged"
    # The routed change is the staging branch's own and still to promote; once promoted and
    # synced again, the staging branch holds only merge history the target lacks.
    assert github.contains(github.branches[REPO][STAGING], routed)
    clock.advance(7 * HOUR)
    promote_pass(store, github, clock)
    (second,) = promotions(store, "open")
    github.refuse_direct_merge(422)
    github.merge_promotion(second["number"])
    clock.advance(60)
    promote_pass(store, github, clock)
    sync = only_sync(github)
    merge_green(store, github, clock, number=sync["number"])
    assert rows(store)[sync["number"]]["state"] == "merged"
    compared = github.branches[REPO]
    assert github.contains(compared[STAGING], compared["main"])
    # Two merge commits of history ahead, no file changed: nothing to promote, ever.
    github.requests.clear()
    for _ in range(4):
        clock.advance(7 * HOUR)
        promote_pass(store, github, clock)
    assert github.writes() == []
    assert len(promotions(store)) == 2
    assert lane_result(store)["next_promotion"] is None
    # A promote-now answers that there is nothing to promote, and is consumed.
    store.request_lane_promotion(REPO, "deps")
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.writes() == []
    assert store.lane_promotion_requests(REPO) == set()
    # The target moving on through ordinary pull requests starts neither.
    github.land("main", "hotfix")
    store.request_lane_promotion(REPO, "deps")
    for _ in range(3):
        clock.advance(7 * HOUR)
        promote_pass(store, github, clock)
    assert github.writes() == []
    assert github.sync_prs() == [] and promotions(store, "open") == []


# ---------------------------------------------------------------- GitHub helper


async def test_close_pull_closes_a_pull_request_without_merging_it(tmp_path):
    from unittest.mock import AsyncMock

    from localci.github import GitHub

    github = GitHub(tmp_path / "token")
    github.request = AsyncMock(return_value={"number": 7, "state": "closed"})
    await github.close_pull(REPO, 7)
    github.request.assert_awaited_once_with("PATCH", "repos/o/r/pulls/7", json={"state": "closed"})


# ---------------------------------------------------------------- nothing to merge, proven


def test_a_push_containing_the_target_just_before_the_merge_is_not_taken_for_nothing_to_sync(tmp_path):
    """Someone pushes a commit containing the target onto the fresh sync branch between
    my-ci's read of it and its merge request: GitHub answers "nothing to merge", but the
    staging branch is still behind. The branch is left alone and a new one built."""
    store, github, clock = refused(tmp_path)
    target = github.branches[REPO]["main"]
    github.after("GET", f"git/ref/heads/{SYNC_BRANCH}", lambda: github.merge_into(SYNC_BRANCH, target))
    promote_pass(store, github, clock)
    assert sync_merge(target) in github.writes()
    assert "deps" in work(store)["sync"]
    assert SYNC_BRANCH in work(store)["left"]
    clock.advance(60)
    promote_pass(store, github, clock)
    pr = only_sync(github)
    assert pr["headRefName"] == f"{SYNC_BRANCH}-2"
    assert not github.behind_base(pr["number"])
    assert ref_delete(SYNC_BRANCH) not in github.writes()
    merge_green(store, github, clock, number=pr["number"])
    assert github.contains(github.branches[REPO][STAGING], target)


# ---------------------------------------------------------------- closing a sync that fell behind


def behind_and_refused(tmp_path):
    """Sync #101 is open and green; a routed merge leaves it behind its base."""
    store, github, clock = refused(tmp_path)
    promote_pass(store, github, clock)
    github.land(STAGING, "pr-2")
    github.set_checks(SYNC_PR, [check()])
    github.requests.clear()
    clock.advance(60)
    return store, github, clock


def test_a_close_whose_answer_was_lost_still_counts_as_my_cis_rebuild(tmp_path):
    store, github, clock = behind_and_refused(tmp_path)
    github.fail("PATCH", f"pulls/{SYNC_PR}", httpx.ReadTimeout("no answer"), after=True)
    promote_pass(store, github, clock)
    assert close_pull(SYNC_PR) in github.writes()
    assert work(store)["sync"]["deps"]["closing"] == SYNC_PR
    assert work(store)["sync"]["deps"]["rebuilt"] == 1
    clock.advance(60)
    promote_pass(store, github, clock)  # finds #101 closed: my-ci's own close
    assert rows(store)[SYNC_PR]["state"] == "released"
    assert rows(store)[SYNC_PR]["reason"].startswith("closed by my-ci")
    assert SYNC_BRANCH not in github.branches[REPO]
    entry = work(store)["sync"]["deps"]
    assert entry["rebuilt"] == 1 and "closing" not in entry and "number" not in entry
    clock.advance(60)
    promote_pass(store, github, clock)
    new = only_sync(github)
    assert new["number"] != SYNC_PR and not github.behind_base(new["number"])


def test_a_close_that_failed_before_github_acted_is_sent_again_and_counted_once(tmp_path):
    store, github, clock = behind_and_refused(tmp_path)
    github.fail("PATCH", f"pulls/{SYNC_PR}", GitHubError(502, "PATCH", f"repos/o/r/pulls/{SYNC_PR}"))
    promote_pass(store, github, clock)
    assert any(p["number"] == SYNC_PR for p in github.prs[REPO])
    for _ in range(2):
        clock.advance(60)
        promote_pass(store, github, clock)
    assert github.writes().count(close_pull(SYNC_PR)) == 2
    assert rows(store)[SYNC_PR]["state"] == "released"
    assert work(store)["sync"]["deps"]["rebuilt"] == 1


def test_a_sync_closed_by_someone_else_still_drops_the_need(tmp_path):
    store, github, clock = refused(tmp_path)
    promote_pass(store, github, clock)
    github.close_sync(SYNC_PR)
    clock.advance(60)
    promote_pass(store, github, clock)
    assert rows(store)[SYNC_PR]["state"] == "released"
    assert "deps" not in work(store)["sync"]


def test_a_behind_sync_github_refuses_for_another_reason_pauses_without_a_rebuild(tmp_path):
    """Only GitHub's "not up to date" refusal leads to a rebuild; a missing approval on a
    sync that is also behind pauses the lane naming it, as before."""
    store, github, clock = behind_and_refused(tmp_path)
    github.approval_required.add(SYNC_PR)
    promote_pass(store, github, clock)
    assert close_pull(SYNC_PR) not in github.writes()
    assert saved_lane(store)["paused"] is True
    assert lane_result(store)["error"].startswith(
        f"sync pull request #{SYNC_PR} into {STAGING} cannot be merged"
    )


def test_a_rebuild_closes_only_the_lanes_own_recorded_sync_pull_request(tmp_path):
    from tests.lane_fakes import MY_CI

    store, github, clock = behind_and_refused(tmp_path)
    others = [
        staged(
            8, login="octo-cat", typename="User", baseRefName=STAGING, headRefName="feature/x", sha="8" * 40
        ),
        fork_pr(9, SYNC_BRANCH, STAGING, sha=github.branches[REPO][SYNC_BRANCH]),
        staged(
            10,
            login=MY_CI,
            typename="User",
            baseRefName="main",
            headRefName="promote/dep_test-x",
            sha="a" * 40,
        ),
        staged(
            11, login=MY_CI, typename="User", baseRefName=STAGING, headRefName="lane-sync/other", sha="c" * 40
        ),
    ]
    github.prs[REPO].extend(others)
    github.branches[REPO]["lane-sync/other"] = "c" * 40
    promote_pass(store, github, clock)
    closes = [r for r in github.writes() if r[0] == "PATCH"]
    assert closes == [close_pull(SYNC_PR)]
    assert {8, 9, 10, 11} <= {p["number"] for p in github.prs[REPO]}
    assert "lane-sync/other" in github.branches[REPO]


def test_a_rebuild_never_deletes_a_stored_branch_outside_lane_sync(tmp_path):
    """A stored sync branch is only ever a ``lane-sync/`` branch; should one not be, the
    pull request is still closed, but the branch is never deleted."""
    from tests.lane_fakes import MY_CI

    store, github, clock = graph_promoted(tmp_path)
    github.merge_promotion(N)
    store.execute("UPDATE lane_promotions SET state='merged', finished=? WHERE repo=?", (clock(), REPO))
    github.land(STAGING, "pr-2")
    target = github.branches[REPO]["main"]
    github.branches[REPO]["sync-by-hand"] = target
    old = staged(7, login=MY_CI, typename="User", baseRefName=STAGING, headRefName="sync-by-hand", sha=target)
    github.prs[REPO].append(old)
    entry = {"target": "main", "created": clock(), "branch": "sync-by-hand", "sha": target, "number": 7}
    store.save_lane_promotion_work(REPO, {"pending": {}, "cleanup": {}, "reset": {}, "sync": {"deps": entry}})
    store.upsert_lane_pr(
        REPO, 7, lane="deps", kind="sync", state="waiting", head=target, base=STAGING, reason=""
    )
    merge_green(store, github, clock, number=7)
    assert close_pull(7) in github.writes()
    assert github.branches[REPO]["sync-by-hand"] == target
    assert ref_delete("sync-by-hand") not in github.writes()


# ---------------------------------------------------------------- branches left alone


def test_a_branch_left_alone_stays_listed_until_it_is_gone(tmp_path):
    from localci.lane_operations import lanes_payload

    store, github, clock = refused(tmp_path)
    github.fail("POST", "merges", httpx.ReadTimeout("no answer"), after=True)
    promote_pass(store, github, clock)
    clock.advance(60)
    promote_pass(store, github, clock)
    for _ in range(3):
        clock.advance(60)
        promote_pass(store, github, clock)
        (repo,) = [item for item in lanes_payload(store)["repos"] if item["name"] == REPO]
        (left,) = repo["left_branches"]["deps"]
        assert left["branch"] == SYNC_BRANCH and "moved" in left["why"] and left["at"] > 0
    # Checked at most hourly, with one read for all of them.
    reads = [r for r in github.requests if "matching-refs" in r[1]]
    assert len(reads) <= 1
    del github.branches[REPO][SYNC_BRANCH]  # the operator deletes it
    github.requests.clear()
    clock.advance(2 * HOUR)
    promote_pass(store, github, clock)
    assert [r[1] for r in github.requests if "matching-refs" in r[1]] == [
        "repos/o/r/git/matching-refs/heads/lane-sync/?per_page=100&page=1"
    ]
    assert work(store)["left"] == {}
    (repo,) = [item for item in lanes_payload(store)["repos"] if item["name"] == REPO]
    assert repo["left_branches"] == {}
    assert all(r[0] != "DELETE" or "lane-sync" not in r[1] for r in github.writes())


def test_a_branch_left_alone_past_the_first_page_of_branches_stays_listed(tmp_path):
    store, github, clock = refused(tmp_path)
    github.fail("POST", "merges", httpx.ReadTimeout("no answer"), after=True)
    promote_pass(store, github, clock)
    clock.advance(60)
    promote_pass(store, github, clock)
    assert SYNC_BRANCH in work(store)["left"]
    for n in range(150):  # other lane-sync/ branches that sort before it
        github.branches[REPO][f"lane-sync/a-{n:03d}"] = "c" * 40
    github.requests.clear()
    clock.advance(2 * HOUR)
    promote_pass(store, github, clock)
    pages = [r[1] for r in github.requests if "matching-refs" in r[1]]
    assert len(pages) == 2
    assert SYNC_BRANCH in work(store)["left"]


def test_when_every_name_is_taken_the_refusal_counts_the_branches_left_alone(tmp_path):
    store, github, clock = refused(tmp_path)
    for _ in range(9):
        github.fail("POST", "merges", httpx.ReadTimeout("no answer"), after=True)
        promote_pass(store, github, clock)
        clock.advance(60)
    promote_pass(store, github, clock)
    assert len(work(store)["left"]) == 9
    assert lane_result(store)["error"] == (
        f"sync branch {SYNC_BRANCH} and its numbered variants all exist; my-ci left 9 of them alone "
        "(listed on the Lanes screen; delete them when convenient); merge main into "
        f"{STAGING} by hand"
    )


def test_stored_work_from_an_earlier_version_reads_with_no_branches_left_alone(tmp_path):
    import json

    store, _, _ = refused(tmp_path)
    old = {"pending": {}, "cleanup": {}, "reset": {}, "sync": {"deps": {"target": "main", "created": 1.0}}}
    store.execute(
        "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (f"lane_promotion_work:{REPO}", json.dumps(old)),
    )
    assert work(store)["left"] == {}
    assert work(store)["sync"]["deps"]["target"] == "main"


def stray(tmp_path, record=None):
    """A merge answer was lost: ``SYNC_BRANCH`` is left alone and listed; ``-2`` is open.
    ``record`` is called with the store before the first pass."""
    store, github, clock = refused(tmp_path)
    if record is not None:
        record(store)
    github.fail("POST", "merges", httpx.ReadTimeout("no answer"), after=True)
    promote_pass(store, github, clock)
    clock.advance(60)
    promote_pass(store, github, clock)
    assert SYNC_BRANCH in work(store)["left"]
    return store, github, clock


@pytest.mark.parametrize(
    "failing",
    ["transport", "502", "partial"],
)
def test_a_failed_listing_of_sync_branches_keeps_every_branch_left_alone_listed(tmp_path, failing):
    store, github, clock = stray(tmp_path)
    del github.branches[REPO][SYNC_BRANCH]  # gone, but no listing has said so yet
    for n in range(150):  # a second page of lane-sync/ branches
        github.branches[REPO][f"lane-sync/a-{n:03d}"] = "c" * 40
    for _ in range(3):
        if failing == "transport":
            github.fail("GET", "git/matching-refs", httpx.ConnectError("no route"))
        elif failing == "502":
            github.fail("GET", "git/matching-refs", GitHubError(502, "GET", "repos/o/r/git/matching-refs"))
        else:  # the first page arrives, the second fails: never a partial list
            github.after(
                "GET",
                "git/matching-refs",
                lambda: github.fail("GET", "git/matching-refs", GitHubError(502, "GET", "x")),
            )
        clock.advance(2 * HOUR)
        promote_pass(store, github, clock)
        assert SYNC_BRANCH in work(store)["left"]
    github.hooks.clear()
    clock.advance(2 * HOUR)
    promote_pass(store, github, clock)  # a listing that succeeds sees it gone
    assert SYNC_BRANCH not in work(store)["left"]


def queued_for_deletion(store) -> set[str]:
    """Every branch ever saved in the deletion queue from now on, however briefly."""
    seen: set[str] = set()
    watch(store, seen)
    return seen


def watch(store, seen: set[str]):
    save = store.save_lane_promotion_work

    def recording(repo, value):
        seen.update(value.get("cleanup") or {})
        save(repo, value)

    store.save_lane_promotion_work = recording


def assert_stray_untouched(store, github, branches, queued):
    for branch in branches:
        assert all(r != ref_delete(branch) for r in github.requests), branch
        assert branch not in queued, branch


def test_a_branch_left_alone_is_never_deleted_or_queued_for_deletion_by_my_ci(tmp_path):
    queued: set[str] = set()
    store, github, clock = stray(tmp_path, lambda store: watch(store, queued))
    second = only_sync(github)
    # A rebuild: the open sync falls behind and is closed and built again.
    github.land(STAGING, "pr-2")
    merge_green(store, github, clock, number=second["number"])
    assert close_pull(second["number"]) in github.writes()
    assert_stray_untouched(store, github, [SYNC_BRANCH], queued)
    clock.advance(60)
    promote_pass(store, github, clock)
    third = only_sync(github)
    assert_stray_untouched(store, github, [SYNC_BRANCH], queued)
    # The need ends: the sync merges and its own branch is deleted, the stray is not.
    merge_green(store, github, clock, number=third["number"])
    assert "deps" not in work(store)["sync"]
    for _ in range(3):
        clock.advance(2 * HOUR)
        promote_pass(store, github, clock)
        assert_stray_untouched(store, github, [SYNC_BRANCH], queued)
    assert SYNC_BRANCH in github.branches[REPO] and SYNC_BRANCH in work(store)["left"]


def test_branches_left_alone_are_never_deleted_when_every_name_is_taken(tmp_path):
    store, github, clock = refused(tmp_path)
    queued = queued_for_deletion(store)
    for _ in range(9):
        github.fail("POST", "merges", httpx.ReadTimeout("no answer"), after=True)
        promote_pass(store, github, clock)
        clock.advance(60)
    for _ in range(3):
        promote_pass(store, github, clock)
        clock.advance(2 * HOUR)
    left = sorted(work(store)["left"])
    assert len(left) == 9
    assert_stray_untouched(store, github, left, queued)
    assert all(name in github.branches[REPO] for name in left)
