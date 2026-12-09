"""When a lane promotes its staging branch (spec §10.1; plan 0005 D2, D3, D8, W1.1).

``due`` is a pure function of the stored rows, the compare result and the wall clock, so
it is tested with plain values and no sleeping. The engine-level tests below use the
injected wall clock (``wall_clock``) and a fake GitHub; nothing reaches the network.
"""

import json

import pytest

from localci.github import GitHubError
from tests.lane_fakes import (
    BASE_MAIN,
    HOUR,
    MY_CI,
    REPO,
    STAGING,
    STAGING_TIP,
    T0,
    PromoteGitHub,
    WallClock,
    deps_lane,
    make_store,
    merged_row,
    promote_lane,
    promote_pass,
    promotions,
    seed_promotion,
    staged,
)

SIX_HOURS = 6 * HOUR
NOT_AHEAD = f"nothing to promote: {STAGING} is not ahead of the target branch"
INTERVAL = "the last promotion was opened less than {hours} h ago"


def full_lane(**fields) -> dict:
    """A lane as ``repo_lanes`` returns it: every default filled in."""
    from localci.lanes import repo_lanes

    (value,) = repo_lanes({"lanes": [promote_lane(**fields.pop("promote", {})) | fields]})
    return value


def promotion(created, *, state="closed", number=9, lane="deps") -> dict:
    return {
        "id": f"p{number}",
        "repo": REPO,
        "lane": lane,
        "branch": f"promote/dep_test-{number}",
        "number": number,
        "head": "e" * 40,
        "state": state,
        "included": "[]",
        "reason": "",
        "created": created,
        "finished": None if state == "open" else created + 60,
    }


def lane_pr(number, *, kind="routed", state="waiting", lane="deps") -> dict:
    return {
        "repo": REPO,
        "number": number,
        "lane": lane,
        "kind": kind,
        "state": state,
        "head": "1" * 40,
        "base": STAGING,
        "klass": "",
        "reason": "",
        "fix_attempts": 0,
        "request": "",
        "title": "t",
        "author": "a",
        "created": T0,
        "updated": T0,
    }


def due(lane, promotions_=(), rows=(), *, ahead_by=2, now=T0, requested=False):
    from localci.lane_promote import due as due_

    return due_(lane, list(promotions_), list(rows), ahead_by=ahead_by, now=now, requested=requested)


# ---------------------------------------------------------------- the pure function


def test_a_lane_never_promoted_and_ahead_is_due():
    assert due(full_lane()) is None


def test_a_staging_branch_not_ahead_is_not_due():
    assert due(full_lane(), ahead_by=0) == NOT_AHEAD
    # Even when the operator asked for it: there is nothing to promote.
    assert due(full_lane(), ahead_by=0, requested=True) == NOT_AHEAD


def test_the_interval_counts_from_the_last_promotions_creation():
    last = [promotion(T0 - SIX_HOURS + 60)]
    assert due(full_lane(), last, now=T0) == INTERVAL.format(hours=6)  # 5 h 59 min
    assert due(full_lane(), last, now=T0 + 60) is None  # exactly 6 h
    assert due(full_lane(), last, now=T0 + 3600) is None


@pytest.mark.parametrize("state", ["merged", "closed", "failed"])
def test_the_interval_counts_from_the_newest_row_whatever_its_state(state):
    rows = [promotion(T0 - 3 * SIX_HOURS, number=1), promotion(T0 - HOUR, state=state, number=2)]
    assert due(full_lane(), rows) == INTERVAL.format(hours=6)
    assert due(full_lane(), list(reversed(rows))) == INTERVAL.format(hours=6)


def test_an_open_promotion_is_not_due_even_on_request_or_after_the_interval():
    rows = [promotion(T0 - 10 * SIX_HOURS, state="open", number=12)]
    assert due(full_lane(), rows) == "promotion #12 is open"
    assert due(full_lane(), rows, requested=True) == "promotion #12 is open"


def test_another_lanes_promotions_do_not_count():
    rows = [promotion(T0 - HOUR, state="open", number=12, lane="refactor")]
    assert due(full_lane(), rows) is None


