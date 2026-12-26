"""The ``track`` step (spec §4, §7.1; plan 0002 D2–D6, W1.2).

Each routed pull request of an active lane gets a state and a reason from the shared
gate. Most tests run a pass with the merge step stubbed out (``track_pass``) so the state
``track`` sets stays visible; the merge tests are in ``tests/test_lane_merge.py``.
"""

import json

import pytest

from localci.github import GitHubError
from tests.lane_fakes import (
    REFACTOR_STAGING,
    REPO,
    STAGING,
    STAGING_TIP,
    LaneGitHub,
    check,
    deps_lane,
    head,
    lane_result,
    make_store,
    node,
    refactor_lane,
    refactor_pr,
    repository,
    rows,
    run_pass,
    seed,
    staged,
    state,
    status,
    track_pass,
)

IGNORE = {"green": {"ignore_checks": ["mergecraft review", "mergecraft-approval"]}}
UNKNOWN = "GitHub has not worked out whether it can merge yet (UNKNOWN); retrying next interval"
OVER_100 = "more than 100 checks on the head; cannot confirm them all"
# What plan 0003's diagnoser adds to a red pull request it can do nothing about here.
NO_FIX = "; no automatic fix: fixing is off for this lane"
PENDING_NOTE = "; diagnosis waits for pending checks and GitHub's mergeability"


def tracked(tmp_path, pr, *, lanes=None, repo=None):
    store = make_store(tmp_path, lanes=lanes or [deps_lane()])
    seed(store, pr["number"])
    github = LaneGitHub([pr], repo=repo)
    track_pass(store, github)
    return store, github


# ---------------------------------------------------------------- one pass per gate outcome


@pytest.mark.parametrize(
    ("pr", "lane_fields", "expected"),
    [
        (staged(1), {}, ("green", "ready to merge")),
        (
            staged(1, checks=[check(), check("mergecraft review", "FAILURE")]),
            IGNORE,
            ("green", "ready to merge"),
        ),
        (
            staged(1, checks=[check(), check("lint", None, "IN_PROGRESS")]),
            {},
            ("waiting", "checks pending or failing: lint pending"),
        ),
        (
            staged(1, checks=[check(), check("lint", "FAILURE")]),
            {},
            ("red", f"checks failing: lint failure{NO_FIX}"),
        ),
        # Only the failing checks are named; a pending one does not make it waiting.
        (
            staged(1, checks=[check(), check("lint", "FAILURE"), check("e2e", None, "QUEUED")]),
            {},
            # Red by the gate; the diagnoser (plan 0003) waits for the pending check.
            ("waiting", f"checks failing: lint failure{PENDING_NOTE}"),
        ),
        (
            staged(1, checks=[check(), check("lint", "FAILURE"), check("e2e", "TIMED_OUT")]),
            {},
            ("red", f"checks failing: e2e timed_out, lint failure{NO_FIX}"),
        ),
        (
            staged(1, checks=[check(), status("deploy", "ERROR")]),
            {},
            ("red", f"checks failing: deploy error{NO_FIX}"),
        ),
        # An ignored failure is not a failure; what is left is pending.
        (
            staged(1, checks=[check(), check("mergecraft review", "FAILURE"), check("lint", None, "QUEUED")]),
            IGNORE,
            ("waiting", "checks pending or failing: lint pending"),
        ),
        (
            staged(1, checks=[check("mergecraft review", "FAILURE")]),
            IGNORE,
            ("waiting", "no check has passed yet"),
        ),
        (staged(1, checks=[]), {}, ("waiting", "no check has passed yet")),
        (staged(1, mergeable="UNKNOWN"), {}, ("waiting", UNKNOWN)),
        (staged(1, mergeable="CONFLICTING"), {}, ("red", f"GitHub reports it CONFLICTING{NO_FIX}")),
        (staged(1, isDraft=True), {}, ("waiting", "draft")),
        # A draft is never red, whatever its checks say.
        (staged(1, isDraft=True, checks=[check("lint", "FAILURE")]), {}, ("waiting", "draft")),
        (staged(1, checks=[check()] * 100, total=101), {}, ("waiting", OVER_100)),
        # An incomplete list is not red either: the failure might be one of 100 listed.
        (staged(1, checks=[check("lint", "FAILURE")] * 100, total=101), {}, ("waiting", OVER_100)),
        (staged(1, headRefOid="c" * 40), {}, ("waiting", "no head commit")),
    ],
    ids=[
        "green",
        "green-ignoring-a-failure",
        "pending",
        "failing",
        "failing-and-pending",
        "two-failing",
        "status-error",
        "ignored-failure-and-pending",
        "everything-ignored",
        "no-checks",
        "unknown",
        "conflicting",
        "draft",
        "draft-failing",
        "over-100-checks",
        "over-100-checks-failing",
        "checks-of-another-commit",
    ],
)
def test_state_and_reason_after_one_pass(tmp_path, pr, lane_fields, expected):
    store, github = tracked(tmp_path, pr, lanes=[deps_lane(**lane_fields)])
    assert state(store, 1) == expected
    assert github.writes() == []
    assert lane_result(store)["counts"] == {expected[0]: 1}


