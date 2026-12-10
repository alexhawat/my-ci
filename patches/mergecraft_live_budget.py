"""Observe native per-step enforcement without charging stream usage twice."""

from pathlib import Path


def apply(root):
    def replace(name, old, new):
        path = root / name
        text = path.read_text()
        if text.count(old) != 1:
            raise RuntimeError(f"Pinned live-budget anchor changed: {name}: {old[:80]}")
        text = text.replace(old, new, 1)
        compile(text, str(path), "exec")
        path.write_text(text)

    replace(
        "review/offline_agent.py",
        "                result = await attempt_agent.run(attempt_ctx)",
        "                from mergecraft.localci_live_budget import bind\n"
        "                budget_tracker.stream_tokens_charged = 0\n"
        "                budget_tracker.stream_cost_charged = 0.0\n"
        "                with bind(budget_tracker) as live_budget:\n"
        "                    result = await attempt_agent.run(attempt_ctx)",
    )
    # Enforce the existing cost ceiling on estimates before exporting billed usage.
    charge = (
        "        record_agent_usage(\n"
        "            budget_tracker,\n"
        "            usage,\n"
        '            phase="reviewer_dispatch",\n'
        "            streamed=attempt_ctx.stream_charges,\n"
        "        )\n"
    )
    replace(
        "review/offline_agent.py",
        "        _localci_usages.append(usage)\n" + charge,
        charge + "        usage = live_budget.reported_usage(usage)\n        _localci_usages.append(usage)\n",
    )
    replace(
        "agents/opencode.py",
        '    cache = tokens.get("cache")\n    cache = cache if isinstance(cache, dict) else {}',
        "    from mergecraft.localci_live_budget import current\n"
        "    live_budget = current()\n"
        "    try:\n"
        "        if live_budget is not None and not live_budget.accept(event):\n"
        "            # A duplicate is skipped; invalid counters or cost stop the review.\n"
        "            if live_budget.error:\n"
        "                accumulator.halt_reason = str(live_budget.error)\n"
        "            return\n"
        "    except Exception:\n"
        '        accumulator.halt_reason = "Live usage evidence failed; review stopped"\n'
        "        return\n"
        '    cache = tokens.get("cache")\n    cache = cache if isinstance(cache, dict) else {}',
    )
    replace(
        "agents/opencode.py",
        "    accumulator.absorb_usage(payload)\n    if stop:\n        accumulator.halt_reason = stop\n",
        "    accumulator.absorb_usage(payload)\n"
        "    if live_budget is not None:\n"
        "        try:\n"
        "            live_budget.observe(event, stop)\n"
        "        except Exception:\n"
        '            accumulator.halt_reason = "Live usage evidence failed; review stopped"\n'
        "            return\n"
        "    if stop:\n        accumulator.halt_reason = stop\n        return\n"
        "    if live_budget is not None and live_budget.loops.reason:\n"
        "        accumulator.halt_reason = live_budget.loops.reason\n",
    )
    # The new revision passes per-dispatch charges explicitly. A caller that reports
    # usage without them (the image's own accounting test) still pays only the
    # remainder, as the tracker did before the charges moved into StreamCharges.
    replace(
        "utils/run_bounds.py",
        "    phase_totals: Counter[str] = field(default_factory=Counter)\n"
        "    _over_target_warned: bool = field(default=False, repr=False)\n",
        "    phase_totals: Counter[str] = field(default_factory=Counter)\n"
        "    _over_target_warned: bool = field(default=False, repr=False)\n"
        "    stream_tokens_charged: int = 0\n"
        "    stream_cost_charged: float = 0.0\n",
    )
    replace(
        "utils/run_bounds.py",
        "    charges = streamed or StreamCharges()\n",
        "    charges = streamed\n"
        "    if charges is None:\n"
        "        charges = StreamCharges(\n"
        "            tokens=tracker.stream_tokens_charged, cost_usd=tracker.stream_cost_charged\n"
        "        )\n",
    )
    replace(
        "agents/stream_budget.py",
        "        if stream_charges is not None:\n            stream_charges.tokens += count\n",
        "        if budget_tracker is not None:\n"
        "            budget_tracker.stream_tokens_charged += count\n"
        "        if stream_charges is not None:\n"
        "            stream_charges.tokens += count\n",
    )
    replace(
        "agents/stream_budget.py",
        "            if stream_charges is not None:\n                stream_charges.cost_usd += cost_usd\n",
        "            if budget_tracker is not None:\n"
        "                budget_tracker.stream_cost_charged += cost_usd\n"
        "            if stream_charges is not None:\n"
        "                stream_charges.cost_usd += cost_usd\n",
    )
    replace(
        "review/offline_agent.py",
        """    except BudgetExhausted as exc:
        result = _offline_failure(
            error=str(exc),
            outcome=budget_exhaustion_outcome(exc),
            diff_path=str(materialization.path),
        )""",
        """    except BudgetExhausted as exc:
        outcome = budget_exhaustion_outcome(exc)
        packet_path = None
        try:
            packet_path = await asyncio.to_thread(
                _emit_offline_packet, prepared.tool_context, cwd=cwd,
                materialization=materialization, run_succeeded=False,
                structured_output=prepared.tool_context.tool_state.output, output_path=evidence_packet_path,
            )
        except Exception:
            logger.warning("Budget-stop evidence export unavailable")
        return OfflineReviewResult(
            success=False, error=str(exc), outcome=outcome,
            diff_path=str(materialization.path), evidence_packet_path=packet_path,
        )""",
    )
    # A bound secondary reviewer runs under the same live budget as the primary:
    # plan 0003's slot-bound dispatch is the seam that replaces the deleted
    # localci_review_pipeline.run_attempt wrapper.
    replace(
        "review/roster_execution.py",
        "    async def _invoke() -> AgentResult:\n"
        "        from mergecraft.tracing import get_tracer_from_settings\n"
        "        from mergecraft.tracing.signals import agent_run_span\n"
        "\n"
        "        with agent_run_span(\n"
        "            get_tracer_from_settings(settings),\n"
        "            agent_id=record_as,\n"
        '            role="reviewer",\n'
        "            executed_model=attempt_model,\n"
        "        ):\n"
        "            return await attempt_agent.run(run_ctx)\n",
        "    reported_usage = None\n"
        "\n"
        "    async def _invoke() -> AgentResult:\n"
        "        nonlocal reported_usage\n"
        "        from mergecraft.tracing import get_tracer_from_settings\n"
        "        from mergecraft.tracing.signals import agent_run_span\n"
        "\n"
        "        with agent_run_span(\n"
        "            get_tracer_from_settings(settings),\n"
        "            agent_id=record_as,\n"
        '            role="reviewer",\n'
        "            executed_model=attempt_model,\n"
        "        ):\n"
        "            from mergecraft.localci_live_budget import bind\n"
        "\n"
        "            with bind(tool_context.budget_tracker) as live_budget:\n"
        "                result = await attempt_agent.run(run_ctx)\n"
        "            reported_usage = live_budget.reported_usage(result.usage)\n"
        "            return result\n",
    )
    replace(
        "review/roster_execution.py",
        "        charge_reviewer_usage(\n"
        "            tool_state=tool_state,\n"
        "            budget_tracker=tool_context.budget_tracker,\n"
        "            usage=result.usage,\n"
        "            model=attempt_model,\n"
        "            streamed=run_ctx.stream_charges,\n"
        "        )\n",
        "        charge_reviewer_usage(\n"
        "            tool_state=tool_state,\n"
        "            budget_tracker=tool_context.budget_tracker,\n"
        "            usage=reported_usage if reported_usage is not None else result.usage,\n"
        "            model=attempt_model,\n"
        "            streamed=run_ctx.stream_charges,\n"
        "        )\n",
    )


if __name__ == "__main__":
    apply(Path("/opt/mergecraft/src/mergecraft"))
