"""The shared gate (spec §7.1; plan 0002 D1–D3, D6, W1.1).

``head_refusal`` is extracted from ``merge_refusal`` (``localci/auto_merge.py``) and
``lane_refusal`` (``localci/lanes.py``) is the staging-branch test plus ``head_refusal``
with the lane's ``ignore_checks``. ``tests/test_auto_merge.py`` stays the proof that
``merge_refusal`` did not change; the tests below pin the new functions and that both
gates agree wherever they overlap. The new names are imported inside each test so the
file collects before they exist.
"""

import json

import pytest

from localci.auto_merge import AutoMergeConfig, local_refusal, merge_refusal
from tests.lane_fakes import STAGING, STAGING_TIP, check, head, repository, staged, status

REPO = "o/r"
HEAD = head(1)
OTHER = "c" * 40


def lane_dict(**fields) -> dict:
    """A lane as ``repo_lanes`` returns it: validated, defaults filled in."""
    from localci.lanes import repo_lanes

    value = {
        "id": "deps",
        "enabled": True,
        "staging_branch": STAGING,
        "match": [{"authors": ["dependabot[bot]"]}],
    }
    (lane,) = repo_lanes({"lanes": [{**value, **fields}]})
    return lane


IGNORING = {"green": {"ignore_checks": ["mergecraft review", "mergecraft-approval"]}}


def gate(pr, *, lane=None, repo=None, **kwargs):
    from localci.lanes import lane_refusal

    return lane_refusal(
        pr,
        lane if lane is not None else lane_dict(),
        repo=REPO,
        repository=repo if repo is not None else repository(),
        **kwargs,
    )


# ---------------------------------------------------------------- lane_refusal (W1.1)


def test_a_green_pr_on_the_staging_branch_passes():
    assert gate(staged(1)) is None


@pytest.mark.parametrize(
    ("pr", "lane_fields", "reason"),
    [
        (staged(1, baseRefName="main"), {}, "targets main, not the staging branch dep_test"),
        (staged(1, baseRefName=None), {}, "targets an unknown branch, not the staging branch dep_test"),
        # The staging-branch test comes first, as the default-branch test does in merge_refusal.
        (
            staged(1, baseRefName="main", isDraft=True),
            {},
            "targets main, not the staging branch dep_test",
        ),
        (staged(1, isDraft=True), {}, "draft"),
        (
            staged(1, isCrossRepository=True, headRepository={"nameWithOwner": "fork/r"}),
            {},
            "not a same-repository pull request",
        ),
        (staged(1, headRepository={"nameWithOwner": "fork/r"}), {}, "not a same-repository pull request"),
        (staged(1, headRepository=None), {}, "not a same-repository pull request"),
        (staged(1, headRefOid="x"), {}, "no head commit"),
        # The checks are for another commit than the head.
        (staged(1, headRefOid=OTHER), {}, "no head commit"),
        (staged(1, commits={"nodes": []}), {}, "no head commit"),
        (
            staged(1, checks=[check()] * 100, total=101),
            {},
            "more than 100 checks on the head; cannot confirm them all",
        ),
        # Ignoring a check never makes a partial list complete.
        (
            staged(1, checks=[check()] * 99 + [check("mergecraft review", "FAILURE")], total=101),
            IGNORING,
            "more than 100 checks on the head; cannot confirm them all",
        ),
        (staged(1, checks=[]), {}, "no check has passed yet"),
        (
            staged(1, checks=[check(conclusion="SKIPPED"), check("b", "NEUTRAL")]),
            {},
            "no check has passed yet",
        ),
        (
            staged(1, checks=[check(), check("lint", None, "IN_PROGRESS")]),
            {},
            "checks pending or failing: lint pending",
        ),
        (
            staged(1, checks=[check(), status("deploy", "PENDING")]),
            {},
            "checks pending or failing: deploy pending",
        ),
        (
            staged(1, checks=[check(), check("lint", "FAILURE")]),
            {},
            "checks pending or failing: lint failure",
        ),
        (
            staged(1, checks=[check(), check("lint", "FAILURE"), check("e2e", "TIMED_OUT")]),
            {},
            "checks pending or failing: e2e timed_out, lint failure",
        ),
        (
            staged(1, checks=[check(), status("deploy", "ERROR")]),
            {},
            "checks pending or failing: deploy error",
        ),
        # Ignored names are exact: a similar name is still required.
        (
            staged(1, checks=[check(), check("mergecraft review (pull_request)", "FAILURE")]),
            IGNORING,
            "checks pending or failing: mergecraft review (pull_request) failure",
        ),
        # Everything ignored: nothing has passed (D2).
        (
            staged(1, checks=[check("mergecraft review", "SUCCESS")]),
            IGNORING,
            "no check has passed yet",
        ),
        (
            staged(
                1, checks=[check("mergecraft review", "FAILURE"), status("mergecraft-approval", "PENDING")]
            ),
            IGNORING,
            "no check has passed yet",
        ),
        # An ignored failure does not hide a real pending check.
        (
            staged(1, checks=[check(), check("mergecraft review", "FAILURE"), check("lint", None, "QUEUED")]),
            IGNORING,
            "checks pending or failing: lint pending",
        ),
        (
            staged(1, mergeable="UNKNOWN"),
            {},
            "GitHub has not worked out whether it can merge yet (UNKNOWN); retrying next interval",
        ),
        (
            staged(1, mergeable=None),
            {},
            "GitHub has not worked out whether it can merge yet (UNKNOWN); retrying next interval",
        ),
        (staged(1, mergeable="CONFLICTING"), {}, "GitHub reports it CONFLICTING"),
        (staged(1, mergeable="MERGEABLE"), {}, None),
        # Checks are tested before mergeability.
        (
            staged(1, checks=[check(), check("lint", "FAILURE")], mergeable="CONFLICTING"),
            {},
            "checks pending or failing: lint failure",
        ),
        # The lane's merge method (D6).
        (staged(1), {"merge": {"method": "rebase"}}, "the repository does not allow rebase merges"),
        (staged(1), {"merge": {"method": "merge"}}, None),
        # A label is not part of the lane gate: matching is the router's job.
        (staged(1, labels=()), {}, None),
    ],
    ids=[
        "wrong-base",
        "no-base",
        "wrong-base-before-draft",
        "draft",
        "fork",
        "head-elsewhere",
        "head-deleted",
        "bad-head",
        "checks-of-another-commit",
        "no-commit",
        "more-than-100-checks",
        "more-than-100-checks-ignoring",
        "no-checks",
        "nothing-succeeded",
        "pending-check-run",
        "pending-status",
        "failing",
        "two-failing-sorted",
        "status-error",
        "ignore-is-exact",
        "everything-ignored",
        "everything-ignored-failing",
        "ignored-failure-real-pending",
        "unknown",
        "mergeable-null",
        "conflicting",
        "mergeable",
        "checks-before-mergeable",
        "method-not-allowed",
        "method-allowed",
        "no-label-needed",
    ],
)
def test_each_lane_refusal(pr, lane_fields, reason):
    assert gate(pr, lane=lane_dict(**lane_fields)) == reason