def test_a_fixing_base_fix_pr_holds_the_promotion():
    rows = [lane_pr(7, kind="base-fix", state="fixing")]
    assert due(full_lane(), rows=rows) == "waiting for the staging-branch fix #7"
    assert due(full_lane(), rows=rows, requested=True) == "waiting for the staging-branch fix #7"


@pytest.mark.parametrize(
    "row",
    [
        lane_pr(7, kind="base-fix", state="green"),
        lane_pr(7, kind="base-fix", state="red"),
        lane_pr(7, kind="routed", state="fixing"),
        lane_pr(7, kind="base-fix", state="fixing", lane="refactor"),
    ],
    ids=["green-base-fix", "red-base-fix", "fixing-routed", "other-lanes-base-fix"],
)
def test_only_a_fixing_base_fix_pr_of_the_lane_holds_it(row):
    assert due(full_lane(), rows=[row]) is None


def test_promote_now_skips_only_the_interval():
    recent = [promotion(T0 - HOUR)]
    assert due(full_lane(), recent) == INTERVAL.format(hours=6)
    assert due(full_lane(), recent, requested=True) is None


def test_promotion_off_is_never_due():
    lane = full_lane(promote={"enabled": False})
    assert due(lane) == "promotion is off for this lane"
    assert due(lane, requested=True) == "promotion is off for this lane"


def test_a_paused_or_disabled_lane_is_never_due():
    assert due(full_lane(paused=True), requested=True) == "the lane is paused"
    assert due(full_lane(enabled=False), requested=True) == "the lane is off"


def test_the_interval_is_the_lanes_own_at_call_time():
    rows = [promotion(T0 - HOUR - 60)]
    assert due(full_lane(promote={"every_hours": 6}), rows) == INTERVAL.format(hours=6)
    assert due(full_lane(promote={"every_hours": 1}), rows) is None
    assert due(full_lane(promote={"every_hours": 2}), rows) == INTERVAL.format(hours=2)


def test_due_does_not_read_the_clock_itself(monkeypatch):
    import time

    monkeypatch.setattr(time, "time", lambda: pytest.fail("due must use the given now"))
    assert due(full_lane(), [promotion(T0 - SIX_HOURS)], now=T0) is None


# ---------------------------------------------------------------- through the engine


def ahead_store(tmp_path, *, lanes=None):
    store = make_store(tmp_path, lanes=[promote_lane()] if lanes is None else lanes)
    merged_row(store, 1, updated=T0 - 2 * HOUR)
    return store


def snapshot_creations(github) -> list:
    return [r for r in github.writes() if r[0] == "POST" and r[1] == "repos/o/r/git/refs"]


def test_the_engine_promotes_a_lane_that_is_due(tmp_path):
    store = ahead_store(tmp_path)
    github = PromoteGitHub()
    promote_pass(store, github, WallClock())
    assert len(snapshot_creations(github)) == 1
    assert len(promotions(store, "open")) == 1


def test_the_engine_waits_for_the_interval_on_the_injected_clock(tmp_path):
    store = ahead_store(tmp_path)
    seed_promotion(store, created=T0 - SIX_HOURS + 60, state="closed")
    github = PromoteGitHub()
    clock = WallClock(T0)
    promote_pass(store, github, clock)
    assert github.writes() == []
    clock.advance(60)
    promote_pass(store, github, clock)
    assert len(snapshot_creations(github)) == 1


def test_a_changed_interval_applies_at_the_next_pass(tmp_path):
    store = ahead_store(tmp_path)
    seed_promotion(store, created=T0 - HOUR - 60, state="closed")
    github = PromoteGitHub()
    promote_pass(store, github, WallClock())
    assert github.writes() == []
    config = json.loads(store.repo(REPO)["config"])
    config["lanes"][0]["promote"]["every_hours"] = 1
    store.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps(config), REPO))
    promote_pass(store, github, WallClock())
    assert len(snapshot_creations(github)) == 1


