"""Replay the hosted action's coverage output through both workflow gates."""

import subprocess

import pytest
import yaml
from test_github_review_fallback import HEAD, POLICY, WORKFLOW, job_step, run_primary_gate


def test_hosted_review_uses_observable_reads_and_trusted_policy():
    config = yaml.safe_load((WORKFLOW.parents[2] / ".mergecraft/config.yaml").read_text())
    assert config["review"]["coverage"]["onIncomplete"] == "inconclusive"
    assert config["prApproveEnabled"] is config["autoMergeEnabled"] is False
    primary = yaml.safe_load(WORKFLOW.read_text())["jobs"]["primary"]
    steps = primary["steps"]
    action = next(step for step in steps if step.get("id") == "mergecraft")
    pin = "c63574a2e92b8f4692b9b1a956d940f99bc1babb"
    assert action["uses"] == f"alexhawat/mergeCraft@{pin}"
    assert action["env"]["MERGECRAFT_ACTION_SHA"] == pin
    # The pinned model, its registered provider and the key the workflow passes agree.
    model = "opencode-go/deepseek-v4.1-flash"
    assert config["models"] == [action["with"]["model"]] == [model]
    assert action["with"]["model_pin"] == "enabled"
    (provider,) = config["providers"]
    assert provider["label"] == model.split("/")[0]
    key = "${{ secrets.OPENCODE_GO_API_KEY }}"
    slot = f"LLM_PROVIDER_{provider['envIndex']}_API_KEY"
    assert action["env"][slot] == key
    assert "secrets.OPENCODE_GO_API_KEY != ''" in primary["env"]["HAS_AUTH"]
    assert not any("ANTHROPIC" in name for name in action["env"])
    assert action["with"]["shell"] == action["with"]["push"] == "disabled"
    assert action["if"] == "env.HAS_AUTH == 'true'"
    assert "github.event.pull_request.head.repo.full_name == github.repository" in primary["env"]["HAS_AUTH"]
    assert primary["permissions"]["contents"] == "read"
    assert "ref" not in steps[0]["with"]
    prompt = job_step("primary", "prompt")
    assert "mergecraft_read_diff" in prompt and "nextOffset" in prompt
    coverage = next(step for step in steps if step.get("id") == "coverage")
    assert coverage["if"] == "steps.gate.outputs.reviewer == 'primary'"
    assert (
        "toJSON(fromJSON(steps.mergecraft.outputs.evidence_packet).coverage.complete)"
        in coverage["env"]["COMPLETE"]
    )
    # The last backup is the same review and gates on the second key alone.
    secondary = yaml.safe_load(WORKFLOW.read_text())["jobs"]["secondary"]
    repeat = next(step for step in secondary["steps"] if step.get("id") == "mergecraft")
    assert (repeat["uses"], repeat["with"]) == (action["uses"], action["with"])
    second = "${{ secrets.OPENCODE_GO_API_KEY_2 }}"
    assert repeat["env"] == {
        "MERGECRAFT_ACTION_SHA": pin,
        "OPENCODE_GO_API_KEY": second,
        slot: second,
    }
    for label in ("gate", "coverage"):
        assert job_step("secondary", label) == job_step("primary", label)
    assert secondary["env"]["HAS_BACKUP_AUTH"] == "false"
    assert secondary["permissions"] == primary["permissions"]
    same_repo = "github.event.pull_request.head.repo.full_name == github.repository"
    assert same_repo in secondary["if"] and "needs.sdk.outputs.unavailable == 'true'" in secondary["if"]


@pytest.mark.parametrize(
    "verdict,complete,reviewed_head,passes",
    [
        ("success", "true", HEAD, True),
        ("success", "false", HEAD, False),  # Partial read, even with an approving verdict.
        ("neutral", "false", HEAD, False),  # No reads.
        ("success", "null", HEAD, False),
        ("success", '"true"', HEAD, False),
        ("success", "true", "b" * 40, False),
        ("failure", "true", HEAD, False),
    ],
)
def test_review_coverage_gate(tmp_path, verdict, complete, reviewed_head, passes):
    result, output = run_primary_gate(tmp_path, verdict, verdict, "", POLICY)
    if output == "reviewer=primary":
        assert result.returncode == 0
        result = subprocess.run(
            ["bash", "-c", job_step("primary", "coverage")],
            env={"HEAD_SHA": HEAD, "REVIEWED_HEAD_SHA": reviewed_head, "COMPLETE": complete},
            capture_output=True,
        )
    else:
        assert output is None
    assert (result.returncode == 0) == passes