def test_track_records_the_head_and_base_it_decided_for(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, sha="c" * 40)
    github = LaneGitHub([staged(1)])
    track_pass(store, github)
    row = rows(store)[1]
    assert (row["state"], row["head"], row["base"]) == ("green", head(1), STAGING)


def test_a_red_pr_stays_red_and_untouched_in_this_plan(tmp_path):
    store, github = tracked(tmp_path, staged(1, checks=[check(), check("lint", "FAILURE")]))
    track_pass(store, github)
    assert state(store, 1) == ("red", f"checks failing: lint failure{NO_FIX}")
    assert github.writes() == []
    assert rows(store)[1]["fix_attempts"] == 0


def test_a_merge_method_the_repository_refuses_is_a_lane_error_on_every_pr(tmp_path):
    """D6: not a per-PR surprise. Both a would-be-green and a would-be-red PR show it."""
    store = make_store(tmp_path, lanes=[deps_lane(merge={"method": "rebase"})])
    seed(store, 1)
    seed(store, 2)
    github = LaneGitHub([staged(1), staged(2, checks=[check(), check("lint", "FAILURE")])])
    run_pass(store, github)
    message = "the repository does not allow rebase merges"
    assert state(store, 1) == ("waiting", message)
    assert state(store, 2) == ("waiting", message)
    assert lane_result(store)["error"] == message
    assert github.merges() == []


def test_a_lane_whose_method_is_allowed_has_no_lane_error(tmp_path):
    store, _ = tracked(tmp_path, staged(1))
    assert lane_result(store)["error"] == ""


# ---------------------------------------------------------------- pull requests no longer open


def test_a_closed_pr_is_released(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 5)
    github = LaneGitHub([staged(5)])
    github.close(5)
    track_pass(store, github)
    assert state(store, 5) == ("released", "closed")
    assert ("GET", "repos/o/r/pulls/5", None) in github.requests
    assert github.writes() == []


def test_a_pr_someone_merged_into_the_staging_branch_is_recorded_merged(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 5)
    github = LaneGitHub([staged(5)])
    github.close(5, merged=True)
    track_pass(store, github)
    assert state(store, 5) == ("merged", "merged into dep_test")
    assert github.writes() == []


@pytest.mark.parametrize("status_code", [502, 404, 403])
def test_a_failed_read_of_a_pr_no_longer_open_changes_nothing(tmp_path, status_code):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 5, state="green", reason="ready to merge")
    github = LaneGitHub([])
    original = github.request

    async def request(method, path, **kwargs):
        if method == "GET" and path == "repos/o/r/pulls/5":
            github.requests.append((method, path, None))
            raise GitHubError(status_code, method, path)
        return await original(method, path, **kwargs)

    github.request = request
    run_pass(store, github)
    assert state(store, 5) == ("green", "ready to merge")
    assert github.writes() == []


