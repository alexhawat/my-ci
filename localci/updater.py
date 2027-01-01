"""Install an explicitly confirmed release or branch commit from a detached executor helper."""

import asyncio
import json
import os
import posixpath
import re
import shlex
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path

KEY = "update"
ACTIVE = ("requested", "running")
HELPER_LABEL = "localci.updater"
HELPER_TIMEOUT = 3600
LOG_LIMIT = 8000
SOCKET = "/var/run/docker.sock"
IMAGES = {"dashboard": ("app", "localci-controller:1"), "executor": ("worker", "localci-executor:1")}
DOCKER_TIMEOUT = 5
# The branches the dashboard offers as an update source besides published releases.
BRANCHES = ("main", "test")
# Dashboard and worker must agree on what a requested update can contain. 2 added branches.
PROTOCOL = 2
# Overlays tracked in the repository. Any other Compose file could change what an update starts.
COMPOSE_FILES = (("compose.yaml",), ("compose.yaml", "compose.lightweight.yaml"))
BUILD_TIMEOUT = 1200

# The editor is an optional profile; the helper is not part of the Compose project and
# cannot read the database, so it asks the app for the add-on flag. A failure of either
# command prints a line and never fails the update.
EDITOR_BLOCK = r"""
if eval "$LOCALCI_COMPOSE exec -T app python -m localci.editor_proxy --state --require-addon"; then
  eval "$LOCALCI_COMPOSE --profile mergecraft up -d --no-build editor" || echo "The editor did not start; start it with docker compose --profile mergecraft up -d editor." >&2
else
  code=$?
  # Exit 3 is the add-on off (stay silent). Any other failure is not the add-on
  # flag: the app may not be ready yet, so say what to run and never fail the update.
  [ "$code" -eq 3 ] || echo "The editor state could not be read; start it with docker compose --profile mergecraft up -d editor." >&2
fi
"""


def upstream() -> str:
    repo = os.environ.get("LOCALCI_UPDATE_REPO", "").strip() or "alexhawat/my-ci"
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9_][a-zA-Z0-9_.-]*", repo):
        raise ValueError("Invalid update repository")
    return repo


def validate(candidate: dict):
    """A candidate is a release (tag and image digests) or a branch commit, never a mix."""
    if "branch" in candidate:
        if (
            set(candidate) != {"repo", "branch", "sha"}
            or candidate["repo"] != upstream()
            or candidate["branch"] not in BRANCHES
            or not re.fullmatch("[a-f0-9]{40}", candidate["sha"] or "")
        ):
            raise ValueError("Invalid branch identity")
        return
    if (
        candidate.get("repo") != upstream()
        or not re.fullmatch(
            r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}(?:(?:a|b|rc)[0-9]*)?", candidate.get("tag", "")
        )
        or not re.fullmatch("[a-f0-9]{40}", candidate.get("sha", ""))
        or any(not re.fullmatch("sha256:[a-f0-9]{64}", candidate.get(key, "")) for key in IMAGES)
    ):
        raise ValueError("Invalid release identity")


def release(data: dict) -> dict:
    """Parse only the canonical records appended by the protected release job."""
    if data["draft"] is not False or data["prerelease"] is not False:
        raise ValueError("Expected a published stable release")
    repo = upstream()
    lines = data["body"].splitlines()

    def one(prefix):
        values = [line.removeprefix(prefix) for line in lines if line.startswith(prefix)]
        if len(values) != 1:
            raise ValueError("Missing or ambiguous release metadata")
        return values[0]

    candidate = {"repo": repo, "tag": data["tag_name"], "sha": one("Source commit ")}
    for image in IMAGES:
        candidate[image] = one(f"- ghcr.io/{repo.lower()}/{image}@")
    validate(candidate)
    return candidate


