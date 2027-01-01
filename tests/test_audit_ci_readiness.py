import json
import os
import subprocess
import sys

import pytest

from scripts import check_ci_readiness as ci


@pytest.fixture
def policy():
    rules = json.loads(ci.TEMPLATE.read_text())["rules"]
    jobs = [{"name": name, "app": {"id": 15368}} for name in ci.CHECKS]
    return {
        "rules": [rules[:-1], rules[-1:]],
        **{
            case: [{"total_count": 5, "check_runs": jobs[:2]}, {"total_count": 5, "check_runs": jobs[2:]}]
            for case in ci.CASES
        },
    }


def test_policy(policy):
    assert ci.policy(policy) == []
    checks = policy["rules"][1][0]["parameters"]["required_status_checks"]
    checks.append({"context": "extra", "integration_id": 1})
    assert ci.policy(policy) == []
    checks.pop(1)
    assert "main: missing CodeQL (actions)" in ci.policy(policy)
    checks[0]["integration_id"] = 42
    assert "main: wrong source CI gate" in ci.policy(policy)


@pytest.mark.parametrize("case", ci.CASES)
def test_jobs(policy, case):
    pages = policy[case]
    job = pages[1]["check_runs"][0]
    job["name"] = "renamed"
    assert any("missing" in issue for issue in ci.policy(policy))
    job["name"] = pages[0]["check_runs"][0]["name"]
    assert any("duplicate" in issue for issue in ci.policy(policy))
    pages.pop()
    with pytest.raises(ValueError):
        ci.policy(policy)


