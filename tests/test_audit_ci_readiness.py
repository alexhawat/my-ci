import json
import os
import subprocess
import sys
from copy import deepcopy

import pytest

from scripts import check_ci_readiness as ci


def sample(number, case):
    sha = str(number) * 40
    promotion = case == "promotion"
    head = dict(repo={"full_name": ci.REPO}, sha=sha, ref="test" if promotion else "feature")
    base = {"ref": "main" if promotion else "test"}
    pr = dict(number=number, head=head, base=base, draft=False, changed_files=1)
    jobs = []
    runs = []
    for suite, workflow, names in [
        (1, "ci", ["CI gate"]),
        (2, "codeql", ["CodeQL (actions)", "CodeQL (python)", "CodeQL (javascript-typescript)"]),
        (3, "mergecraft", ["mergeCraft review"]),
    ]:
        if workflow == "mergecraft" and not promotion:
            continue
        runs.append(
            dict(
                check_suite_id=suite,
                event="pull_request_target" if workflow == "mergecraft" else "pull_request",
                path=f".github/workflows/{workflow}.yml",
                head_sha=sha,
                head_branch=head["ref"],
                pull_requests=[dict(number=number, base=base, head=head)],
            )
        )
        for name in names:
            jobs.append(
                dict(
                    name=name,
                    app={"id": 15368},
                    check_suite={"id": suite},
                    head_sha=sha,
                    status="completed",
                    conclusion="success",
                )
            )
    # A push run on the same SHA is neither a duplicate PR check nor a substitute.
    runs.append(dict(event="push", check_suite_id=99))
    jobs.append(dict(name="CI gate", app={"id": 15368}, check_suite={"id": 99}))
    return dict(
        pr=pr,
        files=[[{"filename": "guide.md" if case == "docs" else "src.py"}]],
        runs=[dict(total_count=len(runs), workflow_runs=runs)],
        jobs=[dict(total_count=len(jobs), check_runs=part) for part in (jobs[:2], jobs[2:])],
    )


@pytest.fixture
def policy():
    rules = json.loads(ci.TEMPLATE.read_text())["rules"]
    return {
        "rules": [rules[:-1], rules[-1:]],
        **{case: sample(number, case) for number, case in enumerate(ci.CASES, 1)},
    }


def test_policy(policy):
    assert ci.policy(policy) == []
    params = policy["rules"][1][0]["parameters"]
    checks = params["required_status_checks"]
    checks.append({"context": "extra", "integration_id": 1})
    assert ci.policy(policy) == []
    params["strict_required_status_checks_policy"] = False
    assert "main: strict checks disabled" in ci.policy(policy)
    checks.pop(1)
    assert "main: missing CodeQL (actions)" in ci.policy(policy)
    checks[0]["integration_id"] = 42
    assert "main: wrong source CI gate" in ci.policy(policy)


@pytest.mark.parametrize("case", ci.CASES)
def test_jobs(policy, case):
    pages = policy[case]["jobs"]
    job = pages[1]["check_runs"][0]
    job["name"] = "renamed"
    assert any("missing" in issue for issue in ci.policy(policy))
    job["name"] = pages[0]["check_runs"][1]["name"]
    assert any("duplicate" in issue for issue in ci.policy(policy))
    pages.pop()
    with pytest.raises(ValueError):
        ci.policy(policy)


@pytest.mark.parametrize("case", ci.CASES)
@pytest.mark.parametrize(
    "bad, error",
    [
        ({"head_sha": "f" * 40}, "wrong head"),
        ({"app": {"id": 123}}, "wrong source"),
        ({"status": "queued"}, "incomplete"),
        ({"conclusion": "cancelled"}, "unsuccessful"),
        ({"conclusion": "skipped"}, "unsuccessful"),
        ({"conclusion": "failure"}, "unsuccessful"),
        ({"conclusion": "neutral"}, "unsuccessful"),
        ({"conclusion": None}, "unsuccessful"),
    ],
)
def test_present_but_ineligible(policy, case, bad, error):
    policy[case]["jobs"][0]["check_runs"][0].update(bad)
    assert f"{case}: {error} CI gate" in ci.policy(policy)


@pytest.mark.parametrize("case", ci.CASES)
def test_draft(policy, case):
    policy[case]["pr"]["draft"] = True
    assert f"{case}: draft" in ci.policy(policy)


@pytest.mark.parametrize("conclusion", ["cancelled", "skipped", "failure"])
def test_failed_required_review(policy, conclusion):
    review = policy["promotion"]["jobs"][1]["check_runs"][-2]
    review["conclusion"] = conclusion
    assert "promotion: unsuccessful mergeCraft review" in ci.policy(policy)


def test_manual_and_wrong_workflow(policy):
    runs = policy["promotion"]["runs"][0]["workflow_runs"]
    runs[2]["event"] = "workflow_dispatch"
    assert "promotion: missing mergeCraft review" in ci.policy(policy)
    runs[2]["event"] = "pull_request_target"
    runs[2]["path"] = ".github/workflows/other.yml"
    assert "promotion: wrong workflow mergeCraft review" in ci.policy(policy)
    runs[2]["path"] = ".github/workflows/mergecraft.yml"
    policy["promotion"]["jobs"][1]["check_runs"][-2]["name"] = "mergeCraft manual review"
    assert "promotion: missing mergeCraft review" in ci.policy(policy)


