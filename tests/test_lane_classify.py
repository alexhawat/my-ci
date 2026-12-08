"""Classifying a red pull request (spec §8.1; plan 0003 D1–D4, W1.1) and the two lane-only
GitHub reads it decides from (W2.1).

:func:`localci.lane_diagnose.classify` is pure: it gets the candidate node of the pull
request, the lane (as ``repo_lanes`` returns it), the lane's other open routed pull
requests, the staging branch's tip and its checks, this pull request's earlier attempts and
the check runs read for its head, and answers one class. Each class has one test that
reads like the rule; the boundaries follow.
"""

import copy
from unittest.mock import AsyncMock

import pytest

from localci.github import AUTO_MERGE_QUERY, GitHub, GitHubError
from tests.lane_fakes import REPO, STAGING, STAGING_TIP, check, head, staged, status

OLD_TIP = "b" * 40
FLAKY = ("CANCELLED", "TIMED_OUT", "STARTUP_FAILURE")


def lane(**fields) -> dict:
    """A lane with every default filled in, as the engine sees it."""
    from localci.lanes import repo_lanes

    value = {
        "id": "deps",
        "enabled": True,
        "staging_branch": STAGING,
        "match": [{"authors": ["dependabot[bot]"]}],
    }
    lanes = repo_lanes({"lanes": [{**value, **fields}]})
    assert lanes, "the test lane must be valid"
    return lanes[0]


def tip(*outcomes, oid=STAGING_TIP) -> dict:
    return {"oid": oid, "outcomes": list(outcomes)}


def runs_of(pr: dict, ids: dict[str, int | None]) -> list[dict]:
    """``check_runs`` for the pull request's head: check runs with the given workflow-run ids."""
    result = []
    for item in pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"]:
        if item["__typename"] == "CheckRun":
            outcome = (item.get("conclusion") or "PENDING") if item["status"] == "COMPLETED" else "PENDING"
            run_id = ids.get(item["name"])
            result.append(
                {
                    "name": item["name"],
                    "type": "check",
                    "outcome": outcome,
                    "job_id": None if run_id is None else run_id * 10,
                    "run_id": run_id,
                }
            )
        else:
            result.append(
                {
                    "name": item["context"],
                    "type": "status",
                    "outcome": item["state"],
                    "job_id": None,
                    "run_id": None,
                }
            )
    return result


def attempt(kind: str, sha: str, outcome: str = "rerun-requested") -> dict:
    return {"kind": kind, "head_before": sha, "head_after": "", "outcome": outcome, "summary": ""}


def classify(pr, *, lane_=None, peers=(), staging=None, history=(), runs=None):
    from localci.lane_diagnose import classify as classify_

    return classify_(
        pr,
        lane_ or lane(),
        peers=list(peers),
        staging=staging or tip(),
        history=list(history),
        runs=runs,
    )


def failing(number, *names, outcome="FAILURE", **fields):
    """A routed pull request, current with the staging tip, whose checks ``names`` failed."""
    return staged(number, checks=[check()] + [check(name, outcome) for name in names], **fields)


# ---------------------------------------------------------------- the Diagnosis value


def test_classify_returns_a_diagnosis_with_class_checks_remedy_and_run_ids():
    from localci.lane_diagnose import Diagnosis

    diagnosis = classify(failing(1, "lint"))
    assert isinstance(diagnosis, Diagnosis)
    assert (diagnosis.klass, list(diagnosis.checks), diagnosis.remedy, list(diagnosis.run_ids)) == (
        "own",
        ["lint"],
        "fix",
        [],
    )


def test_the_failing_checks_are_sorted_unique_and_leave_out_ignored_and_passing_ones():
    pr = staged(
        1,
        checks=[
            check("zeta", "FAILURE"),
            check(),
            check("alpha", "FAILURE"),
            check("alpha", "FAILURE"),
            check("mergecraft review", "FAILURE"),
            check("skipped", "SKIPPED"),
            check("neutral", "NEUTRAL"),
            status("deploy", "ERROR"),
        ],
    )
    diagnosis = classify(pr, lane_=lane(green={"ignore_checks": ["mergecraft review"]}))
    assert list(diagnosis.checks) == ["alpha", "deploy", "zeta"]