@pytest.mark.parametrize("final", ["merged", "released"])
def test_finished_rows_are_not_read_again(tmp_path, final):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 5, state=final, reason="done")
    github = LaneGitHub([])
    run_pass(store, github)
    assert ("GET", "repos/o/r/pulls/5", None) not in github.requests
    assert state(store, 5) == (final, "done")


def test_a_released_pr_that_is_still_open_stays_released(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="released", reason="no longer matches the lane")
    github = LaneGitHub([staged(1)])
    run_pass(store, github)
    assert state(store, 1) == ("released", "no longer matches the lane")
    assert github.writes() == []


def test_a_pr_whose_base_someone_changed_is_released(tmp_path):
    """Characterisation: plan 0001's route step releases it; track must not undo that."""
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1)
    github = LaneGitHub([staged(1, baseRefName="main")])
    run_pass(store, github)
    assert state(store, 1) == ("released", "base changed to main")
    assert github.writes() == []


# ---------------------------------------------------------------- heads (spec §4, D5)


def add_attempt(store, number, head_after, *, repo=REPO):
    store.execute(
        """INSERT INTO lane_attempts(id,repo,number,lane,kind,head_before,head_after,outcome,started)
        VALUES(?,?,?,?,?,?,?,?,?)""",
        (f"att-{number}-{head_after[:4]}", repo, number, "deps", "fix", "c" * 40, head_after, "pushed", 1.0),
    )


PENDING = [check(), check("lint", None, "IN_PROGRESS")]


def test_a_new_head_pushed_by_someone_else_resets_attempts_and_unparks(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="parked", sha="c" * 40, reason="fix budget spent", fix_attempts=3)
    github = LaneGitHub([staged(1, checks=PENDING)])
    track_pass(store, github)
    row = rows(store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"], row["head"]) == (
        "waiting",
        "checks pending or failing: lint pending",
        0,
        head(1),
    )


def test_a_new_head_resets_the_attempts_of_a_red_pr_too(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="red", sha="c" * 40, reason="checks failing: lint failure", fix_attempts=2)
    github = LaneGitHub([staged(1)])
    track_pass(store, github)
    assert (rows(store)[1]["state"], rows(store)[1]["fix_attempts"]) == ("green", 0)


