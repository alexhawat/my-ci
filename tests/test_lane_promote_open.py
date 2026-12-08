"""Opening a promotion (spec §10.2; plan 0005 D1, D3, D7, W1.2).

A due lane creates ``promote/<staging>-<YYYYMMDD-HHMM>`` (UTC, from the injected wall
clock) at the staging tip, opens one pull request from it to the target branch, reads both
back, and only then records the promotion. Every pass below runs on a new engine object
(``promote_pass``), as after a worker restart, over the same store.
"""

import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from localci.github import GitHub, GitHubError
from tests.lane_fakes import (
    FIRST_PROMOTION,
    HOUR,
    MY_CI,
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
    promote_lane,
    promote_pass,
    promotions,
    rows,
    seed,
    seed_promotion,
    staged,
)

THIRD = "7" * 40
N = FIRST_PROMOTION


def ref_post(branch=SNAPSHOT, sha=STAGING_TIP):
    return ("POST", "repos/o/r/git/refs", {"ref": f"refs/heads/{branch}", "sha": sha})


def pulls_post(title, body, head=SNAPSHOT, base="main"):
    return ("POST", "repos/o/r/pulls", {"title": title, "head": head, "base": base, "body": body})


def ref_delete(branch=SNAPSHOT):
    return ("DELETE", f"repos/o/r/git/refs/heads/{branch}", None)


def body(lines: list[str], *, branch=SNAPSHOT, sha=STAGING_TIP) -> str:
    """The promotion pull request's body (contract: see the W1 evidence)."""
    intro = f"Promotes `{STAGING}` to `main` from the snapshot branch `{branch}` at {sha}."
    if not lines:
        return f"{intro}\n\nNo lane pull request was merged into `{STAGING}` since the last promotion."
    return "\n".join([intro, "", f"Merged into `{STAGING}` since the last promotion:", "", *lines])


def line(number, title=None, author="dependabot\\[bot\\]"):
    return f"- #{number} {title or f'Bump thing {number}'} by {author}"


def due_store(tmp_path, *, merged=(1, 2), lanes=None):
    """The done-when setup: the last promotion merged 6 h 01 min ago, then ``merged``
    lane pull requests were merged into the staging branch."""
    store = make_store(tmp_path, lanes=[promote_lane()] if lanes is None else lanes)
    seed_promotion(store, created=T0 - 6 * HOUR - 60, state="merged", number=90)
    for offset, number in enumerate(merged):
        merged_row(store, number, updated=T0 - 3 * HOUR + offset * 60)
    return store


def opened(tmp_path, **kwargs):
    store = due_store(tmp_path, **kwargs)
    github = PromoteGitHub()
    clock = WallClock()
    promote_pass(store, github, clock)
    github.requests.clear()
    return store, github, clock


def sent_bodies(github) -> list[str]:
    return [r[2]["body"] for r in github.writes() if r[1] == "repos/o/r/pulls"]


# ---------------------------------------------------------------- done when


