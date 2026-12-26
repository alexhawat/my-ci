"""Characterisation: the runner's review files must keep their exact bytes.

The editor API and the runner must build a review config with one function
(spec §4).  This file records what a run writes today through the real
``Runner.execute`` entry point -- ``review-control/review-config.yaml``,
``review-control/local-review-pipeline`` and ``review-env`` -- so that the
extraction in W2 is provably byte-for-byte neutral.

Every value here is synthetic: the only credential value is
``synthetic-review-key`` and the commits are ``a``*40 / ``b``*40.

Re-record (only from a deliberate contract change recorded in the plan)::

    PYTHONPATH=. uv run python tests/test_review_golden.py --record
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml

from localci.github import GitHub
from localci.runner import Runner
from localci.store import Store

GOLDEN = Path(__file__).parent / "fixtures" / "review-config-golden"
HEAD = "a" * 40
BASE = "b" * 40
SECRET = "synthetic-review-key"
REVIEW_IMAGE = "localci-review:fixture"
CONTROL_FILES = ("local-review-pipeline", "review-config.yaml", "review-env")

# The values a fixture review environment may hold.  Anything else -- in
# particular anything credential-shaped -- fails ``test_golden_env_values_are_sentinels``.
ALLOWED_ENV_VALUES = {
    "worker-relay",
    "1",
    "5",
    "1200",
    "3000",
    "5000",
    "/dev/null",
    "/control/review-config.yaml",
    "/tmp/mergecraft-profile.jsonl",
}

BASE_SECTIONS = """runBounds: {tokenBudget: 2000000, tokenBudgetTolerance: 0.1, toolCallBudget: 123}
review:
  ignorePaths: [private/**]
  roundBudgets: {multipliers: [2.0], carryOver: true}
  skipWhenOnly: ['execution_files/**']
agents:
  verifier: {role: verifier}
"""

BASE_MODE_INSTRUCTIONS = """modeInstructions:
  Review: 'Existing operator instruction.'
  Implement: 'Keep changes small.'
"""

BASE_REGISTERED_PROVIDER = """providers:
  - {label: acme, envIndex: 3}
"""

BASE_OAUTH_PROVIDER = """providers:
  - {label: acme, envIndex: 3, authKind: oauth}
"""

BASE_TRUSTED_REVIEWER = """agents:
  reviewer: {role: reviewer, lens: security}
"""

CASES = {
    # An empty pipeline writes no pipeline file and uses the isolated default roster.
    "empty-pipeline": {
        "base": "{}\n",
        "config": {"review_pipeline": []},
        "secrets": {"OPENAI_API_KEY": SECRET},
    },
    "one-chain": {
        "base": "{}\n",
        "config": {
            "review_pipeline": [
                [{"label": "Primary", "model": "openai/gpt-5", "credential": "OPENAI_API_KEY"}],
            ]
        },
        "secrets": {"OPENAI_API_KEY": SECRET},
    },
    # The same one-chain reviewer in shape 2 writes the same bytes as the shape 1
    # case except for the read-as-shape-2 defaults (D2/D3).
    "one-reviewer-v2": {
        "base": "{}\n",
        "config": {
            "review_pipeline": [
                {
                    "name": "reviewer",
                    "label": "Primary",
                    "after": None,
                    "lens": None,
                    "required": True,
                    "timeoutSeconds": None,
                    "chain": [{"label": "Primary", "model": "openai/gpt-5", "credential": "OPENAI_API_KEY"}],
                }
            ]
        },
        "secrets": {"OPENAI_API_KEY": SECRET},
    },
    "two-chains-with-backups": {
        "base": BASE_SECTIONS,
        "config": {
            "review_pipeline": [
                [
                    {"label": "Primary", "model": "openai/gpt-5", "credential": "OPENAI_API_KEY"},
                    {
                        "label": "Fallback",
                        "model": "anthropic/claude-sonnet-4",
                        "credential": "ANTHROPIC_API_KEY",
                    },
                ],
                [
                    {"label": "Second", "model": "openai/gpt-5-mini", "credential": "OPENAI_API_KEY"},
                    {
                        "label": "Second fallback",
                        "model": "anthropic/claude-haiku-4",
                        "credential": "ANTHROPIC_API_KEY",
                    },
                ],
            ]
        },
        "secrets": {"OPENAI_API_KEY": SECRET, "ANTHROPIC_API_KEY": SECRET},
    },
    # Two reviewers, one model each and no backup slot: the baseline writes
    # ``allowFallback: false`` because ``any(len(chain) > 1 for chain in chains)``
    # is false.  A second chain is a second reviewer, not a fallback.
    "two-chains-without-backups": {
        "base": BASE_SECTIONS,
        "config": {
            "review_pipeline": [
                [{"label": "Primary", "model": "openai/gpt-5", "credential": "OPENAI_API_KEY"}],
                [{"label": "Second", "model": "openai/gpt-5-mini", "credential": "OPENAI_API_KEY"}],
            ]
        },
        "secrets": {"OPENAI_API_KEY": SECRET},
    },
    "registered-provider": {
        "base": BASE_REGISTERED_PROVIDER,
        "config": {
            "review_pipeline": [
                [{"label": "Team B", "model": "acme/model-1", "credential": "TEAM_B_API_KEY"}],
            ]
        },
        "secrets": {"TEAM_B_API_KEY": SECRET},
        "blocked": True,
    },
    "ceiling-set": {
        "base": BASE_SECTIONS,
        "config": {
            "review_token_ceiling": 5000,
            "review_pipeline": [
                [{"label": "Primary", "model": "openai/gpt-5", "credential": "OPENAI_API_KEY"}],
            ],
        },
        "secrets": {"OPENAI_API_KEY": SECRET},
    },
    "ceiling-unset": {
        "base": BASE_SECTIONS,
        "config": {
            "review_token_ceiling": None,
            "review_pipeline": [
                [{"label": "Primary", "model": "openai/gpt-5", "credential": "OPENAI_API_KEY"}],
            ],
        },
        "secrets": {"OPENAI_API_KEY": SECRET},
    },
    "mode-instructions-set": {
        "base": BASE_MODE_INSTRUCTIONS,
        "config": {
            "review_pipeline": [
                [{"label": "Primary", "model": "openai/gpt-5", "credential": "OPENAI_API_KEY"}],
            ],
            "review_timeout": 1200,
        },
        "secrets": {"OPENAI_API_KEY": SECRET},
    },
    # A refused configuration blocks the mergeCraft step with today's sentence and
    # writes no review files at all.
    "refusal-agent-conflict": {
        "base": BASE_TRUSTED_REVIEWER,
        "config": {
            "review_pipeline": [
                [{"label": "Primary", "model": "openai/gpt-5", "credential": "OPENAI_API_KEY"}],
            ]
        },
        "secrets": {"OPENAI_API_KEY": SECRET},
        "blocked": True,
    },
    "refusal-provider-not-api-key": {
        "base": BASE_OAUTH_PROVIDER,
        "config": {
            "review_pipeline": [
                [{"label": "Team", "model": "acme/model-1", "credential": "TEAM_API_KEY"}],
            ]
        },
        "secrets": {"TEAM_API_KEY": SECRET},
        "blocked": True,
    },
    "refusal-provider-not-registered": {
        "base": "{}\n",
        "config": {
            "review_pipeline": [
                [{"label": "Unknown", "model": "nowhere/model-1", "credential": "OPENAI_API_KEY"}],
            ]
        },
        "secrets": {"OPENAI_API_KEY": SECRET},
        "blocked": True,
    },
    "refusal-missing-credential": {
        # The stored review scope is not empty -- the credential the slot names is.
        "base": "{}\n",
        "config": {
            "review_pipeline": [
                [{"label": "Primary", "model": "openai/gpt-5", "credential": "OPENAI_API_KEY"}],
            ]
        },
        "secrets": {"ANTHROPIC_API_KEY": SECRET},
        "blocked": True,
    },
    "refusal-no-review-secrets": {
        "base": "{}\n",
        "config": {
            "review_pipeline": [
                [{"label": "Primary", "model": "openai/gpt-5", "credential": "OPENAI_API_KEY"}],
            ]
        },
        "secrets": {},
        "blocked": True,
    },
}


def pull_request() -> dict:
    return {
        "number": 4,
        "title": "Maintenance",
        "state": "open",
        "draft": False,
        "head": {"sha": HEAD, "ref": "feature", "repo": {"full_name": "owner/repo"}},
        "base": {"sha": BASE, "repo": {"full_name": "owner/repo"}},
        "user": {"login": "owner"},
    }


async def run_case(root: Path, case: dict) -> tuple[dict[str, bytes], dict]:
    """Drive the real ``Runner.execute`` and capture the written review files.

    ``review_secrets`` is returned as the stored review scope so the review phase
    runs; the base configuration is the ``git show`` answer, as in
    ``tests/test_review_startup.py``.
    """
    github_token = root / "github-token"
    github_token.write_text("fixture-token")
    store = Store(root / "data/db")
    secrets = dict(case["secrets"])

    def read_secrets(repo: str, scope: str) -> dict[str, str]:
        return dict(secrets) if scope == "review" else {}

    runner = Runner(store, GitHub(github_token), root / "data", read_secrets)
    captured: dict[str, bytes] = {}

    async def command(*args, **kwargs):
        if args[:2] == ("git", "clone"):
            Path(args[-1]).mkdir(parents=True, exist_ok=True)
        if args[:2] == ("git", "show"):
            return 0, case["base"]
        if args[:2] == ("docker", "create"):
            env = Path(args[args.index("--env-file") + 1])
            control = env.parent / "review-control"
            captured["review-env"] = env.read_bytes()
            captured["review-config.yaml"] = (control / "review-config.yaml").read_bytes()
            pipeline = control / "local-review-pipeline"
            captured["local-review-pipeline"] = pipeline.read_bytes() if pipeline.exists() else b""
        return 0, ""

    runner.command = command
    runner.cleanup = AsyncMock()
    rid = store.enqueue("owner/repo", pull_request(), {"review": True, **case["config"]})
    await runner.execute(store.claim())
    run = store.rows("SELECT * FROM runs WHERE id=?", (rid,))[0]
    step = next(item for item in json.loads(run["steps"]) if item["name"] == "mergeCraft")
    return captured, step


@pytest.fixture(autouse=True)
def review_image(monkeypatch):
    monkeypatch.setenv("LOCALCI_REVIEW_IMAGE", REVIEW_IMAGE)


@pytest.fixture
def root(tmp_path):
    return tmp_path


@pytest.mark.parametrize("name", [key for key, case in CASES.items() if not case.get("blocked")])
async def test_written_review_files_match_the_recorded_bytes(root, name):
    captured, _ = await run_case(root, CASES[name])
    written = {filename: data for filename, data in captured.items() if data}
    assert captured["review-config.yaml"] and captured["review-env"]
    golden = GOLDEN / name
    assert sorted(p.name for p in golden.iterdir()) == sorted(written)
    for filename, data in written.items():
        assert data == (golden / filename).read_bytes(), f"{name}/{filename} changed"


@pytest.mark.parametrize("name", [key for key, case in CASES.items() if case.get("blocked")])
async def test_refusals_block_with_the_recorded_message(root, name):
    captured, step = await run_case(root, CASES[name])
    assert step["state"] == "blocked"
    assert step["message"] == (GOLDEN / name / "blocked.txt").read_text()
    assert captured == {}


async def test_empty_pipeline_writes_no_pipeline_file(root):
    captured, _ = await run_case(root, CASES["empty-pipeline"])
    assert captured["local-review-pipeline"] == b""
    assert not (GOLDEN / "empty-pipeline" / "local-review-pipeline").exists()


def test_golden_env_values_are_sentinels():
    """No recorded review environment may carry anything but a fixture value."""
    for env_file in sorted(GOLDEN.glob("*/review-env")):
        for line in env_file.read_text().splitlines():
            key, _, value = line.partition("=")
            assert key, f"{env_file}: a line without a name"
            assert value in ALLOWED_ENV_VALUES, f"{env_file}: {key} holds an unexpected value"
    assert SECRET not in (GOLDEN / "one-chain" / "review-env").read_text()


def test_no_recorded_case_writes_a_local_review_pipeline_file():
    """D7: the run hands the native roster ``credentialEnv`` instead of a control file."""
    assert not list(GOLDEN.glob("*/local-review-pipeline"))


def test_two_chains_with_backups_record_their_credential_env():
    recorded = yaml.safe_load((GOLDEN / "two-chains-with-backups" / "review-config.yaml").read_text())
    agents = recorded["agents"]
    assert agents["reviewer"]["credentialEnv"] == [
        "LOCALCI_REVIEW_KEY_0_0",
        "LOCALCI_REVIEW_KEY_0_1",
    ]
    assert agents["reviewer-2"]["credentialEnv"] == [
        "LOCALCI_REVIEW_KEY_1_0",
        "LOCALCI_REVIEW_KEY_1_1",
    ]
    assert "after" not in agents["reviewer"]
    assert agents["reviewer-2"]["after"] == "reviewer"


def test_two_chains_without_backups_record_no_fallback():
    """The base rule, stated on the bytes: two single-model chains allow no fallback.

    Baseline ``review_pipeline.py:82`` at d5a547e writes
    ``allowFallback=any(len(chain) > 1 for chain in chains)``; a pipeline whose
    chains each hold one model must keep ``allowFallback: false``.  Asserting it
    here as well as byte-for-byte makes a change to that expression name itself.
    """
    recorded = (GOLDEN / "two-chains-without-backups" / "review-config.yaml").read_text()
    assert "\nallowFallback: false\n" in recorded
    assert "allowFallback: true" not in recorded
    assert recorded.count("modelChain:") == 2


def record(directory: Path = GOLDEN) -> None:
    """Re-record every case from the current runner (see the module docstring)."""
    import os

    os.environ.setdefault("LOCALCI_REVIEW_IMAGE", REVIEW_IMAGE)
    for name, case in CASES.items():
        with tempfile.TemporaryDirectory() as temporary:
            captured, step = asyncio.run(run_case(Path(temporary), case))
        target = directory / name
        target.mkdir(parents=True, exist_ok=True)
        for stale in target.iterdir():
            stale.unlink()
        if case.get("blocked"):
            (target / "blocked.txt").write_text(step["message"])
            continue
        for filename, data in captured.items():
            if data:
                (target / filename).write_bytes(data)


if __name__ == "__main__":
    if "--record" not in sys.argv:
        raise SystemExit("usage: PYTHONPATH=. uv run python tests/test_review_golden.py --record")
    record()
    print(f"recorded {len(CASES)} cases into {GOLDEN}")
