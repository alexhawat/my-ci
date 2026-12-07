"""Hostile-agent cases for the lane fixer, added after its independent security review.

Each test reproduces one way an agent (or a pull request) could defeat a property the
fixer must hold: the budgets (F1), the branches a fix may be pushed to (F2), the
container's tools and privileges (F3, F6), the workspace the agent is given (F4), the
worker's memory and disk (F5), the process control and cost meter (F7), the head a lost
answer leaves behind (F8), the attempt's in-flight window (F9), agent text (F10) and
crash leftovers (F11). Nothing here reaches the network or starts Docker.
"""

import asyncio
import json
import math
from pathlib import Path

import pytest

from tests.lane_fakes import REPO, check, deps_lane, rows, staged
from tests.lane_fix_support import attempts, make_origin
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


# ---------------------------------------------------------------- F2 branches a fix may push to


def on_branch(name):
    return lambda shas: [red(1, shas["base"], headRefName=name)]


@pytest.mark.parametrize(
    ("branch", "why"),
    [
        ("main", "it is the repository's default branch"),
        ("dep_test", "it is a lane's staging or target branch"),
        ("ref_test", "it is a lane's staging or target branch"),
        ("promote/dep_test-20261208-0000", "it is reserved for my-ci's promotions"),
        ("lane-sync/dep_test-20261208-0000", "it is reserved for my-ci's promotions"),
    ],
)
def test_no_fix_starts_for_a_head_branch_that_is_not_safe_to_write(tmp_path, branch, why):
    from tests.lane_fakes import refactor_lane

    case = Case(tmp_path, prs=on_branch(branch))
    case.store.execute(
        "UPDATE repos SET config=? WHERE name=?",
        (
            json.dumps({"watch_only": True, "lanes": [deps_lane(fix={"enabled": True}), refactor_lane()]}),
            REPO,
        ),
    )
    case.run()
    assert case.stub.calls == []
    assert attempts(case.store) == []
    assert case.github.writes() == []
    state, reason = rows(case.store)[1]["state"], rows(case.store)[1]["reason"]
    assert (state, reason) == (
        "red",
        f"checks failing: lint failure; my-ci changes nothing on its head branch {branch}: {why}",
    )


def test_a_branch_behind_the_staging_branch_is_not_updated_when_it_is_the_default_branch(tmp_path):
    case = Case(tmp_path, prs=lambda shas: [red(1, shas["base"], headRefName="main", baseRefOid="b" * 40)])
    case.run()
    assert case.github.writes() == []
    assert attempts(case.store) == []


async def test_push_changes_refuses_a_head_branch_that_is_not_safe_on_its_fresh_read():
    from localci.lane_fix import UnsafeBranch, accept, push_changes
    from tests.lane_fakes import STAGING, FixGitHub, head
    from tests.test_lane_push import fix_lane, tree
    from tests.test_lane_push import write as change

    for branch, default in (("main", "main"), (STAGING, ""), ("promote/x", ""), ("a..b", "")):
        github = FixGitHub([staged(1, checks=[check("lint", "FAILURE")], headRefName=branch)])
        patch = accept([change("src/app.py")], fix_lane(), tree())
        with pytest.raises(UnsafeBranch) as caught:
            await push_changes(
                github, REPO, 1, patch, head=head(1), staging=STAGING, message="m", default=default
            )
        assert str(caught.value).endswith("; nothing was pushed"), branch
        assert github.writes() == [], branch


async def test_push_changes_reads_the_default_branch_from_the_pull_request_itself():
    from localci.lane_fix import UnsafeBranch, accept, push_changes
    from tests.lane_fakes import STAGING, FixGitHub, head
    from tests.test_lane_push import fix_lane, tree
    from tests.test_lane_push import write as change

    github = FixGitHub([staged(1, checks=[check("lint", "FAILURE")], headRefName="trunk")])
    original = github.request

    async def with_default(method, path, **kwargs):
        answer = await original(method, path, **kwargs)
        if method == "GET" and path == "repos/o/r/pulls/1":
            answer = {
                **answer,
                "base": {**answer["base"], "repo": {"full_name": REPO, "default_branch": "trunk"}},
            }
        return answer

    github.request = with_default  # type: ignore[method-assign]
    patch = accept([change("src/app.py")], fix_lane(), tree())
    with pytest.raises(UnsafeBranch):
        await push_changes(github, REPO, 1, patch, head=head(1), staging=STAGING, message="m")
    assert github.writes() == []


# ---------------------------------------------------------------- F3, F6 the container and its tools


class RecordingDocker:
    """``OpenCodeEngine``'s command runner, replaced: it records each call and, at the
    moment of the call, the archive a ``docker cp -`` is fed; ``docker cp <name>:… -`` gets
    the archive ``outputs`` holds for that source (an empty one by default)."""

    def __init__(self, outputs=None, start=(0, "")):
        self.calls: list[tuple[tuple, dict]] = []
        self.archives: list[bytes] = []
        self.outputs = outputs or {}
        self.start = start

    async def __call__(self, *args, **kwargs):
        import io
        import tarfile

        self.calls.append((args, kwargs))
        if kwargs.get("stdin_file") is not None:
            self.archives.append(Path(kwargs["stdin_file"]).read_bytes())
        if args[:2] == ("docker", "start"):
            return self.start
        if args[:2] == ("docker", "cp") and args[-1] == "-":
            data = self.outputs.get(args[2].split(":", 1)[1])
            if data is None:
                buffer = io.BytesIO()
                tarfile.open(fileobj=buffer, mode="w").close()
                data = buffer.getvalue()
            Path(kwargs["stdout_file"]).write_bytes(data)
        return 0, ""