def test_done_when_one_pass_opens_one_promotion_from_a_frozen_snapshot(tmp_path):
    store = due_store(tmp_path)
    github = PromoteGitHub()
    clock = WallClock()  # 6 h 01 min after the last promotion
    promote_pass(store, github, clock)

    title = "chore(deps): promote dep_test (2 pull requests)"
    expected = body([line(1), line(2)])
    assert github.writes() == [ref_post(), pulls_post(title, expected)]
    assert github.branches[REPO][SNAPSHOT] == STAGING_TIP
    (pr,) = github.open_promotions()
    assert (pr["number"], pr["headRefName"], pr["baseRefName"]) == (N, SNAPSHOT, "main")

    (row,) = promotions(store, "open")
    assert row["lane"] == "deps" and row["branch"] == SNAPSHOT and row["number"] == N
    assert row["head"] == STAGING_TIP and json.loads(row["included"]) == [1, 2]
    assert row["created"] == T0 and row["finished"] is None and row["reason"] == ""
    tracked = rows(store)[N]
    assert (tracked["kind"], tracked["lane"], tracked["state"]) == ("promotion", "deps", "waiting")
    assert (tracked["head"], tracked["base"], tracked["title"]) == (STAGING_TIP, "main", title)
    assert tracked["reason"] == f"opened from {SNAPSHOT}; checks are read at the next pass"
    assert lane_result(store)["next_promotion"] is None  # one is open

    # A third merge into the staging branch changes neither the snapshot nor the PR.
    github.requests.clear()
    github.branches[REPO][STAGING] = THIRD
    github.ahead[STAGING] = 3
    merged_row(store, 3, updated=T0 + 60)
    clock.advance(7 * HOUR)
    promote_pass(store, github, clock)
    assert github.writes() == []
    assert github.branches[REPO][SNAPSHOT] == STAGING_TIP
    assert github.pr(REPO, N)["headRefOid"] == STAGING_TIP
    assert len(promotions(store, "open")) == 1

    # GitHub reports it merged: the next pass brings the staging branch level and
    # deletes the snapshot branch.
    github.requests.clear()
    github.merge_promotion(N)
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.writes() == [
        ("POST", "repos/o/r/merges", {"base": STAGING, "head": "main"}),
        ref_delete(),
    ]
    assert github.branches[REPO][STAGING] == SYNCED and SNAPSHOT not in github.branches[REPO]
    (row,) = [p for p in promotions(store) if p["number"] == N]
    assert row["state"] == "merged" and row["finished"] == clock.now
    assert (rows(store)[N]["state"], rows(store)[N]["reason"]) == ("merged", "merged into main")


def test_every_promotion_write_is_read_back_before_the_next_one(tmp_path):
    store = due_store(tmp_path)
    github = PromoteGitHub()
    promote_pass(store, github, WallClock())
    requests = [(r[0], r[1]) for r in github.requests]
    create = requests.index(("POST", "repos/o/r/git/refs"))
    open_ = requests.index(("POST", "repos/o/r/pulls"))
    read_ref = requests.index(("GET", f"repos/o/r/git/ref/heads/{SNAPSHOT}"), create)
    assert create < read_ref < open_
    assert ("GET", f"repos/o/r/pulls/{N}") in requests[open_ + 1 :]


# ---------------------------------------------------------------- the snapshot branch