@pytest.mark.parametrize(
    "lane",
    [deps_lane(), promote_lane() | {"paused": True}, promote_lane() | {"enabled": False}],
    ids=["promotion-off", "paused", "disabled"],
)
def test_a_lane_that_may_not_promote_never_writes(tmp_path, lane):
    store = ahead_store(tmp_path, lanes=[lane])
    store.request_lane_promotion(REPO, "deps")
    github = PromoteGitHub()
    promote_pass(store, github, WallClock())
    assert github.writes() == []
    assert promotions(store) == []


def test_promote_now_skips_the_interval_and_is_consumed(tmp_path):
    store = ahead_store(tmp_path)
    seed_promotion(store, created=T0 - HOUR, state="closed")
    store.request_lane_promotion(REPO, "deps")
    assert store.lane_promotion_requests(REPO) == {"deps"}
    github = PromoteGitHub()
    promote_pass(store, github, WallClock())
    assert len(snapshot_creations(github)) == 1
    assert store.lane_promotion_requests(REPO) == set()


def test_promote_now_with_nothing_to_promote_is_consumed_without_a_write(tmp_path):
    store = ahead_store(tmp_path)
    store.request_lane_promotion(REPO, "deps")
    github = PromoteGitHub(ahead=0)
    promote_pass(store, github, WallClock())
    assert github.writes() == []
    assert store.lane_promotion_requests(REPO) == set()


def test_promote_now_survives_a_failed_compare(tmp_path):
    store = ahead_store(tmp_path)
    seed_promotion(store, created=T0 - HOUR, state="closed")
    store.request_lane_promotion(REPO, "deps")
    github = PromoteGitHub()
    github.fail("GET", "compare/", GitHubError(502, "GET", "repos/o/r/compare/main...dep_test"))
    promote_pass(store, github, WallClock())
    assert github.writes() == []
    assert store.lane_promotion_requests(REPO) == {"deps"}
    # The next pass acts on it.
    promote_pass(store, github, WallClock(T0 + 60))
    assert len(snapshot_creations(github)) == 1
    assert store.lane_promotion_requests(REPO) == set()


def test_promote_now_waits_while_a_promotion_is_open(tmp_path):
    store = ahead_store(tmp_path)
    seed_promotion(store, created=T0 - HOUR, state="open", number=12, branch="promote/dep_test-x")
    store.request_lane_promotion(REPO, "deps")
    github = PromoteGitHub()
    github.branches[REPO]["promote/dep_test-x"] = "e" * 40
    github.prs[REPO].append(
        staged(
            12,
            login=MY_CI,
            typename="User",
            baseRefName="main",
            headRefName="promote/dep_test-x",
            sha="e" * 40,
        )
    )
    store.upsert_lane_pr(REPO, 12, lane="deps", kind="promotion", state="waiting", head="e" * 40, base="main")
    promote_pass(store, github, WallClock())
    assert github.writes() == []
    assert store.lane_promotion_requests(REPO) == {"deps"}


def test_a_request_is_per_lane_and_per_repository(tmp_path):
    store = ahead_store(tmp_path)
    store.request_lane_promotion(REPO, "deps")
    store.request_lane_promotion(REPO, "refactor")
    store.request_lane_promotion("o/other", "deps")
    assert store.lane_promotion_requests(REPO) == {"deps", "refactor"}
    assert store.lane_promotion_requests("o/other") == {"deps"}
    assert store.lane_promotion_requests("o/none") == set()


# ---------------------------------------------------------------- sync by pull request (spec §10.5)


@pytest.mark.parametrize("state", ["waiting", "green", "red", "parked"])
def test_an_open_sync_pull_request_blocks_the_promotion(state):
    row = lane_pr(7, kind="sync", state=state)
    assert due(full_lane(), rows=[row]) == "sync pull request #7 is open"
    assert due(full_lane(), rows=[row], requested=True) == "sync pull request #7 is open"


@pytest.mark.parametrize(
    "row",
    [
        lane_pr(7, kind="sync", state="merged"),
        lane_pr(7, kind="sync", state="released"),
        lane_pr(7, kind="sync", lane="refactor"),
    ],
    ids=["merged", "released", "other-lane"],
)
def test_a_finished_or_other_lanes_sync_does_not_block(row):
    assert due(full_lane(), rows=[row]) is None


