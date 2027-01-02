"""GitHub metadata is necessary but cannot establish independent VM disposal."""

import json
import subprocess

import pytest

from scripts import check_ci_readiness as ci
from scripts import check_smoke_run as check

SHA = "a" * 40


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    identity = dict(
        repository=ci.REPO,
        workflow=".github/workflows/runtime-smoke.yml",
        event="schedule",
        ref="refs/heads/main",
        sha=SHA,
        run_id=123,
        attempt=1,
        job_id=456,
        runner_id=789,
        labels=["runtime-smoke-123-1"],
        environment="runtime-smoke",
    )
    receipt = dict(
        trusted_sha=SHA,
        job=identity,
        admission=identity.copy(),
        status="completed",
        conclusion="success",
        run_status="completed",
        run_conclusion="success",
        branches=["main"],
        token_scopes=["runtime-smoke"],
        jobs_on_vm=[456],
        stages=list(ci.STAGES),
        admitted_before_steps=True,
        ephemeral=True,
        deregistered=True,
        destroyed=True,
    )
    run = dict(
        repository={"full_name": ci.REPO},
        head_repository={"full_name": ci.REPO},
        path=identity["workflow"],
        head_branch="main",
        event="schedule",
        id=123,
        run_attempt=1,
        head_sha=SHA,
        status="completed",
        conclusion="success",
    )
    job = dict(
        id=456,
        run_id=123,
        run_attempt=1,
        name="smoke",
        head_sha=SHA,
        labels=identity["labels"],
        runner_id=789,
        status="completed",
        conclusion="success",
        steps=[dict(name="Check isolated runtime", status="completed", conclusion="success")],
    )
    pages = [{"total_count": 1, "jobs": [job]}]
    calls = []

    def get(command, **kwargs):
        assert command[:-1] == ["gh", "api", "--hostname", "github.com", "--method", "GET"]
        assert kwargs["timeout"] <= 30
        path = command[-1]
        calls.append(path)
        root = f"repos/{ci.REPO}/actions/runs/123"
        if path == root:
            data = run
        else:
            assert path.startswith(root + "/attempts/1/jobs?per_page=100&page=")
            data = pages[int(path.split("=")[-1]) - 1]
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(data))

    monkeypatch.setattr(subprocess, "run", get)

    def invoke(sha=SHA):
        path = tmp_path / "receipt.json"
        path.write_text(json.dumps(receipt))
        return check.main(["123", "1", sha, str(path)])

    return invoke, receipt, run, job, pages, calls


def test_complete(evidence, capsys):
    invoke, _, _, _, _, calls = evidence
    assert invoke() == 0
    assert len(calls) == 3 and calls[0] == calls[-1]
    assert capsys.readouterr().out == "smoke: verified\n"


@pytest.mark.parametrize(
    "field,value",
    [
        ("event", "workflow_dispatch"),
        ("head_branch", "test"),
        ("id", 321),
        ("path", ".github/workflows/other.yml"),
        ("run_attempt", 2),
        ("head_repository", {"full_name": "another/repo"}),
        ("head_sha", "b" * 40),
        ("status", "queued"),
        ("conclusion", "cancelled"),
    ],
)
def test_untrusted_or_incomplete_run(evidence, field, value):
    invoke, _, run, *_ = evidence
    run[field] = value
    assert invoke() == 1


def test_cancelled_schedule(evidence):
    # Sanitized shape of the cancelled schedule: no runner ever completed the job.
    invoke, _, run, job, *_ = evidence
    run["conclusion"] = "cancelled"
    job.update(conclusion="cancelled", runner_id=0, steps=[])
    assert invoke() == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("run_id", 124),
        ("run_attempt", True),
        ("id", 123),
        ("runner_id", 0),
        ("runner_id", 788),
        ("name", "other"),
        ("labels", ["runtime-smoke-123-2"]),
        ("head_sha", "b" * 40),
        ("status", "queued"),
        ("conclusion", "skipped"),
        ("steps", []),
    ],
)
def test_wrong_job(evidence, field, value):
    invoke, _, _, job, *_ = evidence
    job[field] = value
    assert invoke() == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("destroyed", False),
        ("deregistered", False),
        ("jobs_on_vm", [456, 457]),
        ("admitted_before_steps", False),
        ("stages", list(ci.STAGES[:-1])),
        ("stages", list(ci.STAGES[1:])),
        ("trusted_sha", "b" * 40),
        ("branches", ["*"]),
    ],
)
def test_independent_receipt(evidence, field, value):
    invoke, receipt, *_ = evidence
    receipt[field] = value
    assert invoke() == 1


def test_no_teardown(evidence):
    invoke, receipt, *_ = evidence
    del receipt["destroyed"]
    assert invoke() != 0


def test_attempt_races_and_partial_reads(evidence, monkeypatch):
    invoke, _, run, _, pages, calls = evidence
    get = subprocess.run

    def retry(command, **kwargs):
        if len(calls) == 2:
            run["run_attempt"] += 1
        return get(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", retry)
    assert invoke() == 1
    run["run_attempt"] = 1
    pages[0]["total_count"] = 2
    pages.append({"total_count": 2, "jobs": []})
    assert invoke() == 2


def test_extra_job_on_second_page(evidence):
    invoke, _, _, job, pages, _ = evidence
    pages[0]["total_count"] = 2
    pages.append({"total_count": 2, "jobs": [dict(job, id=457)]})
    assert invoke() == 1


@pytest.mark.parametrize(
    "error", [subprocess.CalledProcessError(1, ["private"]), subprocess.TimeoutExpired("gh", 30)]
)
def test_api_unavailable(evidence, monkeypatch, capsys, error):
    def deny(*args, **kwargs):
        raise error

    monkeypatch.setattr(subprocess, "run", deny)
    assert evidence[0]() == 2
    assert capsys.readouterr().out == "smoke: unknown\n"


def test_mismatched_admission_and_wrong_trusted_sha(evidence):
    invoke, receipt, *_ = evidence
    assert invoke("b" * 40) == 1
    receipt["admission"]["runner_id"] = 790
    assert invoke() == 1


def test_pagination_bound(evidence):
    invoke, _, _, job, pages, calls = evidence
    pages[:] = [{"total_count": check.MAX_PAGES + 1, "jobs": [job]}] * check.MAX_PAGES
    assert invoke() == 2
    assert len(calls) == 1 + check.MAX_PAGES


def test_skipped_step(evidence):
    invoke, _, _, job, *_ = evidence
    job["steps"][0]["conclusion"] = "skipped"
    assert invoke() == 1