def test_a_new_head_made_by_a_lane_attempt_keeps_attempts_and_stays_parked(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="parked", sha="c" * 40, reason="fix budget spent", fix_attempts=3)
    add_attempt(store, 1, head(1))
    github = LaneGitHub([staged(1, checks=PENDING)])
    track_pass(store, github)
    row = rows(store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"]) == ("parked", "fix budget spent", 3)


def test_a_new_head_made_by_a_lane_attempt_keeps_the_attempt_count(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="red", sha="c" * 40, reason="checks failing: lint failure", fix_attempts=2)
    add_attempt(store, 1, head(1))
    github = LaneGitHub([staged(1)])
    track_pass(store, github)
    assert (rows(store)[1]["state"], rows(store)[1]["fix_attempts"]) == ("green", 2)


def test_an_attempt_on_another_repository_does_not_count_as_the_lanes_own_head(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="parked", sha="c" * 40, reason="fix budget spent", fix_attempts=3)
    add_attempt(store, 1, head(1), repo="o/elsewhere")
    github = LaneGitHub([staged(1, checks=PENDING)])
    track_pass(store, github)
    assert (rows(store)[1]["state"], rows(store)[1]["fix_attempts"]) == ("waiting", 0)


def test_a_parked_pr_with_the_same_head_stays_parked(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="parked", reason="fix budget spent", fix_attempts=3)
    github = LaneGitHub([staged(1)])
    run_pass(store, github)
    row = rows(store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"]) == ("parked", "fix budget spent", 3)
    assert github.merges() == []


# ---------------------------------------------------------------- what a pass reads from


def test_a_pr_routed_in_this_pass_is_tracked_from_the_next_pass(tmp_path):
    """Its candidate read predates the retarget: GitHub recomputes mergeability and the
    checks for the new base. It stays ``waiting`` (not released for its old base, not
    merged) until the next pass reads it again."""
    store = make_store(tmp_path, lanes=[deps_lane()])
    pr = node(1, headRefOid=head(1))
    pr["commits"] = staged(1)["commits"]
    github = LaneGitHub([pr])
    run_pass(store, github)
    assert github.writes() == [("PATCH", "repos/o/r/pulls/1", {"base": STAGING})]
    assert rows(store)[1]["state"] == "waiting"
    github.requests.clear()
    track_pass(store, github)
    assert state(store, 1) == ("green", "ready to merge")


def test_a_paused_lane_beside_an_active_one_is_not_tracked(tmp_path):
    """The paused lane's rows keep their state and reason, and its closed pull request is
    not read; the active lane in the same repository is tracked."""
    store = make_store(tmp_path, lanes=[deps_lane(paused=True), refactor_lane()])
    seed(store, 1, reason="")
    seed(store, 2, state="green", reason="ready to merge")
    seed(store, 3, lane_id="refactor", base=REFACTOR_STAGING)
    github = LaneGitHub(
        [staged(1, checks=[check("lint", "FAILURE")]), staged(2), refactor_pr(3)], repo=repository()
    )
    github.close(2)
    track_pass(store, github)
    assert state(store, 1) == ("waiting", "")
    assert state(store, 2) == ("green", "ready to merge")
    assert state(store, 3) == ("green", "ready to merge")
    assert ("GET", "repos/o/r/pulls/2", None) not in github.requests


def test_an_incomplete_candidate_read_changes_nothing(tmp_path):
    """Never a partial list: the read is refused, so no row moves and nothing is sent."""
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="green", reason="ready to merge")
    seed(store, 2)
    github = LaneGitHub([staged(1), staged(2)])
    github.failing[REPO] = RuntimeError("More than 1000 open pull requests; refusing a partial list")
    run_pass(store, github)
    assert state(store, 1) == ("green", "ready to merge")
    assert state(store, 2) == ("waiting", "")
    assert github.requests == []
    assert store.lane_results()[REPO]["error"] == (
        "Could not check pull requests: More than 1000 open pull requests; refusing a partial list"
    )


def test_a_lane_with_nothing_routed_sends_no_request_beyond_the_read(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    github = LaneGitHub([node(1, login="someone", typename="User")])
    run_pass(store, github)
    assert github.requests == []


# ---------------------------------------------------------------- my-ci's own run (D3)


def local_store(tmp_path, **config):
    return make_store(tmp_path, lanes=[deps_lane()], enabled=True, watch_only=False, **config)


def add_run(store, number=1, *, sha=None, base=STAGING_TIP, state_="success", steps=None):
    pr = {
        "number": number,
        "title": f"Bump thing {number}",
        "state": "open",
        "draft": False,
        "head": {
            "sha": sha or head(number),
            "ref": f"dependabot/pip/thing-{number}",
            "repo": {"full_name": REPO},
        },
        "base": {"sha": base, "ref": STAGING, "repo": {"full_name": REPO}},
        "user": {"login": "dependabot[bot]"},
    }
    rid = store.enqueue(REPO, pr, {})
    store.execute(
        "UPDATE runs SET state=?,steps=? WHERE id=?",
        (state_, json.dumps(steps or [{"name": "CI", "state": "success"}]), rid),
    )


LOCALLY_GREEN = [check(), status()]


def test_a_repository_run_here_needs_a_my_ci_result_on_the_head(tmp_path):
    store = local_store(tmp_path)
    seed(store, 1)
    github = LaneGitHub([staged(1)])
    track_pass(store, github)
    assert state(store, 1) == ("waiting", "no my-ci result on head 1111111 yet")


def test_a_repository_run_here_needs_its_own_run(tmp_path):
    store = local_store(tmp_path)
    seed(store, 1)
    github = LaneGitHub([staged(1, checks=LOCALLY_GREEN)])
    track_pass(store, github)
    assert state(store, 1) == ("waiting", "my-ci has not run this pull request yet")


def test_my_cis_run_must_be_of_the_staging_branchs_current_tip(tmp_path):
    """The base is the staging branch's tip as GitHub reports it now, not the PR's
    ``baseRefOid`` from the candidate read."""
    store = local_store(tmp_path)
    seed(store, 1)
    add_run(store, base="b" * 40)  # The candidate's baseRefOid: an older staging tip.
    github = LaneGitHub([staged(1, checks=LOCALLY_GREEN, baseRefOid="b" * 40)])
    track_pass(store, github)
    assert state(store, 1) == ("waiting", "my-ci has not finished a run of head 1111111 on base eeeeeee yet")
    assert ("GET", "repos/o/r/git/ref/heads/dep_test", None) in github.requests


def test_a_passing_run_of_the_head_on_the_staging_tip_makes_it_green(tmp_path):
    store = local_store(tmp_path)
    seed(store, 1)
    add_run(store)
    github = LaneGitHub([staged(1, checks=LOCALLY_GREEN)])
    track_pass(store, github)
    assert state(store, 1) == ("green", "ready to merge")


def test_my_cis_review_threshold_applies_to_lanes(tmp_path):
    store = local_store(tmp_path, review=True, review_failure_threshold="minor")
    seed(store, 1)
    add_run(
        store,
        steps=[
            {"name": "CI", "state": "success"},
            {"name": "mergeCraft", "state": "success", "review_failure_threshold": "major"},
        ],
    )
    github = LaneGitHub([staged(1, checks=LOCALLY_GREEN)])
    track_pass(store, github)
    assert state(store, 1) == (
        "waiting",
        "mergeCraft review ran with the major threshold; the repository now fails at minor",
    )


def test_a_watched_only_repository_needs_no_my_ci_result(tmp_path):
    store, github = tracked(tmp_path, staged(1, checks=[check()]))
    assert state(store, 1) == ("green", "ready to merge")
    assert store.rows("SELECT id FROM runs") == []


# ---------------------------------------------------------------- WV follow-up M1: ``fixing`` rows

FIXING = "fix attempt running"


def open_attempt(store, number, *, kind="fix", started=None, finished=None, head_after=""):
    """An attempt row as the fix stage writes it (spec §3): open while ``finished`` is NULL."""
    import time

    store.execute(
        """INSERT INTO lane_attempts(id,repo,number,lane,kind,head_before,head_after,outcome,started,finished)
        VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (
            f"open-{number}-{kind}-{started}",
            REPO,
            number,
            "deps",
            kind,
            head(number),
            head_after,
            "running" if finished is None else "pushed",
            time.time() if started is None else started,
            finished,
        ),
    )


def engine_pass(store, github, *, before=None):
    """One full pass with an engine created first, so attempts ``before`` adds after it
    count as this worker's own."""
    import asyncio

    from tests.lane_fakes import make_engine

    engine = make_engine(store, github)
    if before:
        before()
    asyncio.run(engine.run_once())


@pytest.mark.parametrize(
    "checks", [[check()], [check(), check("lint", "FAILURE")]], ids=["would-be-green", "would-be-red"]
)
def test_a_fixing_pr_with_an_attempt_in_flight_keeps_its_state_and_is_never_merged(tmp_path, checks):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="fixing", reason=FIXING, fix_attempts=1)
    github = LaneGitHub([staged(1, checks=checks)])
    engine_pass(store, github, before=lambda: open_attempt(store, 1))
    row = rows(store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"], row["head"]) == ("fixing", FIXING, 1, head(1))
    assert github.writes() == []


def test_a_fixing_pr_with_an_attempt_in_flight_is_not_released_when_it_closes(tmp_path):
    """The attempt ends first (its push re-reads the pull request, spec §9.4); the pass
    after it records the close."""
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="fixing", reason=FIXING)
    github = LaneGitHub([staged(1)])
    github.close(1)
    engine_pass(store, github, before=lambda: open_attempt(store, 1))
    assert state(store, 1) == ("fixing", FIXING)
    assert ("GET", "repos/o/r/pulls/1", None) not in github.requests


@pytest.mark.parametrize(
    "attempt",
    [
        {"finished": 1.0},  # ended
        {"started": 1.0},  # left open by a worker that stopped long ago
    ],
    ids=["finished", "stale"],
)
def test_a_fixing_pr_with_no_attempt_in_flight_is_judged_again(tmp_path, attempt):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="fixing", reason=FIXING)
    github = LaneGitHub([staged(1)])
    engine_pass(store, github, before=lambda: open_attempt(store, 1, **attempt))
    if "finished" in attempt:
        # A recorded push without a resulting head is ambiguous.
        assert state(store, 1) == ("waiting", "could not verify agent provenance and human approval")
        assert not github.merges()
    else:
        assert state(store, 1) == ("merged", "merged into dep_test")


def test_an_attempt_left_open_by_an_earlier_worker_is_not_in_flight(tmp_path):
    """Opened a minute ago, but before this worker's lane engine started: a restarted
    worker runs no attempt it did not start, so the row is not stranded."""
    import time

    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="fixing", reason=FIXING)
    open_attempt(store, 1, started=time.time() - 60)
    github = LaneGitHub([staged(1, checks=[check(), check("lint", "FAILURE")])])
    engine_pass(store, github)
    assert state(store, 1) == ("red", f"checks failing: lint failure{NO_FIX}")


