"""Exercise a three-level bound roster in the pinned image without provider traffic.

Plan 0006 W1.5 rewrites this file for mergeCraft's native ``credentialEnv`` binding
(mergeCraft plan 0003).  The old file reached into ``mergecraft.localci_review_pipeline``;
the native mechanism keys each reviewer's chain position from the private
``LOCALCI_REVIEW_KEY_<i>_<j>`` variable for that attempt only, advances a chain on an
eligible failure under one deadline, and charges every attempt once.

The assertion map from the old file is in
``.ignorelocal/evidence/0006-pipeline-v2/w1-d8-table.md``.
"""

import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import yaml
from mergecraft.agents.harness_render import _reviewer_batches_without_bound
from mergecraft.agents.registry import load_registry
from mergecraft.agents.resolution import credentials
from mergecraft.agents.resolution.chain import run_with_model_chain
from mergecraft.agents.shared import AgentResult, AgentRunContext, AgentUsage
from mergecraft.config.settings import load_repo_settings
from mergecraft.mcp.context import PayloadEvent, RepoIdentity, ResolvedPayload, ToolContext
from mergecraft.mcp.tool_state import init_tool_state
from mergecraft.review.roster_dispatch import reviewer_dispatch_batches
from mergecraft.review.roster_execution import run_pending_roster_reviewers
from mergecraft.utils.github import GitHubClient
from mergecraft.utils.instructions import ResolvedInstructions
from mergecraft.utils.run_bounds import BudgetTracker, resolve_run_bounds

A, B, C = "anthropic/claude-sonnet", "openai/gpt-5.3-codex", "opencode-go/deepseek-v4.1-flash"
TARGET = {A: "ANTHROPIC_API_KEY", B: "OPENAI_API_KEY", C: "OPENCODE_GO_API_KEY"}

# The three sequential levels of the old fixture, now bound natively (D8 row 1).
BOUND = {
    "reviewer": (["LOCALCI_REVIEW_KEY_0_0"], [A]),
    "reviewer-2": (["LOCALCI_REVIEW_KEY_1_0", "LOCALCI_REVIEW_KEY_1_1"], [A, B]),
    "reviewer-3": (["LOCALCI_REVIEW_KEY_2_0"], [C]),
}
KEYS = {
    "LOCALCI_REVIEW_KEY_0_0": "fixture-0",
    "LOCALCI_REVIEW_KEY_1_0": "fixture-0",
    "LOCALCI_REVIEW_KEY_1_1": "fixture-1",
    "LOCALCI_REVIEW_KEY_2_0": "fixture-2",
}


def write_config(root: Path) -> None:
    config = root / ".mergecraft/config.yaml"
    config.parent.mkdir(exist_ok=True)
    config.write_text(
        yaml.safe_dump(
            {
                "models": [A],
                "agents": {
                    "reviewer": {
                        "role": "reviewer",
                        "modelChain": [A],
                        "credentialEnv": ["LOCALCI_REVIEW_KEY_0_0"],
                    },
                    "reviewer-2": {
                        "role": "reviewer",
                        "modelChain": [A, B],
                        "credentialEnv": ["LOCALCI_REVIEW_KEY_1_0", "LOCALCI_REVIEW_KEY_1_1"],
                        "after": "reviewer",
                    },
                    "reviewer-3": {
                        "role": "reviewer",
                        "modelChain": [C],
                        "credentialEnv": ["LOCALCI_REVIEW_KEY_2_0"],
                        "after": "reviewer-2",
                    },
                },
            }
        )
    )


def tool_context(root: Path, settings) -> tuple[ToolContext, AgentRunContext, BudgetTracker]:
    state = init_tool_state(owner="local", name="demo", dir=str(root))
    tracker = BudgetTracker(resolve_run_bounds(settings=settings))
    tool = ToolContext(
        agent_id="opencode",
        repo=RepoIdentity(owner="local", name="demo"),
        payload=ResolvedPayload(event=PayloadEvent(trigger="unknown"), shell="disabled"),
        github=GitHubClient(token=""),
        github_installation_token="",
        git_token="",
        api_token="",
        modes=(),
        tool_state=state,
        mcp_server_url="",
        tmpdir=str(root),
        trust_tier="trusted",
        budget_tracker=tracker,
    )
    ctx = AgentRunContext(
        payload={},
        mcp_server_url="",
        tmpdir=str(root),
        instructions="Review",
        subagent_denied_tools=(),
        tool_state=state,
        budget_tracker=tracker,
    )
    return tool, ctx, tracker


