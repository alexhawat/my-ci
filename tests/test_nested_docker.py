"""A CI worker whose nested Docker died under Sysbox is an infrastructure error, re-run in
a fresh container; a failure of the code under test never is, whatever its output says."""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from test_service import pr

from localci.github import GitHub
from localci.nested_docker import PROBE, FaultEvidence, has_fault
from localci.runner import Runner
from localci.store import MAX_RECOVERIES, Store

REMOUNT = "Error response from daemon: remount /, flags: 0x84000: function not implemented"
UNMOUNT = "failed to unmount /tmp/containerd-mount1: function not implemented"
OPENAT2 = "runc create failed: openat2 /sys/fs/cgroup/docker/x/cgroup.procs: function not implemented"

# act's own output: results follow "[job] " directly, a step's output follows "[job]   | ".
BUILD_HIT = f"""[ci/docker] ⭐ Run Main Build the image
[ci/docker]   | target app: failed to solve: {UNMOUNT}
[ci/docker]   ❌  Failure - Main Build the image [36s]
[ci/docker] exitcode '2': failure
{REMOUNT}
[ci/docker] ⭐ Run Complete job
[ci/docker]   ✅  Success - Complete job
[ci/docker] 🏁  Job failed
"""
COPY_HIT = f"""[ci/test] ⭐ Run Main Setup
[ci/test]   ✅  Success - Main Setup [3m]
[ci/test] {REMOUNT}
[ci/test] ⭐ Run Main Test
[ci/test]   ❌  Failure - Main Test [25ms]
[ci/test] failed to copy content to container: {REMOUNT}
[ci/test] ⭐ Run Complete job
[ci/test]   ✅  Success - Complete job
[ci/test] 🏁  Job failed
"""
TEST_FAILURE = """[ci/unit] ⭐ Run Main Unit tests
[ci/unit]   | 1 failed, 20 passed
[ci/unit]   ❌  Failure - Main Unit tests [9s]
[ci/unit] exitcode '1': failure
[ci/unit] ⭐ Run Complete job
[ci/unit]   ✅  Success - Complete job
[ci/unit] 🏁  Job failed
"""
# The test failed first; Docker died only while act cleaned up after it.
FAILURE_THEN_TEARDOWN_HIT = TEST_FAILURE.replace(
    "[ci/unit]   ✅  Success - Complete job", f"[ci/unit] {REMOUNT}\n[ci/unit]   ✅  Success - Complete job"
)
PRINTS_THE_TEXT = TEST_FAILURE.replace("1 failed, 20 passed", f"AssertionError: {REMOUNT!r} not handled")
PASSED = "[ci/unit] 🏁  Job succeeded\n"


def evidence(output: str) -> FaultEvidence:
    result = FaultEvidence()
    for line in output.splitlines():
        if line.startswith("["):
            job, text = line[1:].split("] ", 1)
            result.feed(job, text)
    return result


@pytest.mark.parametrize("line", [REMOUNT, UNMOUNT, OPENAT2, "mount: /x: Function not implemented"])
def test_fault_text_covers_the_emulated_syscalls(line):
    assert has_fault(line)


@pytest.mark.parametrize(
    "line", ["", "getrandom: function not implemented", "function not implemented: mount", "mount failed"]
)
def test_other_text_is_not_the_fault(line):
    assert not has_fault(line)