def test_promote_now_with_the_staging_branch_behind_opens_a_sync_first(tmp_path):
    from tests.lane_sync_fakes import DIRECT, SyncGitHub

    store = ahead_store(tmp_path)
    store.request_lane_promotion(REPO, "deps")
    github = SyncGitHub()
    github.behind[STAGING] = 1  # someone pushed to the target directly
    github.refuse_direct_merge(422)
    clock = WallClock()
    promote_pass(store, github, clock)
    writes = github.writes()
    assert writes[0] == DIRECT
    assert [r[:2] for r in writes[1:]] == [
        ("POST", "repos/o/r/git/refs"),
        ("POST", "repos/o/r/merges"),
        ("POST", "repos/o/r/pulls"),
    ]
    assert writes[1][2] == {"ref": "refs/heads/lane-sync/dep_test-20261207-1201", "sha": STAGING_TIP}
    assert writes[2][2] == {"base": "lane-sync/dep_test-20261207-1201", "head": BASE_MAIN}
    assert writes[3][2]["base"] == STAGING
    assert promotions(store) == []
    assert store.lane_promotion_requests(REPO) == {"deps"}
    (sync,) = github.sync_prs()
    # Open: the request waits, nothing more is sent.
    github.requests.clear()
    clock.advance(60)
    promote_pass(store, github, clock)
    assert github.writes() == []
    assert promotions(store) == []
    # Merged: the promotion opens and consumes the request.
    github.close_sync(sync["number"], merged=True)
    clock.advance(60)
    promote_pass(store, github, clock)
    assert len(promotions(store, "open")) == 1
    assert store.lane_promotion_requests(REPO) == set()


def test_promote_now_with_the_staging_branch_behind_merges_it_level_directly_when_allowed(tmp_path):
    from tests.lane_sync_fakes import DIRECT, SyncGitHub

    store = ahead_store(tmp_path)
    store.request_lane_promotion(REPO, "deps")
    github = SyncGitHub()
    github.behind[STAGING] = 1
    clock = WallClock()
    promote_pass(store, github, clock)
    assert github.writes() == [DIRECT]
    assert github.sync_prs() == [] and promotions(store) == []
    github.ahead[STAGING] = 2  # the fake's merge zeroes it; the staging branch is still ahead
    clock.advance(60)
    promote_pass(store, github, clock)
    assert len(promotions(store, "open")) == 1
    assert github.writes().count(DIRECT) == 1
    assert store.lane_promotion_requests(REPO) == set()


def test_a_due_promotion_without_a_request_does_not_sync_first(tmp_path):
    """Bringing the staging branch level is for after a promotion and for promote-now; an
    ordinary due promotion opens as before."""
    from tests.lane_sync_fakes import SyncGitHub

    store = ahead_store(tmp_path)
    github = SyncGitHub()
    github.behind[STAGING] = 1
    promote_pass(store, github, WallClock())
    assert [r[:2] for r in github.writes()] == [("POST", "repos/o/r/git/refs"), ("POST", "repos/o/r/pulls")]
    assert github.writes()[0][2]["ref"].startswith("refs/heads/promote/")


# ---------------------------------------------------------------- merge history alone is nothing to promote

HISTORY_ONLY = f"nothing to promote: {STAGING} differs from the target branch only by merge history"


def test_a_staging_branch_ahead_only_by_merge_history_is_not_due():
    from localci.lane_promote import due as due_

    assert due_(full_lane(), [], [], ahead_by=2, now=T0, changed=False) == HISTORY_ONLY
    assert due_(full_lane(), [], [], ahead_by=2, now=T0, requested=True, changed=False) == HISTORY_ONLY
    assert due_(full_lane(), [], [], ahead_by=2, now=T0, changed=True) is None


def test_promote_now_on_merge_history_alone_answers_nothing_to_promote(tmp_path):
    store = ahead_store(tmp_path)
    store.request_lane_promotion(REPO, "deps")
    github = PromoteGitHub()
    github.history_only.add(STAGING)
    promote_pass(store, github, WallClock())
    assert github.writes() == []
    assert store.lane_promotion_requests(REPO) == set()
    from tests.lane_fakes import lane_result

    assert lane_result(store)["next_promotion"] is None