def test_an_attempt_on_another_pr_does_not_hold_a_fixing_row(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="fixing", reason=FIXING)
    github = LaneGitHub([staged(1, checks=[check(), check("lint", "FAILURE")])])
    engine_pass(store, github, before=lambda: open_attempt(store, 2))
    assert state(store, 1) == ("red", f"checks failing: lint failure{NO_FIX}")


@pytest.mark.parametrize("kind", ["fix", "update", "base-fix"])
def test_a_head_my_ci_made_neither_resets_attempts_nor_unparks(tmp_path, kind):
    """Any attempt kind that records the new head in ``head_after`` (a branch update too)."""
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="parked", sha="c" * 40, reason="fix budget spent", fix_attempts=2)
    open_attempt(store, 1, kind=kind, started=1.0, finished=2.0, head_after=head(1))
    github = LaneGitHub([staged(1)])
    track_pass(store, github)
    row = rows(store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"], row["head"]) == (
        "parked",
        "fix budget spent",
        2,
        head(1),
    )


# ------------------------------------------------- operator requests (spec §5 step 2)
#
# The dashboard's retry and release routes only set ``lane_prs.request``; the worker applies
# the request at the start of the lane's next pass, before routing and tracking.


def request(store, number, value):
    store.execute("UPDATE lane_prs SET request=? WHERE repo=? AND number=?", (value, REPO, number))