def install():
    """Run from the existing executor image, never import code from the mounted checkout."""
    checkout = Path(os.environ["LOCALCI_CHECKOUT"])
    candidate = json.loads(os.environ["LOCALCI_RELEASE"])
    validate(candidate)
    source = "https://github.com/" + candidate["repo"]
    sha = candidate["sha"]
    branch = candidate.get("branch")
    compose = shlex.split(os.environ["LOCALCI_COMPOSE"])
    owner = checkout.stat()

    def run(*args, timeout=20):
        with subprocess.Popen(args, stdout=subprocess.PIPE, start_new_session=True, text=True) as proc:
            try:
                output, _ = proc.communicate(timeout=timeout)
            except BaseException:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                raise
            if proc.returncode:
                raise RuntimeError(f"{args[0]} failed with status {proc.returncode}")
            return output.strip()

    def git(*args):
        return run(
            "setpriv",
            f"--reuid={owner.st_uid}",
            f"--regid={owner.st_gid}",
            "--clear-groups",
            "env",
            "HOME=/tmp",
            "GIT_TERMINAL_PROMPT=0",
            "GIT_NO_REPLACE_OBJECTS=1",
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(checkout),
            *args,
            timeout=90,
        )

    def verify_clean():
        if git("status", "--porcelain", "--untracked-files=no"):
            raise RuntimeError("The deployment checkout has uncommitted changes to tracked files.")

    verify_clean()
    before = git("rev-parse", "HEAD")
    running = os.environ["LOCALCI_RUNNING_VERSION"]
    if running and running != before:
        raise RuntimeError("Checkout differs from running revision")
    ref = "refs/heads/" + branch if branch else "refs/tags/" + candidate["tag"]
    if git("ls-remote", "--get-url", source + ".git") != source + ".git":
        raise RuntimeError("Git URL rewrite refused")

    def fetch(wanted):
        git("fetch", "--quiet", "--no-tags", source + ".git", wanted)
        return git("rev-parse", "FETCH_HEAD^{commit}")

    def contains(tip, commit):
        try:
            git("merge-base", "--is-ancestor", commit, tip)
        except RuntimeError:
            return False
        return True

    tip = fetch(ref)
    if branch:
        # The branch may have gained commits while runs drained: install what was confirmed.
        if not contains(tip, sha):
            raise RuntimeError("The confirmed commit is no longer on the branch")
        # Branches can diverge, so this may not be a fast-forward. Never leave a commit
        # behind that exists only in this checkout.
        if not contains(tip, before) and not any(
            contains(fetch("refs/heads/" + other), before) for other in BRANCHES if other != branch
        ):
            raise RuntimeError("The running revision is not on an upstream branch")
    else:
        if tip != sha:
            raise RuntimeError("Release tag moved")
        if not contains(sha, before):
            raise RuntimeError("The release does not include the running revision")
    for rev in (before, sha):
        schema = re.findall(r"^SCHEMA_VERSION = ([0-9]+)$", git("show", rev + ":localci/store.py"), re.M)
        if schema != [os.environ["LOCALCI_SCHEMA"]]:
            raise RuntimeError("Schema change requires an offline upgrade with a verified backup")

    def current(service):
        container = run(*compose, "ps", "-q", service)
        if not container:
            raise RuntimeError(f"Missing {service} container")
        return run("docker", "inspect", "--format", "{{.Image}}", container)

    def check_config():
        services = json.loads(run(*compose, "config", "--format", "json"))["services"]
        for service, tag in [*IMAGES.values(), ("runtime-init", IMAGES["executor"][1])]:
            if services[service]["image"] != tag:
                raise RuntimeError("Unsupported Compose image override")
        for service in ("app", "worker"):
            health = services[service]["healthcheck"]
            if health.get("disable") or health["test"][0] == "NONE":
                raise RuntimeError("Healthcheck required")

    check_config()
    previous = {service: current(service) for service, _ in IMAGES.values()}
    incoming = {}
    for key, (service, tag) in IMAGES.items():
        if branch:
            image = f"{tag.partition(':')[0]}:{sha}"
            # BuildKit fetches the exact commit itself, so the checkout is not the build context.
            run(
                "docker",
                "build",
                "--progress=plain",
                f"--target={key}",
                f"--build-arg=LOCALCI_VERSION={sha}",
                f"--label=org.opencontainers.image.revision={sha}",
                f"--label=org.opencontainers.image.source={source}",
                f"--tag={image}",
                f"{source}.git#{sha}",
                timeout=BUILD_TIMEOUT,
            )
        else:
            image = f"ghcr.io/{candidate['repo'].lower()}/{key}@{candidate[key]}"
            run("docker", "pull", image, timeout=300)
        record = json.loads(run("docker", "image", "inspect", image))[0]
        labels = record["Config"]["Labels"]
        if (
            (not branch and image not in record["RepoDigests"])
            or labels["org.opencontainers.image.revision"] != sha
            or labels["org.opencontainers.image.source"] != source
            or f"LOCALCI_VERSION={sha}" not in record["Config"]["Env"]
        ):
            raise RuntimeError("Unexpected image")
        incoming[service] = record["Id"]

    def recreate(images):
        # The initializer changes data ownership. Neither service may still be using it.
        run(*compose, "stop", "app", "worker", timeout=180)
        for service, tag in IMAGES.values():
            run("docker", "tag", images[service], tag)
        up = [*compose, "up", "-d", "--force-recreate", "--no-deps", "--no-build", "--pull", "never"]
        run(*up, "runtime-init", timeout=60)
        initializer = run(*compose, "ps", "-aq", "runtime-init")
        if (
            not initializer
            or run("docker", "wait", initializer, timeout=180) != "0"
            or run("docker", "inspect", "--format", "{{.Image}}", initializer) != images["worker"]
        ):
            raise RuntimeError("Runtime initialization failed")
        run(*up, "--wait", "--wait-timeout", "180", "app", "worker", timeout=240)
        for service, expected in images.items():
            if current(service) != expected:
                raise RuntimeError(f"Unexpected running {service} image")

    verify_clean()
    if git("rev-parse", "HEAD") != before:
        raise RuntimeError("Deployment checkout changed during update")
    print(f"localci-update: {before} {sha}", flush=True)
    replacing = False
    try:
        if branch:
            git("reset", "--quiet", "--keep", sha)  # Refuses to overwrite local changes.
        else:
            git("merge", "--quiet", "--ff-only", sha)
        if git("rev-parse", "HEAD") != sha:
            raise RuntimeError("Unexpected checkout after update")
        verify_clean()
        check_config()
        replacing = True
        recreate(incoming)
    except Exception:
        if git("rev-parse", "HEAD") == sha:
            git("reset", "--keep", before)
        if git("rev-parse", "HEAD") != before:
            raise RuntimeError("Rollback blocked by concurrent checkout changes") from None
        if replacing:
            recreate(previous)
        print("Restored previous checkout and services.", flush=True)
        raise
    print(f"Updated to {sha}.", flush=True)
    try:
        run("sh", "-c", EDITOR_BLOCK, timeout=90)
    except (RuntimeError, subprocess.TimeoutExpired):
        print("Check the optional editor manually.")


