"""The ``act`` step: classify each red routed pull request and apply at most one remedy that
needs no agent (spec §8.1, §8.2; plan 0003 D2–D5, D7, W1.2).

The fake (``tests/lane_fakes.RemedyGitHub``) records every request; ``writes()`` is the
list of mutations. The two lane-only reads (``branch_checks``, ``check_runs``) are recorded
in their own lists. Tests that need "the next pass of the same worker" reuse one engine;
tests of a restart make a new one (spec: an attempt left open by an earlier worker is not
in flight).
"""

import asyncio
import json
import time
from unittest.mock import AsyncMock, Mock

import pytest

from localci.github import GitHub, GitHubError
from tests.lane_fakes import (
    MERGE_SHA,
    REFACTOR_STAGING,
    REPO,
    STAGING,
    STAGING_TIP,
    RemedyGitHub,
    check,
    deps_lane,
    head,
    lane_result,
    make_engine,
    make_store,
    new_head,
    refactor_lane,
    refactor_pr,
    repository,
    review,
    reviews,
    rows,
    seed,
    staged,
    state,
    status,
)

OLD_TIP = "b" * 40
NO_FIX = "no automatic fix: fixing is off for this lane"
PENDING_NOTE = "diagnosis waits for pending checks and GitHub's mergeability"
RERUN_77 = "re-running failed jobs (workflow run 77)"
UPDATING = "updating the branch from dep_test"
RERUN_PATH = "repos/o/r/actions/runs/{}/rerun-failed-jobs"
UPDATE_PATH = "repos/o/r/pulls/{}/update-branch"


def rerun(run_id):
    return ("POST", RERUN_PATH.format(run_id), None)


def update(number, sha):
    return ("PUT", UPDATE_PATH.format(number), {"expected_head_sha": sha})


def merge_puts(github):
    return [r for r in github.requests if r[0] == "PUT" and r[1].endswith("/merge")]


def attempts(store, number=None):
    query = "SELECT * FROM lane_attempts WHERE repo=?"
    args: tuple = (REPO,)
    if number is not None:
        query += " AND number=?"
        args += (number,)
    return store.rows(query + " ORDER BY started, rowid", args)


def flaky_pr(number=1, *, conclusion="CANCELLED", **fields):
    return staged(number, checks=[check(), check("e2e", conclusion)], **fields)


def red_pr(number=1, name="lint", **fields):
    return staged(number, checks=[check(), check(name, "FAILURE")], **fields)


def setup(tmp_path, prs, *, lanes=None, runs=None, **github_fields):
    """A store with the lane's rows for ``prs`` (``waiting``: ``track`` judges them) and the fake."""
    store = make_store(tmp_path, lanes=lanes or [deps_lane()])
    for pr in prs:
        seed(store, pr["number"], sha=pr["headRefOid"])
    github = RemedyGitHub(prs, **github_fields)
    for (sha, name), ids in (runs or {}).items():
        github.workflow_runs[(sha, name)] = ids
    return store, github


def once(engine):
    asyncio.run(engine.run_once())


def new_pass(store, github, **kwargs):
    """A pass by a freshly started worker (a new engine)."""
    engine = make_engine(store, github, **kwargs)
    once(engine)
    return engine


# ---------------------------------------------------------------- done when (plan)


def test_done_when_three_prs_failing_the_same_check_are_base_wide_with_no_attempt(tmp_path):
    prs = [red_pr(n, "image-scan-slim") for n in (1, 2, 3)]
    store, github = setup(tmp_path, prs)
    new_pass(store, github)
    reason = (
        "checks failing: image-scan-slim failure; "
        "the same check fails on 3 pull requests of this lane; fix the staging branch"
    )
    for number in (1, 2, 3):
        row = rows(store)[number]
        assert (row["state"], row["klass"], row["reason"]) == ("red", "base-wide", reason)
    assert attempts(store) == []
    assert github.writes() == []
    assert lane_result(store)["counts"] == {"red": 3}


def test_done_when_a_cancelled_job_is_re_run_once(tmp_path):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    engine = make_engine(store, github)
    before = time.time()
    once(engine)
    after = time.time()
    assert github.writes() == [rerun(77)]
    [row] = attempts(store)
    assert (
        row["repo"],
        row["number"],
        row["lane"],
        row["kind"],
        row["head_before"],
        row["head_after"],
        row["klass"],
        json.loads(row["checks"]),
        row["outcome"],
        row["finished"],
        row["cost_usd"],
    ) == (REPO, 1, "deps", "rerun", head(1), "", "flaky", ["e2e"], "rerun-requested", None, 0)
    assert before <= row["started"] <= after
    assert (rows(store)[1]["state"], rows(store)[1]["reason"], rows(store)[1]["klass"]) == (
        "fixing",
        RERUN_77,
        "flaky",
    )
    once(engine)
    assert github.writes() == [rerun(77)]
    assert len(attempts(store)) == 1


def test_the_attempt_row_is_written_before_the_rerun_request(tmp_path):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    seen = []
    github.before_write = lambda method, path, body: seen.append(
        [(r["kind"], r["head_before"], r["outcome"], r["finished"]) for r in attempts(store)]
    )
    new_pass(store, github)
    assert seen == [[("rerun", head(1), "running", None)]]


