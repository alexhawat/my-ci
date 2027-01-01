"""Release confirmation, disposable checkout recovery and scheduler progress."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from localci import updater, worker
from localci.controller import Controller


def test_release_requires_matching_source_and_image_identities(monkeypatch):
    monkeypatch.setenv("LOCALCI_UPDATE_REPO", "example/project")
    repo = "example/project"
    sha = "a" * 40
    body = f"- ghcr.io/{repo}/dashboard@sha256:{'b' * 64}\n- ghcr.io/{repo}/executor@sha256:{'c' * 64}\nSource commit {sha}\n"
    metadata = dict(tag_name="v1.2.3", draft=False, prerelease=False, body=body)
    assert updater.release(metadata)["sha"] == sha
    for bad in (
        dict(tag_name="main"),
        dict(draft=True),
        dict(prerelease=True),
        dict(body=body.replace(repo, "example/other")),
        dict(body=body.replace(sha, sha[:12])),
        dict(body=body + body),
    ):
        with pytest.raises(ValueError):
            updater.release({**metadata, **bad})
    monkeypatch.setenv("LOCALCI_UPDATE_REPO", "../project")
    with pytest.raises(ValueError):
        updater.upstream()


async def test_capacity_probe_allows_a_cold_daemon_but_still_times_out(tmp_path, monkeypatch):
    controller = Controller(tmp_path)
    probe = AsyncMock(return_value=(124, "Docker command timed out"))
    monkeypatch.setattr(updater, "docker", probe)
    try:
        with pytest.raises(RuntimeError, match="Could not read Docker capacity"):
            await controller.worker()
        probe.assert_awaited_once_with("info", "--format", "{{json .}}", max_seconds=30)
    finally:
        controller.store.close()


async def test_hung_docker_is_reaped(monkeypatch):
    proc = AsyncMock()
    pipe = asyncio.Event()
    proc.communicate = pipe.wait
    proc.pid = 123456
    killed = []
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    monkeypatch.setattr(os, "killpg", lambda pid, sig: (killed.append(pid), pipe.set()))
    monkeypatch.setattr(updater, "DOCKER_TIMEOUT", 0.01)
    assert (await asyncio.wait_for(updater.docker("info"), 1))[0] != 0
    assert killed == [proc.pid]
    proc.wait.assert_awaited_once()


async def test_stalled_scheduler_expires_then_recovers(tmp_path, monkeypatch):
    controller = Controller(tmp_path)
    controller.capacity = {"cpus": 8, "memory_gb": 16}
    monkeypatch.setattr(controller, "refresh_review_image", AsyncMock())
    blocked = asyncio.Event()
    entered = asyncio.Event()

    async def stalled(*args):
        entered.set()
        await blocked.wait()

    published = asyncio.Event()
    heartbeat = controller.heartbeat

    async def record(seen):
        await heartbeat(seen)
        published.set()

    monkeypatch.setattr(controller, "heartbeat", record)
    monkeypatch.setattr(updater, "start", stalled)
    updater.save(controller.store, {"state": "requested"})
    task = asyncio.create_task(controller.schedule())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not worker.healthy(tmp_path)
        blocked.set()
        await asyncio.wait_for(published.wait(), 2)
        assert worker.healthy(tmp_path)
        published.clear()
        blocked.clear()
        entered.clear()
        await asyncio.wait_for(entered.wait(), 3)
        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now + 120)
        assert not worker.healthy(tmp_path)
        blocked.set()
        await asyncio.wait_for(published.wait(), 2)
        assert worker.healthy(tmp_path)
        monkeypatch.setenv("HOSTNAME", "replacement-worker")
        assert not worker.healthy(tmp_path)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        controller.store.close()


INSTALLS = [
    *[("release", f) for f in ("", "health", "tag", "image", "schema", "dirty", "pull", "override")],
    *[("branch", f) for f in ("", "health", "image", "schema", "dirty", "build", "rewritten", "local")],
]


@pytest.mark.parametrize("source,failure", INSTALLS)
def test_disposable_install(tmp_path, source, failure):
    """Run the shipped helper against a moving Git branch and a recording Docker double."""
    repo = tmp_path / "upstream"
    checkout = tmp_path / "checkout"
    repo.mkdir()

    def git(*args, cwd=repo):
        return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "ci@example.com")
    (repo / "localci").mkdir()
    store = repo / "localci/store.py"
    store.write_text("SCHEMA_VERSION = 15\n")
    git("add", ".")
    git("commit", "-qm", "previous")
    before = git("rev-parse", "HEAD")
    git("clone", "-q", str(repo), str(checkout))
    if source == "branch":
        # main gains a commit that test never gets, and the deployment runs it: the
        # branches have diverged, as they do after every promotion merge.
        git("branch", "test")
        git("commit", "--allow-empty", "-qm", "promotion")
        git("pull", "-q", "--ff-only", cwd=checkout)
        before = git("rev-parse", "HEAD")
        git("checkout", "-q", "test")
    if failure == "local":
        git(
            "-c",
            "user.name=F",
            "-c",
            "user.email=ci@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "x",
            cwd=checkout,
        )
        before = git("rev-parse", "HEAD", cwd=checkout)
    store.write_text("SCHEMA_VERSION = 16\n" if failure == "schema" else "SCHEMA_VERSION = 15\n# release\n")
    git("commit", "-qam", "release")
    sha = git("rev-parse", "HEAD")
    git("tag", "v1.2.3")
    git("commit", "--allow-empty", "-qm", "later")
    if failure == "tag":
        git("tag", "-f", "v1.2.3")
    if failure == "rewritten":
        git("reset", "-q", "--hard", "HEAD~2")
    if failure == "dirty":
        (checkout / "localci/store.py").write_text("# local edit")

    def executable(name, script):
        path = tmp_path / name
        path.write_text(script)
        path.chmod(0o755)

    if os.getuid() != 0:
        executable("setpriv", '#!/bin/sh\nshift 3\nexec "$@"\n')

    executable(
        "git",
        f"""#!/bin/sh