def test_classify_does_not_change_its_inputs():
    pr = failing(1, "e2e", outcome="CANCELLED", baseRefOid=OLD_TIP)
    peers = [failing(2, "e2e", outcome="CANCELLED")]
    staging = tip(("e2e", "SUCCESS"))
    history = [attempt("update", head(1))]
    runs = runs_of(pr, {"e2e": 77})
    before = copy.deepcopy((pr, peers, staging, history, runs))
    classify(pr, peers=peers, staging=staging, history=history, runs=runs)
    assert (pr, peers, staging, history, runs) == before


# ---------------------------------------------------------------- one test per row of §8.1


def test_1_pending_a_required_check_is_still_running():
    pr = staged(1, checks=[check("lint", "FAILURE"), check("e2e", None, "IN_PROGRESS")])
    diagnosis = classify(pr)
    assert (diagnosis.klass, diagnosis.remedy) == ("pending", "")


def test_1_pending_github_has_not_worked_out_mergeability():
    diagnosis = classify(failing(1, "lint", mergeable="UNKNOWN"))
    assert (diagnosis.klass, diagnosis.remedy) == ("pending", "")


def test_2_conflict_github_reports_it_conflicting():
    diagnosis = classify(failing(1, "lint", mergeable="CONFLICTING"))
    assert (diagnosis.klass, diagnosis.remedy) == ("conflict", "fix")


def test_3_base_wide_the_check_also_fails_on_the_staging_tip():
    diagnosis = classify(failing(1, "image-scan-slim"), staging=tip(("image-scan-slim", "FAILURE")))
    assert (diagnosis.klass, diagnosis.remedy) == ("base-wide", "base-fix")


def test_3_base_wide_the_check_fails_on_threshold_routed_prs_of_the_lane():
    peers = [failing(2, "image-scan-slim"), failing(3, "image-scan-slim")]
    diagnosis = classify(failing(1, "image-scan-slim"), peers=peers)
    assert (diagnosis.klass, diagnosis.remedy) == ("base-wide", "base-fix")


@pytest.mark.parametrize("conclusion", FLAKY)
def test_4_flaky_every_failure_is_a_cancelled_timed_out_or_startup_failure_check_run(conclusion):
    pr = failing(1, "e2e", outcome=conclusion)
    diagnosis = classify(pr, runs=runs_of(pr, {"e2e": 77}))
    assert (diagnosis.klass, diagnosis.remedy, list(diagnosis.run_ids)) == ("flaky", "rerun", [77])


def test_5_stale_the_base_commit_is_not_the_staging_tip():
    diagnosis = classify(failing(1, "lint", baseRefOid=OLD_TIP))
    assert (diagnosis.klass, diagnosis.remedy) == ("stale", "update")


def test_6_own_otherwise():
    diagnosis = classify(failing(1, "lint"))
    assert (diagnosis.klass, diagnosis.remedy) == ("own", "fix")


# ---------------------------------------------------------------- boundaries: order


def test_pending_wins_over_everything():
    """A running check beside a conflict, a base-wide failure, a flaky failure and a stale
    base: nothing is decided until it finishes."""
    pr = staged(
        1,
        checks=[
            check("image-scan-slim", "FAILURE"),
            check("e2e", "CANCELLED"),
            check("lint", None, "QUEUED"),
        ],
        mergeable="CONFLICTING",
        baseRefOid=OLD_TIP,
    )
    diagnosis = classify(
        pr,
        staging=tip(("image-scan-slim", "FAILURE")),
        peers=[failing(2, "image-scan-slim"), failing(3, "image-scan-slim")],
        runs=runs_of(pr, {"e2e": 77}),
    )
    assert diagnosis.klass == "pending"


def test_unknown_mergeability_wins_over_a_conflict_free_base_wide_failure():
    diagnosis = classify(
        failing(1, "image-scan-slim", mergeable="UNKNOWN"), staging=tip(("image-scan-slim", "FAILURE"))
    )
    assert diagnosis.klass == "pending"


def test_an_incomplete_check_list_is_never_classified_beyond_pending():
    """More than 100 checks: the failure might be one of the unlisted ones (never a partial list)."""
    pr = staged(1, checks=[check("lint", "FAILURE")] * 100, total=101)
    assert classify(pr).klass == "pending"


