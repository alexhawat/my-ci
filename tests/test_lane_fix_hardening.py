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
import time
from pathlib import Path

import pytest

from tests.lane_fakes import REPO, check, deps_lane, rows, staged
from tests.lane_fix_support import attempts, make_origin, write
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
        "waiting",
        f"not merged: my-ci changes nothing on its head branch {branch}: {why}",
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
        if args[:2] == ("docker", "inspect"):
            return 0, "none false 0"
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
    # ``external_directory`` is a map of directories, checked on its own below.
    allowed = {tool for tool, rule in permission.items() if rule != "deny" and tool != "external_directory"}
    assert allowed <= {"read", "edit", "glob", "grep", "list"}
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


# ---------------------------------------------------------------- F5 the worker's memory and disk


def tar_of(entries, prefix="work"):
    """An archive as ``docker cp <name>:/work -`` streams it: ``entries`` are
    ``(name, kind, data_or_target)`` with kind ``file``, ``exec``, ``dir``, ``link``,
    ``hardlink``, ``fifo`` or ``chardev``."""
    import io
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as bundle:
        root = tarfile.TarInfo(prefix)
        root.type, root.mode = tarfile.DIRTYPE, 0o755
        bundle.addfile(root)
        for name, kind, value in entries:
            member = tarfile.TarInfo(f"{prefix}/{name}")
            member.mode = 0o755 if kind == "exec" else 0o644
            if kind in ("file", "exec"):
                member.size = len(value)
                bundle.addfile(member, io.BytesIO(value))
                continue
            member.type = {
                "dir": tarfile.DIRTYPE,
                "link": tarfile.SYMTYPE,
                "hardlink": tarfile.LNKTYPE,
                "fifo": tarfile.FIFOTYPE,
                "chardev": tarfile.CHRTYPE,
            }[kind]
            member.linkname = value if kind in ("link", "hardlink") else ""
            bundle.addfile(member)
    return buffer.getvalue()


def unpack(tmp_path, data, **limits):
    from localci.lane_agent import unpack_work

    archive = tmp_path / "work.tar"
    archive.write_bytes(data)
    dest = tmp_path / "unpacked"
    unpack_work(archive, dest, **{"max_members": 1000, "max_bytes": 1_000_000, **limits})
    return dest