def test_the_pr_is_read_again_before_the_rerun(tmp_path):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    new_pass(store, github)
    read = ("GET", "repos/o/r/pulls/1", None)
    assert read in github.requests
    assert github.requests.index(read) < github.requests.index(rerun(77))


# ---------------------------------------------------------------- re-run (spec §8.2)


def test_rerun_sends_one_request_per_distinct_workflow_run(tmp_path):
    pr = staged(
        1,
        checks=[
            check(),
            check("e2e-a", "CANCELLED"),
            check("e2e-b", "TIMED_OUT"),
            check("build", "STARTUP_FAILURE"),
        ],
    )
    runs = {(head(1), "e2e-a"): (78, 501), (head(1), "e2e-b"): (78, 502), (head(1), "build"): (77, 503)}
    store, github = setup(tmp_path, [pr], runs=runs)
    new_pass(store, github)
    assert github.writes() == [rerun(77), rerun(78)]
    [row] = attempts(store)
    assert (row["kind"], json.loads(row["checks"])) == ("rerun", ["build", "e2e-a", "e2e-b"])
    assert state(store, 1) == ("fixing", "re-running failed jobs (workflow runs 77, 78)")


def test_a_failing_check_with_no_workflow_run_is_not_re_run(tmp_path):
    store, github = setup(tmp_path, [staged(1, checks=[check(), check("external-scan", "CANCELLED")])])
    new_pass(store, github)
    assert github.writes() == []
    assert attempts(store) == []
    assert state(store, 1) == ("red", f"checks failing: external-scan cancelled; {NO_FIX}")
    assert rows(store)[1]["klass"] == "own"


def test_the_workflow_run_ids_come_from_the_lane_only_read_of_the_head(tmp_path):
    """The candidate read carries no ids (the shared query does not ask for them)."""
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    candidate_checks = github.pr(REPO, 1)["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"][
        "nodes"
    ]
    assert all("databaseId" not in c and "checkSuite" not in c for c in candidate_checks)
    new_pass(store, github)
    assert github.check_run_reads == [(REPO, head(1))]
    assert github.writes() == [rerun(77)]


def test_a_status_context_failure_beside_a_cancelled_job_is_not_re_run(tmp_path):
    pr = staged(1, checks=[check(), check("e2e", "CANCELLED"), status("deploy", "ERROR")])
    store, github = setup(tmp_path, [pr], runs={(head(1), "e2e"): (77, 501)})
    new_pass(store, github)
    assert github.writes() == []
    assert rows(store)[1]["klass"] == "own"


def test_a_plain_failure_is_never_re_run(tmp_path):
    store, github = setup(tmp_path, [red_pr(1, "e2e")], runs={(head(1), "e2e"): (77, 501)})
    new_pass(store, github)
    assert github.writes() == []
    assert state(store, 1) == ("red", f"checks failing: e2e failure; {NO_FIX}")


def test_403_on_rerun_records_error_with_githubs_status_and_the_pr_stays_red(tmp_path):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    github.rerun_errors[77] = [GitHubError(403, "POST", RERUN_PATH.format(77))]
    engine = make_engine(store, github)
    once(engine)
    summary = "GitHub refused to re-run workflow run 77 (HTTP 403)"
    [row] = attempts(store)
    assert (row["kind"], row["outcome"], row["summary"]) == ("rerun", "error", summary)
    assert row["finished"] is not None
    assert state(store, 1) == ("red", f"checks failing: e2e cancelled; {summary}")
    # Not sent again for this head, by this worker or after a restart.
    once(engine)
    new_pass(store, github)
    assert github.writes() == [rerun(77)]


@pytest.mark.parametrize(
    "error",
    [
        GitHubError(502, "POST", RERUN_PATH.format(77)),
        GitHubError(503, "POST", RERUN_PATH.format(77)),
        GitHubError(429, "POST", RERUN_PATH.format(77)),
        GitHubError(403, "POST", RERUN_PATH.format(77), retry_after=30.0),
    ],
    ids=["502", "503", "429", "403-rate-limited"],
)
def test_a_transient_rerun_failure_is_retried_next_pass_and_not_remembered(tmp_path, error):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    github.rerun_errors[77] = [error]
    engine = make_engine(store, github)
    once(engine)
    summary = f"re-running workflow run 77 failed (HTTP {error.status}); the next pass tries again"
    [row] = attempts(store)
    assert (row["outcome"], row["summary"]) == ("retry", summary)
    assert row["finished"] is not None
    assert state(store, 1) == ("red", f"checks failing: e2e cancelled; {summary}")
    once(engine)
    assert github.writes() == [rerun(77), rerun(77)]
    assert [r["outcome"] for r in attempts(store)] == ["retry", "rerun-requested"]
    assert state(store, 1) == ("fixing", RERUN_77)