def test_conflict_wins_over_base_wide():
    diagnosis = classify(
        failing(1, "image-scan-slim", mergeable="CONFLICTING"),
        staging=tip(("image-scan-slim", "FAILURE")),
        peers=[failing(2, "image-scan-slim"), failing(3, "image-scan-slim")],
    )
    assert diagnosis.klass == "conflict"


def test_base_wide_wins_over_flaky_and_stale():
    pr = failing(1, "e2e", outcome="CANCELLED", baseRefOid=OLD_TIP)
    diagnosis = classify(pr, staging=tip(("e2e", "CANCELLED")), runs=runs_of(pr, {"e2e": 77}))
    assert diagnosis.klass == "base-wide"


def test_flaky_wins_over_stale():
    pr = failing(1, "e2e", outcome="TIMED_OUT", baseRefOid=OLD_TIP)
    assert classify(pr, runs=runs_of(pr, {"e2e": 77})).klass == "flaky"


# ---------------------------------------------------------------- boundaries: base-wide


def test_base_wide_by_staging_tip_failure_with_a_single_pr():
    """One routed pull request is enough when the staging tip itself fails the check."""
    diagnosis = classify(
        failing(1, "image-scan-slim"), peers=[], staging=tip(("image-scan-slim", "TIMED_OUT"))
    )
    assert diagnosis.klass == "base-wide"


def test_a_check_that_passes_or_runs_on_the_staging_tip_is_not_base_wide():
    for outcome in ("SUCCESS", "PENDING", "SKIPPED", "NEUTRAL"):
        assert classify(failing(1, "lint"), staging=tip(("lint", outcome))).klass == "own", outcome


def test_another_check_failing_on_the_staging_tip_does_not_make_it_base_wide():
    assert classify(failing(1, "lint"), staging=tip(("image-scan-slim", "FAILURE"))).klass == "own"


@pytest.mark.parametrize(
    ("failing_peers", "quiet_peers", "expected"),
    [
        (2, 1, "base-wide"),  # at the threshold: 3 of 4
        (3, 0, "base-wide"),  # above: 4 of 4
        (3, 2, "base-wide"),  # above: 4 of 6
        (1, 2, "own"),  # below: 2 of 4
        (1, 3, "own"),  # below: 2 of 5
    ],
    ids=["at", "above-all", "above-some", "below-of-4", "below-of-5"],
)
def test_base_wide_by_peer_count_at_below_and_above_the_threshold(failing_peers, quiet_peers, expected):
    """``base_wide_threshold`` is 3 by default; the count includes the pull request itself."""
    peers = [failing(n, "image-scan-slim") for n in range(2, 2 + failing_peers)]
    peers += [staged(n) for n in range(5, 5 + quiet_peers)]
    assert classify(failing(1, "image-scan-slim"), peers=peers).klass == expected


def test_the_threshold_is_the_lanes_own():
    peers = [failing(n, "image-scan-slim") for n in (2, 3)] + [staged(n) for n in (5, 6, 7)]
    assert classify(failing(1, "image-scan-slim"), peers=peers).klass == "base-wide"
    strict = lane(fix={"base_wide_threshold": 4})
    assert classify(failing(1, "image-scan-slim"), lane_=strict, peers=peers).klass == "own"


@pytest.mark.parametrize(
    ("threshold", "failing_peers", "quiet_peers", "expected"),
    [
        (3, 1, 0, "base-wide"),  # 2 routed, both fail: all of them
        (3, 0, 1, "own"),  # 2 routed, one fails
        (4, 2, 0, "base-wide"),  # 3 routed, all 3 fail, threshold 4
        (4, 1, 1, "own"),  # 3 routed, 2 fail, threshold 4
        (3, 0, 0, "own"),  # a single routed pull request is not "2 or more"
    ],
    ids=["two-of-two", "one-of-two", "three-of-three", "two-of-three", "alone"],
)
def test_all_of_them_counts_when_fewer_than_the_threshold_are_routed(
    threshold, failing_peers, quiet_peers, expected
):
    peers = [failing(n, "image-scan-slim") for n in range(2, 2 + failing_peers)]
    peers += [staged(n) for n in range(6, 6 + quiet_peers)]
    diagnosis = classify(
        failing(1, "image-scan-slim"), lane_=lane(fix={"base_wide_threshold": threshold}), peers=peers
    )
    assert diagnosis.klass == expected