@pytest.mark.parametrize(
    ("output", "verdict"),
    [
        (PASSED, None),
        (BUILD_HIT, True),
        (COPY_HIT, True),
        (BUILD_HIT + COPY_HIT + PASSED, True),
        (TEST_FAILURE, False),
        (TEST_FAILURE + COPY_HIT, False),
        (COPY_HIT + TEST_FAILURE, False),
        (FAILURE_THEN_TEARDOWN_HIT, False),
        # Still running when the run timed out: the failed step counts already.
        (BUILD_HIT + "[ci/unit] ⭐ Run Main Unit tests\n", True),
        (BUILD_HIT + "[ci/unit]   ❌  Failure - Main Unit tests [9s]\n", False),
        # A job that failed outside its steps.
        ("[ci/unit]   ❌  Error in if-expression\n[ci/unit] 🏁  Job failed\n", False),
        (f"[ci/unit] {REMOUNT}\n[ci/unit] 🏁  Job failed\n", True),
        # continue-on-error did not fail the job.
        (
            "[ci/test] ⭐ Run Main Lint\n[ci/test] Failed but continue next step\n"
            "[ci/test]   ❌  Failure - Main Lint [1s]\n" + COPY_HIT,
            True,
        ),
        # act's name for several jobs at once after the split at "]".
        (COPY_HIT.replace("ci/test]", "ci/test [a]"), False),
    ],
)
def test_every_failed_step_must_show_the_fault(output, verdict):
    assert evidence(output).verdict() is verdict


class Worker:
    """The docker and git commands of a run. ``outputs`` is what act prints per workflow."""

    def __init__(self, runner, outputs, *, broken, fail=None, timeout=False):
        self.runner, self.outputs, self.broken = runner, outputs, broken
        self.fail, self.timeout = fail, timeout
        self.probes = 0

    async def __call__(self, *args, **kwargs):
        if args[:2] == ("git", "clone"):
            Path(args[-1]).mkdir(parents=True)
        if args[:2] == ("git", "show"):
            return (
                0,
                "on: pull_request\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps: [{run: echo ok}]",
            )
        if PROBE in args:
            self.probes += 1
            assert kwargs["honor_cancel"] is False  # It also has to answer after the deadline.
            return (1, REMOUNT) if self.broken else (0, "")
        if self.fail and self.fail in " ".join(args):
            raise RuntimeError("docker exited 1; see run log")
        if "act" in args:
            output = self.outputs[Path(args[args.index("-W") + 1]).name]
            self.runner.log(output)
            if self.timeout:
                raise TimeoutError("run reached its timeout")
            return int("Job failed" in output), ""
        return 0, ""


async def execute(tmp_path, monkeypatch, outputs, *, runtime="sysbox-runc", store=None, **worker):
    monkeypatch.setenv("LOCALCI_WORKER_RUNTIME", runtime)
    token = tmp_path / "token"
    token.write_text("fixture-token")
    store = store or Store(tmp_path / "data/db")
    runner = Runner(store, GitHub(token), tmp_path / "data", lambda *_: {})
    runner.command = commands = Worker(runner, outputs, **worker)
    runner.cleanup = AsyncMock()
    runner.remove_network = AsyncMock()
    config = {"workflows": [f".github/workflows/{name}" for name in outputs]}
    rid = store.enqueue("owner/repo", pr(), config)
    assert rid
    await runner.execute(store.claim())
    row = store.rows("SELECT * FROM runs WHERE id=?", (rid,))[0]
    states = {step["name"]: step["state"] for step in json.loads(row["steps"])}
    return store, row, states, commands


def requeued(store) -> bool:
    return bool(store.enqueue("owner/repo", pr(), {}))


@pytest.mark.parametrize("output", [BUILD_HIT, COPY_HIT, BUILD_HIT + PASSED])
async def test_dead_nested_docker_is_an_infrastructure_error_and_runs_again(tmp_path, monkeypatch, output):
    store, row, states, _ = await execute(tmp_path, monkeypatch, {"ci.yml": output}, broken=True)
    assert row["state"] == "error" and states["ci.yml"] == "error"
    assert "Infrastructure error, not a test failure" in row["message"]
    assert requeued(store)
    budget = store.rows("SELECT attempts,recoveries FROM revision_attempts")[0]
    assert dict(budget) == {"attempts": 1, "recoveries": 1}  # The operator's retries are untouched.


async def test_automatic_reruns_stop_at_the_existing_limit(tmp_path, monkeypatch):
    store = None
    for _ in range(MAX_RECOVERIES + 1):
        store, row, _, _ = await execute(
            tmp_path, monkeypatch, {"ci.yml": COPY_HIT}, broken=True, store=store
        )
        assert row["state"] == "error"
    assert not requeued(store)