def test_a_rerun_is_not_repeated_for_the_same_head_after_a_restart(tmp_path):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    new_pass(store, github)
    # The re-run was cancelled too; a restarted worker finds the same head red again.
    github.set_checks(1, [check(), check("e2e", "CANCELLED")])
    new_pass(store, github)
    assert github.writes() == [rerun(77)]
    assert len(attempts(store)) == 1
    row = rows(store)[1]
    assert (row["state"], row["klass"], row["reason"]) == (
        "red",
        "own",
        f"checks failing: e2e cancelled; {NO_FIX}",
    )


def test_a_rerun_is_sent_again_for_a_new_head(tmp_path):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    new_pass(store, github)
    pushed = "c" * 40
    pr = github.pr(REPO, 1)
    pr["headRefOid"] = pushed
    github.set_checks(1, [check(), check("e2e", "CANCELLED")])
    github.workflow_runs[(pushed, "e2e")] = (79, 601)
    new_pass(store, github)
    assert github.writes() == [rerun(77), rerun(79)]
    assert [(r["kind"], r["head_before"]) for r in attempts(store)] == [("rerun", head(1)), ("rerun", pushed)]


def test_a_head_that_moved_before_the_rerun_cancels_it(tmp_path):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    github.moves[1] = "c" * 40
    new_pass(store, github)
    assert github.writes() == []
    assert attempts(store) == []
    assert state(store, 1) == (
        "red",
        "checks failing: e2e cancelled; its head moved before the re-run; the next pass decides again",
    )


def test_a_failed_read_before_the_rerun_sends_nothing_and_is_retried(tmp_path):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    github.read_errors[1] = [GitHubError(502, "GET", "repos/o/r/pulls/1")]
    engine = make_engine(store, github)
    once(engine)
    assert github.writes() == []
    assert attempts(store) == []
    assert state(store, 1) == (
        "red",
        "checks failing: e2e cancelled; reading it before the re-run failed (HTTP 502); the next pass tries again",
    )
    once(engine)
    assert github.writes() == [rerun(77)]


# ---------------------------------------------------------------- update (spec §8.2)


def test_update_sends_expected_head_sha_and_reads_the_new_head_back(tmp_path):
    store, github = setup(tmp_path, [red_pr(1, baseRefOid=OLD_TIP)])
    new_pass(store, github)
    assert github.writes() == [update(1, head(1))]
    [row] = attempts(store)
    assert (
        row["kind"],
        row["head_before"],
        row["head_after"],
        row["klass"],
        json.loads(row["checks"]),
        row["outcome"],
        row["finished"],
    ) == ("update", head(1), new_head(1), "stale", ["lint"], "updated", None)
    assert (rows(store)[1]["state"], rows(store)[1]["reason"], rows(store)[1]["klass"]) == (
        "fixing",
        UPDATING,
        "stale",
    )
    put = update(1, head(1))
    reads = [i for i, r in enumerate(github.requests) if r == ("GET", "repos/o/r/pulls/1", None)]
    assert reads and reads[0] < github.requests.index(put) < reads[-1]


def test_the_attempt_row_is_written_before_the_update_request(tmp_path):
    store, github = setup(tmp_path, [red_pr(1, baseRefOid=OLD_TIP)])
    seen = []
    github.before_write = lambda method, path, body: seen.append(
        [(r["kind"], r["head_before"], r["outcome"], r["finished"]) for r in attempts(store)]
    )
    new_pass(store, github)
    assert seen == [[("update", head(1), "running", None)]]


def test_422_on_update_records_head_moved_and_is_not_sent_again_for_that_head(tmp_path):
    store, github = setup(tmp_path, [red_pr(1, baseRefOid=OLD_TIP)])
    github.update_errors[1] = [GitHubError(422, "PUT", UPDATE_PATH.format(1))]
    engine = make_engine(store, github)
    once(engine)
    summary = "GitHub refused to update the branch (HTTP 422)"
    [row] = attempts(store)
    assert (row["kind"], row["outcome"], row["summary"], row["head_after"]) == (
        "update",
        "head-moved",
        summary,
        "",
    )
    assert row["finished"] is not None
    assert state(store, 1) == ("red", f"checks failing: lint failure; {summary}")
    once(engine)
    new_pass(store, github)
    assert github.writes() == [update(1, head(1))]
    row = rows(store)[1]
    assert (row["state"], row["klass"], row["reason"]) == (
        "red",
        "own",
        f"checks failing: lint failure; {NO_FIX}",
    )


def test_a_transient_update_failure_is_retried_next_pass(tmp_path):
    store, github = setup(tmp_path, [red_pr(1, baseRefOid=OLD_TIP)])
    github.update_errors[1] = [GitHubError(502, "PUT", UPDATE_PATH.format(1))]
    engine = make_engine(store, github)
    once(engine)
    summary = "updating the branch failed (HTTP 502); the next pass tries again"
    assert [(r["outcome"], r["summary"]) for r in attempts(store)] == [("retry", summary)]
    assert state(store, 1) == ("red", f"checks failing: lint failure; {summary}")
    once(engine)
    assert github.writes() == [update(1, head(1)), update(1, head(1))]
    assert state(store, 1) == ("fixing", UPDATING)


