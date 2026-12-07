"""Hostile-agent cases for the lane fixer, added after its independent security review.

Each test reproduces one way an agent (or a pull request) could defeat a property the
fixer must hold: the budgets (F1), the branches a fix may be pushed to (F2), the
container's tools and privileges (F3, F6), the workspace the agent is given (F4), the
worker's memory and disk (F5), the process control and cost meter (F7), the head a lost
answer leaves behind (F8), the attempt's in-flight window (F9), agent text (F10) and
crash leftovers (F11). Nothing here reaches the network or starts Docker.
"""

import json
import math
from pathlib import Path

import pytest

from tests.lane_fakes import check, rows, staged
from tests.lane_fix_support import attempts
from tests.test_lane_fix import Case, red


class ScriptedEngine:
    """An engine whose result the test chooses, as a hostile agent could shape it."""

    def __init__(self, result=None, edit=None, error=None):
        self.result, self.edit, self.error = result, edit, error
        self.calls = 0

    async def run(self, work, control, out, limits, *, env):
        from localci.lane_fix import EngineResult

        self.calls += 1
        if self.error is not None:
            raise self.error
        if self.edit is not None:
            self.edit(Path(work))
        return self.result or EngineResult(cost_usd=None, log="")


def scripted(case, engine):
    case.fixer.engine = engine
    return engine


# ---------------------------------------------------------------- F1 budgets


def test_a_tiny_reported_cost_and_a_failed_exit_still_charge_the_ceiling_and_count(tmp_path):
    from localci.lane_fix import EngineResult

    case = Case(tmp_path)
    engine = scripted(case, ScriptedEngine(EngineResult(cost_usd=0.0001, log="", exit_code=1)))
    case.run(6)
    assert engine.calls == 3
    assert [row["cost_usd"] for row in attempts(case.store, kind="fix")] == [2.0, 2.0, 2.0]
    assert rows(case.store)[1]["state"] == "parked"


def test_a_lane_starts_at_most_five_attempts_a_day_with_the_default_budgets(tmp_path):
    from localci.lane_fix import EngineResult

    case = Case(
        tmp_path,
        prs=lambda shas: [
            red(1, shas["base"]),
            staged(2, sha=shas["pr2"], checks=[check(), check("types", "FAILURE")]),
        ],
    )
    engine = scripted(case, ScriptedEngine(EngineResult(cost_usd=0.0, log="", exit_code=1)))
    case.run(12)
    assert engine.calls == 5
    spent = sum(row["cost_usd"] for row in attempts(case.store))
    assert spent == 10.0


def test_a_budget_stop_and_a_head_moved_attempt_count(tmp_path):
    from localci.lane_fix import EngineResult

    case = Case(tmp_path)
    scripted(case, ScriptedEngine(EngineResult(cost_usd=2.0, log="", budget_exhausted=True)))
    case.run()
    assert rows(case.store)[1]["fix_attempts"] == 1


def test_the_reported_cost_is_kept_for_display_only(tmp_path):
    case = Case(tmp_path, cost=0.37)
    case.run()
    attempt = case.attempt()
    assert attempt["cost_usd"] == 2.0
    result = json.loads((case.root / "lanes" / attempt["id"] / "result.json").read_text())
    assert result == {"reported_cost_usd": 0.37}


def test_an_attempt_that_never_started_a_container_is_not_charged_or_counted(tmp_path):
    case = Case(tmp_path, prs=lambda shas: [red(1, "9" * 40)])  # a head the origin does not have
    engine = scripted(case, ScriptedEngine())
    case.run()
    assert engine.calls == 0
    attempt = case.attempt()
    assert (attempt["outcome"], attempt["cost_usd"]) == ("error", 0.0)
    assert attempt["summary"].startswith("preparing the fix failed: fetching 9999999")
    assert rows(case.store)[1]["fix_attempts"] == 0


@pytest.mark.parametrize(
    "line",
    [
        '{"type":"step_finish","part":{"cost":NaN}}',
        '{"type":"step_finish","part":{"cost":Infinity}}',
        '{"type":"step_finish","part":{"cost":1e999}}',
        '{"type":"step_finish","part":{"cost":-1}}',
        '{"type":"step_finish","part":{"cost":true}}',
        '{"type":"step_finish","part":{"cost":"1"}}',
        'x{"type":"step_finish","part":{"cost":5}}',
        '{"type":"step_finish","part":{"cost":5}}{"type":"step_finish","part":{"cost":5}}',
    ],
    ids=["nan", "infinity", "overflow", "negative", "bool", "string", "glued", "two-on-a-line"],
)
def test_a_cost_that_is_not_a_finite_non_negative_number_is_ignored(line):
    from localci.lane_agent import step_cost
    from localci.lane_fix import opencode_cost

    assert step_cost(line) is None
    assert opencode_cost(line) is None


def test_a_reported_total_that_overflows_is_unknown():
    from localci.lane_fix import opencode_cost

    line = json.dumps({"type": "step_finish", "part": {"cost": 1e308}})
    assert opencode_cost("\n".join([line] * 3)) is None
    assert math.isfinite(opencode_cost(line) or 0)