def test_a_peer_failing_another_check_does_not_count():
    peers = [failing(2, "lint"), failing(3, "lint")]
    assert classify(failing(1, "image-scan-slim"), peers=peers).klass == "own"


def test_a_peer_whose_check_is_still_running_does_not_count_as_failing():
    peers = [failing(2, "image-scan-slim"), staged(3, checks=[check("image-scan-slim", None, "IN_PROGRESS")])]
    assert classify(failing(1, "image-scan-slim"), peers=peers).klass == "own"


# ---------------------------------------------------------------- boundaries: ignored checks


def test_an_ignored_check_never_makes_it_base_wide():
    ignore = lane(green={"ignore_checks": ["image-scan-slim"]})
    pr = staged(1, checks=[check(), check("image-scan-slim", "FAILURE"), check("lint", "FAILURE")])
    peers = [failing(2, "image-scan-slim"), failing(3, "image-scan-slim")]
    assert classify(pr, lane_=ignore, peers=peers, staging=tip(("image-scan-slim", "FAILURE"))).klass == "own"


def test_an_ignored_check_still_running_does_not_make_it_pending():
    ignore = lane(green={"ignore_checks": ["mergecraft review"]})
    pr = staged(
        1, checks=[check(), check("lint", "FAILURE"), check("mergecraft review", None, "IN_PROGRESS")]
    )
    assert classify(pr, lane_=ignore).klass == "own"


def test_an_ignored_plain_failure_does_not_stop_a_flaky_one():
    ignore = lane(green={"ignore_checks": ["mergecraft review"]})
    pr = staged(1, checks=[check(), check("e2e", "CANCELLED"), check("mergecraft review", "FAILURE")])
    diagnosis = classify(pr, lane_=ignore, runs=runs_of(pr, {"e2e": 77, "mergecraft review": 78}))
    assert (diagnosis.klass, list(diagnosis.run_ids)) == ("flaky", [77])


def test_an_ignored_status_failure_does_not_stop_a_flaky_one():
    ignore = lane(green={"ignore_checks": ["deploy"]})
    pr = staged(1, checks=[check(), check("e2e", "TIMED_OUT"), status("deploy", "ERROR")])
    assert classify(pr, lane_=ignore, runs=runs_of(pr, {"e2e": 77})).klass == "flaky"


# ---------------------------------------------------------------- boundaries: flaky (D3)


def test_a_cancelled_check_beside_a_plain_failure_is_not_flaky():
    pr = staged(1, checks=[check(), check("e2e", "CANCELLED"), check("lint", "FAILURE")])
    assert classify(pr, runs=runs_of(pr, {"e2e": 77, "lint": 78})).klass == "own"


def test_a_plain_failure_alone_is_never_flaky():
    pr = failing(1, "e2e")
    assert classify(pr, runs=runs_of(pr, {"e2e": 77})).klass == "own"


def test_a_failed_status_context_is_not_flaky():
    """A status context cannot be re-run, so it skips class 4 even beside a cancelled check."""
    pr = staged(1, checks=[check(), check("e2e", "CANCELLED"), status("deploy", "ERROR")])
    assert classify(pr, runs=runs_of(pr, {"e2e": 77})).klass == "own"


@pytest.mark.parametrize("state", ["ERROR", "FAILURE"])
def test_a_failed_status_context_alone_is_own(state):
    assert classify(staged(1, checks=[check(), status("deploy", state)])).klass == "own"


def test_a_failing_check_with_no_workflow_run_is_not_flaky_and_falls_through():
    """A third-party app's check run has no workflow run and cannot be re-run."""
    pr = failing(1, "external-scan", outcome="CANCELLED")
    assert classify(pr, runs=runs_of(pr, {})).klass == "own"
    stale = failing(1, "external-scan", outcome="CANCELLED", baseRefOid=OLD_TIP)
    assert classify(stale, runs=runs_of(stale, {})).klass == "stale"