def test_a_head_that_moved_before_the_update_cancels_it(tmp_path):
    store, github = setup(tmp_path, [red_pr(1, baseRefOid=OLD_TIP)])
    github.moves[1] = "c" * 40
    new_pass(store, github)
    assert github.writes() == []
    assert attempts(store) == []
    assert state(store, 1) == (
        "red",
        "checks failing: lint failure; its head moved before the branch update; the next pass decides again",
    )


# ---------------------------------------------------------------- fixing until a verdict


def test_after_a_rerun_the_pr_is_fixing_while_checks_run_then_judged_and_merged(tmp_path):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    engine = make_engine(store, github)
    once(engine)
    assert state(store, 1) == ("fixing", RERUN_77)
    once(engine)  # The re-run jobs are still running.
    assert state(store, 1) == ("fixing", RERUN_77)
    assert attempts(store)[0]["finished"] is None
    github.set_checks(1, [check(), check("e2e")])
    once(engine)  # The re-run finished: the attempt ends.
    assert attempts(store)[0]["finished"] is not None
    once(engine)  # Judged by the gate again, and merged.
    assert state(store, 1) == ("merged", "merged into dep_test")
    assert github.remedies() == [rerun(77)]
    assert merge_puts(github) == [
        ("PUT", "repos/o/r/pulls/1/merge", {"sha": head(1), "merge_method": "squash"})
    ]


def test_after_an_update_the_pr_is_fixing_while_checks_run_then_judged_and_merged(tmp_path):
    store, github = setup(tmp_path, [red_pr(1, baseRefOid=OLD_TIP)])
    engine = make_engine(store, github)
    once(engine)
    once(engine)  # The new head's checks are still running.
    assert state(store, 1) == ("fixing", UPDATING)
    assert attempts(store)[0]["finished"] is None
    github.set_checks(1, [check()])
    once(engine)
    assert attempts(store)[0]["finished"] is not None
    once(engine)
    assert state(store, 1) == ("merged", "merged into dep_test")
    assert merge_puts(github) == [
        ("PUT", "repos/o/r/pulls/1/merge", {"sha": new_head(1), "merge_method": "squash"})
    ]


def test_an_update_github_applies_later_is_read_back_on_the_next_pass_and_keeps_the_attempts(tmp_path):
    """``update-branch`` answers 202 before the new head exists: the attempt stays open
    until the new head is read and written to ``head_after``, so it is never taken for a
    push by someone else (no reset of the attempt count)."""
    store, github = setup(tmp_path, [red_pr(1, baseRefOid=OLD_TIP)])
    store.execute("UPDATE lane_prs SET fix_attempts=1 WHERE repo=? AND number=1", (REPO,))
    github.delayed_update.add(1)
    engine = make_engine(store, github)
    once(engine)
    [row] = attempts(store)
    assert (row["outcome"], row["head_after"], row["finished"]) == ("updated", "", None)
    once(engine)  # GitHub has made the new head; its checks run.
    [row] = attempts(store)
    assert (row["head_after"], row["finished"]) == (new_head(1), None)
    assert state(store, 1) == ("fixing", UPDATING)
    github.set_checks(1, [check()])
    reviews(github, head(1))
    once(engine)
    once(engine)
    assert github.writes() == [update(1, head(1))]
    assert "human" in rows(store)[1]["reason"]
    github.pages.return_value = [review(new_head(1))]
    once(engine)
    row = rows(store)[1]
    assert (row["state"], row["fix_attempts"]) == ("merged", 1)
    assert github.writes()[0] == update(1, head(1))
    assert len([r for r in github.writes() if r[1].endswith("/update-branch")]) == 1


# ---------------------------------------------------------------- base-wide and the staging tip (D2, D7)


def test_base_wide_by_the_staging_tip_with_a_single_pr(tmp_path):
    store, github = setup(tmp_path, [red_pr(1, "image-scan-slim")])
    github.staging_outcomes[STAGING] = [("image-scan-slim", "FAILURE"), ("CI / test", "SUCCESS")]
    new_pass(store, github)
    assert state(store, 1) == (
        "red",
        "checks failing: image-scan-slim failure; the same check fails on the staging branch dep_test; fix the staging branch",
    )
    assert rows(store)[1]["klass"] == "base-wide"
    assert github.writes() == [] and attempts(store) == []


def test_base_wide_beats_a_cancelled_job_shared_with_the_staging_tip(tmp_path):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    github.staging_outcomes[STAGING] = [("e2e", "CANCELLED")]
    new_pass(store, github)
    assert github.writes() == []
    assert rows(store)[1]["klass"] == "base-wide"


def test_the_staging_tip_is_read_once_per_lane_per_pass(tmp_path):
    prs = [red_pr(n, "image-scan-slim") for n in (1, 2, 3)]
    store, github = setup(tmp_path, prs)
    new_pass(store, github)
    assert github.branch_check_reads == [(REPO, STAGING)]