def engine_run(tmp_path, docker, *, usd=2.0):
    from localci.lane_fix import Limits, OpenCodeEngine

    work, control, out = (
        tmp_path / "attempt" / "work",
        tmp_path / "attempt" / "control",
        tmp_path / "attempt" / "out",
    )
    for path in (work, control, out):
        path.mkdir(parents=True)
    (work / "src").mkdir()
    (work / "src" / "app.py").write_text("VALUE = 1\n")
    (work / "run.sh").write_text("#!/bin/sh\n")
    (work / "run.sh").chmod(0o755)
    engine = OpenCodeEngine(docker, image="example.invalid/review:test", cpus=2, memory_gb=4)
    limits = Limits(seconds=1200, usd=usd, model="openai/gpt-test", container="localci-lane-fix-abc")
    result = asyncio.run(engine.run(work, control, out, limits, env={"OPENAI_API_KEY": "k-FAKE"}))
    return result, work, control, out


def test_the_container_drops_every_privilege_and_runs_as_the_review_user(tmp_path):
    docker = RecordingDocker()
    engine_run(tmp_path, docker)
    [(create, _)] = [call for call in docker.calls if call[0][:2] == ("docker", "create")]
    for flag in (
        "--user=mergecraft",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=1024",
    ):
        assert flag in create, flag


def test_the_agent_gets_file_tools_only(tmp_path):
    docker = RecordingDocker()
    _, _, control, _ = engine_run(tmp_path, docker)
    config = json.loads((control / "opencode.json").read_text())
    permission = config["permission"]
    assert permission["*"] == "deny"
    assert {tool for tool, rule in permission.items() if rule != "deny"} <= {
        "read",
        "edit",
        "glob",
        "grep",
        "list",
    }
    for tool in ("execute", "webfetch", "websearch"):
        assert permission[tool] == "deny"


def test_the_prompt_says_the_agent_runs_no_commands():
    from localci.lane_fix import PROMPT

    assert "cannot run commands" in PROMPT
    assert "test suite" not in PROMPT.replace("cannot run", "")  # no instruction to run one


def test_the_inputs_go_in_as_one_archive_the_review_user_can_write(tmp_path):
    import io
    import tarfile

    docker = RecordingDocker()
    engine_run(tmp_path, docker)
    [(copy, kwargs)] = [call for call in docker.calls if call[0][:3] == ("docker", "cp", "-")]
    assert copy == ("docker", "cp", "-", "localci-lane-fix-abc:/")
    [archive] = docker.archives
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        members = {member.name: member for member in bundle.getmembers()}
    assert {"work", "work/src/app.py", "work/run.sh", "control/opencode.json", "out"} <= set(members)
    assert members["work"].mode == 0o777 and members["work/src/app.py"].mode == 0o666
    assert members["work/run.sh"].mode == 0o777
    assert all(member.uid == 0 and member.gid == 0 and not member.uname for member in members.values())


# ---------------------------------------------------------------- F4 the workspace is the head's bytes


ATTRIBUTES = {
    ".gitattributes": b"*.bat eol=crlf\nid.txt ident\n*.txt filter=hostile\n",
    "build.bat": b"@echo off\necho build\n",
    "id.txt": b"$Id$\n",
}


def test_gitattributes_change_nothing_the_agent_did_not_change(tmp_path):
    from localci.lane_fix import collect_changes, prepare_workspace
    from tests.lane_fakes import blob_sha
    from tests.lane_fix_support import FAKE_TOKEN

    origin, shas = make_origin(tmp_path, {"attrs": ATTRIBUTES})
    work = tmp_path / "attempt-work"
    manifest = asyncio.run(prepare_workspace(work, url=str(origin), head=shas["attrs"], token=FAKE_TOKEN))
    for path, data in ATTRIBUTES.items():
        assert (work / path).read_bytes() == data, path
        assert manifest[path] == ("100644", blob_sha(data))
    assert collect_changes(work, manifest) == []


def test_the_token_is_never_on_a_command_line(tmp_path, monkeypatch):
    from localci import lane_fix
    from tests.lane_fix_support import FAKE_TOKEN

    seen: list[tuple] = []
    original = asyncio.create_subprocess_exec

    async def recording(*args, **kwargs):
        seen.append(args)
        return await original(*args, **kwargs)

    monkeypatch.setattr(lane_fix.asyncio, "create_subprocess_exec", recording)
    origin, shas = make_origin(tmp_path)
    asyncio.run(
        lane_fix.prepare_workspace(tmp_path / "w", url=str(origin), head=shas["base"], token=FAKE_TOKEN)
    )
    assert seen
    assert not any(FAKE_TOKEN in str(arg) for args in seen for arg in args)