def test_one_cancelled_check_without_a_workflow_run_stops_the_others_being_re_run():
    pr = staged(1, checks=[check(), check("e2e", "CANCELLED"), check("external-scan", "CANCELLED")])
    assert classify(pr, runs=runs_of(pr, {"e2e": 77})).klass == "own"


def test_without_the_check_run_read_nothing_is_flaky():
    """The workflow-run ids come only from the lane's own read (``runs``); without it the
    pull request falls through."""
    assert classify(failing(1, "e2e", outcome="CANCELLED"), runs=None).klass == "own"


def test_the_run_ids_are_the_distinct_workflow_runs_sorted():
    pr = staged(
        1,
        checks=[
            check(),
            check("e2e-a", "CANCELLED"),
            check("e2e-b", "TIMED_OUT"),
            check("build", "STARTUP_FAILURE"),
        ],
    )
    diagnosis = classify(pr, runs=runs_of(pr, {"e2e-a": 78, "e2e-b": 78, "build": 77}))
    assert (diagnosis.klass, list(diagnosis.run_ids)) == ("flaky", [77, 78])
    assert list(diagnosis.checks) == ["build", "e2e-a", "e2e-b"]


def test_flaky_with_a_rerun_attempt_for_this_head_falls_through():
    pr = failing(1, "e2e", outcome="CANCELLED")
    runs = runs_of(pr, {"e2e": 77})
    assert classify(pr, runs=runs, history=[attempt("rerun", head(1))]).klass == "own"
    stale = failing(1, "e2e", outcome="CANCELLED", baseRefOid=OLD_TIP)
    assert classify(stale, runs=runs, history=[attempt("rerun", head(1))]).klass == "stale"


@pytest.mark.parametrize("outcome", ["rerun-requested", "error", "head-moved", "running"])
def test_any_rerun_attempt_for_this_head_counts_whatever_its_outcome(outcome):
    pr = failing(1, "e2e", outcome="CANCELLED")
    history = [attempt("rerun", head(1), outcome)]
    assert classify(pr, runs=runs_of(pr, {"e2e": 77}), history=history).klass == "own"


def test_a_rerun_attempt_that_failed_transiently_does_not_count():
    """Outcome ``retry``: GitHub answered 5xx, 429 or a rate limit; nothing was re-run."""
    pr = failing(1, "e2e", outcome="CANCELLED")
    history = [attempt("rerun", head(1), "retry")]
    assert classify(pr, runs=runs_of(pr, {"e2e": 77}), history=history).klass == "flaky"


def test_a_rerun_attempt_for_another_head_or_of_another_kind_does_not_count():
    pr = failing(1, "e2e", outcome="CANCELLED")
    history = [
        attempt("rerun", "c" * 40),
        attempt("update", head(1), "updated"),
        attempt("fix", head(1), "pushed"),
    ]
    assert classify(pr, runs=runs_of(pr, {"e2e": 77}), history=history).klass == "flaky"


# ---------------------------------------------------------------- boundaries: stale and own


def test_stale_with_an_update_attempt_for_this_head_falls_through_to_own():
    pr = failing(1, "lint", baseRefOid=OLD_TIP)
    assert classify(pr, history=[attempt("update", head(1), "head-moved")]).klass == "own"


def test_stale_with_an_update_attempt_that_failed_transiently_is_still_stale():
    pr = failing(1, "lint", baseRefOid=OLD_TIP)
    assert classify(pr, history=[attempt("update", head(1), "retry")]).klass == "stale"


def test_stale_with_an_update_attempt_for_another_head_is_still_stale():
    pr = failing(1, "lint", baseRefOid=OLD_TIP)
    assert classify(pr, history=[attempt("update", "c" * 40, "updated")]).klass == "stale"


def test_stale_compares_with_the_staging_tip_it_is_given():
    pr = failing(1, "lint", baseRefOid=OLD_TIP)
    assert classify(pr, staging=tip(oid=OLD_TIP)).klass == "own"


def test_a_conflict_with_no_failing_check_is_still_a_conflict():
    diagnosis = classify(staged(1, mergeable="CONFLICTING"))
    assert (diagnosis.klass, list(diagnosis.checks)) == ("conflict", [])


