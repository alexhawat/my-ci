"""Run a local two-workflow fixture through the real Sysbox worker and nested act."""

import asyncio
import os
import subprocess
import tempfile
import zipfile
from pathlib import Path

from localci.dependency_cache import docker_host_path
from localci.github import GitHub
from localci.job_storage import OWNER, deployment, job_storage
from localci.runner import Runner
from localci.store import Store
from smoke import git

FIRST = """on: pull_request
jobs:
  proof:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262
      - env:
          INPUT: ${{ secrets.FIXTURE_KEY }}
        run: |
          test "$(id -u)" != 0
          test "$INPUT" = fixture-only-value
          test "$(cat revision.txt)" = head
          echo verified > proof.txt
      - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9
        with:
          name: sysbox-proof
          path: proof.txt
"""
SECOND = """on: pull_request
jobs:
  next:
    runs-on: ubuntu-latest
    steps:
      - run: test "$(id -u)" != 0
"""


async def main():
    os.environ["LOCALCI_WORKER_RUNTIME"] = "sysbox-runc"
    with tempfile.TemporaryDirectory(prefix="localci-sysbox-") as directory:
        root = Path(directory)
        source = root / "source"
        workflows = source / ".github/workflows"
        workflows.mkdir(parents=True)
        git(source, "init", "-b", "main")
        git(source, "config", "user.name", "Local CI fixture")
        git(source, "config", "user.email", "fixture@example.com")
        (workflows / "first.yml").write_text(FIRST)
        (workflows / "second.yml").write_text(SECOND)
        revision = source / "revision.txt"
        revision.write_text("base")
        git(source, "add", ".")
        git(source, "commit", "-m", "Fixture base")
        base = git(source, "rev-parse", "HEAD")
        revision.write_text("head")
        git(source, "commit", "-am", "Fixture PR")
        repo = {"full_name": "fixture/localci", "name": "localci", "owner": {"login": "fixture"}}
        pr = {
            "number": 1,
            "title": "Sysbox fixture",
            "state": "open",
            "draft": False,
            "user": {"login": "fixture"},
            "head": {"sha": git(source, "rev-parse", "HEAD"), "ref": "feature", "repo": repo},
            "base": {"sha": base, "ref": "main", "repo": repo},
        }
        token = root / "token"
        token.write_text("fixture-only-token")
        data = root / "data"
        store = Store(data / "db")
        runner = Runner(
            store,
            GitHub(token),
            data,
            lambda _, scope: {"FIXTURE_KEY": "fixture-only-value"} if scope == "ci" else {},
        )
        rid = store.enqueue(
            repo["full_name"],
            pr,
            {"workflows": [".github/workflows/first.yml", ".github/workflows/second.yml"]},
        )
        worker = f"localci-run-{rid}"
        original = runner.command
        observed = []
        hybrid = job_storage().hybrid

        async def fixture_command(*args, **kwargs):
            args = tuple(
                str(source) if arg == "https://github.com/fixture/localci.git" else arg for arg in args
            )
            if "act" in args and "-W" in args:
                filename = Path(args[args.index("-W") + 1]).name
                _, config = await original(
                    "docker",
                    "inspect",
                    "--format",
                    "{{.HostConfig.Runtime}} {{.HostConfig.Privileged}}",
                    worker,
                    capture=True,
                )
                assert config.strip() == "sysbox-runc false", config
                if hybrid:
                    _, mounted = await original(
                        "docker", "exec", worker, "df", "-T", "/var/lib/docker/volumes", capture=True
                    )
                    assert mounted.splitlines()[-1].split()[1] == "tmpfs", mounted
                if filename == "second.yml":
                    await original(
                        "docker",
                        "exec",
                        worker,
                        "sh",
                        "-ec",
                        "test ! -e /control/first.yml.secrets && ! grep -q '^FIXTURE_KEY=' /control/second.yml.secrets",
                    )
                observed.append(filename)
            return await original(*args, **kwargs)

        runner.command = fixture_command
        try:
            await runner.execute(store.claim())
        finally:
            if hybrid:  # The shared image belongs to this fixture's data directory only.
                owner = deployment(await docker_host_path(original, data) or data)
                _, volumes = await original(
                    "docker", "volume", "ls", "-q", "--filter", f"label={OWNER}={owner}", capture=True
                )
                for volume in volumes.split():
                    await original("docker", "volume", "rm", volume, capture=True)
        row = store.rows("SELECT state,message FROM runs WHERE id=?", (rid,))[0]
        if row["state"] != "success":
            raise RuntimeError(f"{row}\n{(data / 'logs' / f'{rid}.log').read_text()[-8000:]}")
        assert observed == ["first.yml", "second.yml"]
        if hybrid:  # Not the fallback, which would pass every other check.
            log = (data / "logs" / f"{rid}.log").read_text()
            assert "cloned from the shared copy" in log and "stay on disk" not in log, log[:4000]
        archives = [
            p for p in (data / "artifacts" / rid / "ci").rglob("*") if p.is_file() and zipfile.is_zipfile(p)
        ]
        assert len(archives) == 1
        with zipfile.ZipFile(archives[0]) as archive:
            assert archive.read("proof.txt").strip() == b"verified"
        for query in (["ps", "-a"], ["network", "ls"]):
            names = await asyncio.to_thread(
                subprocess.check_output,
                ["docker", *query, "--format", "{{.Names}}" if query[0] == "ps" else "{{.Name}}"],
                text=True,
            )
            assert worker not in names.splitlines()
        print(
            "PASS: Sysbox runtime, Privileged=false, checkout, scoped secrets, nested jobs, artifact and cleanup"
        )


if __name__ == "__main__":
    asyncio.run(main())