def test_the_stamp_is_utc_and_deterministic_under_the_injected_clock(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        store = due_store(tmp_path)
        github = PromoteGitHub()
        promote_pass(store, github, WallClock(T0 + 59))  # 12:01:59 UTC, 04:01 local
        assert github.writes()[0] == ref_post()
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


@pytest.mark.parametrize("status", [422, 409])
def test_a_stamp_collision_appends_a_counter_and_leaves_the_other_branch_alone(tmp_path, status):
    store = due_store(tmp_path)
    github = PromoteGitHub(ref_exists_status=status)
    github.branches[REPO][SNAPSHOT] = "4" * 40
    promote_pass(store, github, WallClock())
    (pr,) = github.open_promotions()
    assert pr["headRefName"] == f"{SNAPSHOT}-2"
    assert github.branches[REPO][f"{SNAPSHOT}-2"] == STAGING_TIP
    assert github.branches[REPO][SNAPSHOT] == "4" * 40
    assert github.deletes() == []
    assert promotions(store, "open")[0]["branch"] == f"{SNAPSHOT}-2"


def test_a_second_collision_takes_the_next_counter(tmp_path):
    store = due_store(tmp_path)
    github = PromoteGitHub()
    github.branches[REPO][SNAPSHOT] = "4" * 40
    github.branches[REPO][f"{SNAPSHOT}-2"] = "4" * 40
    promote_pass(store, github, WallClock())
    (pr,) = github.open_promotions()
    assert pr["headRefName"] == f"{SNAPSHOT}-3"
    assert github.deletes() == []


# ---------------------------------------------------------------- refusals and transient errors


def test_github_refusing_the_pull_request_deletes_the_snapshot_and_records_why(tmp_path):
    store = due_store(tmp_path)
    github = PromoteGitHub()
    github.fail("POST", "pulls", GitHubError(422, "POST", "repos/o/r/pulls"))
    clock = WallClock()
    promote_pass(store, github, clock)
    title = "chore(deps): promote dep_test (2 pull requests)"
    assert github.writes() == [ref_post(), pulls_post(title, body([line(1), line(2)])), ref_delete()]
    assert github.promote_branches() == []
    assert promotions(store, "open") == []
    (failed,) = promotions(store, "failed")
    assert failed["reason"] == "GitHub refused to open the promotion pull request (HTTP 422)"
    assert failed["number"] is None and failed["created"] == T0 and failed["branch"] == SNAPSHOT
    assert not [row for row in rows(store).values() if row["kind"] == "promotion"]
    # The interval counts from the failed attempt, as from any row (spec §10.1).
    github.requests.clear()
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.writes() == []


TRANSIENT = [
    GitHubError(502, "POST", "repos/o/r/pulls"),
    GitHubError(429, "POST", "repos/o/r/pulls", retry_after=30.0),
    GitHubError(403, "POST", "repos/o/r/pulls", retry_after=30.0),
    httpx.ConnectError("no route"),
]
TRANSIENT_IDS = ["502", "429", "403-rate-limited", "transport"]


def assert_one_clean_promotion(store, github):
    """Exactly one open promotion, recorded once, and no snapshot branch left over."""
    (pr,) = github.open_promotions()
    (row,) = promotions(store, "open")
    assert row["number"] == pr["number"] and row["branch"] == pr["headRefName"]
    assert github.promote_branches() == [pr["headRefName"]]
    assert [n for n, r in rows(store).items() if r["kind"] == "promotion"] == [pr["number"]]


@pytest.mark.parametrize("error", TRANSIENT, ids=TRANSIENT_IDS)
def test_a_transient_failure_opening_the_pr_records_nothing_and_leaves_no_orphan(tmp_path, error):
    store = due_store(tmp_path)
    github = PromoteGitHub()
    github.fail("POST", "pulls", error)
    clock = WallClock()
    promote_pass(store, github, clock)
    assert github.open_promotions() == []
    assert promotions(store, "open") == [] and promotions(store, "failed") == []
    assert not [row for row in rows(store).values() if row["kind"] == "promotion"]
    for _ in range(3):  # tried again next pass; nothing piles up
        clock.advance(60)
        promote_pass(store, github, clock)
    assert_one_clean_promotion(store, github)


@pytest.mark.parametrize(
    ("method", "prefix", "error", "after"),
    [
        ("POST", "pulls", httpx.ReadTimeout("no answer"), True),
        ("POST", "pulls", GitHubError(502, "POST", "repos/o/r/pulls"), True),
        ("GET", f"pulls/{N}", GitHubError(502, "GET", f"repos/o/r/pulls/{N}"), False),
    ],
    ids=["answer-lost", "502-after-opening", "read-back-failed"],
)
def test_a_pr_opened_but_not_read_back_is_recorded_later_never_opened_twice(
    tmp_path, method, prefix, error, after
):
    store = due_store(tmp_path)
    github = PromoteGitHub()
    github.fail(method, prefix, error, after=after)
    clock = WallClock()
    promote_pass(store, github, clock)
    # Not read back: not recorded.
    assert promotions(store, "open") == []
    assert not [row for row in rows(store).values() if row["kind"] == "promotion"]
    clock.advance(60)
    promote_pass(store, github, clock)
    clock.advance(7 * HOUR)
    promote_pass(store, github, clock)
    # One snapshot, one pull request: the one GitHub opened on the first pass.
    assert [r[0:2] for r in github.writes()] == [("POST", "repos/o/r/git/refs"), ("POST", "repos/o/r/pulls")]
    assert_one_clean_promotion(store, github)
    assert promotions(store, "open")[0]["number"] == N


@pytest.mark.parametrize(
    ("method", "prefix", "error", "after"),
    [
        ("POST", "git/refs", GitHubError(502, "POST", "repos/o/r/git/refs"), False),
        ("POST", "git/refs", httpx.ReadTimeout("no answer"), True),
        ("GET", f"git/ref/heads/{SNAPSHOT}", GitHubError(502, "GET", "repos/o/r/git/ref"), False),
    ],
    ids=["create-502", "create-answer-lost", "read-back-502"],
)
def test_a_transient_failure_creating_the_snapshot_leaves_no_orphan_branch(
    tmp_path, method, prefix, error, after
):
    store = due_store(tmp_path)
    github = PromoteGitHub()
    github.fail(method, prefix, error, after=after)
    clock = WallClock()
    promote_pass(store, github, clock)
    assert github.open_promotions() == [] and promotions(store, "open") == []
    for _ in range(3):
        clock.advance(60)
        promote_pass(store, github, clock)
    assert_one_clean_promotion(store, github)


def test_one_open_promotion_per_lane_across_restarts_even_when_asked_again(tmp_path):
    store, github, clock = opened(tmp_path)
    github.branches[REPO][STAGING] = THIRD
    github.ahead[STAGING] = 5
    store.request_lane_promotion(REPO, "deps")
    for _ in range(3):
        clock.advance(7 * HOUR)
        promote_pass(store, github, clock)  # a new engine object each time
    assert github.writes() == []
    assert len(promotions(store, "open")) == 1 and len(github.open_promotions()) == 1


def test_a_promote_branch_my_ci_did_not_open_is_never_adopted(tmp_path):
    store = due_store(tmp_path)
    foreign = staged(
        7,
        login="octo-cat",
        typename="User",
        baseRefName="main",
        headRefName=SNAPSHOT,
        sha="4" * 40,
    )
    github = PromoteGitHub([foreign])
    promote_pass(store, github, WallClock())
    (row,) = promotions(store, "open")
    assert row["number"] == N and row["branch"] == f"{SNAPSHOT}-2"
    assert 7 not in rows(store)
    assert github.branches[REPO][SNAPSHOT] == "4" * 40 and github.deletes() == []


def test_a_pr_from_a_promote_branch_is_never_routed(tmp_path):
    """Even when it matches a lane (here by label), the router leaves my-ci's own
    promotion branches alone: retargeting one would send a promotion to the staging branch."""
    store = make_store(tmp_path, lanes=[promote_lane()])
    pr = staged(
        8,
        login=MY_CI,
        typename="User",
        labels=("refactor",),
        baseRefName="main",
        headRefName="promote/dep_test-20261207-0001",
    )
    github = PromoteGitHub([pr], ahead=0)
    config = json.loads(store.repo(REPO)["config"])
    config["lanes"][0]["match"] = [{"labels": ["refactor"]}]
    store.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps(config), REPO))
    promote_pass(store, github, WallClock())
    assert github.writes() == []
    assert 8 not in rows(store)