def test_a_lane_with_no_red_pr_reads_no_staging_checks(tmp_path):
    store, github = setup(tmp_path, [staged(1, checks=[check("lint", None, "QUEUED")])])
    new_pass(store, github)
    assert github.branch_check_reads == [] and github.check_run_reads == []


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (
            RuntimeError("More than 100 checks on dep_test; refusing a partial list"),
            "More than 100 checks on dep_test; refusing a partial list",
        ),
        (GitHubError(502, "POST", "graphql"), "HTTP 502"),
    ],
    ids=["incomplete", "502"],
)
def test_an_unreadable_staging_tip_fails_closed_and_is_read_again_next_pass(tmp_path, error, detail):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    github.branch_check_errors.append(error)
    engine = make_engine(store, github)
    once(engine)
    assert github.writes() == [] and attempts(store) == []
    row = rows(store)[1]
    assert (row["state"], row["klass"], row["reason"]) == (
        "red",
        "",
        f"checks failing: e2e cancelled; not diagnosed: reading the staging branch's checks failed ({detail})",
    )
    once(engine)
    assert github.writes() == [rerun(77)]


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (
            RuntimeError("More than 100 checks on 1111111; refusing a partial list"),
            "More than 100 checks on 1111111; refusing a partial list",
        ),
        (GitHubError(403, "POST", "graphql"), "HTTP 403"),
    ],
    ids=["incomplete", "403"],
)
def test_an_unreadable_check_run_list_sends_no_rerun(tmp_path, error, detail):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    github.check_run_errors.append(error)
    engine = make_engine(store, github)
    once(engine)
    assert github.writes() == [] and attempts(store) == []
    row = rows(store)[1]
    assert (row["state"], row["klass"], row["reason"]) == (
        "red",
        "",
        f"checks failing: e2e cancelled; not diagnosed: reading the head's check runs failed ({detail})",
    )
    once(engine)
    assert github.writes() == [rerun(77)]


# ---------------------------------------------------------------- the classes that do nothing here (D5)


@pytest.mark.parametrize(
    ("pr", "expected"),
    [
        (red_pr(1), ("red", "own", f"checks failing: lint failure; {NO_FIX}")),
        (
            staged(1, mergeable="CONFLICTING"),
            ("red", "conflict", f"GitHub reports it CONFLICTING; {NO_FIX}"),
        ),
        (
            staged(1, checks=[check(), check("lint", "FAILURE"), check("e2e", None, "QUEUED")]),
            ("waiting", "pending", f"checks failing: lint failure; {PENDING_NOTE}"),
        ),
    ],
    ids=["own", "conflict", "pending"],
)
def test_classes_without_an_agent_free_remedy_change_only_the_row(tmp_path, pr, expected):
    store, github = setup(tmp_path, [pr])
    new_pass(store, github)
    row = rows(store)[1]
    assert (row["state"], row["klass"], row["reason"]) == expected
    assert github.writes() == [] and attempts(store) == []


def test_the_diagnosis_is_the_same_on_every_pass(tmp_path):
    store, github = setup(tmp_path, [red_pr(1)])
    engine = make_engine(store, github)
    once(engine)
    once(engine)
    assert state(store, 1) == ("red", f"checks failing: lint failure; {NO_FIX}")


def test_act_never_fixes_or_merges(tmp_path):
    """Fixing switched on: the fix stage is plan 0004's. ``act`` starts no container, pushes
    nothing and merges nothing; the red pull request keeps its class."""
    store, github = setup(tmp_path, [red_pr(1)], lanes=[deps_lane(fix={"enabled": True})])
    runner_factory = Mock(side_effect=AssertionError("no container in plan 0003"))
    from localci.lane_engine import LaneEngine

    asyncio.run(LaneEngine(store, github, runner_factory=runner_factory).run_once())
    runner_factory.assert_not_called()
    assert github.writes() == [] and attempts(store) == []
    row = rows(store)[1]
    assert (row["state"], row["klass"]) == ("red", "own")


def test_act_alone_acts_only_on_red_rows(tmp_path):
    """With every other step stubbed, ``act`` re-runs the stored red row and leaves the
    green one to the merge step."""
    store, github = setup(tmp_path, [flaky_pr(1), staged(2)], runs={(head(1), "e2e"): (77, 501)})
    store.execute("UPDATE lane_prs SET state='red',reason='checks failing: e2e cancelled' WHERE number=1")
    store.execute("UPDATE lane_prs SET state='green',reason='ready to merge' WHERE number=2")
    engine = make_engine(store, github)
    engine.route = engine.track = engine.merge = engine.promote = AsyncMock()
    once(engine)
    assert github.writes() == [rerun(77)]
    assert state(store, 1) == ("fixing", RERUN_77)
    assert state(store, 2) == ("green", "ready to merge")


def test_a_paused_lane_acts_on_nothing(tmp_path):
    lanes = [deps_lane(paused=True), refactor_lane()]
    store = make_store(tmp_path, lanes=lanes)
    seed(store, 1, state="red", reason="checks failing: e2e cancelled")
    seed(store, 3, lane_id="refactor", base=REFACTOR_STAGING, sha=head(3))
    github = RemedyGitHub([flaky_pr(1), refactor_pr(3)], repo=repository())
    github.workflow_runs[(head(1), "e2e")] = (77, 501)
    new_pass(store, github)
    assert github.remedies() == []
    assert github.check_run_reads == []
    assert (REPO, STAGING) not in github.branch_check_reads
    row = rows(store)[1]
    assert (row["state"], row["reason"], row["klass"]) == ("red", "checks failing: e2e cancelled", "")
    assert attempts(store) == []