def test_unpacking_never_writes_through_a_link_or_outside(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    dest = unpack(
        tmp_path,
        tar_of(
            [
                ("a.py", "file", b"x = 1\n"),
                ("run.sh", "exec", b"#!/bin/sh\n"),
                ("escape", "link", str(outside)),
                ("escape/pwned.txt", "file", b"through the link\n"),
            ]
        ),
    )
    assert (dest / "a.py").read_bytes() == b"x = 1\n"
    assert (dest / "run.sh").stat().st_mode & 0o100
    assert (dest / "escape").is_symlink()
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("kind", ["fifo", "chardev", "hardlink"])
def test_a_special_member_becomes_an_entry_the_guard_refuses(tmp_path, kind):
    from localci.lane_fix import collect_changes, patch_refusal
    from tests.test_lane_patch_guard import fix_lane

    dest = unpack(tmp_path, tar_of([("odd", kind, "a.py" if kind == "hardlink" else "")]))
    changes = collect_changes(dest, {})
    assert [(c.path, c.mode) for c in changes] == [("odd", "")]
    assert patch_refusal(changes, fix_lane(), {}).startswith("refused odd: symlinks, submodules")


def test_unpacking_stops_at_the_member_and_byte_caps(tmp_path):
    from localci.lane_agent import WorkTooLarge

    with pytest.raises(WorkTooLarge) as caught:
        unpack(tmp_path, tar_of([(f"f{i}", "file", b"x") for i in range(20)]), max_members=10)
    assert str(caught.value) == "the agent's work directory holds more than 10 entries"
    with pytest.raises(WorkTooLarge) as caught:
        (tmp_path / "b").mkdir()
        unpack(tmp_path / "b", tar_of([("big", "file", b"x" * 5000)]), max_bytes=4096)
    assert str(caught.value) == "the agent's work directory holds more than 4096 bytes"


async def test_the_copy_out_stream_is_capped_and_the_copier_killed(tmp_path):
    from localci.lane_agent import WorkTooLarge, run_command

    with pytest.raises(WorkTooLarge):
        await run_command(
            "sh",
            "-c",
            "head -c 3000000 /dev/zero; sleep 30",
            stdout_file=tmp_path / "out.tar",
            limit=1_000_000,
        )
    assert (tmp_path / "out.tar").stat().st_size <= 1_000_000 + 65_536


def test_a_work_directory_that_grew_too_large_is_refused_and_parks(tmp_path):
    from localci.lane_agent import WorkTooLarge

    case = Case(tmp_path)

    async def huge(work, control, out, limits, *, env):
        raise WorkTooLarge("the agent's work directory holds more than 10 entries")

    case.stub.run = huge  # type: ignore[method-assign]
    case.run()
    attempt = case.attempt()
    assert (attempt["outcome"], attempt["summary"]) == (
        "refused",
        "refused: the agent's work directory holds more than 10 entries",
    )
    assert rows(case.store)[1]["state"] == "parked"


def test_unchanged_files_are_hashed_and_never_kept(tmp_path, monkeypatch):
    from localci import lane_fix
    from tests.lane_fakes import blob_sha

    work = tmp_path / "work"
    work.mkdir()
    manifest = {}
    for i in range(40):
        data = bytes([i]) * 200_000
        (work / f"f{i}.bin").write_bytes(data)
        manifest[f"f{i}.bin"] = ("100644", blob_sha(data))
    (work / "f0.bin").write_bytes(b"changed\n")
    kept: list[str] = []
    original = lane_fix.read_change

    def counting(path):
        kept.append(path.name)
        return original(path)

    monkeypatch.setattr(lane_fix, "read_change", counting)
    changes = lane_fix.collect_changes(work, manifest)
    assert [(c.path, c.data) for c in changes] == [("f0.bin", b"changed\n")]
    assert kept == ["f0.bin"]


def test_collecting_stops_at_more_changes_than_any_lane_allows(tmp_path):
    from localci.lane_fix import PatchRefused, collect_changes

    work = tmp_path / "work"
    work.mkdir()
    for i in range(150):
        (work / f"n{i}.py").write_text("x = 1\n")
    with pytest.raises(PatchRefused) as caught:
        collect_changes(work, {})
    assert str(caught.value) == "refused: the agent changed more than 100 paths"


def test_collecting_refuses_one_changed_file_larger_than_any_lane_allows(tmp_path):
    from localci.lane_fix import PatchRefused, collect_changes

    work = tmp_path / "work"
    work.mkdir()
    (work / "big.txt").write_bytes(b"a" * 1_000_001)
    with pytest.raises(PatchRefused) as caught:
        collect_changes(work, {})
    assert str(caught.value) == "refused: a changed file's new content is larger than 1000000 bytes"


# ---------------------------------------------------------------- F7 process control and the meter


def step(cost):
    return json.dumps({"type": "step_finish", "part": {"cost": cost}})


class StreamingDocker(RecordingDocker):
    """``docker start -a`` feeds ``lines`` to the meter one by one, as the agent prints them."""

    def __init__(self, lines):
        super().__init__()
        self.lines = lines
        self.fed: list[str] = []

    async def __call__(self, *args, **kwargs):
        if args[:2] == ("docker", "start"):
            self.calls.append((args, kwargs))
            for line in self.lines:
                self.fed.append(line)
                kwargs["on_line"](line)
            return 0, "\n".join(self.lines)
        return await super().__call__(*args, **kwargs)


def test_the_meter_stops_the_agent_once_the_reported_cost_reaches_the_ceiling(tmp_path):
    docker = StreamingDocker([step(0.9), "log", step(0.9), step(0.9), step(0.9)])
    result, *_ = engine_run(tmp_path, docker)
    assert result.budget_exhausted and result.cost_usd == pytest.approx(2.7)
    assert len(docker.fed) == 4
    assert docker.calls[-1][0] == ("docker", "rm", "-fv", "localci-lane-fix-abc")
    assert not any(call[0][:3] == ("docker", "cp", "localci-lane-fix-abc:/work") for call in docker.calls)


@pytest.mark.parametrize(
    "lines",
    [
        ["garbage", '{"type":"step_finish"', step(0.0001)],
        ["x" + step(5), step(5) + step(5)],
        ['{"type":"step_finish","part":{"cost":NaN}}', step(-3), step(True)],
    ],
    ids=["garbled-and-tiny", "glued", "nan-negative-bool"],
)
def test_lines_the_meter_cannot_read_do_not_stop_it_and_charge_nothing_less(tmp_path, lines):
    docker = StreamingDocker(lines)
    result, *_ = engine_run(tmp_path, docker)
    assert not result.budget_exhausted


def test_one_huge_reported_step_stops_the_agent(tmp_path):
    result, *_ = engine_run(tmp_path, StreamingDocker([step(1e308)]))
    assert result.budget_exhausted


async def test_a_line_split_across_reads_and_stderr_between_lines_are_metered(tmp_path):
    from localci.lane_agent import run_command, step_cost

    seen: list[float] = []
    line = step(0.5)
    half = len(line) // 2
    script = (
        f"printf '%s' '{line[:half]}'; sleep 0.2; printf '%s\\n' '{line[half:]}'; "
        f"echo 'log on stderr' >&2; printf '%s\\n' '{line}'"
    )
    await run_command("sh", "-c", script, on_line=lambda text: seen.append(step_cost(text) or 0.0))
    assert sum(seen) == 1.0


async def test_a_timeout_kills_the_whole_process_group(tmp_path):
    from localci.lane_agent import run_command

    marker = tmp_path / "survived"
    with pytest.raises(TimeoutError):
        await run_command("sh", "-c", f"(sleep 2; touch {marker}) & sleep 30", max_seconds=1)
    await asyncio.sleep(2.5)
    assert not marker.exists()


async def test_output_past_the_cap_ends_the_command(tmp_path):
    from localci.lane_agent import OUTPUT_LIMIT, run_command

    with pytest.raises(RuntimeError) as caught:
        await run_command("sh", "-c", f"head -c {OUTPUT_LIMIT + 10} /dev/zero; sleep 30", max_seconds=30)
    assert str(caught.value) == f"sh wrote more than {OUTPUT_LIMIT} bytes"


# ---------------------------------------------------------------- F8 a lost answer to the ref move


def test_a_ref_move_whose_answer_is_lost_still_leaves_the_head_known_as_my_cis(tmp_path):
    import httpx

    case = Case(tmp_path)
    original = case.github.request

    async def lost(method, path, **kwargs):
        answer = await original(method, path, **kwargs)
        if method == "PATCH" and "/git/refs/heads/" in path:
            raise httpx.ReadTimeout("the answer was lost")
        return answer

    case.github.request = lost  # type: ignore[method-assign]
    case.run()
    [commit] = case.github.made_commits
    assert case.github.pr(REPO, 1)["headRefOid"] == commit  # GitHub did move it
    attempt = case.attempt()
    assert (attempt["outcome"], attempt["head_after"]) == ("error", commit)
    case.run()
    row = rows(case.store)[1]
    assert (row["head"], row["fix_attempts"]) == (commit, 1)  # not taken for someone else's push


# ---------------------------------------------------------------- F9 a long attempt stays in flight


def test_a_fix_attempt_running_longer_than_an_hour_is_still_in_flight(tmp_path):
    block = asyncio.Event()
    case = Case(tmp_path, block=block)

    async def go():
        await case.engine.run_once()
        assert case.stub.started is not None
        await asyncio.wait_for(case.stub.started.wait(), 30)
        case.store.execute("UPDATE lane_attempts SET started=? WHERE kind='fix'", (time.time() - 7200,))
        await case.engine.run_once()
        during = rows(case.store)[1]["state"]
        block.set()
        await case.engine.drain()
        return during

    assert asyncio.run(go()) == "fixing"
    row = rows(case.store)[1]
    assert (row["state"], row["fix_attempts"]) == ("fixing", 1)
    assert case.attempt()["outcome"] == "pushed"


# ---------------------------------------------------------------- F10 agent text


HIDDEN = "‮⁦​‍﻿\x07\x1b"


def test_agent_text_loses_bidi_zero_width_and_control_characters():
    from localci.lane_fix import commit_message, fix_title, staging_fix_body

    summary = f"Fix{HIDDEN} lint\n\nThe {HIDDEN}import was unused.\n"
    texts = [
        commit_message("deps", summary, "abc"),
        fix_title(summary),
        staging_fix_body("dep_test", [1], summary, "abc"),
    ]
    for text in texts:
        assert not any(char in text for char in HIDDEN), repr(text)
    assert texts[0] == "fix(deps): Fix lint\n\nThe import was unused.\n\nMy-CI-Lane-Attempt: abc"


# ---------------------------------------------------------------- F11 crash leftovers


def test_the_env_file_lives_in_the_attempts_own_directory_and_goes(tmp_path):
    docker = RecordingDocker()
    _, work, _, _ = engine_run(tmp_path, docker)
    [(create, _)] = [call for call in docker.calls if call[0][:2] == ("docker", "create")]
    env_file = Path(create[create.index("--env-file") + 1])
    assert env_file.parent == work.parent / "private"
    assert not env_file.parent.exists()


def leftovers(root: Path, attempt: str) -> Path:
    directory = root / "lanes" / attempt
    for name in ("work", "control", "out", "private"):
        (directory / name).mkdir(parents=True)
        (directory / name / "file").write_text("left by a crash\n")
    (directory / "agent.log").write_text("log\n")
    return directory


def test_starting_the_worker_removes_what_a_crashed_attempt_left(tmp_path):
    from localci.lane_fix import sweep_attempts

    directory = leftovers(tmp_path, "a" * 32)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("not the worker's\n")
    (tmp_path / "lanes" / ("b" * 32)).symlink_to(outside)
    sweep_attempts(tmp_path)
    assert sorted(path.name for path in directory.iterdir()) == ["agent.log"]
    assert (outside / "keep").exists()


def test_prune_removes_a_finished_attempts_scratch_and_leaves_a_running_one(tmp_path, monkeypatch):
    from localci.controller import Controller

    monkeypatch.setenv("LOCALCI_TOKEN_FILE", str(tmp_path / "no-token"))
    controller = Controller(tmp_path / "data")
    finished = leftovers(tmp_path / "data", "f" * 32)
    running = leftovers(tmp_path / "data", "e" * 32)
    for attempt, done in (("f" * 32, time.time() - 60), ("e" * 32, None)):
        controller.store.execute(
            """INSERT INTO lane_attempts(id,repo,number,lane,kind,head_before,outcome,started,finished)
            VALUES(?,?,1,'deps','fix',?,'running',?,?)""",
            (attempt, REPO, "9" * 40, time.time() - 120, done),
        )
    controller.prune()
    assert sorted(path.name for path in finished.iterdir()) == ["agent.log"]
    assert (running / "work" / "file").exists()


def test_a_fix_waits_until_the_worker_has_removed_old_containers(tmp_path):
    from localci.lane_fix import Fixer

    order: list[str] = []
    ready = asyncio.Event()

    async def wait_ready():
        order.append("waited")
        await ready.wait()

    case = Case(tmp_path)
    case.fixer = Fixer(
        root=case.root,
        engine=case.stub,
        secrets=case.fixer.secrets,
        token=case.fixer.token,
        clone_url=case.fixer.clone_url,
        ready=wait_ready,
    )
    case.restart()

    async def go():
        await case.engine.run_once()
        await asyncio.sleep(0.2)
        started_before = len(case.stub.calls)
        ready.set()
        await case.engine.drain()
        return started_before

    assert asyncio.run(go()) == 0
    assert order == ["waited"] and len(case.stub.calls) == 1


def test_the_stored_summary_loses_hidden_characters_too(tmp_path):
    from localci.lane_fix import read_summary

    out = tmp_path / "out"
    out.mkdir()
    (out / "summary.md").write_text(f"Fix{HIDDEN} lint\n")
    assert read_summary(out, []) == "Fix lint"


# ================================================================ second review round


# ---------------------------------------------------------------- N1 unsafe heads: route, merge, delete


def lane_with_unsafe_head(tmp_path, head_branch, **deps_fields):
    from tests.lane_fakes import LaneGitHub, lane, make_store

    store = make_store(
        tmp_path,
        lanes=[
            deps_lane(**deps_fields),
            lane(id="b", staging_branch="dep_test2", match=[{"labels": ["other"]}]),
        ],
    )
    github = LaneGitHub(
        [staged(9, headRefName=head_branch)],
        branches={"main": "b" * 40, "dep_test": "a" * 40, "dep_test2": "9" * 40, "develop": "9" * 40},
    )
    return store, github


@pytest.mark.parametrize(
    ("head_branch", "fields", "why"),
    [
        ("dep_test2", {}, "it is a lane's staging or target branch"),
        ("develop", {"target_branch": "develop"}, "it is a lane's staging or target branch"),
        ("main", {}, "it is the repository's default branch"),
    ],
    ids=["other-lanes-staging", "non-default-target", "default"],
)
def test_a_pr_with_an_unsafe_head_is_never_routed_merged_or_its_branch_deleted(
    tmp_path, head_branch, fields, why
):
    from tests.lane_fakes import lane_result, run_pass

    store, github = lane_with_unsafe_head(tmp_path, head_branch, **fields)
    for _ in range(3):
        run_pass(store, github)
    assert 9 not in rows(store)
    assert not any(r[0] in ("PUT", "DELETE") for r in github.requests)
    reasons = [d["reason"] for d in lane_result(store)["decisions"] if d["pr"] == 9]
    assert reasons == [f"not routed: my-ci changes nothing on its head branch {head_branch}: {why}"]


def test_a_routed_row_with_an_unsafe_head_from_before_is_never_merged(tmp_path):
    from tests.lane_fakes import run_pass, seed

    store, github = lane_with_unsafe_head(tmp_path, "dep_test2")
    seed(store, 9)
    run_pass(store, github)
    assert not any(r[0] in ("PUT", "DELETE") for r in github.requests)
    row = rows(store)[9]
    assert (row["state"], row["reason"]) == (
        "waiting",
        "not merged: my-ci changes nothing on its head branch dep_test2: it is a lane's staging or target branch",
    )


async def test_the_shared_deletion_keeps_a_branch_it_is_told_to_protect():
    from localci.auto_merge import delete_merged_branch
    from tests.lane_fakes import LaneGitHub, head, repository

    github = LaneGitHub(
        [staged(9, headRefName="dep_test2")], branches={"main": "b" * 40, "dep_test2": head(9)}
    )
    pr = {"headRefName": "dep_test2", "headRefOid": head(9)}
    note = await delete_merged_branch(github, REPO, pr, repository(), set(), protected={"dep_test2"})
    assert note == "branch dep_test2 kept: it is a lane's staging or target branch"
    assert github.requests == []


def test_the_shared_predicate_allows_a_kinds_own_prefix_only():
    from localci.lanes import unsafe_branch

    assert (
        unsafe_branch("promote/dep_test-1", default="main", lanes=set())
        == "it is reserved for my-ci's promotions"
    )
    assert unsafe_branch("promote/dep_test-1", default="main", lanes=set(), allowed=("promote/",)) == ""
    assert unsafe_branch("lane-sync/x", default="main", lanes=set(), allowed=("promote/",)) != ""


# ---------------------------------------------------------------- N2 stored credentials are never pushed


SECRET = "review-key-FAKE-not-a-real-key-0001"


def guard(changes, secrets):
    from localci.lane_fix import patch_refusal
    from tests.test_lane_patch_guard import fix_lane, head_tree

    return patch_refusal(changes, fix_lane(), head_tree(), secrets=secrets)


def test_a_file_holding_a_stored_credential_is_refused_without_echoing_it():
    from tests.test_lane_patch_guard import write as change

    message = guard([change("src/app.py", f"KEY = '{SECRET}'\n".encode())], [SECRET])
    assert message == "refused src/app.py: its new content holds a stored credential"
    assert SECRET not in message


def test_an_encoded_credential_is_refused_too():
    import base64

    from tests.test_lane_patch_guard import write as change

    encoded = base64.b64encode(f"user:{SECRET}".encode())
    assert guard([change("src/app.py", b"AUTH = '" + encoded + b"'\n")], [SECRET]) == (
        "refused src/app.py: its new content holds a stored credential"
    )
    secret = "p@ss word/FAKE-0001"
    assert guard([change("src/b.py", b"url = 'https://u:p%40ss%20word%2FFAKE-0001@host'\n")], [secret]) == (
        "refused src/b.py: its new content holds a stored credential"
    )


def test_a_path_holding_a_stored_credential_is_refused_without_echoing_it():
    from tests.test_lane_patch_guard import write as change

    message = guard([change(f"src/{SECRET}.py")], [SECRET])
    assert message == "refused: a changed path holds a stored credential"


def test_a_short_stored_value_does_not_refuse_every_change():
    from tests.test_lane_patch_guard import write as change

    assert guard([change("src/app.py", b"abc = 1\n")], ["abc", "", "  "]) is None


def test_the_agent_writing_the_review_key_into_a_file_pushes_nothing(tmp_path):
    from tests.lane_fix_support import REVIEW_VALUE

    case = Case(tmp_path, edit=write("src/app.py", f"KEY = '{REVIEW_VALUE}'\n".encode()))
    case.run()
    assert case.github.writes() == []
    attempt = case.attempt()
    assert (attempt["outcome"], attempt["summary"]) == (
        "refused",
        "refused src/app.py: its new content holds a stored credential",
    )
    assert REVIEW_VALUE not in json.dumps(rows(case.store)[1])


def test_a_summary_holding_a_stored_credential_pushes_nothing(tmp_path):
    from tests.lane_fix_support import REVIEW_VALUE

    case = Case(tmp_path, summary=f"Fix lint\n\nused {REVIEW_VALUE}\n")
    case.run()
    assert case.github.writes() == []
    assert case.attempt()["summary"] == "refused: the agent's summary holds a stored credential"


# ---------------------------------------------------------------- N3 read scope


def test_the_agent_may_read_control_and_out_but_no_other_outside_directory(tmp_path):
    _, _, control, _ = engine_run(tmp_path, RecordingDocker())
    permission = json.loads((control / "opencode.json").read_text())["permission"]
    assert permission["external_directory"] == {"*": "deny", "/control/**": "allow", "/out/**": "allow"}


# ---------------------------------------------------------------- N4 an attempt that cannot start backs off


def test_an_attempt_that_cannot_start_is_tried_again_only_after_an_hour_for_the_same_head(tmp_path):
    case = Case(tmp_path, prs=lambda shas: [red(1, "9" * 40)])  # a head the origin does not have
    case.run(3)
    case.restart()
    case.run()
    [attempt] = attempts(case.store, kind="fix")
    assert attempt["cost_usd"] == 0.0
    reason = rows(case.store)[1]["reason"]
    assert reason.startswith(
        "checks failing: lint failure; a fix waits: the last attempt for this head could not start ("
    )
    case.store.execute("UPDATE lane_attempts SET started=started-3700")
    case.run()
    assert len(attempts(case.store, kind="fix")) == 2


def test_the_fix_fetch_is_bounded_well_below_ten_minutes():
    from localci import lane_fix

    assert lane_fix.FETCH_SECONDS <= 180


# ---------------------------------------------------------------- N5 hidden characters in paths


@pytest.mark.parametrize("path", ["src/a‮b.py", "src/​app.py", "src/a⁦b.py"])
def test_a_path_with_hidden_characters_is_refused(path):
    from tests.test_lane_patch_guard import write as change

    assert guard([change(path)], []) == f"refused {json.dumps(path)}: its name holds hidden characters"


# ---------------------------------------------------------------- N6 a start-up that never finishes


def test_a_fix_does_not_wait_forever_for_the_start_up_sweep(tmp_path, monkeypatch):
    from localci import lane_fix
    from localci.lane_fix import Fixer

    monkeypatch.setattr(lane_fix, "READY_SECONDS", 0.2)
    never = asyncio.Event()

    async def wait_forever():
        await never.wait()

    case = Case(tmp_path)
    case.fixer = Fixer(
        root=case.root,
        engine=case.stub,
        secrets=case.fixer.secrets,
        token=case.fixer.token,
        clone_url=case.fixer.clone_url,
        ready=wait_forever,
    )
    case.restart()
    case.run()
    assert case.stub.calls == []
    attempt = case.attempt()
    assert (attempt["outcome"], attempt["cost_usd"]) == ("error", 0.0)
    assert (
        attempt["summary"] == "the worker's start-up has not removed old fix containers yet; no fix started"
    )
    assert case.engine.fixes == {}
    assert rows(case.store)[1]["fix_attempts"] == 0


# ================================================================ third review round


# ---------------------------------------------------------------- N7 a credential in a file name


@pytest.mark.parametrize(
    "path",
    [f"src/x\t{SECRET}", f"src/x\n{SECRET}.py", f"../{SECRET}", f"src/../{SECRET}.py", f"src/​{SECRET}.py"],
    ids=["tab", "newline", "dotdot", "dotdot-inside", "hidden-character"],
)
def test_a_credential_in_a_path_another_path_rule_refuses_is_never_quoted(path):
    from tests.test_lane_patch_guard import write as change

    message = guard([change(path)], [SECRET])
    assert message == "refused: a changed path holds a stored credential"
    assert SECRET not in (message or "")


def test_a_credential_in_a_path_below_a_link_of_the_head_is_never_quoted():
    from localci.lane_fix import patch_refusal
    from tests.test_lane_patch_guard import fix_lane, head_tree
    from tests.test_lane_patch_guard import write as change

    tree = head_tree({"vendor": ("120000", b"../elsewhere")})
    message = patch_refusal([change(f"vendor/{SECRET}.py")], fix_lane(), tree, secrets=[SECRET])
    assert message == "refused: a changed path holds a stored credential"


def test_a_credential_in_an_oversized_files_name_is_never_quoted(tmp_path):
    from localci.lane_fix import MAX_CONTENT
    from tests.lane_fix_support import REVIEW_VALUE

    case = Case(tmp_path, edit=write(f"src/{REVIEW_VALUE}.py", b"x" * (MAX_CONTENT + 1)))
    case.run()
    assert case.github.writes() == []
    attempt = case.attempt()
    assert attempt["outcome"] == "refused"
    assert attempt["summary"] == (f"refused: a changed file's new content is larger than {MAX_CONTENT} bytes")
    assert REVIEW_VALUE not in json.dumps(rows(case.store)[1])


def test_a_credential_in_one_of_too_many_files_is_never_quoted(tmp_path):
    from localci.lane_fix import MAX_CHANGED
    from tests.lane_fix_support import REVIEW_VALUE

    def many(work: Path):
        for n in range(MAX_CHANGED + 1):
            write(f"src/m{n:03}_{REVIEW_VALUE}.py", b"x = 1\n")(work)

    case = Case(tmp_path, edit=many)
    case.run()
    attempt = case.attempt()
    assert (attempt["outcome"], attempt["summary"]) == (
        "refused",
        f"refused: the agent changed more than {MAX_CHANGED} paths",
    )


def test_an_engine_error_naming_a_credential_is_never_logged_or_stored(tmp_path, caplog):
    import logging

    from tests.lane_fix_support import CI_VALUE, REVIEW_VALUE

    case = Case(tmp_path)
    scripted(case, ScriptedEngine(error=OSError(f"cannot open /work/src/{REVIEW_VALUE} or {CI_VALUE}")))
    with caplog.at_level(logging.DEBUG):
        case.run()
    attempt = case.attempt()
    assert (attempt["outcome"], attempt["summary"]) == ("error", "the fix agent failed (OSError)")
    logged = "\n".join(caplog.text.splitlines())
    assert "the fix agent failed" in json.dumps(attempt["summary"])
    assert REVIEW_VALUE not in logged and CI_VALUE not in logged
    assert "Lane fix attempt" in logged


def test_a_credential_the_agent_puts_in_a_file_name_reaches_no_record(tmp_path, monkeypatch, caplog):
    """The verifier's S10: the agent creates ``src/x<TAB><review key>``. Nothing is pushed, and
    the key is in none of what my-ci keeps or serves."""
    import logging

    from fastapi.testclient import TestClient

    from localci.app import create_app
    from tests.lane_fix_support import REVIEW_VALUE

    case = Case(tmp_path, edit=write(f"src/x\t{REVIEW_VALUE}"))
    with caplog.at_level(logging.DEBUG):
        case.run()
    assert case.github.writes() == []
    attempt = case.attempt()
    assert (attempt["outcome"], attempt["summary"]) == (
        "refused",
        "refused: a changed path holds a stored credential",
    )
    row = rows(case.store)[1]
    assert (row["state"], row["reason"]) == (
        "parked",
        "fix refused: refused: a changed path holds a stored credential",
    )
    directory = case.root / "lanes" / attempt["id"]
    kept = {path.name: path.read_text(errors="replace") for path in directory.iterdir() if path.is_file()}
    assert "result.json" in kept
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path, background=False)
    with TestClient(
        app, headers={"Tailscale-User-Login": "owner@example.com", "Origin": app.state.controller.base_url}
    ) as http:
        served = http.get("/api/lanes").text
    assert "fix refused" in served
    everything = {
        "attempt": json.dumps(attempts(case.store)),
        "pr": json.dumps(row),
        "pass result": json.dumps(case.store.lane_results()),
        "log": caplog.text,
        "files": json.dumps(kept),
        "api": served,
    }
    for where, text in everything.items():
        assert REVIEW_VALUE not in text, where
        assert json.dumps(REVIEW_VALUE)[1:-1] not in text, where


