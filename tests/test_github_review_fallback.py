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
            "HAS_SDK_AUTH": "true",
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
        ("", "", "infra_error", {"HAS_SDK_AUTH": "false"}, None),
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
    publish = job_step("review", "Publish the backup review and enforce its verdict")
    assert (subprocess.run(["bash", "-c", publish], env=env).returncode == 0) == passes


def usage(**limits):
    meters = {"rolling": "ok", "weekly": "ok", "monthly": "ok"} | limits
    return json.dumps({"usage": {name: {"status": status} for name, status in meters.items()}}) + "\n200"


OK, USED_UP = usage(), usage(weekly="rate-limited")
REFUSED = "{}\n403"


@pytest.mark.parametrize(
    "first,second,slot,asked",
    [
        (OK, OK, "1", 1),
        (USED_UP, OK, "2", 2),
        (usage(rolling="rate-limited"), OK, "2", 2),
        (usage(monthly="rate-limited"), OK, "2", 2),
        (REFUSED, OK, "2", 2),
        ("{}\n401", OK, "2", 2),
        # Nothing better to move to, so the first key keeps its own fallback.
        (USED_UP, USED_UP, "1", 2),
        (USED_UP, REFUSED, "1", 2),
        (USED_UP, "{}\n500", "1", 2),
        # An unclear answer about the first key does not move the review.
        ("{}\n500", OK, "1", 1),
        ("{}\n200", OK, "1", 1),
        ("not json\n200", OK, "1", 1),
        ("unreachable", OK, "1", 1),
        # With one key there is nothing to choose, and nothing is asked.
        (USED_UP, None, "1", 0),
        (None, OK, "2", 0),
    ],
)
def test_review_key_choice(tmp_path, first, second, slot, asked):
    curl = tmp_path / "curl"
    curl.write_text(
        '#!/bin/sh\nread -r header\necho "$*" >> "$CALLS"\n'
        'case "$header" in *first-key) reply="$FIRST_REPLY" ;; *second-key) reply="$SECOND_REPLY" ;; esac\n'
        '[ "$reply" != unreachable ] || exit 7\nprintf "%s" "$reply"\n'
    )
    curl.chmod(0o755)
    calls, output = tmp_path / "calls", tmp_path / "output"
    calls.touch()
    env = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "CALLS": str(calls),
        "GITHUB_OUTPUT": str(output),
        "FIRST_KEY": "first-key" if first else "",
        "SECOND_KEY": "second-key" if second else "",
        "FIRST_REPLY": first or "",
        "SECOND_REPLY": second or "",
    }
    script = job_step("primary", "go_key")
    result = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert output.read_text() == f"slot={slot}\n"
    assert calls.read_text().count("/inference/go/v1/usage") == asked
    # Neither key is printed or passed as a process argument.
    assert "-key" not in calls.read_text() + output.read_text() + result.stdout.replace("-key is", "")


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


@pytest.mark.parametrize(
    "reviewer,passes",
    [
        ("primary", True),
        ("sdk", True),
        ("ignored", True),
        ("policy", True),
        ("manual", True),
        ("", False),
        ("other", False),
    ],
)
def test_required_job_accepts_only_known_review_paths(reviewer, passes):
    enforce = job_step("review", "Enforce the primary result")
    env = os.environ | {"PRIMARY_RESULT": "success", "REVIEWER": reviewer}
    assert (subprocess.run(["bash", "-c", enforce], env=env, capture_output=True).returncode == 0) == passes