def version() -> str:
    """The commit this image was built from, or "" for a build that did not record it."""
    return os.environ.get("LOCALCI_VERSION", "").strip()


def load(store) -> dict:
    rows = store.rows("SELECT value FROM settings WHERE key=?", (KEY,))
    return json.loads(rows[0]["value"]) if rows else {}


def save(store, value: dict):
    store.execute(
        "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, json.dumps(value)),
    )


def transition(store, allowed: tuple[str | None, ...], value: dict, expected: dict | None = None) -> bool:
    """Replace the update state only if its current state is one of ``allowed``, atomically."""
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT value FROM settings WHERE key=?", (KEY,)).fetchone()
        current = json.loads(row[0]).get("state") if row else None
        if current not in allowed or (expected is not None and (not row or json.loads(row[0]) != expected)):
            return False
        db.execute(
            "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (KEY, json.dumps(value)),
        )
        return True


def admits_runs(settings: dict, update: dict) -> bool:
    """New runs start only while the queue is not paused and no update is pending or running."""
    return not settings["paused"] and update.get("state") not in ACTIVE


def deployment(inspect: dict) -> tuple[dict | None, str]:
    """The Compose deployment a worker container belongs to, from its ``docker inspect`` record.

    Returns the deployment, or None and the reason self-update is not available.
    """
    if os.environ.get("LOCALCI_SELF_UPDATE", "").strip().lower() in {"0", "false", "no", "off"}:
        return None, "Self-update is turned off by LOCALCI_SELF_UPDATE."
    labels = inspect.get("Config", {}).get("Labels") or {}
    project = labels.get("com.docker.compose.project", "")
    directory = labels.get("com.docker.compose.project.working_dir", "")
    files = [f for f in labels.get("com.docker.compose.project.config_files", "").split(",") if f]
    if not (project and directory and files):
        return None, "Self-update needs my-ci to run under Docker Compose from a git checkout."
    if not posixpath.isabs(directory) or any(
        not posixpath.isabs(f) or posixpath.commonpath([directory, f]) != directory for f in files
    ):
        return None, "Self-update needs every Compose file inside the project directory."
    if (
        posixpath.normpath(directory) != directory
        or directory in ("/", "/app")
        or directory.startswith("/app/")
        or files not in [[f"{directory}/{name}" for name in names] for names in COMPOSE_FILES]
    ):
        return None, "Self-update requires the standard compose.yaml outside the helper runtime."
    socket = next(
        (m["Source"] for m in inspect.get("Mounts", []) if m.get("Destination") == SOCKET),
        "",
    )
    if not socket:
        return None, "The execution worker has no Docker socket mount."
    return {
        "project": project,
        "directory": directory,
        "files": files,
        "image": inspect.get("Image", ""),
        "socket": socket,
    }, ""


