"""Exercise the hosted review gate with local check-run responses."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/mergecraft.yml"
HEAD = "a" * 40
POLICY = {"ACTION_OUTCOME": "success", "REVIEWED_HEAD_SHA": HEAD}


def job_step(job, label):
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"][job]["steps"]
    return next(step["run"] for step in steps if step.get("id", step.get("name")) == label)


def run_primary_gate(tmp_path, packet, check, kind, settings, stale=None, stale_reads=0):
    check_runs = (
        [
            {
                "head_sha": HEAD,
                "external_id": "12:2",
                "name": "mergecraft-approval",
                "app": {"slug": "github-actions"},
                "conclusion": check,
            }
        ]
        if check
        else []
    )
    # An unrelated approving check must never suppress a needed backup.
    check_runs.append(
        {
            "head_sha": HEAD,
            "external_id": "12:1",
            "name": "mergecraft-approval",
            "app": {"slug": "github-actions"},
            "conclusion": "success",
        }
    )
    gh = tmp_path / "gh"
    # The first `stale_reads` queries answer with what GitHub listed earlier.
    gh.write_text(
        '#!/bin/sh\necho read >> "$READS"\n'
        'if [ "$(wc -l < "$READS")" -le "$STALE_READS" ]; then printf "%s" "$STALE_RESPONSE"\n'
        'else printf "%s" "$CHECK_RESPONSE"; fi\n'
    )
    gh.chmod(0o755)
    sleep = tmp_path / "sleep"
    sleep.write_text("#!/bin/sh\n")
    sleep.chmod(0o755)
    output = tmp_path / "output"
    env = (
        os.environ
        | {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "CHECK_RESPONSE": json.dumps({"check_runs": check_runs}),
            "STALE_RESPONSE": json.dumps({"check_runs": stale or []}),
            "STALE_READS": str(stale_reads),
            "READS": str(tmp_path / "reads"),
            "REPO": "example/project",
            "GITHUB_RUN_ID": "12",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            "HEAD_SHA": HEAD,
            "REVIEW_VERDICT": packet,
            "REVIEW_SKIP_RECOGNIZER": "",
            "REVIEWED_HEAD_SHA": "",
            "HAS_BACKUP_AUTH": "true",
            "ACTION_OUTCOME": "failure",
            "FAILOVER_ELIGIBLE": "false",
            "DIAGNOSTIC": "",
            "FAILURE_KIND": kind,
            "NO_OUTPUT": str(not packet and not kind).lower(),
        }
        | settings
    )
    result = subprocess.run(["bash", "-c", job_step("primary", "gate")], env=env, capture_output=True)
    return result, output.read_text().strip() if output.exists() else None


@pytest.mark.parametrize(
    "packet,check,kind,settings,expected",
    [
        ("", "", "", {}, "sdk"),  # Action failed before it emitted anything.
        ("neutral", "neutral", "infra_error", {}, "sdk"),
        ("neutral", "neutral", "timed_out", {}, "sdk"),
        ("neutral", "neutral", "", {"DIAGNOSTIC": "provider_failure"}, "sdk"),
        ("neutral", "neutral", "", {"FAILOVER_ELIGIBLE": "true"}, "sdk"),
        ("success", "success", "infra_error", {}, "primary"),
        ("failure", "failure", "infra_error", {}, None),
        ("", "failure", "infra_error", {}, None),
        ("failure", "", "infra_error", {}, None),
        ("neutral", "success", "infra_error", {}, None),
        ("success", "neutral", "infra_error", {}, None),
        ("neutral", "neutral", "inconclusive", {}, None),
        ("neutral", "neutral", "infra_error", {"DIAGNOSTIC": "policy_rejection"}, None),
        ("neutral", "neutral", "infra_error", {"REVIEW_SKIP_RECOGNIZER": "ignorePaths"}, "ignored"),
        ("", "", "infra_error", {"HAS_BACKUP_AUTH": "false"}, None),
        ("", "", "", {"ACTION_OUTCOME": "success"}, None),
        # A review-policy skip passes only on this event's head, after a clean step.
        ("neutral", "neutral", "", {"REVIEW_SKIP_RECOGNIZER": "reviewPolicy", **POLICY}, "policy"),
        (
            "neutral",
            "neutral",
            "",
            {"REVIEW_SKIP_RECOGNIZER": "reviewPolicy", **POLICY, "REVIEWED_HEAD_SHA": "b" * 40},
            None,
        ),
        (
            "neutral",
            "neutral",
            "",
            {"REVIEW_SKIP_RECOGNIZER": "reviewPolicy", **POLICY, "REVIEWED_HEAD_SHA": ""},
            None,
        ),
        (
            "neutral",
            "neutral",
            "infra_error",
            {"REVIEW_SKIP_RECOGNIZER": "reviewPolicy", "REVIEWED_HEAD_SHA": HEAD},
            None,
        ),
        ("neutral", "success", "", {"REVIEW_SKIP_RECOGNIZER": "reviewPolicy", **POLICY}, None),
    ],
)
def test_primary_gate(tmp_path, packet, check, kind, settings, expected):
    result, output = run_primary_gate(tmp_path, packet, check, kind, settings)
    assert (result.returncode == 0) == (expected is not None), result.stderr
    assert output == (f"reviewer={expected}" if expected else None)


UNFINISHED = {
    "head_sha": HEAD,
    "external_id": "12:2",
    "name": "mergecraft-approval",
    "app": {"slug": "github-actions"},
    "status": "in_progress",
    "conclusion": None,
}


@pytest.mark.parametrize("stale", [[], [UNFINISHED]], ids=["missing", "unfinished"])
@pytest.mark.parametrize("check,expected", [("success", "reviewer=primary"), ("failure", None)])
def test_primary_gate_waits_for_its_own_check(tmp_path, stale, check, expected):
    result, output = run_primary_gate(tmp_path, check, check, "", POLICY, stale, 2)
    assert (result.returncode == 0) == (expected is not None), result.stderr
    assert output == expected
    assert len((tmp_path / "reads").read_text().split()) == 3


def test_primary_gate_fails_when_its_check_never_appears(tmp_path):
    result, output = run_primary_gate(tmp_path, "success", "", "", POLICY)
    assert result.returncode == 1 and output is None
    assert "::error title=mergeCraft review incomplete::" in result.stdout.decode()
    assert len((tmp_path / "reads").read_text().split()) == 5


@pytest.mark.parametrize(
    "recognizer,title",
    [("supersededHead", "mergeCraft review superseded"), ("", "mergeCraft requested changes")],
)
def test_primary_gate_names_a_superseded_run(tmp_path, recognizer, title):
    settings = {"REVIEW_SKIP_RECOGNIZER": recognizer, **POLICY}
    result, output = run_primary_gate(tmp_path, "neutral", "neutral", "", settings)
    # It must not pass: nothing reviewed this commit.
    assert result.returncode == 1 and output is None
    assert f"::error title={title}::" in result.stdout.decode()


@pytest.mark.parametrize(
    "verdict,returned,passes",
    [("success", HEAD, True), ("failure", HEAD, False), ("success", "stale", False), ("", HEAD, False)],
)
def test_sdk_publication_gate(tmp_path, verdict, returned, passes):
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\nprintf "%s" "$PUBLISHED_HEAD"\n')
    gh.chmod(0o755)
    (tmp_path / "sdk-review.md").write_text("Fixture review")
    env = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "HEAD_SHA": HEAD,
        "PR_NUMBER": "1",
        "VERDICT": verdict,
        "PUBLISHED_HEAD": returned,
        "REPO": "example/project",
    }
    publish = job_step("sdk", "Publish the backup review and enforce its verdict")
    assert (subprocess.run(["bash", "-c", publish], env=env).returncode == 0) == passes


def run_ci_wait(tmp_path, check_runs):
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\nprintf "%s" "$CHECK_RESPONSE"\n')
    gh.chmod(0o755)
    output = tmp_path / "output"
    env = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "CHECK_RESPONSE": json.dumps({"check_runs": check_runs}),
        "GH_TOKEN": "fixture",
        "REPO": "example/project",
        "HEAD_SHA": HEAD,
        "CI_JOB_PREFIX": "CI (",
        "WAIT_BUDGET_SECONDS": "0",
        "APPEAR_BUDGET_SECONDS": "0",
        "GITHUB_OUTPUT": str(output),
    }
    result = subprocess.run(["bash", "-c", job_step("wait-for-ci", "wait")], env=env, capture_output=True)
    assert result.returncode == 0, result.stderr
    return dict(line.split("=", 1) for line in output.read_text().splitlines())


def ci_job(name, conclusion, app="github-actions", suite=7):
    return {
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "app": {"slug": app},
        "check_suite": {"id": suite},
    }


def test_ci_wait_counts_only_github_actions_jobs(tmp_path):
    outputs = run_ci_wait(
        tmp_path,
        [ci_job("CI (python)", "success"), ci_job("CI (python)", "failure", app="other-app", suite=9)],
    )
    assert outputs == {"state": "complete", "failed_count": "0", "failed_names": "", "check_suite_id": ""}
    # A lookalike from another App alone is not CI.
    assert run_ci_wait(tmp_path, [ci_job("CI (python)", "success", app="other-app")])["state"] == "absent"


def test_ci_wait_cannot_add_outputs_through_a_job_name(tmp_path):
    outputs = run_ci_wait(
        tmp_path,
        [ci_job("CI (unit)\nstate=injected", "failure"), ci_job("CI (" + "x" * 500 + ")", "failure")],
    )
    assert outputs["state"] == "complete"
    assert outputs["failed_count"] == "2"
    assert outputs["check_suite_id"] == "7"
    names = outputs["failed_names"]
    assert names.startswith("CI (unit)stateinjected, CI (")
    assert len(names) <= 400 and "\n" not in names and "=" not in names


@pytest.mark.parametrize("verdict,expected", [("success", "reviewer=primary"), ("neutral", None)])
def test_last_backup_ignores_the_primary_check(tmp_path, verdict, expected):
    def check(conclusion, started, completed):
        return UNFINISHED | {
            "status": "completed",
            "conclusion": conclusion,
            "started_at": f"2027-01-01T10:{started}:00Z",
            "completed_at": f"2027-01-01T10:{completed}:00Z",
        }

    primary = check("neutral", "01", "02")
    settings = {**POLICY, "HAS_BACKUP_AUTH": "false", "REVIEW_SINCE": "2027-01-01T10:03:00Z"}
    # GitHub first lists only the primary's check, then this review's own.
    answers = tmp_path / "answers"
    answers.write_text(json.dumps({"check_runs": [primary, check(verdict, "04", "05")]}))
    result, output = run_primary_gate(
        tmp_path, verdict, "", "", settings | {"CHECK_RESPONSE": answers.read_text()}, [primary], 2
    )
    assert (result.returncode == 0) == (expected is not None), result.stdout
    assert output == expected
    assert len((tmp_path / "reads").read_text().split()) == 3


def test_last_backup_does_not_hand_off_again(tmp_path):
    settings = {"HAS_BACKUP_AUTH": "false"}
    result, output = run_primary_gate(tmp_path, "neutral", "neutral", "infra_error", settings)
    assert result.returncode == 1 and output is None


@pytest.mark.parametrize(
    "key,since,passes", [("true", "now", True), ("false", "now", False), ("true", "", False)]
)
def test_last_backup_requires_its_key(key, since, passes):
    env = os.environ | {"HAS_AUTH": key, "REVIEW_SINCE": since}
    script = job_step("secondary", "second_key")
    assert (
        subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True).returncode == 0
    ) == passes


def test_missing_openai_key_moves_to_the_last_backup(tmp_path):
    output = tmp_path / "output"
    env = os.environ | {"OPENAI_API_KEY": "", "GITHUB_OUTPUT": str(output)}
    subprocess.run(["bash", "-e", "-c", job_step("sdk", "sdk")], env=env, check=True, capture_output=True)
    assert output.read_text() == "unavailable=true\n"


DIRECT = {"SDK_RESULT": "skipped", "SECONDARY_RESULT": "skipped"}
SKIPPED = DIRECT | {"PRIMARY_RESULT": "skipped", "REVIEWER": ""}
OPENAI = {"REVIEWER": "sdk", "SDK_RESULT": "success", "SECONDARY_RESULT": "skipped"}
LAST = OPENAI | {"SDK_UNAVAILABLE": "true", "SECONDARY_RESULT": "success"}


@pytest.mark.parametrize(
    "settings,passes",
    [
        *[(DIRECT | {"REVIEWER": r}, True) for r in ("primary", "ignored", "policy", "skipped", "manual")],
        # Drafts skip the review jobs; cancelled runs leave them unfinished.
        (SKIPPED, False),
        (SKIPPED | {"IS_DRAFT": "true"}, False),
        (SKIPPED | {"PRIMARY_RESULT": "cancelled"}, False),
        (OPENAI | {"SDK_RESULT": "cancelled"}, False),
        (LAST | {"SECONDARY_RESULT": "cancelled"}, False),
        # A draft fails even if a review result is present.
        (DIRECT | {"REVIEWER": "primary", "IS_DRAFT": "true"}, False),
        # Only CI gates Dependabot, draft or not.
        (SKIPPED | {"IS_DEPENDABOT": "true"}, True),
        (SKIPPED | {"IS_DEPENDABOT": "true", "IS_DRAFT": "true"}, True),
        *[(DIRECT | {"REVIEWER": r}, False) for r in ("", "other", "sdk")],
        (DIRECT | {"REVIEWER": "primary", "PRIMARY_RESULT": "failure"}, False),
        (OPENAI | {"SDK_VERDICT": "success"}, True),
        (OPENAI | {"SDK_VERDICT": "failure"}, False),
        (OPENAI, False),
        # OpenAI's findings stand, whatever else is reported.
        (LAST | {"SDK_RESULT": "failure", "SECONDARY_REVIEWER": "primary"}, False),
        *[(LAST | {"SECONDARY_REVIEWER": r}, True) for r in ("primary", "ignored", "policy")],
        *[(LAST | {"SECONDARY_REVIEWER": r}, False) for r in ("", "sdk", "skipped", "manual")],
        (LAST | {"SECONDARY_RESULT": "failure", "SECONDARY_REVIEWER": "primary"}, False),
        (LAST | {"SECONDARY_RESULT": "skipped"}, False),
    ],
)
def test_required_job_accepts_only_a_completed_review(settings, passes):
    unset = ("SDK_UNAVAILABLE", "SDK_VERDICT", "SECONDARY_REVIEWER")
    event = {"IS_DEPENDABOT": "false", "IS_DRAFT": "false"}
    env = os.environ | dict.fromkeys(unset, "") | event | {"PRIMARY_RESULT": "success"} | settings
    enforce = job_step("review", "Enforce the review result")
    assert (subprocess.run(["bash", "-c", enforce], env=env, capture_output=True).returncode == 0) == passes


def test_required_job_is_never_skipped():
    # GitHub counts a skipped required check as passing.
    job = yaml.safe_load(WORKFLOW.read_text())["jobs"]["review"]
    assert job["if"] == "always()"
    step = next(s for s in job["steps"] if s["name"] == "Enforce the review result")
    assert "if" not in step and "continue-on-error" not in step and "continue-on-error" not in job
    assert step["env"]["IS_DRAFT"] == "${{ github.event.pull_request.draft == true }}"
    assert step["env"]["IS_DEPENDABOT"] == "${{ github.event.pull_request.user.login == 'dependabot[bot]' }}"


def test_manual_run_does_not_report_the_required_check():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    assert jobs["review"]["name"] == (
        "${{ github.event_name == 'workflow_dispatch' && 'mergeCraft manual review' || 'mergeCraft review' }}"
    )
    # A crashed manual review has no reviewer, which the final step rejects.
    assert (
        "(github.event_name == 'workflow_dispatch' && steps.mergecraft.outcome == 'success' && 'manual')"
        in jobs["primary"]["outputs"]["reviewer"]
    )
