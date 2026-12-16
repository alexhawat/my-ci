"""Steps metered from the usage journal are charged once and priced against the cost limit.

No CLI and no network: the journal rows are written here, as the usage plugin would
write them, and travel through the patched OpenCode adapter and the final usage charge.
"""

import importlib
import io
import json
import os
import tempfile
import time
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mergecraft.localci_compaction import UsageJournal
from mergecraft.localci_live_budget import bind
from mergecraft.utils.run_bounds import BudgetTracker, RunBounds, StreamCharges, record_agent_usage

adapter = importlib.import_module("mergecraft.agents.opencode")
runner = importlib.import_module("mergecraft.agents.cli_runner")

GO = "opencode-go/deepseek-v4.1-flash"
# OpenCode Go doubles its rates in weekday peak hours (UTC).
OFF_PEAK = 1793491200.0  # Sunday 2026-11-01 00:00
PEAK = 1793584800.0  # Monday 2026-11-02 02:00


def tracker(cost_budget=5.0):
    return BudgetTracker(
        RunBounds(
            token_budget=100_000_000,
            token_budget_tolerance=0,
            cost_budget_usd=cost_budget,
            tool_call_budget=100,
            run_timeout_s=60,
            context_retrieval_timeout_s=10,
            max_diff_lines=10000,
            external_operation_timeout_s=10,
        )
    )


def rows(nonce, usages):
    """Journal lines for primary requests with these (input, output) tokens, cumulative as OpenCode sends them."""
    yield {"nonce": nonce, "kind": "ready"}
    total_in = total_out = 0
    for number, (tokens_in, tokens_out) in enumerate(usages):
        base = {"nonce": nonce, "session": "session", "request": number, "request_kind": "primary"}
        yield {**base, "kind": "request"}
        total_in, total_out = total_in + tokens_in, total_out + tokens_out
        tokens = {"input": total_in, "output": total_out, "reasoning": 0, "cache": {"read": 0, "write": 0}}
        # OpenCode reports no cost for a subscription model.
        yield {**base, "kind": "usage", "tokens": tokens, "cost": 0}


def review(model, usages, budget, *, at_exit=False, now=OFF_PEAK):
    """Run the adapter over the journal; ``at_exit`` leaves every row to the final drain."""
    charges = StreamCharges()
    events = [
        {
            "type": "step_finish",
            "sessionID": "session",
            "part": {
                "id": f"part-{number}",
                "tokens": {"input": i, "output": o, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            },
        }
        for number, (i, o) in enumerate(usages)
    ]
    # With no step event to trigger it, the journal is read once, when the CLI has exited.
    stdout = "" if at_exit else "\n".join(json.dumps(e) for e in events)
    process = SimpleNamespace(stdout=io.StringIO(stdout), stderr=io.StringIO(""), pid=123, poll=lambda: None)
    ctx = SimpleNamespace(
        tool_state=SimpleNamespace(driver_reports_reads=False, repos={}, primary_repo_key=""),
        idle_timeout_s=60,
        resolved_model=model,
        budget_tracker=budget,
        stream_charges=charges,
    )
    with tempfile.TemporaryDirectory() as tmp, bind(budget) as live, ExitStack() as stack:
        os.environ["LOCALCI_PROFILE_PATH"] = str(Path(tmp) / "profile.jsonl")
        live.journal = UsageJournal(tmp)
        live.journal.path.write_text("".join(json.dumps(r) + "\n" for r in rows(live.journal.nonce, usages)))
        for name, value in {
            "watchdog_for_process": SimpleNamespace(stalled=False, touch=Mock(), stop=Mock()),
            "spawn_agent_cli": process,
            "start_stderr_drain": SimpleNamespace(join=Mock(), text=lambda: ""),
            "track_process_group": nullcontext(),
            "wait_or_kill_process_group": 0,
            "kill_process_group": None,
        }.items():
            stack.enter_context(patch.object(runner, name, return_value=value))
        stack.enter_context(patch.object(time, "time", return_value=now))
        result = adapter._run_opencode_cli_streaming(cmd=[], ctx=ctx, env={}, session={})
        assert not live.journal_error_type, live.journal_error_detail
        # What mergeCraft does once the dispatch returns.
        record_agent_usage(budget, result.usage, phase="reviewer_dispatch", streamed=charges)
        saved = json.loads((Path(tmp) / "mergecraft-usage.json").read_text())
    return result, charges, saved


for at_exit, now, multiplier in ((False, OFF_PEAK, 1), (True, OFF_PEAK, 1), (False, PEAK, 2)):
    budget = tracker()
    result, charges, saved = review(GO, [(1000, 100), (2000, 200)], budget, at_exit=at_exit, now=now)
    assert result.success, result.error
    assert budget.tokens_used == saved["total_tokens"] == 3300, (at_exit, budget.tokens_used, saved)
    assert budget.phase_totals["reviewer_dispatch"] == 3300, budget.phase_totals
    # A dispatch that ends early reports this split instead of its final usage.
    assert (charges.tokens, charges.input_tokens, charges.output_tokens) == (3300, 3000, 300), charges
    expected = multiplier * (3000 * 0.15 + 300 * 0.60) / 1_000_000
    assert abs(budget.cost_used - expected) < 1e-12, (budget.cost_used, expected)
    assert abs(result.usage.cost_usd - expected) < 1e-12, "The cost must be charged once"
print("PASS: journal steps are charged once and priced, while streaming and at the final drain")

budget = tracker()
result, _, _ = review(GO, [(20_000_000, 10_000_000)], budget)
assert not result.success and result.metadata.get("budget_exhausted"), result
assert budget.last_exhausted is not None and budget.last_exhausted.kind == "cost", budget.last_exhausted
assert "cost budget exhausted" in result.error, result.error
print("PASS: an OpenCode Go review stops at its cost limit")

budget = tracker()
result, _, _ = review("opencode-go/model-without-a-published-rate", [(1000, 100)], budget)
assert budget.tokens_used == 1100 and budget.cost_used == 0
assert result.usage.cost_usd is None, "An unknown price must stay unknown, never zero"
print("PASS: a model without a published rate reports an unknown cost")