def helper_command(target: dict, name: str, candidate: dict, running: str) -> list[str]:
    from localci.store import SCHEMA_VERSION

    validate(candidate)
    compose = shlex.join(
        [
            "docker",
            "compose",
            "--project-name",
            target["project"],
            "--project-directory",
            target["directory"],
            *[arg for f in target["files"] for arg in ("-f", f)],
        ]
    )
    return [
        "docker",
        "run",
        "-d",
        "--name",
        name,
        "--label",
        f"{HELPER_LABEL}=true",
        "--network",
        "host",
        "-v",
        f"{target['socket']}:{SOCKET}",
        "-v",
        f"{target['directory']}:{target['directory']}",
        "-w",
        target["directory"],
        "-e",
        f"LOCALCI_CHECKOUT={target['directory']}",
        "-e",
        f"LOCALCI_UPDATE_REPO={upstream()}",
        "-e",
        f"LOCALCI_RELEASE={json.dumps(candidate)}",
        "-e",
        f"LOCALCI_SCHEMA={SCHEMA_VERSION}",
        "-e",
        f"LOCALCI_RUNNING_VERSION={running}",
        "-e",
        f"LOCALCI_COMPOSE={compose}",
        "--entrypoint",
        "python",
        target["image"],
        "-I",
        "/app/localci/updater.py",
    ]


async def docker(*args: str, max_seconds: float | None = None) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    # Keep draining while killing the group. A descendant can inherit the
    # pipes even after the Docker CLI itself has exited.
    drain = asyncio.create_task(proc.communicate())
    try:
        output, error = await asyncio.wait_for(
            asyncio.shield(drain), max_seconds if max_seconds is not None else DOCKER_TIMEOUT
        )
    except (TimeoutError, asyncio.CancelledError) as exc:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        with suppress(TimeoutError, OSError):
            await asyncio.wait_for(drain, 2)
        with suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), 2)
        if isinstance(exc, asyncio.CancelledError):
            raise
        return 124, "Docker command timed out"
    if args[0] == "logs":
        output += error
    return proc.returncode or 0, (error if proc.returncode else output).decode(errors="replace")