def test_a_retry_request_clears_the_attempts_and_takes_the_pr_out_of_parked(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="parked", reason="fix budget spent", fix_attempts=3)
    request(store, 1, "retry")
    github = LaneGitHub([staged(1, checks=PENDING)])
    track_pass(store, github)
    row = rows(store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"], row["request"]) == (
        "waiting",
        "checks pending or failing: lint pending",
        0,
        "",
    )
    assert github.writes() == []


def test_a_retried_pr_is_judged_in_the_same_pass(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="parked", reason="fix budget spent", fix_attempts=3)
    request(store, 1, "retry")
    track_pass(store, LaneGitHub([staged(1)]))
    row = rows(store)[1]
    assert (row["state"], row["reason"], row["fix_attempts"], row["request"]) == (
        "green",
        "ready to merge",
        0,
        "",
    )


def test_a_release_request_releases_the_pr_and_leaves_it_on_the_staging_branch(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="green", reason="ready to merge")
    request(store, 1, "release")
    github = LaneGitHub([staged(1)])
    run_pass(store, github)
    row = rows(store)[1]
    assert (row["state"], row["reason"], row["request"], row["base"]) == (
        "released",
        "released by the operator",
        "",
        STAGING,
    )
    # Not merged, not retargeted back, nothing sent: the PR simply stops being tracked.
    assert github.writes() == []
    run_pass(store, github)
    assert state(store, 1) == ("released", "released by the operator")
    assert github.writes() == []