async def exercise(root: Path, retry: bool) -> None:
    write_config(root)
    settings = load_repo_settings(root=root)
    registry = load_registry(settings=settings)
    registry.validate()

    # Row 1: three sequential levels, and row 2: the harness launches none of them.
    assert [len(level) for level in reviewer_dispatch_batches(registry)] == [1, 1, 1]
    assert _reviewer_batches_without_bound(registry, reviewer_dispatch_batches(registry)) == ()

    # Rows 2-4: the primary chain's order of (model, key) attempts, a repeated model
    # with a distinct key, and the provider variable restored afterwards.
    primary_keys = ["LOCALCI_PRIMARY_0", "LOCALCI_PRIMARY_1", "LOCALCI_PRIMARY_2"]
    original = dict(os.environ)
    os.environ.update({name: f"primary-{index}" for index, name in enumerate(primary_keys)})
    slots = [
        credentials.SlotBinding(slug=A, source=primary_keys[0]),
        credentials.SlotBinding(slug=A, source=primary_keys[1]),
        credentials.SlotBinding(slug=B, source=primary_keys[2]),
    ]
    primary = []

    async def primary_attempt(slug: str) -> AgentResult:
        primary.append((slug, os.environ[TARGET[slug]]))
        return AgentResult(
            success=slug == B,
            terminal_submission_received=slug == B,
            metadata={"retryable": True},
        )

    try:
        with patch("mergecraft.agents.resolution.runtime.agent_mode_for_slug", return_value="opencode"):
            _, result = await run_with_model_chain(
                settings=settings, run_once=primary_attempt, max_attempts=3, slots=slots
            )
    finally:
        for name in primary_keys:
            os.environ.pop(name, None)
    assert result.success and primary == [(A, "primary-0"), (A, "primary-1"), (B, "primary-2")], primary
    assert os.environ.get("ANTHROPIC_API_KEY") == original.get("ANTHROPIC_API_KEY")
    assert os.environ.get("OPENAI_API_KEY") == original.get("OPENAI_API_KEY")

    # Rows 5-8: the secondary roster, one usage row per attempt, charged once.
    tool, ctx, tracker = tool_context(root, settings)
    attempts = []

    class Agent:
        name = "opencode"

        async def run(self, run_ctx: AgentRunContext) -> AgentResult:
            agent_id = next(
                name
                for name in ("reviewer-2", "reviewer-3")
                if f"Your reviewer agent_id is `{name}`." in run_ctx.instructions.system
            )
            slug = run_ctx.resolved_model
            attempts.append((agent_id, slug, os.environ[TARGET[slug]]))
            model = run_ctx.resolved_model
            if agent_id == "reviewer-2":
                success = model == B if retry else model == A
            else:
                success = model == C and retry
            if success:
                from mergecraft.mcp.tool_state import record_reviewer_dispatch_run

                record_reviewer_dispatch_run(
                    tool.tool_state, agent_id=agent_id, findings=[], model_slug=model
                )
            return AgentResult(
                success=success,
                terminal_submission_received=success,
                metadata={"retryable": True},
                usage=AgentUsage(agent=self.name, input_tokens=10, output_tokens=5, cost_usd=0.01),
            )

    os.environ.update(KEYS)
    try:
        with (
            patch("mergecraft.review.roster_execution.agent_binary_available", return_value=True),
            patch("mergecraft.review.roster_execution.resolve_runtime_agent", return_value=Agent()),
            patch("mergecraft.review.roster_execution.resolve_model", side_effect=lambda slug, **kw: slug),
            patch(
                "mergecraft.utils.instructions.resolve_instructions",
                return_value=ResolvedInstructions(system="review", user=""),
            ),
            patch("mergecraft.review.roster_execution.subagent_denied_tool_names", return_value=[]),
            patch("mergecraft.review.roster_execution.verifier_denied_tool_names", return_value=[]),
        ):
            summary = await run_pending_roster_reviewers(
                tool_context=tool,
                base_run_ctx=ctx,
                settings=settings,
                payload={},
                repo_root=root,
                per_reviewer_timeout_s=10,
            )
    finally:
        for name in KEYS:
            os.environ.pop(name, None)

    expected = (
        [("reviewer-2", A, "fixture-0"), ("reviewer-2", B, "fixture-1"), ("reviewer-3", C, "fixture-2")]
        if retry
        else [("reviewer-2", A, "fixture-0"), ("reviewer-3", C, "fixture-2")]
    )
    assert attempts == expected, (attempts, summary)
    # One usage row per attempt: a charged-but-unlisted attempt would pass the
    # token and cost totals alone.
    assert len(tool.tool_state.usage_entries) == len(attempts), tool.tool_state.usage_entries
    assert tracker.tokens_used == 15 * len(attempts)
    assert abs(tracker.cost_used - 0.01 * len(attempts)) < 1e-9
    # Row 9: a required reviewer's failure is the run's hard error; the optional
    # path returns no hard error.
    assert (summary.hard_error is None) == retry

    # Row 10: only the running reviewer is recorded; the map is empty afterwards.
    assert tool.tool_state.reviewer_running_models == {}


with TemporaryDirectory() as directory:
    asyncio.run(exercise(Path(directory), True))
    asyncio.run(exercise(Path(directory), False))
print("PASS: native bound roster, per-position keys, retry and required failure")