def test_lanes_still_never_enqueue_a_run(tmp_path):
    store, github = setup(
        tmp_path, [flaky_pr(), red_pr(2, baseRefOid=OLD_TIP)], runs={(head(1), "e2e"): (77, 501)}
    )
    new_pass(store, github)
    assert sorted(github.writes()) == sorted([rerun(77), update(2, head(2))])
    assert store.rows("SELECT id FROM runs") == []


def test_a_merge_in_the_same_pass_does_not_change_what_act_decided_against(tmp_path):
    """``act`` runs before ``merge``: the staging tip it compares with is the one read in
    this pass, so a pull request current with it is not called stale."""
    store, github = setup(tmp_path, [staged(1), red_pr(2)])
    new_pass(store, github)
    assert github.branches[REPO][STAGING] == MERGE_SHA  # #1 merged after act.
    assert state(store, 2) == ("red", f"checks failing: lint failure; {NO_FIX}")
    assert github.remedies() == []
    assert STAGING_TIP != MERGE_SHA


# ---------------------------------------------------------------- the GitHub calls (W3.1)


async def test_rerun_failed_jobs_posts_to_the_workflow_run(tmp_path):
    github = GitHub(tmp_path / "token")
    github.request = AsyncMock(return_value=None)
    await github.rerun_failed_jobs(REPO, 77)
    github.request.assert_awaited_once_with("POST", "repos/o/r/actions/runs/77/rerun-failed-jobs")


async def test_update_branch_names_the_expected_head(tmp_path):
    github = GitHub(tmp_path / "token")
    github.request = AsyncMock(return_value={"message": "Updating pull request branch."})
    await github.update_branch(REPO, 7, head(1))
    github.request.assert_awaited_once_with(
        "PUT", "repos/o/r/pulls/7/update-branch", json={"expected_head_sha": head(1)}
    )


async def test_the_remedy_calls_pass_githubs_errors_through(tmp_path):
    github = GitHub(tmp_path / "token")
    error = GitHubError(422, "PUT", "repos/o/r/pulls/7/update-branch")
    github.request = AsyncMock(side_effect=error)
    with pytest.raises(GitHubError) as caught:
        await github.update_branch(REPO, 7, head(1))
    assert (
        caught.value is error
        and str(caught.value) == "GitHub returned HTTP 422 for PUT repos/o/r/pulls/7/update-branch"
    )


# ---------------------------------------------------------------- at most three branch updates per pull request


def moving_github(prs):
    """The remedy fake, but each branch update makes a distinct new head (as on GitHub)."""
    from tests.lane_fakes import rollup

    class MovingGitHub(RemedyGitHub):
        made = 0

        def apply_update(self, number):
            self.made += 1
            sha = f"{self.made:x}".rjust(40, "e")
            pr = self.pr(REPO, number)
            pr["headRefOid"] = sha
            pr["baseRefOid"] = self.branches[REPO][pr["baseRefName"]]
            pr["commits"] = rollup(sha, [check(conclusion=None, status="IN_PROGRESS")])
            self.branches[REPO][pr["headRefName"]] = sha

    return MovingGitHub(prs)


def updates_sent(github):
    return [r for r in github.writes() if r[1].endswith("/update-branch")]


CAPPED = "it is behind the staging branch dep_test; my-ci has stopped updating it after 3 updates"


def test_a_red_pr_is_updated_at_most_three_times_until_someone_else_pushes(tmp_path):
    """Every staging move would otherwise update a pull request that fails on its own again
    (each update makes a new head, which has had no update)."""
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, fix_attempts=2)
    github = moving_github([red_pr(1, baseRefOid=OLD_TIP)])
    engine = make_engine(store, github)
    for move in range(4):
        once(engine)  # Updates the branch (the fourth time: does not).
        github.set_checks(1, [check(), check("lint", "FAILURE")])  # The new head fails too.
        once(engine)  # The update's checks finished: the attempt ends.
        github.branches[REPO][STAGING] = str(move) * 40  # The staging branch moves on.
    assert len(updates_sent(github)) == 3
    once(engine)
    assert len(updates_sent(github)) == 3
    row = rows(store)[1]
    assert (row["state"], row["klass"], row["reason"]) == (
        "red",
        "stale",
        f"checks failing: lint failure; {CAPPED}",
    )
    assert row["fix_attempts"] == 2  # Every head since was my-ci's own.
    assert [r["outcome"] for r in attempts(store)] == ["updated"] * 3
    # Someone else pushes: my-ci may update the new head again.
    pr = github.pr(REPO, 1)
    pr["headRefOid"] = PUSHED_HEAD
    github.set_checks(1, [check(), check("lint", "FAILURE")])
    once(engine)
    assert updates_sent(github)[-1] == update(1, PUSHED_HEAD)
    assert len(updates_sent(github)) == 4


PUSHED_HEAD = "c" * 40


# ---------------------------------------------------------------- interrupted jobs are not evidence of a base-wide failure