if [ "$5" = fetch ]; then
  [ "$8" = https://github.com/example/project.git ] || exit 44
  exec "{shutil.which("git")}" "$1" "$2" "$3" "$4" fetch --quiet --no-tags "{repo}" "$9"
fi
exec "{shutil.which("git")}" "$@"
""",
    )
    executable(
        "docker",
        """#!/bin/sh
echo "$@" >> commands
case "$1" in
  compose)
    case "$2" in
      config) echo '{"services":{"app":{"image":"localci-controller:1","healthcheck":{"test":["CMD"]}},"worker":{"image":"localci-executor:1","healthcheck":{"test":["CMD"]}},"runtime-init":{"image":"localci-executor:1"}}}' | sed "s/localci-controller:1/$APP_IMAGE/" ;;
      ps) echo "$4" ;;
      up) if [ "$9" = runtime-init ]; then cp worker runtime-init; exit 0; fi; if [ "$FAILURE" = health ] && [ ! -e failed ]; then touch failed; exit 1; fi ;;
      exec) exit 3 ;;
    esac ;;
  wait) echo 0 ;;
  inspect) cat "$4" ;;
  pull) [ "$FAILURE" != pull ] || exit 1 ;;
  build) [ "$FAILURE" != build ] || exit 1 ;;
  image)
    case "$3" in
      */dashboard@*) service=app ;;
      */executor@*) service=worker ;;
      localci-controller:$SHA) service=app ;;
      localci-executor:$SHA) service=worker ;;
      *) exit 99 ;;
    esac
    printf '[{"Id":"new-%s","RepoDigests":["%s"],"Config":{"Labels":{"org.opencontainers.image.revision":"%s","org.opencontainers.image.source":"https://github.com/example/project"},"Env":["LOCALCI_VERSION=%s"]}}]' "$service" "$3" "$REVISION" "$REVISION" ;;
  tag) case "$3" in localci-controller:1) echo "$2" > app ;; localci-executor:1) echo "$2" > worker ;; esac ;;
  *) exit 98 ;;
esac
""",
    )
    for service in ("app", "worker"):
        (tmp_path / service).write_text("old-" + service)
    candidate = dict(
        repo="example/project",
        sha=sha,
        tag="v1.2.3",
        dashboard="sha256:" + "d" * 64,
        executor="sha256:" + "e" * 64,
    )
    if source == "branch":
        candidate = dict(repo="example/project", branch="test", sha=sha)
    env = dict(
        SHA=sha,
        PATH=f"{tmp_path}:{os.environ['PATH']}",
        LOCALCI_CHECKOUT=str(checkout),
        LOCALCI_RUNNING_VERSION=before,
        LOCALCI_SCHEMA="15",
        LOCALCI_COMPOSE="docker compose",
        LOCALCI_RELEASE=json.dumps(candidate),
        LOCALCI_UPDATE_REPO="example/project",
        FAILURE=failure,
        REVISION=before if failure == "image" else sha,
        APP_IMAGE="override" if failure == "override" else "localci-controller:1",
    )
    result = subprocess.run(
        [sys.executable, "-I", str(Path(updater.__file__).resolve())],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert (result.returncode == 0) == (not failure), result.stderr
    assert git("rev-parse", "HEAD", cwd=checkout) == (before if failure else sha)
    for service in ("app", "worker"):
        assert (tmp_path / service).read_text().strip() == ("old-" if failure else "new-") + service
    log = tmp_path / "commands"
    commands = log.read_text() if log.exists() else ""
    assert commands.count("--wait --wait-timeout") == ({"health": 2, "": 1}.get(failure, 0))
    if failure in ("", "health"):
        assert (
            commands.index("compose stop app worker")
            < commands.index("wait runtime-init")
            < commands.index("--wait --wait-timeout")
        )
    if failure == "health":
        assert "Restored previous" in result.stdout
    if source == "branch" and not failure:
        # Built from the confirmed commit, although the branch has moved on since.
        assert sha != git("rev-parse", "test")
        for target in ("dashboard", "executor"):
            assert f"--target={target} --build-arg=LOCALCI_VERSION={sha}" in commands
        assert commands.count(f"https://github.com/example/project.git#{sha}") == 2
        assert "pull" not in [line.split()[0] for line in commands.splitlines()]


async def test_image_probe_reaps_inherited_pipe(tmp_path, monkeypatch):
    # The CLI exits first. Its child keeps stdout open until group cleanup.
    spawned = []
    original = asyncio.create_subprocess_exec

    async def spawn(*args, **kwargs):
        assert args[:3] == ("docker", "image", "inspect")
        assert kwargs["start_new_session"]
        proc = await original(
            sys.executable,
            "-c",
            "import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(15)'])",
            **kwargs,
        )
        spawned.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr("localci.controller.REVIEW_IMAGE_TIMEOUT", 0.5)
    controller = Controller(tmp_path)
    try:
        assert await asyncio.wait_for(controller.read_review_image("fixture"), 5) is None
        assert spawned[0].returncode is not None
        assert spawned[0].stdout.at_eof() and spawned[0].stderr.at_eof()
    finally:
        controller.store.close()