# ---------------------------------------------------------------- a command ended early still finishes


@pytest.mark.parametrize("ending", ["copy-out-cap", "output-cap", "meter"])
async def test_a_command_ended_while_its_output_is_unread_still_finishes(tmp_path, monkeypatch, ending):
    """When the reader stops early (a cap, a meter's stop), asyncio may already have paused
    reading the pipe because unread output piled up; the end of the process is then never
    seen unless what is left is read. A tiny stream limit makes that pause certain."""
    from localci import lane_agent
    from localci.lane_agent import WorkTooLarge, run_command

    original = asyncio.create_subprocess_exec

    async def paused_early(*args, **kwargs):
        kwargs["limit"] = 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(lane_agent.asyncio, "create_subprocess_exec", paused_early)
    script = "yes x | head -c 3000000; sleep 30"

    def stop(line):
        raise RuntimeError("stopped by the meter")

    if ending == "copy-out-cap":
        call = run_command("sh", "-c", script, stdout_file=tmp_path / "out", limit=100_000)
        expected: type[Exception] = WorkTooLarge
    elif ending == "output-cap":
        call = run_command("sh", "-c", script, limit=100_000)
        expected = RuntimeError
    else:
        call = run_command("sh", "-c", script, on_line=stop)
        expected = RuntimeError
    started = time.monotonic()
    with pytest.raises(expected):
        await asyncio.wait_for(call, 20)
    assert time.monotonic() - started < 10