def test_two_prs_sharing_only_a_cancelled_job_each_get_their_one_rerun(tmp_path):
    runs = {(head(1), "e2e"): (77, 501), (head(2), "e2e"): (78, 502)}
    store, github = setup(tmp_path, [flaky_pr(1), flaky_pr(2)], runs=runs)
    new_pass(store, github)
    assert sorted(github.writes()) == [rerun(77), rerun(78)]
    for number, run_id in ((1, 77), (2, 78)):
        row = rows(store)[number]
        assert (row["state"], row["klass"], row["reason"]) == (
            "fixing",
            "flaky",
            f"re-running failed jobs (workflow run {run_id})",
        )


# ---------------------------------------------------------------- an attempt with no verdict in time is closed


LATE = "no verdict was seen in time: its checks had not finished after 60 minutes"
STOPPED = "no verdict was seen in time: the worker that started it stopped"


def test_a_rerun_whose_checks_run_past_the_in_flight_window_is_closed_and_still_counts(tmp_path):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    engine = make_engine(store, github)
    once(engine)
    assert state(store, 1) == ("fixing", RERUN_77)
    # The re-run jobs are still running more than an hour later.
    engine.started_at -= 7200
    store.execute("UPDATE lane_attempts SET started=started-4000")
    once(engine)
    [row] = attempts(store)
    assert (row["outcome"], row["summary"]) == ("no-verdict", f"{RERUN_77}; {LATE}")
    assert row["finished"] is not None
    assert rows(store)[1]["state"] == "waiting"  # Judged by the gate: its checks run.
    # The re-run was cancelled again: the closed attempt still used up this head's re-run.
    github.set_checks(1, [check(), check("e2e", "CANCELLED")])
    once(engine)
    assert github.writes() == [rerun(77)]
    assert rows(store)[1]["klass"] == "own"


def test_an_update_left_open_by_an_earlier_worker_is_closed_and_still_counts(tmp_path):
    store, github = setup(tmp_path, [red_pr(1, baseRefOid=OLD_TIP)])
    new_pass(store, github)
    [row] = attempts(store)
    assert (row["outcome"], row["finished"]) == ("updated", None)
    new_pass(store, github)  # A restarted worker; the new head's checks still run.
    [row] = attempts(store)
    assert (row["outcome"], row["summary"], row["head_after"]) == (
        "no-verdict",
        f"{UPDATING}; {STOPPED}",
        new_head(1),
    )
    assert row["finished"] is not None
    github.set_checks(1, [check(), check("lint", "FAILURE")])
    new_pass(store, github)
    assert github.writes() == [update(1, head(1))]
    assert len(attempts(store)) == 1


def test_an_attempt_of_this_worker_inside_the_window_is_not_closed(tmp_path):
    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    engine = make_engine(store, github)
    once(engine)
    once(engine)
    [row] = attempts(store)
    assert (row["outcome"], row["finished"]) == ("rerun-requested", None)


# ---------------------------------------------------------------- an update's head read after a restart


COMMIT_PATH = "repos/o/r/git/commits/{}"


def commits_github(prs, parents):
    """The remedy fake, also answering ``GET git/commits/{sha}`` with ``parents[sha]``."""

    class CommitsGitHub(RemedyGitHub):
        async def request(self, method, path, *, credential=None, **kwargs):
            if method == "GET" and path.startswith("repos/o/r/git/commits/"):
                self.requests.append((method, path, None))
                sha = path.rsplit("/", 1)[1]
                value = parents[sha]
                if isinstance(value, Exception):
                    raise value
                return {"sha": sha, "parents": [{"sha": p} for p in value]}
            return await super().request(method, path, credential=credential, **kwargs)

    return CommitsGitHub(prs)


def commit_reads(github):
    return [r for r in github.requests if "/git/commits/" in r[1]]


def restart_before_the_update_head_is_read(tmp_path, parents):
    """A worker asks for an update GitHub makes later, and stops before reading its head."""
    store = make_store(tmp_path, lanes=[deps_lane()])
    seed(store, 1, fix_attempts=2)
    github = commits_github([red_pr(1, baseRefOid=OLD_TIP)], parents)
    github.delayed_update.add(1)
    new_pass(store, github)
    [row] = attempts(store)
    assert (row["outcome"], row["head_after"], row["finished"]) == ("updated", "", None)
    new_pass(store, github)  # A restarted worker; GitHub has made the new head.
    return store, github


def test_a_merge_commit_on_the_old_head_is_taken_as_the_updates_head_after_a_restart(tmp_path):
    store, github = restart_before_the_update_head_is_read(tmp_path, {new_head(1): [head(1), STAGING_TIP]})
    assert commit_reads(github) == [("GET", COMMIT_PATH.format(new_head(1)), None)]
    [row] = attempts(store)
    assert row["head_after"] == new_head(1)
    lane_row = rows(store)[1]
    assert (lane_row["fix_attempts"], lane_row["head"]) == (2, new_head(1))
    new_pass(store, github)  # Read once: the head is now known as my-ci's.
    assert len(commit_reads(github)) == 1


