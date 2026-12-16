"""Route the installed CLI's complete native usage through upstream accounting."""

from pathlib import Path


def replace(path, old, new):
    value = path.read_text()
    if value.count(old) != 1:
        raise RuntimeError(f"Pinned compaction anchor changed: {path.name}: {old[:60]}")
    value = value.replace(old, new, 1)
    compile(value, str(path), "exec")
    path.write_text(value)


# The journal carries no step time and mergeCraft prices OpenCode Go only for a known one.
# Rows are read as they arrive, so the reader's clock serves; the journal's own would be
# the agent's to write. The dispatch's stream charges keep the final charge to the remainder.
ABSORB = """lambda row: _absorb_step_usage(
                accumulator, {{**row, "timestamp": time.time() * 1000}},
                model={model}, budget_tracker={budget}, stream_charges={charges},
            )"""


def reconcile_final_call(path):
    anchor = "    def classify(returncode: int, stderr_text: str) -> AgentResult:\n"
    replace(
        path,
        anchor,
        anchor
        + """        import time

        from mergecraft.localci_compaction import consume
        consume(
            accumulator, {},
            """
        + ABSORB.format(
            model="ctx.resolved_model",
            budget="ctx.budget_tracker",
            charges="getattr(ctx, 'stream_charges', None)",
        )
        + """,
            final=True,
            unrouted=returncode != 0 and (session or {}).get("error_type") == "provider.no-route",
        )
""",
    )


def apply(root):
    path = root / "agents/opencode_config.py"
    replace(
        path,
        "    return json.dumps(config)",
        "    from mergecraft.localci_compaction import configure\n    configure(ctx, model, config)\n    return json.dumps(config)",
    )
    path = root / "agents/opencode.py"
    anchor = '    if event.get("type") != "step_finish":\n        return\n    part = event.get("part")'
    replace(
        path,
        anchor,
        """    import time

    from mergecraft.localci_compaction import consume
    if consume(
            accumulator, event,
            """
        + ABSORB.format(model="model", budget="budget_tracker", charges="stream_charges")
        + """,
    ):
        return
"""
        + anchor,
    )
    reconcile_final_call(path)


if __name__ == "__main__":
    apply(Path("/opt/mergecraft/src/mergecraft"))