# ---------------------------------------------------------------- the pull request's text (D7)


def test_titles_and_authors_are_escaped_for_markdown(tmp_path):
    store = make_store(tmp_path, lanes=[promote_lane()])
    merged_row(
        store,
        4,
        updated=T0 - HOUR,
        title="Fix *all* the [docs](http://x) <b> @octo #3\n\tnext_one",
        author="octo-cat",
    )
    github = PromoteGitHub()
    promote_pass(store, github, WallClock())
    escaped = r"Fix \*all\* the \[docs\]\(http\:\/\/x\) \<b\> \@octo \#3 next\_one"
    assert sent_bodies(github) == [body([line(4, escaped, r"octo\-cat")])]
    assert github.writes()[1][2]["title"] == "chore(deps): promote dep_test (1 pull request)"


def test_the_body_lists_sixty_pull_requests_then_says_how_many_more(tmp_path):
    store = make_store(tmp_path, lanes=[promote_lane()])
    for number in range(1, 66):
        merged_row(store, number, updated=T0 - 2 * HOUR + number)
    github = PromoteGitHub()
    github.next_number = 500
    promote_pass(store, github, WallClock())
    expected = body([*(line(n) for n in range(1, 61)), "- and 5 more"])
    assert sent_bodies(github) == [expected]
    assert github.writes()[1][2]["title"] == "chore(deps): promote dep_test (65 pull requests)"
    assert json.loads(promotions(store, "open")[0]["included"]) == list(range(1, 66))