# ---------------------------------------------------------------- the lane-only reads (W0, W2.1)


def commit_page(nodes, *, total=None, oid=None):
    return {"totalCount": len(nodes) if total is None else total, "nodes": nodes}


def gql_check(name, conclusion="FAILURE", status_="COMPLETED", *, job=None, run=None):
    return {
        "__typename": "CheckRun",
        "databaseId": job,
        "name": name,
        "status": status_,
        "conclusion": conclusion,
        "checkSuite": {"workflowRun": None if run is None else {"databaseId": run}},
    }


def test_the_shared_query_still_reads_no_check_run_or_workflow_run_ids():
    """The ids come from a lane-only read, so a token that cannot read workflow runs
    never breaks auto-merge's read (plan 0001 WV L1)."""
    compact = " ".join(AUTO_MERGE_QUERY.split())
    assert "databaseId" not in compact and "workflowRun" not in compact


async def test_check_runs_reads_job_and_workflow_run_ids_of_a_head_with_its_own_query(tmp_path):
    from localci import github as github_module

    github = GitHub(tmp_path / "token")
    sha = head(1)
    github.graphql = AsyncMock(
        return_value={
            "repository": {
                "object": {
                    "oid": sha,
                    "statusCheckRollup": {
                        "contexts": commit_page(
                            [
                                gql_check("e2e", "CANCELLED", job=501, run=77),
                                gql_check("lint", None, "IN_PROGRESS", job=502, run=78),
                                gql_check("external-scan", "FAILURE", job=503),
                                {"__typename": "StatusContext", "context": "deploy", "state": "ERROR"},
                            ]
                        )
                    },
                }
            }
        }
    )
    result = await github.check_runs(REPO, sha)
    assert result == [
        {"name": "e2e", "type": "check", "outcome": "CANCELLED", "job_id": 501, "run_id": 77},
        {"name": "lint", "type": "check", "outcome": "PENDING", "job_id": 502, "run_id": 78},
        {"name": "external-scan", "type": "check", "outcome": "FAILURE", "job_id": 503, "run_id": None},
        {"name": "deploy", "type": "status", "outcome": "ERROR", "job_id": None, "run_id": None},
    ]
    query, variables = github.graphql.await_args.args
    assert query is not AUTO_MERGE_QUERY and query is github_module.LANE_CHECKS_QUERY
    compact = " ".join(query.split())
    assert "databaseId" in compact and "workflowRun { databaseId }" in compact
    assert variables == {"owner": "o", "name": "r", "oid": sha}


async def test_check_runs_refuses_a_partial_list(tmp_path):
    github = GitHub(tmp_path / "token")
    nodes = [gql_check("lint", job=1, run=2)] * 100
    github.graphql = AsyncMock(
        return_value={
            "repository": {"object": {"statusCheckRollup": {"contexts": commit_page(nodes, total=101)}}}
        }
    )
    with pytest.raises(RuntimeError) as caught:
        await github.check_runs(REPO, head(1))
    assert str(caught.value) == "More than 100 checks on 1111111; refusing a partial list"


async def test_check_runs_of_a_commit_without_checks_is_empty(tmp_path):
    github = GitHub(tmp_path / "token")
    github.graphql = AsyncMock(
        return_value={"repository": {"object": {"oid": head(1), "statusCheckRollup": None}}}
    )
    assert await github.check_runs(REPO, head(1)) == []


async def test_check_runs_of_an_unknown_commit_is_refused(tmp_path):
    github = GitHub(tmp_path / "token")
    github.graphql = AsyncMock(return_value={"repository": {"object": None}})
    with pytest.raises(RuntimeError) as caught:
        await github.check_runs(REPO, head(1))
    assert str(caught.value) == "GitHub returned no commit 1111111 of o/r"