def test_requests_on_a_paused_lane_wait_until_it_is_resumed(tmp_path):
    store = make_store(tmp_path, lanes=[deps_lane(paused=True), refactor_lane()])
    seed(store, 1, state="parked", reason="fix budget spent", fix_attempts=3)
    seed(store, 2)
    request(store, 1, "retry")
    request(store, 2, "release")
    track_pass(store, LaneGitHub([staged(1, checks=PENDING), staged(2)], repo=repository()))
    found = rows(store)
    assert (found[1]["state"], found[1]["fix_attempts"], found[1]["request"]) == ("parked", 3, "retry")
    assert (found[2]["state"], found[2]["request"]) == ("waiting", "release")


# ------------------------------------- a removed lane releases its pull requests (F7)
# The rules editor says a removed lane's routed pull requests "are released at the
# worker's next pass". That holds when no enabled lane is left in the repository too.


def set_lanes(store, lanes):
    saved = json.loads(store.repo(REPO)["config"])
    store.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps({**saved, "lanes": lanes}), REPO))


@pytest.mark.parametrize(
    "remaining",
    [[], [refactor_lane(enabled=False)], [refactor_lane(paused=True)], [refactor_lane()]],
    ids=["no-lane-left", "only-an-off-lane-left", "only-a-paused-lane-left", "an-active-lane-left"],
)
def test_removing_a_lane_releases_its_prs_at_the_next_pass(tmp_path, remaining):
    store = make_store(tmp_path, lanes=[deps_lane(), *remaining])
    seed(store, 1, state="waiting")
    seed(store, 2, state="parked", reason="fix budget spent", fix_attempts=3)
    seed(store, 3, state="green", reason="ready to merge")
    seed(store, 4, state="merged", reason="merged into dep_test")
    if remaining:
        seed(store, 5, lane_id="refactor", state="waiting", base=REFACTOR_STAGING)
    set_lanes(store, remaining)
    github = LaneGitHub([staged(1), staged(2), staged(3), refactor_pr(5)])
    track_pass(store, github)
    for number in (1, 2, 3):
        assert state(store, number) == ("released", "its lane was removed"), number
    # A finished row stays as it is, and the remaining lane's row is not touched.
    assert state(store, 4) == ("merged", "merged into dep_test")
    if remaining:
        assert state(store, 5)[0] != "released"
    # Nothing is sent to GitHub: the pull requests stay on their staging branch.
    assert github.writes() == []
    track_pass(store, github)
    assert state(store, 1) == ("released", "its lane was removed")


def test_an_unreadable_lane_list_releases_nothing(tmp_path):
    """Fail closed: lanes that cannot be read are not lanes that were removed."""
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, state="waiting")
    set_lanes(store, [deps_lane(), {"id": "Not A Valid Id"}])
    run_pass(store, LaneGitHub([staged(1)]))
    assert state(store, 1)[0] == "waiting"