def test_the_body_lists_what_was_merged_since_the_last_merged_promotion(tmp_path):
    store = make_store(tmp_path, lanes=[promote_lane()])
    merged_at = T0 - 20 * HOUR
    closed_at = T0 - 10 * HOUR
    seed_promotion(store, created=merged_at, state="merged", number=90, included=[1])
    seed_promotion(store, created=closed_at, state="closed", number=91, included=[2])
    merged_row(store, 1, updated=merged_at - 60)  # promoted by #90
    merged_row(store, 2, updated=merged_at + 60)  # in #91, which closed unmerged: listed again
    merged_row(store, 3, updated=closed_at + 60)
    merged_row(store, 4, updated=closed_at + 120, kind="base-fix", title="fix(deps): pin the image")
    merged_row(store, 5, updated=closed_at + 180, lane_id="refactor")  # another lane
    seed(store, 6, state="released", reason="closed")  # not merged
    seed(store, 7, state="green", reason="ready to merge", lane_id="retired")  # not merged
    github = PromoteGitHub()
    promote_pass(store, github, WallClock())
    assert sent_bodies(github) == [body([line(2), line(3), line(4, r"fix\(deps\)\: pin the image")])]
    assert github.writes()[1][2]["title"] == "chore(deps): promote dep_test (3 pull requests)"
    assert json.loads(promotions(store, "open")[0]["included"]) == [2, 3, 4]


def test_a_staging_branch_ahead_without_lane_merges_still_promotes(tmp_path):
    store = make_store(tmp_path, lanes=[promote_lane()])
    github = PromoteGitHub()
    promote_pass(store, github, WallClock())
    assert sent_bodies(github) == [body([])]
    assert github.writes()[1][2]["title"] == "chore(deps): promote dep_test (0 pull requests)"
    assert json.loads(promotions(store, "open")[0]["included"]) == []


def test_an_explicit_target_branch_is_the_promotions_base(tmp_path):
    store = make_store(tmp_path, lanes=[promote_lane() | {"target_branch": "release"}])
    github = PromoteGitHub()
    github.branches[REPO]["release"] = "3" * 40
    promote_pass(store, github, WallClock())
    (pr,) = github.open_promotions()
    assert pr["baseRefName"] == "release"
    assert rows(store)[pr["number"]]["base"] == "release"


# ---------------------------------------------------------------- GitHub helpers


async def test_compare_reads_the_three_dot_comparison(tmp_path):
    github = GitHub(tmp_path / "token")
    github.request = AsyncMock(return_value={"ahead_by": 2, "behind_by": 0, "status": "ahead"})
    assert (await github.compare(REPO, "main", STAGING))["ahead_by"] == 2
    github.request.assert_awaited_once_with("GET", "repos/o/r/compare/main...dep_test")


async def test_open_pull_posts_exactly_title_head_base_and_body(tmp_path):
    github = GitHub(tmp_path / "token")
    answer = {"number": 5, "head": {"ref": SNAPSHOT, "sha": STAGING_TIP}, "base": {"ref": "main"}}
    github.request = AsyncMock(return_value=answer)
    result = await github.open_pull(REPO, head=SNAPSHOT, base="main", title="t", body="b")
    assert result == answer
    github.request.assert_awaited_once_with(
        "POST", "repos/o/r/pulls", json={"title": "t", "head": SNAPSHOT, "base": "main", "body": "b"}
    )
    github.request = AsyncMock(side_effect=GitHubError(422, "POST", "repos/o/r/pulls"))
    with pytest.raises(GitHubError) as caught:
        await github.open_pull(REPO, head=SNAPSHOT, base="main", title="t", body="b")
    assert caught.value.status == 422
    assert str(caught.value) == "GitHub returned HTTP 422 for POST repos/o/r/pulls"


# ---------------------------------------------------------------- verifier follow-up


def test_a_pr_from_a_lane_fix_branch_is_never_routed(tmp_path):
    store = make_store(tmp_path, lanes=[promote_lane()])
    pr = staged(9, baseRefName="main", headRefName="lane-fix/deps-9")  # dependabot[bot], matches
    github = PromoteGitHub([pr], ahead=0)
    promote_pass(store, github, WallClock())
    assert github.writes() == []
    assert 9 not in rows(store)