async def test_branch_checks_reads_the_tip_and_its_outcomes(tmp_path):
    from localci import github as github_module

    github = GitHub(tmp_path / "token")
    github.graphql = AsyncMock(
        return_value={
            "repository": {
                "ref": {
                    "target": {
                        "oid": STAGING_TIP,
                        "statusCheckRollup": {
                            "contexts": commit_page(
                                [
                                    {
                                        "__typename": "CheckRun",
                                        "name": "image-scan-slim",
                                        "status": "COMPLETED",
                                        "conclusion": "FAILURE",
                                    },
                                    {
                                        "__typename": "CheckRun",
                                        "name": "e2e",
                                        "status": "QUEUED",
                                        "conclusion": None,
                                    },
                                    {"__typename": "StatusContext", "context": "deploy", "state": "SUCCESS"},
                                ]
                            )
                        },
                    }
                }
            }
        }
    )
    assert await github.branch_checks(REPO, STAGING) == {
        "oid": STAGING_TIP,
        "outcomes": [("image-scan-slim", "FAILURE"), ("e2e", "PENDING"), ("deploy", "SUCCESS")],
    }
    query, variables = github.graphql.await_args.args
    assert query is not AUTO_MERGE_QUERY and query is github_module.LANE_BRANCH_QUERY
    assert variables == {"owner": "o", "name": "r", "ref": "refs/heads/dep_test"}


async def test_branch_checks_of_a_tip_without_checks_has_no_outcomes(tmp_path):
    github = GitHub(tmp_path / "token")
    github.graphql = AsyncMock(
        return_value={"repository": {"ref": {"target": {"oid": STAGING_TIP, "statusCheckRollup": None}}}}
    )
    assert await github.branch_checks(REPO, STAGING) == {"oid": STAGING_TIP, "outcomes": []}


async def test_branch_checks_refuses_a_partial_list_and_a_missing_branch(tmp_path):
    github = GitHub(tmp_path / "token")
    nodes = [{"__typename": "StatusContext", "context": "x", "state": "SUCCESS"}] * 100
    github.graphql = AsyncMock(
        return_value={
            "repository": {
                "ref": {
                    "target": {
                        "oid": STAGING_TIP,
                        "statusCheckRollup": {"contexts": commit_page(nodes, total=101)},
                    }
                }
            }
        }
    )
    with pytest.raises(RuntimeError) as caught:
        await github.branch_checks(REPO, STAGING)
    assert str(caught.value) == "More than 100 checks on dep_test; refusing a partial list"
    github.graphql = AsyncMock(return_value={"repository": {"ref": None}})
    with pytest.raises(RuntimeError) as caught:
        await github.branch_checks(REPO, STAGING)
    assert str(caught.value) == "GitHub returned no branch dep_test of o/r"


async def test_a_failed_lane_read_raises_githubs_error_unchanged(tmp_path):
    github = GitHub(tmp_path / "token")
    error = GitHubError(502, "POST", "graphql")
    github.graphql = AsyncMock(side_effect=error)
    with pytest.raises(GitHubError) as caught:
        await github.branch_checks(REPO, STAGING)
    assert caught.value is error
    with pytest.raises(GitHubError) as caught:
        await github.check_runs(REPO, head(1))
    assert caught.value is error


# ---------------------------------------------------------------- at most three branch updates per pull request


H1, H2, H3 = "a1" * 20, "a2" * 20, "a3" * 20
PUSHED = "c" * 40


def update_made(before: str, after: str, outcome: str = "updated") -> dict:
    return {"kind": "update", "head_before": before, "head_after": after, "outcome": outcome, "summary": ""}


def test_stale_after_three_updates_by_my_ci_is_not_updated_again():
    """Each update makes a new head, so "one update per head" alone bounds nothing: my-ci
    updates a pull request at most three times since a head someone else pushed."""
    history = [update_made(head(1), H1), update_made(H1, H2), update_made(H2, H3)]
    diagnosis = classify(failing(1, "lint", sha=H3, baseRefOid=OLD_TIP), history=history)
    assert (diagnosis.klass, diagnosis.remedy, diagnosis.checks) == ("stale", "", ("lint",))


def test_two_updates_by_my_ci_leave_room_for_a_third():
    history = [update_made(head(1), H1), update_made(H1, H2)]
    diagnosis = classify(failing(1, "lint", sha=H2, baseRefOid=OLD_TIP), history=history)
    assert (diagnosis.klass, diagnosis.remedy) == ("stale", "update")