def test_unknown_without_association(policy):
    for run in policy["promotion"]["runs"][0]["workflow_runs"]:
        run["pull_requests"] = []
    with pytest.raises(ValueError):
        ci.policy(policy)


@pytest.mark.parametrize(
    "bad", [{"number": True}, {"number": 1.0}, {"draft": 0}, {"draft": None}, {"changed_files": True}]
)
def test_invalid_pr_metadata(policy, bad):
    policy["ordinary"]["pr"].update(bad)
    with pytest.raises(ValueError):
        ci.policy(policy)


@pytest.mark.parametrize("record", ["job", "run", "association"])
def test_invalid_ids(policy, record):
    case = policy["ordinary"]
    run = case["runs"][0]["workflow_runs"][0]
    if record == "job":
        case["jobs"][0]["check_runs"][0]["check_suite"]["id"] = True
    elif record == "run":
        run["check_suite_id"] = True
    else:
        run["pull_requests"][0]["number"] = True
    with pytest.raises(ValueError):
        ci.policy(policy)


def test_matching_sha_without_pr_is_insufficient(policy):
    promotion = policy["promotion"]
    # A different check on the same head cannot replace the required job.
    promotion["runs"][0]["workflow_runs"][2]["pull_requests"][0]["head"] = {"sha": "a" * 40}
    assert "promotion: missing mergeCraft review" in ci.policy(policy)


def test_unrelated_strict_rule_cannot_mask_drift(policy):
    rules = policy["rules"][1]
    other = deepcopy(rules[0])
    other["parameters"]["required_status_checks"] = [{"context": "other", "integration_id": 12}]
    rules.append(other)
    rules[0]["parameters"]["strict_required_status_checks_policy"] = False
    assert "main: strict checks disabled" in ci.policy(policy)


def test_rules_only(monkeypatch, policy, capsys):
    monkeypatch.setattr(ci, "api", lambda path: policy["rules"])
    monkeypatch.setattr(sys, "argv", ["check", "--rules-only"])
    assert ci.main() == 0
    assert capsys.readouterr().out == "effective checks: verified\n"
    policy["rules"][1][0]["parameters"]["strict_required_status_checks_policy"] = 1
    assert ci.main() == 1
    assert "strict checks disabled" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["check", "--rules-only", "--smoke", "fake.json"])
    with pytest.raises(SystemExit) as exc:
        ci.main()
    assert exc.value.code == 2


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
    for number, case in enumerate(ci.CASES, 1):
        data = policy[case]
        sha = data["pr"]["head"]["sha"]
        responses[f"pulls/{number}"] = [data["pr"]]
        responses[f"pulls/{number}/files?per_page=100"] = data["files"]
        responses[f"actions/runs?head_sha={sha}&per_page=100"] = data["runs"]
        responses[f"commits/{sha}/check-runs?filter=latest&per_page=100"] = data["jobs"]

    def get(command, **kwargs):
        assert command[:-1] == ["gh", "api", "--method", "GET", "--paginate", "--slurp"]
        path = command[-1].removeprefix("repos/alexhawat/my-ci/")
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(responses[path]))

    monkeypatch.setattr(subprocess, "run", get)
    assert ci.live_policy([1, 2, 3]) == []
    with pytest.raises(ValueError):
        ci.live_policy([2, 1, 3])
    policy["promotion"]["runs"][0]["workflow_runs"][0]["pull_requests"][0]["number"] = 444
    assert "promotion: missing CI gate" in ci.live_policy([1, 2, 3])
    responses["pulls/3"][0]["base"]["ref"] = "test"
    with pytest.raises(ValueError):
        ci.live_policy([1, 2, 3])


@pytest.mark.parametrize("change", ["draft", "sha", "base"])
def test_drift(monkeypatch, policy, change):
    data = policy["ordinary"]
    pr = data["pr"]
    after = deepcopy(pr)
    if change == "sha":
        after["head"]["sha"] = "f" * 40
    elif change == "draft":
        after["draft"] = True
    else:
        after["base"]["ref"] = "other"
    replies = iter([policy["rules"], [pr], data["files"], data["runs"], data["jobs"], [after]])
    monkeypatch.setattr(ci, "api", lambda path: next(replies))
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


def test_policy_without_smoke(monkeypatch, policy, capsys):
    monkeypatch.setattr(sys, "argv", ["check", "--prs", "1", "2", "3"])
    monkeypatch.setattr(ci, "live_policy", lambda numbers: ci.policy(policy))
    assert ci.main() == 0
    assert capsys.readouterr().out == "policy: verified\nsmoke: not requested\n"
    policy["promotion"]["jobs"][0]["check_runs"][0]["conclusion"] = "skipped"
    assert ci.main() == 1
    assert "unsuccessful CI gate" in capsys.readouterr().out