def test_a_crash_between_the_two_records_leaves_neither_and_the_next_pass_records_both(tmp_path):
    """The ``lane_promotions`` row and the promotion's ``lane_prs`` row are one write: a
    failure storing the second leaves no open promotion that is never tracked."""
    store = due_store(tmp_path)
    store.execute(
        "CREATE TRIGGER crash BEFORE INSERT ON lane_prs WHEN NEW.kind='promotion' "
        "BEGIN SELECT RAISE(ABORT, 'crash'); END"
    )
    github = PromoteGitHub()
    clock = WallClock()
    promote_pass(store, github, clock)
    assert [pr["number"] for pr in github.open_promotions()] == [N]  # opened on GitHub
    assert promotions(store) == [p for p in promotions(store) if p["number"] == 90]
    assert N not in rows(store)
    store.execute("DROP TRIGGER crash")
    github.requests.clear()
    clock.advance(60)
    promote_pass(store, github, clock)
    assert [r for r in github.writes() if r[1] == "repos/o/r/pulls"] == []  # adopted, not reopened
    assert [p["number"] for p in promotions(store, "open")] == [N]
    assert (rows(store)[N]["kind"], rows(store)[N]["state"]) == ("promotion", "waiting")


def test_a_merged_row_touched_after_its_promotion_is_not_listed_again(tmp_path):
    """The body lists what no merged promotion carried, whatever later updated the row."""
    store = make_store(tmp_path, lanes=[promote_lane()])
    seed_promotion(store, created=T0 - 7 * HOUR, state="merged", number=90, included=[1])
    merged_row(store, 1, updated=T0 - HOUR)  # promoted by #90, its row touched since
    merged_row(store, 2, updated=T0 - 2 * HOUR)
    github = PromoteGitHub()
    promote_pass(store, github, WallClock())
    assert sent_bodies(github) == [body([line(2)])]
    assert json.loads(promotions(store, "open")[0]["included"]) == [2]


def test_a_promotion_created_in_the_future_blocks_at_most_one_interval(tmp_path):
    """Clock skew: a stored ``created`` ahead of the wall clock counts as now, once."""
    store = make_store(tmp_path, lanes=[promote_lane()])
    seed_promotion(store, created=T0 + 48 * HOUR, state="merged", number=90)
    github = PromoteGitHub()
    clock = WallClock()
    promote_pass(store, github, clock)
    assert github.writes() == []
    assert lane_result(store)["next_promotion"] == T0 + 6 * HOUR
    clock.now = T0 + 6 * HOUR
    promote_pass(store, github, clock)
    assert github.writes()[0] == ref_post("promote/dep_test-20261207-1801")
    assert len(promotions(store, "open")) == 1


def test_a_fork_pull_request_from_a_branch_of_the_pending_snapshots_name_is_never_adopted(tmp_path):
    from tests.lane_sync_fakes import SyncGitHub, fork_pr

    store = due_store(tmp_path)
    github = SyncGitHub()
    github.fail("POST", "pulls", GitHubError(502, "POST", "repos/o/r/pulls"))  # before GitHub acts
    clock = WallClock()
    promote_pass(store, github, clock)
    assert promotions(store, "open") == []
    github.prs[REPO].append(fork_pr(7, SNAPSHOT, "main", sha=STAGING_TIP))
    clock.advance(60)
    promote_pass(store, github, clock)
    assert 7 not in rows(store)
    (row,) = promotions(store, "open")
    assert (row["number"], row["branch"]) == (N, SNAPSHOT)


def test_a_moved_promotion_snapshot_is_named_in_the_lanes_error_with_its_own_pull_request(tmp_path):
    """my-ci opened #100, its answer was lost, and someone pushed to the snapshot before the
    next pass: #100 is not adopted, and the lane's error names the branch and #100 only,
    never a title, nor a fork's pull request from a branch of the same name."""
    from tests.lane_sync_fakes import SyncGitHub, fork_pr

    store = due_store(tmp_path)
    github = SyncGitHub()
    github.fail("POST", "pulls", httpx.ReadTimeout("no answer"), after=True)
    clock = WallClock()
    promote_pass(store, github, clock)
    assert promotions(store, "open") == []
    github.branches[REPO][SNAPSHOT] = THIRD
    github.set_checks(N, [], sha=THIRD)
    github.pr(REPO, N)["title"] = "<img src=x onerror=alert(1)>"
    github.prs[REPO].append(fork_pr(7, SNAPSHOT, "main", sha=THIRD))
    clock.advance(60)
    promote_pass(store, github, clock)
    assert promotions(store, "open") == [] and N not in rows(store)
    assert lane_result(store)["error"] == (
        f"left snapshot branch {SNAPSHOT} and pull request #{N} alone: "
        "the branch moved after my-ci created it"
    )
    assert github.deletes() == []
