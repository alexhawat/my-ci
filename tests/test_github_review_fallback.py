"""Exercise the hosted review gate with local check-run responses."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/mergecraft.yml"
HEAD = "a" * 40


def job_step(job, label):
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"][job]["steps"]
    return next(step["run"] for step in steps if step.get("id", step.get("name")) == label)


@pytest.mark.parametrize(
    "packet,check,kind,settings,expected",
    [
        ("", "", "", {}, "sdk"),  # Action failed before it emitted anything.
        ("neutral", "neutral", "infra_error", {}, "sdk"),
        ("neutral", "neutral", "timed_out", {}, "sdk"),
        ("neutral", "neutral", "", {"DIAGNOSTIC": "provider_failure"}, "sdk"),
        ("neutral", "neutral", "", {"FAILOVER_ELIGIBLE": "true"}, "sdk"),
        ("success", "success", "infra_error", {}, "claude"),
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
    ],
)
def test_claude_gate(tmp_path, packet, check, kind, settings, expected):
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
    gh.write_text('#!/bin/sh\nprintf "%s" "$CHECK_RESPONSE"\n')
    gh.chmod(0o755)
    output = tmp_path / "output"
    env = (
        os.environ
        | {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "CHECK_RESPONSE": json.dumps({"check_runs": check_runs}),
            "REPO": "example/project",
            "GITHUB_RUN_ID": "12",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            "HEAD_SHA": HEAD,
            "REVIEW_VERDICT": packet,
            "REVIEW_SKIP_RECOGNIZER": "",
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
    assert (result.returncode == 0) == (expected is not None), result.stderr
    assert (output.read_text().strip() if output.exists() else None) == (
        f"reviewer={expected}" if expected else None
    )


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
