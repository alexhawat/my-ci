from pathlib import Path

import pytest
import test_runner_regressions as runs
import yaml

from localci import policy


def workflow(job):
    return yaml.safe_dump({"on": "pull_request", "jobs": {"verify": job}})


@pytest.mark.parametrize("label", ["ubuntu-latest", "ubuntu-24.04", "ubuntu-22.04", "ubuntu-20.04"])
def test_singleton_matches_scalar(label):
    def planned(runner):
        return policy.plan(workflow({"runs-on": runner, "steps": [{"run": "true"}]}), set(), {})

    assert planned([label]) == planned(label)


@pytest.mark.parametrize(
    "job",
    [
        None,
        "invalid",
        [],
        {"runs-on": ["ubuntu-latest", "gpu"]},
        {"runs-on": {"labels": "ubuntu-latest"}},
        {"runs-on": [{}]},
        {"runs-on": "ubuntu-custom"},
        {"runs-on": "ubuntu-latest", "strategy": []},
        {
            "runs-on": "${{ matrix.os }}",
            "strategy": {"matrix": "${{ fromJSON(needs.setup.outputs.matrix) }}"},
        },
        {"runs-on": "ubuntu-latest", "strategy": {"matrix": {"os": "${{ fromJSON(inputs.os) }}"}}},
        {"runs-on": "ubuntu-latest", "steps": [None]},
        {
            "runs-on": "ubuntu-latest",
            "steps": [{"uses": "gitleaks/gitleaks-action@v2", "env": {"GITLEAKS_VERSION": "9.0.0"}}],
        },
    ],
)
async def test_refusal_preserves_review(tmp_path, monkeypatch, job):
    monkeypatch.setattr(runs, "JOB", workflow(job))
    flow = runs.ReviewFlow(tmp_path, monkeypatch)
    row = await flow.execute()
    assert row["state"] == "blocked", row["message"]
    assert "verify:" in row["message"]
    assert any(call[:3] == ("docker", "start", "-a") for call in flow.calls)
    assert not any("act" in call for call in flow.calls)


async def test_launch_images(tmp_path, monkeypatch):
    job = {"runs-on": ["ubuntu-latest"], "steps": [{"uses": "gitleaks/gitleaks-action@v2"}]}
    monkeypatch.setattr(runs, "JOB", workflow(job))
    flow = runs.ReviewFlow(tmp_path, monkeypatch)
    copied = []

    async def record(*args, **kwargs):
        if args[:2] == ("docker", "cp") and Path(args[2]).name == "control":
            copied.append(yaml.safe_load((Path(args[2]) / "ci.yml").read_text()))
        return await flow.command(*args, **kwargs)

    flow.runner.command = record
    row = await flow.execute()
    assert row["state"] == "success", row["message"]
    act = next(call for call in flow.calls if "act" in call)
    assert (
        "ubuntu-22.04=ghcr.io/catthehacker/ubuntu:act-22.04@sha256:0e32bd8aad68cf9eb9685d7ee2827e593c1e484290d3fa78b4fdf1909083698c"
        in act
    )
    assert (
        "ubuntu-20.04=ghcr.io/catthehacker/ubuntu:act-20.04@sha256:48f10e978f6cc7b4034a6958fe03de2dad322502d4792033457586ba08cbea12"
        in act
    )
    scan = copied[0]["jobs"]["verify"]["steps"][-1]["run"]
    assert (
        "docker.io/zricethezav/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f"
        in scan.split()
    )


def test_mutable_mapping_is_blocked(monkeypatch):
    monkeypatch.setitem(policy.RUNTIME_IMAGES, "ubuntu-22.04", "ghcr.io/catthehacker/ubuntu:act-22.04")
    with pytest.raises(policy.Blocked, match="verify:"):
        policy.plan(workflow({"runs-on": "ubuntu-22.04"}), set(), {})


def test_static_matrix_checks_include_overrides():
    matrix = {"os": ["ubuntu-22.04", "ubuntu-20.04"]}
    job = {"runs-on": "${{ matrix.os }}", "strategy": {"matrix": matrix}, "steps": [{"run": "true"}]}
    planned, _ = policy.plan(workflow(job), set(), {})
    assert planned["jobs"]["verify"] == job
    matrix["include"] = [{"os": "windows-latest"}]
    with pytest.raises(policy.Blocked, match="verify: unsupported runner"):
        policy.plan(workflow(job), set(), {})


@pytest.mark.parametrize("text", ["on: true\njobs: {}", "on: pull_request\njobs: ["])
async def test_invalid_workflow_preserves_review(tmp_path, monkeypatch, text):
    monkeypatch.setattr(runs, "JOB", text)
    flow = runs.ReviewFlow(tmp_path, monkeypatch)
    row = await flow.execute()
    assert row["state"] == "blocked", row["message"]
    assert any(call[:3] == ("docker", "start", "-a") for call in flow.calls)
    assert not any("act" in call for call in flow.calls)