def test_an_update_that_failed_transiently_does_not_count_towards_the_three():
    history = [
        update_made(head(1), "", "retry"),
        update_made(head(1), H1),
        update_made(H1, H2),
    ]
    diagnosis = classify(failing(1, "lint", sha=H2, baseRefOid=OLD_TIP), history=history)
    assert (diagnosis.klass, diagnosis.remedy) == ("stale", "update")


@pytest.mark.parametrize("outcome", ["head-moved", "error", "running"])
def test_an_update_request_that_was_sent_counts_towards_the_three(outcome):
    """The third update went out for H2 and made no head; my-ci's fix then pushed H3. The
    count follows every head my-ci made, whatever kind of attempt made it."""
    fix = {"kind": "fix", "head_before": H2, "head_after": H3, "outcome": "pushed", "summary": ""}
    history = [update_made(head(1), H1), update_made(H1, H2), update_made(H2, "", outcome), fix]
    diagnosis = classify(failing(1, "lint", sha=H3, baseRefOid=OLD_TIP), history=history)
    assert (diagnosis.klass, diagnosis.remedy) == ("stale", "")


def test_a_head_someone_else_pushed_starts_the_count_again():
    history = [update_made(head(1), H1), update_made(H1, H2), update_made(H2, H3)]
    diagnosis = classify(failing(1, "lint", sha=PUSHED, baseRefOid=OLD_TIP), history=history)
    assert (diagnosis.klass, diagnosis.remedy) == ("stale", "update")


# ---------------------------------------------------------------- interrupted jobs are not evidence of a base-wide failure


def test_two_prs_sharing_only_a_cancelled_job_are_each_flaky():
    """A runner outage cancels the same job on several pull requests: that says nothing about
    the staging branch, so each is re-run rather than called base-wide."""
    pr = failing(1, "e2e", outcome="CANCELLED")
    diagnosis = classify(pr, peers=[failing(2, "e2e", outcome="CANCELLED")], runs=runs_of(pr, {"e2e": 77}))
    assert (diagnosis.klass, diagnosis.remedy, diagnosis.run_ids) == ("flaky", "rerun", (77,))


@pytest.mark.parametrize("conclusion", FLAKY)
def test_interrupted_jobs_on_threshold_prs_are_not_base_wide(conclusion):
    pr = failing(1, "e2e", outcome=conclusion)
    peers = [failing(n, "e2e", outcome=conclusion) for n in (2, 3, 4)]
    assert classify(pr, peers=peers, runs=runs_of(pr, {"e2e": 77})).klass == "flaky"


def test_a_check_that_plainly_fails_on_several_prs_stays_base_wide():
    peers = [failing(2, "e2e"), failing(3, "e2e")]
    diagnosis = classify(failing(1, "e2e"), peers=peers)
    assert (diagnosis.klass, diagnosis.shared) == ("base-wide", 3)


def test_only_plain_failures_count_towards_the_threshold():
    """The same check fails plainly on two pull requests and is cancelled on two: 2 of 4 is
    below the threshold of 3."""
    peers = [
        failing(2, "e2e"),
        failing(3, "e2e", outcome="CANCELLED"),
        failing(4, "e2e", outcome="TIMED_OUT"),
    ]
    assert classify(failing(1, "e2e"), peers=peers).klass == "own"


def test_a_cancelled_pr_beside_threshold_plain_failures_is_base_wide():
    """Three pull requests fail the check plainly: it is the staging branch's, so the one
    where it was cancelled is not re-run against it."""
    pr = failing(1, "e2e", outcome="CANCELLED")
    peers = [failing(n, "e2e") for n in (2, 3, 4)]
    diagnosis = classify(pr, peers=peers, runs=runs_of(pr, {"e2e": 77}))
    assert (diagnosis.klass, diagnosis.shared) == ("base-wide", 3)


def test_all_of_them_counts_only_plain_failures():
    """Two routed pull requests, one plain failure and one cancelled job: not "all of them"."""
    plain, cancelled = failing(1, "e2e"), failing(2, "e2e", outcome="CANCELLED")
    assert classify(plain, peers=[cancelled]).klass == "own"
    assert classify(cancelled, peers=[plain], runs=runs_of(cancelled, {"e2e": 78})).klass == "flaky"