async def detect() -> tuple[dict | None, str]:
    """This worker's own Compose deployment; the container's hostname is its short ID."""
    code, output = await docker("inspect", os.environ.get("HOSTNAME", ""))
    if code:
        return None, "The execution worker could not inspect its own container."
    try:
        return deployment(json.loads(output)[0])
    except (ValueError, IndexError, KeyError, TypeError):
        return None, "The execution worker could not read its own container record."


async def start(store, target: dict | None, reason: str):
    """Start the helper for a requested update; record why when it cannot start."""
    state = load(store)
    if state.get("state") != "requested":
        return
    if target is None:
        transition(
            store,
            ("requested",),
            {**state, "state": "failed", "finished": time.time(), "error": reason},
            state,
        )
        return
    candidate = state.get("release", {})
    try:
        validate(candidate)
        if state.get("from") != version():
            raise ValueError("Running revision changed")
    except (TypeError, ValueError, AttributeError):
        transition(
            store,
            ("requested",),
            {**state, "state": "failed", "finished": time.time(), "error": "Update confirmation expired."},
            state,
        )
        return
    name = f"{target['project']}-update-{time.time_ns()}"
    running = {**state, "state": "running", "started": time.time(), "helper": name}
    if not transition(store, ("requested",), running, state):
        return
    code, output = await docker(*helper_command(target, name, candidate, version())[1:], max_seconds=15)
    if code and code != 124:
        save(
            store,
            {**running, "state": "failed", "finished": time.time(), "error": output.strip()[-LOG_LIMIT:]},
        )


async def reconcile(store):
    """Record the outcome of a helper that has exited, and remove it."""
    state = load(store)
    if state.get("state") != "running":
        return
    name = state.get("helper", "")
    code, output = await docker("inspect", "--format", "{{json .State}}", name)
    if code and "No such" not in output:
        return  # Keep draining when the daemon cannot tell us whether the helper is active.
    if code:
        save(
            store,
            {**state, "state": "failed", "finished": time.time(), "error": "The update helper disappeared."},
        )
        return
    status = json.loads(output)
    if status.get("Running"):
        if time.time() - state.get("started", time.time()) < HELPER_TIMEOUT:
            return
        if (await docker("kill", name))[0]:
            return
        exit_code, timed_out = None, True
    elif (
        status.get("Status") != "exited"
        or not status.get("StartedAt")
        or str(status["StartedAt"]).startswith("0001-01-01")
    ):
        # A timed-out docker run can leave a created container with exit code zero.
        # Never force-remove it if the daemon started it after the inspection.
        if (await docker("rm", name))[0]:
            return
        save(
            store,
            {
                **state,
                "state": "failed",
                "finished": time.time(),
                "error": "The update helper did not start or complete normally.",
            },
        )
        return
    else:
        exit_code, timed_out = status.get("ExitCode"), False
    _, log = await docker("logs", "--tail", "200", name)
    await docker("rm", "-f", name)
    log = log[-LOG_LIMIT:]
    result = {**state, "finished": time.time(), "log": log}
    for line in log.splitlines():
        if line.startswith("localci-update: "):
            parts = line.split()
            if len(parts) == 3:
                result["checkout_from"], result["to"] = parts[1], parts[2]
    if state.get("release"):
        result["to"] = state["release"]["sha"]
    if exit_code == 0:
        result["state"] = "succeeded"
    else:
        lines = [line for line in log.splitlines() if line.strip()]
        result["state"] = "failed"
        result["error"] = (
            "The update helper ran for more than an hour and was stopped."
            if timed_out
            else (lines[-1] if lines else f"The update helper exited with status {exit_code}.")
        )
    save(store, result)


if __name__ == "__main__":
    install()