@pytest.mark.parametrize(
    "checks",
    [
        [check(), check("mergecraft review", "FAILURE")],
        [check(), check("mergecraft review", "CANCELLED"), status("mergecraft-approval", "PENDING")],
        [check(), status("mergecraft-approval", "ERROR")],
    ],
    ids=["failing-check-run", "cancelled-and-pending-status", "status-error"],
)
def test_a_check_the_lane_ignores_does_not_hold_the_merge(checks):
    pr = staged(1, checks=checks)
    assert gate(pr, lane=lane_dict(**IGNORING)) is None
    assert gate(pr) is not None  # Without the ignore list the same PR is refused.


def test_the_gate_uses_the_lanes_own_staging_branch():
    lane = lane_dict(staging_branch="staging/deps")
    assert gate(staged(1), lane=lane) == "targets dep_test, not the staging branch staging/deps"
    assert gate(staged(1, baseRefName="staging/deps"), lane=lane) is None


# ---------------------------------------------------------------- my-ci's own run (D3)


def run(state="success", sha=HEAD, base=STAGING_TIP, review=("success", "major")):
    steps = [{"name": "CI", "state": "success"}]
    if review:
        steps.append({"name": "mergeCraft", "state": review[0], "review_failure_threshold": review[1]})
    return {"head": sha, "base": base, "state": state, "steps": json.dumps(steps)}


LOCALLY_GREEN = [check(), status()]