async def test_text_in_test_output_never_retries_a_failure_while_docker_works(tmp_path, monkeypatch):
    store, row, _, commands = await execute(tmp_path, monkeypatch, {"ci.yml": PRINTS_THE_TEXT}, broken=False)
    assert commands.probes == 1  # The text only leads to the question; dockerd answers it.
    assert row["state"] == "failure" and row["end_reason"] == ""
    assert not requeued(store)


@pytest.mark.parametrize("output", [TEST_FAILURE, TEST_FAILURE + COPY_HIT, FAILURE_THEN_TEARDOWN_HIT])
async def test_real_failure_is_kept_although_docker_died_too(tmp_path, monkeypatch, output):
    store, row, _, _ = await execute(tmp_path, monkeypatch, {"ci.yml": output}, broken=True)
    assert row["state"] == "failure" and row["end_reason"] == ""
    assert not requeued(store)


async def test_real_failure_in_an_earlier_workflow_is_kept(tmp_path, monkeypatch):
    outputs = {"first.yml": TEST_FAILURE, "second.yml": COPY_HIT}
    store, row, states, _ = await execute(tmp_path, monkeypatch, outputs, broken=True)
    assert states == {"Checkout": "success", "first.yml": "failure", "second.yml": "error"}
    assert row["state"] == "failure" and row["end_reason"] == ""
    assert not requeued(store)


async def test_passing_run_is_not_probed(tmp_path, monkeypatch):
    _, row, _, commands = await execute(tmp_path, monkeypatch, {"ci.yml": PASSED}, broken=True)
    assert row["state"] == "success" and commands.probes == 0


async def test_privileged_worker_is_never_blamed_on_sysbox(tmp_path, monkeypatch):
    store, row, _, commands = await execute(
        tmp_path, monkeypatch, {"ci.yml": COPY_HIT}, broken=True, runtime="privileged"
    )
    assert row["state"] == "failure" and commands.probes == 0
    assert not requeued(store)


@pytest.mark.parametrize(("broken", "again"), [(True, True), (False, False)])
@pytest.mark.parametrize("command", ["docker load", "docker ps -aq"])
async def test_fault_in_my_ci_s_own_commands(tmp_path, monkeypatch, command, broken, again):
    outputs = {"first.yml": PASSED, "second.yml": PASSED}
    store, row, _, _ = await execute(tmp_path, monkeypatch, outputs, broken=broken, fail=command)
    assert row["state"] == "error"
    assert ("Infrastructure error" in row["message"]) is again
    assert requeued(store) is again


@pytest.mark.parametrize(
    ("output", "again"),
    [(BUILD_HIT, True), ("[ci/unit] ⭐ Run Main Unit tests\n", False), (BUILD_HIT + TEST_FAILURE, False)],
)
async def test_timeout_is_blamed_only_on_a_step_that_shows_the_fault(tmp_path, monkeypatch, output, again):
    store, row, _, _ = await execute(tmp_path, monkeypatch, {"ci.yml": output}, broken=True, timeout=True)
    assert row["state"] == "error"
    assert requeued(store) is again


async def test_operator_cancel_is_final_although_docker_died(tmp_path, monkeypatch):
    store = Store(tmp_path / "data/db")
    original = Worker.__call__

    async def cancel_during_probe(self, *args, **kwargs):
        if PROBE in args:
            rid = store.rows("SELECT id FROM runs WHERE state='running'")[0]["id"]
            store.request_cancel(rid, "operator", "Cancelled by operator")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(Worker, "__call__", cancel_during_probe)
    _, row, _, _ = await execute(tmp_path, monkeypatch, {"ci.yml": COPY_HIT}, broken=True, store=store)
    assert row["state"] == "cancelled" and row["end_reason"] == "operator"
    assert not requeued(store)