@pytest.mark.parametrize(
    "parents",
    [["c" * 40], [STAGING_TIP, "c" * 40], GitHubError(502, "GET", "repos/o/r/git/commits/x")],
    ids=["one-parent", "not-on-the-old-head", "unreadable"],
)
def test_any_other_new_head_after_a_restart_is_someone_elses(tmp_path, parents):
    """Fail safe: a head that is not a two-parent merge on the old head, or that cannot be
    read, counts as a push by someone else (attempts reset, as before)."""
    store, github = restart_before_the_update_head_is_read(tmp_path, {new_head(1): parents})
    [row] = attempts(store)
    assert row["head_after"] == ""
    assert rows(store)[1]["fix_attempts"] == 0


def test_an_open_update_is_not_looked_up_for_a_head_my_ci_already_knows(tmp_path):
    store, github = setup(tmp_path, [red_pr(1, baseRefOid=OLD_TIP)])
    new_pass(store, github)
    new_pass(store, github)
    assert commit_reads(github) == []


async def test_commit_parents_reads_the_git_commit(tmp_path):
    github = GitHub(tmp_path / "token")
    github.request = AsyncMock(
        return_value={"sha": head(2), "parents": [{"sha": head(1)}, {"sha": STAGING_TIP}]}
    )
    assert await github.commit_parents(REPO, head(2)) == [head(1), STAGING_TIP]
    github.request.assert_awaited_once_with("GET", f"repos/o/r/git/commits/{head(2)}")


# ---------------------------------------------------------------- pinned: no answer after sending, partial re-runs


def test_a_rerun_that_got_no_answer_is_an_error_and_not_sent_again_for_the_head(tmp_path):
    """GitHub may have acted on a request whose answer was lost: it counts as the head's one
    re-run, for this worker and after a restart."""
    import httpx

    store, github = setup(tmp_path, [flaky_pr()], runs={(head(1), "e2e"): (77, 501)})
    github.rerun_errors[77] = [httpx.ReadTimeout("no answer")]
    engine = make_engine(store, github)
    once(engine)
    summary = "re-running workflow run 77 got no answer (ReadTimeout)"
    [row] = attempts(store)
    assert (row["outcome"], row["summary"]) == ("error", summary)
    assert row["finished"] is not None
    assert state(store, 1) == ("red", f"checks failing: e2e cancelled; {summary}")
    once(engine)
    new_pass(store, github)
    assert github.writes() == [rerun(77)]


def test_an_update_that_got_no_answer_is_an_error_and_not_sent_again_for_the_head(tmp_path):
    import httpx

    store, github = setup(tmp_path, [red_pr(1, baseRefOid=OLD_TIP)])
    github.update_errors[1] = [httpx.ReadTimeout("no answer")]
    engine = make_engine(store, github)
    once(engine)
    summary = "updating the branch got no answer (ReadTimeout)"
    [row] = attempts(store)
    assert (row["outcome"], row["summary"], row["head_after"]) == ("error", summary, "")
    assert row["finished"] is not None
    assert state(store, 1) == ("red", f"checks failing: lint failure; {summary}")
    once(engine)
    new_pass(store, github)
    assert github.writes() == [update(1, head(1))]


def two_run_pr():
    return staged(1, checks=[check(), check("e2e-a", "CANCELLED"), check("e2e-b", "CANCELLED")])


TWO_RUNS = {(head(1), "e2e-a"): (77, 501), (head(1), "e2e-b"): (78, 502)}


@pytest.mark.parametrize(
    ("first_run_after", "expected"),
    [
        ("SUCCESS", [rerun(77), rerun(78), rerun(78)]),
        ("CANCELLED", [rerun(77), rerun(78), rerun(77), rerun(78)]),
    ],
    ids=["first-run-passed", "first-run-cancelled-again"],
)
def test_a_transient_failure_on_the_second_workflow_run_re_runs_what_is_still_interrupted(
    tmp_path, first_run_after, expected
):
    """Re-runs go smallest workflow run first and stop at the first failure. The attempt is
    ``retry``; once the first run's jobs have finished, the next pass re-runs every workflow
    run whose job is still interrupted, the first one again if it was interrupted again."""
    store, github = setup(tmp_path, [two_run_pr()], runs=TWO_RUNS)
    github.rerun_errors[78] = [GitHubError(502, "POST", RERUN_PATH.format(78))]
    engine = make_engine(store, github)
    once(engine)
    summary = "re-running workflow run 78 failed (HTTP 502); the next pass tries again"
    [row] = attempts(store)
    assert (row["outcome"], row["summary"]) == ("retry", summary)
    assert github.writes() == [rerun(77), rerun(78)]
    once(engine)  # Workflow run 77's jobs run again: the gate waits, nothing is sent.
    assert rows(store)[1]["state"] == "waiting"
    assert github.writes() == [rerun(77), rerun(78)]
    github.set_checks(1, [check(), check("e2e-a", first_run_after), check("e2e-b", "CANCELLED")])
    once(engine)
    assert github.writes() == expected
    assert [r["outcome"] for r in attempts(store)] == ["retry", "rerun-requested"]
    assert rows(store)[1]["state"] == "fixing"