@pytest.mark.parametrize(
    ("latest", "review", "threshold", "reason"),
    [
        (None, False, "major", "my-ci has not run this pull request yet"),
        (run(sha=OTHER), False, "major", "my-ci has not finished a run of head 1111111 on base eeeeeee yet"),
        # The staging branch moved after my-ci's run: its run is of the old tip.
        (
            run(base="b" * 40),
            False,
            "major",
            "my-ci has not finished a run of head 1111111 on base eeeeeee yet",
        ),
        (run("failure"), False, "major", "my-ci's run of this revision is failure"),
        (run("running"), False, "major", "my-ci's run of this revision is running"),
        (run(review=("failure", "major")), True, "major", "mergeCraft review is failure"),
        (
            run(review=("success", "major")),
            True,
            "minor",
            "mergeCraft review ran with the major threshold; the repository now fails at minor",
        ),
        (run(), True, "major", None),
    ],
    ids=[
        "missing",
        "other-head",
        "other-base",
        "failed",
        "running",
        "review-failed",
        "below-threshold",
        "passed",
    ],
)
def test_my_cis_own_run_is_judged_against_the_staging_tip(latest, review, threshold, reason):
    local = local_refusal(latest, head=HEAD, base=STAGING_TIP, review=review, threshold=threshold)
    assert gate(staged(1, checks=LOCALLY_GREEN), local=local, require_my_ci=True) == reason


def test_my_ci_result_is_required_on_the_head_when_the_repository_runs_here():
    pr = staged(1, checks=[check()])
    assert gate(pr) is None
    assert gate(pr, require_my_ci=True) == "no my-ci result on head 1111111 yet"
    assert gate(staged(1, checks=LOCALLY_GREEN), require_my_ci=True) is None


def test_my_cis_run_is_consulted_after_the_checks_and_before_mergeability():
    missing = "my-ci has not run this pull request yet"
    pending = staged(1, checks=[*LOCALLY_GREEN, check("lint", None, "IN_PROGRESS")])
    assert gate(pending, local=missing) == "checks pending or failing: lint pending"
    assert gate(staged(1, mergeable="UNKNOWN"), local=missing) == missing


# ---------------------------------------------------------------- head_refusal (D1)


def heads(pr, **kwargs):
    from localci.auto_merge import head_refusal

    return head_refusal(pr, repo=REPO, repository=kwargs.pop("repo", repository()), **kwargs)


def default_branch_pr(**fields):
    """A pull request auto-merge would consider: on the default branch, labelled."""
    return staged(1, baseRefName="main", labels=("execution-files",), **fields)


CONFIG = AutoMergeConfig(enabled=True).model_dump()


@pytest.mark.parametrize(
    "pr",
    [
        default_branch_pr(),
        default_branch_pr(isDraft=True),
        default_branch_pr(isCrossRepository=True),
        default_branch_pr(headRefOid="x"),
        default_branch_pr(checks=[check()] * 100, total=101),
        default_branch_pr(checks=[]),
        default_branch_pr(checks=[check(), check("lint", None, "IN_PROGRESS")]),
        default_branch_pr(checks=[check(), check("lint", "FAILURE")]),
        default_branch_pr(mergeable="UNKNOWN"),
        default_branch_pr(mergeable="CONFLICTING"),
    ],
    ids=[
        "green",
        "draft",
        "fork",
        "no-head",
        "over-100",
        "no-checks",
        "pending",
        "failing",
        "unknown",
        "conflicting",
    ],
)
@pytest.mark.parametrize("method", ["merge", "squash", "rebase"])
@pytest.mark.parametrize("require_my_ci", [False, True])
def test_head_refusal_is_merge_refusal_without_the_base_and_label_tests(pr, method, require_my_ci):
    expected = merge_refusal(
        pr,
        repo=REPO,
        config={**CONFIG, "method": method},
        repository=repository(),
        require_my_ci=require_my_ci,
    )
    assert heads(pr, method=method, require_my_ci=require_my_ci) == expected


def test_head_refusal_has_no_base_or_label_test():
    pr = staged(1, baseRefName="anything", labels=())
    assert heads(pr, method="squash") is None


def test_head_refusal_passes_local_through_after_the_checks():
    assert heads(staged(1), method="squash", local="my-ci's run of this revision is failure") == (
        "my-ci's run of this revision is failure"
    )


def test_head_refusal_drops_ignored_outcomes_before_the_check_tests():
    pr = staged(1, checks=[check(), check("mergecraft review", "FAILURE")])
    assert heads(pr, method="squash") == "checks pending or failing: mergecraft review failure"
    assert heads(pr, method="squash", ignore=frozenset({"mergecraft review"})) is None
    only_ignored = staged(1, checks=[check("mergecraft review")])
    assert heads(only_ignored, method="squash", ignore=frozenset({"mergecraft review"})) == (
        "no check has passed yet"
    )


def test_merge_refusal_keeps_its_signature_and_ignores_nothing():
    """D1: auto-merge has no ignore list, so a failing check named like a lane's ignored
    check still refuses a default-branch merge."""
    pr = default_branch_pr(checks=[check(), check("mergecraft review", "FAILURE")])
    assert merge_refusal(pr, repo=REPO, config=CONFIG, repository=repository()) == (
        "checks pending or failing: mergecraft review failure"
    )