# ---------------------------------------------------------------- promotions are never fixed


def test_no_fix_starts_for_a_red_promotion_pull_request(tmp_path):
    snapshot = "promote/dep_test-20261207-1201"
    case = Case(tmp_path, prs=lambda shas: [red(1, shas["base"], headRefName=snapshot, baseRefName="main")])
    case.store.upsert_lane_pr(
        REPO,
        1,
        lane="deps",
        state="red",
        kind="promotion",
        head=case.sha,
        base="main",
        reason="checks failing",
    )
    case.run(3)
    assert case.stub.calls == []
    assert attempts(case.store) == []
    assert case.github.writes() == []
    assert rows(case.store)[1]["kind"] == "promotion"


# ================================================================ fourth review round


# ---------------------------------------------------------------- L4 an escaped process cannot hang the drain

# A grandchild that leaves the command's process group (so the group kill misses it) and
# keeps the inherited output pipe open, writing its pid to the file named first.
ESCAPE = "import os, sys, time; os.setsid(); open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(30)"


def escaped(pidfile: Path) -> str:
    import shlex
    import sys

    return f"{shlex.quote(sys.executable)} -c {shlex.quote(ESCAPE)} {shlex.quote(str(pidfile))} &"


def kill_escaped(pidfile: Path) -> None:
    import contextlib
    import os
    import signal

    with contextlib.suppress(FileNotFoundError, ValueError, ProcessLookupError):
        os.kill(int(pidfile.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("ending", ["output-cap", "timeout"])
async def test_a_process_that_left_the_group_cannot_hold_an_ended_command_open(tmp_path, ending):
    from localci.lane_agent import run_command

    pidfile = tmp_path / "escaped.pid"
    if ending == "output-cap":
        call = run_command(
            "sh", "-c", f"{escaped(pidfile)} sleep 0.5; yes x | head -c 3000000; sleep 30", limit=100_000
        )
        expected: type[Exception] = RuntimeError
    else:
        call = run_command("sh", "-c", f"{escaped(pidfile)} sleep 0.5; echo done", max_seconds=2)
        expected = TimeoutError
    started = time.monotonic()
    try:
        with pytest.raises(expected) as caught:
            await asyncio.wait_for(call, 20)
        took = time.monotonic() - started
    finally:
        kill_escaped(pidfile)
    assert pidfile.exists(), "the grandchild never started"
    assert took < 10
    if ending == "output-cap":
        assert str(caught.value) == "sh wrote more than 100000 bytes"


async def test_the_workers_own_git_cannot_be_held_open_by_a_process_that_left_its_group(
    tmp_path, monkeypatch
):
    import os

    from localci.lane_fix import git

    pidfile = tmp_path / "escaped.pid"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "git"
    fake.write_text(f"#!/bin/sh\n{escaped(pidfile)}\nsleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(git("fetch", seconds=2), 20)
        took = time.monotonic() - started
    finally:
        kill_escaped(pidfile)
    assert pidfile.exists(), "the grandchild never started"
    assert took < 10


# ---------------------------------------------------------------- L6 a credential split in a file name


@pytest.mark.parametrize(
    "split", ["​", "‮", "⁦", "\t", "\n"], ids=["zero-width", "bidi", "isolate", "tab", "newline"]
)
def test_a_credential_split_by_a_hidden_character_in_a_path_is_refused_without_echoing_it(split):
    from tests.test_lane_patch_guard import write as change

    broken = SECRET[:10] + split + SECRET[10:]
    message = guard([change(f"src/{broken}.py")], [SECRET])
    assert message == "refused: a changed path holds a stored credential"


def test_a_path_with_a_hidden_character_and_no_credential_is_still_quoted_escaped():
    from tests.test_lane_patch_guard import write as change

    message = guard([change("src/a​b.py")], [SECRET])
    assert message == 'refused "src/a\\u200bb.py": its name holds hidden characters'


# ---------------------------------------------------------------- an oversized file's name is never quoted


def test_collecting_an_oversized_file_never_quotes_its_name(tmp_path):
    from localci.lane_fix import MAX_CONTENT, PatchRefused, collect_changes

    work = tmp_path / "work"
    work.mkdir()
    (work / f"x\t{SECRET}.bin").write_bytes(b"a" * (MAX_CONTENT + 1))
    with pytest.raises(PatchRefused) as caught:
        collect_changes(work, {})
    assert str(caught.value) == f"refused: a changed file's new content is larger than {MAX_CONTENT} bytes"