@pytest.fixture
def smoke():
    identity = dict(
        repository="alexhawat/my-ci",
        workflow=".github/workflows/runtime-smoke.yml",
        event="schedule",
        ref="refs/heads/main",
        sha="a" * 40,
        run_id=123,
        attempt=2,
        job_id=456,
        runner_id=789,
        labels=["runtime-smoke-123-2"],
        environment="runtime-smoke",
    )
    return dict(
        job=identity,
        admission=identity.copy(),
        trusted_sha="a" * 40,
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


def test_smoke(smoke):
    assert ci.smoke(smoke) == []
    smoke["stages"].pop(2)
    assert ci.smoke(smoke)


@pytest.mark.parametrize(
    "key,value",
    [
        ("status", "queued"),
        ("conclusion", "cancelled"),
        ("conclusion", "skipped"),
        ("run_conclusion", "cancelled"),
        ("branches", ["*"]),
        ("token_scopes", []),
        ("token_scopes", ["runtime-smoke", "repository"]),
        ("jobs_on_vm", [456, 457]),
        ("destroyed", False),
        ("ephemeral", False),
        ("deregistered", False),
        ("admitted_before_steps", False),
        ("trusted_sha", "b" * 40),
    ],
)
def test_incomplete(smoke, key, value):
    smoke[key] = value
    assert ci.smoke(smoke)


@pytest.mark.parametrize(
    "key,value",
    [
        ("repository", "other/repo"),
        ("workflow", "other"),
        ("event", "workflow_dispatch"),
        ("ref", "refs/heads/test"),
        ("labels", ["runtime-smoke-123-1"]),
        ("environment", "dev"),
        ("sha", "bad"),
        ("job_id", 0),
    ],
)
def test_untrusted(smoke, key, value):
    for record in ("job", "admission"):
        smoke[record][key] = value
    assert ci.smoke(smoke)


def test_assignment(smoke):
    for key in smoke["job"]:
        smoke["admission"] = dict(smoke["job"], **{key: "other"})
        assert ci.smoke(smoke)


def test_denied(monkeypatch, smoke, capsys):
    def deny(*args, **kwargs):
        raise subprocess.CalledProcessError(1, ["private"])

    monkeypatch.setattr(subprocess, "run", deny)
    assert ci.report("main", ci.live_rules) is False
    assert ci.report("smoke", lambda: ci.smoke(smoke)) is True
    assert capsys.readouterr().out == "main: unknown\nsmoke: verified\n"


@pytest.mark.parametrize("installed", [True, False])
def test_real_discovery(tmp_path, installed):
    if installed:
        stub = tmp_path / "zizmor"
        stub.write_text('#!/bin/sh\n[ "$*" = "--offline --format json .github/" ] || exit 1\necho "[]"\n')
        stub.chmod(0o700)
    code = "from localci.workflow_audit import run_zizmor; print(run_zizmor({},None))"
    result = subprocess.run(
        [sys.executable, "-c", code],
        env=dict(os.environ, PATH=str(tmp_path)),
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.strip() == str((installed, [], ""))


def test_live_policy(monkeypatch, policy):
    responses = {"rules/branches/main?per_page=100": policy["rules"]}
    for number, _case in enumerate(ci.CASES, 1):
        sha = str(number) * 40
        responses[f"pulls/{number}"] = [
            dict(
                head=dict(repo={"full_name": ci.REPO}, sha=sha, ref="test" if number == 3 else "feature"),
                base={"ref": "main" if number == 3 else "test"},
                changed_files=1,
            )
        ]
        responses[f"pulls/{number}/files?per_page=100"] = [
            [{"filename": "guide.md" if number == 2 else "src.py"}]
        ]
        pr = responses[f"pulls/{number}"][0]
        jobs = []
        runs = []
        for i, name in enumerate(ci.CHECKS):
            if i == 1 and number != 3:
                continue
            workflow = {0: "ci", 1: "mergecraft"}.get(i, "codeql")
            jobs.append(dict(name=name, app={"id": 15368}, check_suite={"id": i + 1}))
            runs.append(
                dict(
                    check_suite_id=i + 1,
                    event="pull_request_target" if i == 1 else "pull_request",
                    path=f".github/workflows/{workflow}.yml",
                    head_sha=sha,
                    head_branch=pr["head"]["ref"],
                    pull_requests=[dict(number=number, **pr)],
                )
            )
        runs.append(dict(event="push", check_suite_id=99))
        jobs.append(dict(name="CI gate", app={"id": 15368}, check_suite={"id": 99}))
        responses[f"actions/runs?head_sha={sha}&per_page=100"] = [
            dict(total_count=len(runs), workflow_runs=runs)
        ]
        responses[f"commits/{sha}/check-runs?filter=latest&per_page=100"] = [
            dict(total_count=len(jobs), check_runs=jobs)
        ]

    def get(command, **kwargs):
        assert command[:-1] == ["gh", "api", "--method", "GET", "--paginate", "--slurp"]
        path = command[-1].removeprefix("repos/alexhawat/my-ci/")
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(responses[path]))

    monkeypatch.setattr(subprocess, "run", get)
    assert ci.live_policy([1, 2, 3]) == []
    with pytest.raises(ValueError):
        ci.live_policy([2, 1, 3])
    runs[0]["pull_requests"][0]["number"] = 444
    assert "promotion: missing CI gate" in ci.live_policy([1, 2, 3])
    responses["pulls/3"][0]["base"]["ref"] = "test"
    with pytest.raises(ValueError):
        ci.live_policy([1, 2, 3])


@pytest.mark.parametrize("error", [OSError(), subprocess.TimeoutExpired("zizmor", 180)])
def test_scanner_errors(monkeypatch, error):
    from localci import workflow_audit

    def fail(*args, **kwargs):
        assert kwargs["timeout"] == 180
        raise error

    monkeypatch.setattr(workflow_audit.shutil, "which", lambda _: "zizmor")
    monkeypatch.setattr(workflow_audit.subprocess, "run", fail)
    assert workflow_audit.run_zizmor({}, None) == (True, [], "zizmor did not finish")


def test_cli(policy, smoke, monkeypatch, tmp_path, capsys):
    snapshot = tmp_path / "policy.json"
    receipt = tmp_path / "receipt.json"
    snapshot.write_text(json.dumps(policy))
    receipt.write_text(json.dumps(smoke))
    monkeypatch.setattr(sys, "argv", ["check", "--policy", str(snapshot), "--smoke", str(receipt)])
    assert ci.main() == 0
    assert capsys.readouterr().out == "policy: verified\nsmoke: verified\n"
    receipt.write_text("{}")
    assert ci.main() == 1
    assert capsys.readouterr().out == "policy: verified\nsmoke: unknown\n"
