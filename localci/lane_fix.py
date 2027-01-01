"""Fix a red pull request with an agent the worker does not trust (spec §9, §12).

The agent edits a checkout in a container that holds no GitHub credential. Everything it
leaves behind is data: the worker computes what changed itself (:func:`collect_changes`,
which never runs git or anything else from the work directory), the guard
(:func:`patch_refusal`) refuses the change set as a whole or lets it through as an
:class:`AcceptedPatch`, and only that value can be pushed (:func:`push_changes`), through
the Git Data API, as one commit on the head it was made for, with a ref update that
cannot force.
"""

import asyncio
import base64
import contextlib
import dataclasses
import fnmatch
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import unicodedata
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx

from localci.agent_sandbox import selected_key
from localci.github import GitHubError
from localci.lane_agent import PROMPT as PROMPT
from localci.lane_agent import EngineResult as EngineResult
from localci.lane_agent import FixEngine, Limits, WorkTooLarge, real_directory, reap
from localci.lane_agent import OpenCodeEngine as OpenCodeEngine
from localci.lane_agent import opencode_cost as opencode_cost
from localci.lane_precedents import Selection, render
from localci.lanes import unsafe_branch
from localci.runner import (
    MIN_SECRET_FRAGMENT,
    redact,
    redaction_values,
    remove_agent_configuration,
    sanitize,
)

log = logging.getLogger(__name__)

NO_CHANGE = "the agent changed no file"
LINKS = "symlinks, submodules and file modes other than 100644 and 100755 are not allowed"
FILE_MODES = ("100644", "100755")
TEST_DIRECTORIES = {"tests", "test", "__tests__"}
TEST_NAMES = ("test_*.py", "*_test.*", "*.test.*", "*.spec.*")
# The most any lane allows (``LaneFix.max_files`` and ``max_bytes``): collecting stops with
# a refusal beyond them, so the worker never holds more of the agent's output than this.
MAX_CHANGED = 100
MAX_CONTENT = 1_000_000
GIT_SECONDS = 600
# The fetch of the head for a fix: a repository too large to fetch in this long is not
# fixed, and the worker's one fix slot is not held for it.
FETCH_SECONDS = 120


@dataclass(frozen=True)
class Change:
    """One path the agent changed, as the worker found it: ``write`` with the new mode and
    content, or ``delete`` with the mode the head had and no content."""

    path: str
    action: Literal["write", "delete"]
    mode: str
    data: bytes = b""


class PatchRefused(Exception):
    """The guard's refusal; the message is the rule's."""


class HeadMoved(Exception):
    """The pull request (or staging branch) changed before the push: nothing was pushed."""


class UnsafeBranch(Exception):
    """The pull request's head branch is one my-ci never pushes to: nothing was pushed."""


class AcceptedPatch:
    """A change set :func:`accept` let through: the only value :func:`push_changes` takes."""

    __slots__ = ("changes",)
    changes: tuple[Change, ...]

    def __init__(self, *args: object, **kwargs: object):
        raise TypeError("an accepted patch is made only by lane_fix.accept")

    @classmethod
    def _accepted(cls, changes: tuple[Change, ...]) -> "AcceptedPatch":
        patch = object.__new__(cls)
        object.__setattr__(patch, "changes", changes)
        return patch

    def __setattr__(self, name: str, value: object):
        raise AttributeError("an accepted patch cannot be changed")


def blob_id(data: bytes) -> str:
    """Git's id of a blob holding ``data``."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def unsafe_path(path: str, head_tree: dict[str, tuple[str, str]]) -> bool:
    """Whether ``path`` is anything but a plain relative path inside the checkout: absolute,
    with an empty, ``.`` or ``..`` segment, a backslash, a control character, a ``.git``
    segment in any case, a name that is not text, or below a link or submodule of the head."""
    if not path or path.startswith("/") or "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        return True
    try:
        path.encode()
    except UnicodeEncodeError:
        return True
    segments = path.split("/")
    if any(part in ("", ".", "..") or part.casefold() == ".git" for part in segments):
        return True
    return any(
        head_tree.get("/".join(segments[:end]), ("", ""))[0] in ("120000", "160000")
        for end in range(1, len(segments))
    )


def is_test(path: str) -> bool:
    *directories, name = path.casefold().split("/")
    return bool(TEST_DIRECTORIES.intersection(directories)) or any(
        fnmatch.fnmatchcase(name, pattern) for pattern in TEST_NAMES
    )


def denied_prefix(path: str, prefixes: list[str]) -> str | None:
    folded = path.casefold()
    for prefix in prefixes:
        wanted = prefix.casefold()
        if wanted and (folded.startswith(wanted) or folded == wanted.rstrip("/")):
            return prefix
    return None


def utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def credentials(secrets: Sequence[str]) -> list[str]:
    """The stored values long enough to look for: the shortest fragment redaction ever
    removes, so a short or blank value cannot make every change look like a credential."""
    return [value for value in secrets if len(value.strip()) >= MIN_SECRET_FRAGMENT]


def holds_credential(text: str, values: list[str]) -> bool:
    """Whether ``text`` holds one of ``values`` in any form ``runner.redact`` removes
    (raw, JSON- and URL-escaped, base64 alone, embedded or wrapped, a line of a multi-line
    value); a string merely shaped like a GitHub token does not count here."""
    return bool(values) and redact(text, values) != redact(text, [])


def path_forms(path: str) -> set[str]:
    """``path`` as the agent wrote it, without hidden characters (:func:`visible`), and also
    without tabs and line breaks: a stored value split by any of them is found again."""
    shown = visible(path)
    return {path, shown, shown.replace("\t", "").replace("\n", "")}


# Configuration can add protected prefixes, never remove these paths. Match
# build metadata by basename so workspace packages get the same protection.
PROTECTED_FILES = (
    "action.yml",
    "action.yaml",
    "makefile*",
    "build.sh",
    "build.ps1",
    "build.bat",
    "build.py",
    "test.sh",
    "test.ps1",
    "test.bat",
    "runtests.py",
    "justfile",
    "taskfile.y*ml",
    "meson.build",
    "build.ninja",
    "docker-compose*.y*ml",
    "pipfile*",
    "poetry.lock",
    "hatch.toml",
    "jest.setup.*",
    "vitest.setup.*",
    "setuptests.*",
    "karma.conf.*",
    ".mocharc*",
    ".pre-commit-config.yaml",
    "sitecustomize.py",
    "usercustomize.py",
    "gnumakefile",
    "*.mk",
    "cmakelists.txt",
    "*.cmake",
    "dockerfile*",
    "*.dockerfile",
    "containerfile*",
    "compose.y*ml",
    "compose.*.y*ml",
    "*.dockerignore",
    "eslint.config.*",
    ".eslintrc*",
    "package.json",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    ".npmrc",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements*.txt",
    "uv.lock",
    "conftest.py",
    "pytest.ini",
    ".pytest.ini",
    "tox.ini",
    "noxfile.py",
    "jest.config.*",
    "vitest.config.*",
    "playwright.config.*",
    "babel.config.*",
    "cargo.toml",
    "build.rs",
    "build.gradle*",
    "settings.gradle*",
    "pom.xml",
    "rakefile",
    "gemfile",
    "go.mod",
    "build.bazel",
    "build",
    ".mergecraft.*",
)


def protected_path(path: str, prefixes: list[str]) -> str | None:
    prefix = denied_prefix(
        path, [".github/workflows/", ".github/actions/", ".github/scripts/", "ci/", ".mergecraft/", *prefixes]
    )
    if prefix:
        return prefix
    *dirs, name = path.casefold().split("/")
    if (
        ".mergecraft" in dirs
        or ".husky" in dirs
        or any(fnmatch.fnmatchcase(name, pattern) for pattern in PROTECTED_FILES)
    ):
        return path
    return None


def patch_refusal(
    changes: list[Change],
    lane: dict,
    head_tree: dict[str, tuple[str, str]],
    *,
    secrets: Sequence[str] = (),
) -> str | None:
    """Why the change set must not be pushed, or ``None``. Pure. ``lane`` is the lane as
    ``repo_lanes`` returns it; ``head_tree`` maps each path of the head the agent was given
    to ``(mode, blob id)``; ``secrets`` are the repository's stored CI and review values.
    The rules are tried in order, each over every change, and the first that matches
    refuses the whole set (spec §9.3). A path holding a stored credential is refused
    first, before any rule that quotes a path, so no message holds a credential the guard
    recognises; :meth:`Fixer.propose` redacts every message again on its way out."""
    fix = lane["fix"]
    if not changes:
        return NO_CHANGE
    values = credentials(secrets)
    # Before any rule that quotes a path: the path is the agent's, and may hold the value.
    for change in changes:
        if any(holds_credential(form, values) for form in path_forms(change.path)):
            return "refused: a changed path holds a stored credential"
    for change in changes:
        if unsafe_path(change.path, head_tree):
            return f"refused {json.dumps(change.path)}: not a plain relative path inside the checkout"
    for change in changes:
        if visible(change.path) != change.path:
            return f"refused {json.dumps(change.path)}: its name holds hidden characters"
    for change in changes:
        if change.action == "write" and holds_credential(change.data.decode(errors="replace"), values):
            return f"refused {change.path}: its new content holds a stored credential"
    for change in changes:
        if change.action != "write":
            continue
        if change.mode not in FILE_MODES:
            return f"refused {change.path}: {LINKS}"
        old = head_tree.get(change.path)
        if old is not None and old[0] != change.mode:
            return f"refused {change.path}: its mode would change from {old[0]} to {change.mode}"
    for change in changes:
        prefix = protected_path(change.path, fix["deny_paths"])
        if prefix is not None:
            return f"refused {change.path}: it is under the denied path {prefix}"
    for change in changes:
        emptied = change.action == "write" and not change.data.strip() and change.path in head_tree
        if (change.action == "delete" or emptied) and is_test(change.path):
            return f"refused {change.path}: it deletes or empties a test file"
        if change.path in head_tree and is_test(change.path):
            return f"refused {change.path}: an agent cannot rewrite an existing test"
    # The checkout represents renames as delete/write pairs. An exact copy
    # leaves no deletion, so check the source by its trusted Git blob id too.
    written_ids = {blob_id(c.data) for c in changes if c.action == "write"}
    for path, (_, oid) in head_tree.items():
        if oid in written_ids and protected_path(path, fix["deny_paths"]):
            return "refused: a file copies a protected path"
    if len(changes) > fix["max_files"]:
        return f"refused: {len(changes)} files changed; the lane allows at most {fix['max_files']}"
    written = sum(len(change.data) for change in changes if change.action == "write")
    if written > fix["max_bytes"]:
        return f"refused: {written} bytes of new content; the lane allows at most {fix['max_bytes']}"
    for change in changes:
        if change.action == "write" and not utf8(change.data):
            return f"refused {change.path}: its new content is not UTF-8 text"
    return None


def accept(
    changes: list[Change],
    lane: dict,
    head_tree: dict[str, tuple[str, str]],
    *,
    secrets: Sequence[str] = (),
) -> AcceptedPatch:
    """The change set as an :class:`AcceptedPatch`, or :class:`PatchRefused` with the
    guard's message. The patch keeps its own copy of the changes."""
    refusal = patch_refusal(changes, lane, head_tree, secrets=secrets)
    if refusal is not None:
        raise PatchRefused(refusal)
    return AcceptedPatch._accepted(tuple(changes))


def file_blob(path: Path) -> str:
    """The git blob id of a regular file, hashed as it is read, never held."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        digest = hashlib.sha1(b"blob %d\0" % os.fstat(handle.fileno()).st_size)
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def read_change(path: Path) -> bytes:
    """A changed regular file's content, at most one byte past ``MAX_CONTENT``."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        return handle.read(MAX_CONTENT + 1)


def found_entry(path: Path) -> tuple[str, str] | None:
    """``(mode, blob id)`` of one entry of the work directory, without following a link;
    ``None`` for a directory. Anything that is not a file or link has no mode and is never
    opened."""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        return "120000", blob_id(os.fsencode(os.readlink(path)))
    if stat.S_ISDIR(info.st_mode):
        return None
    if not stat.S_ISREG(info.st_mode):
        return "", ""
    return ("100755" if info.st_mode & stat.S_IXUSR else "100644"), file_blob(path)


def changed_content(path: Path, mode: str) -> bytes:
    if mode == "120000":
        return os.fsencode(os.readlink(path))
    if not mode:
        return b""
    data = read_change(path)
    if len(data) > MAX_CONTENT:
        # The name is the agent's and may hold a stored value: it is not quoted.
        raise PatchRefused(f"refused: a changed file's new content is larger than {MAX_CONTENT} bytes")
    return data


def collect_changes(work: Path, manifest: dict[str, tuple[str, str]]) -> list[Change]:
    """What the agent changed in ``work`` against ``manifest`` (the tree it was given, path
    → ``(mode, blob id)``), sorted by path. Computed by walking the directory: git is never
    run and the checkout's own ``.git`` is never read. Links are reported as links (mode
    ``120000``, the target as content), never followed. Every file is hashed as it is read;
    only a changed one's content is kept. More changed paths or content than any lane
    allows raises :class:`PatchRefused` at once. Omitted links and submodules are not reported as deleted."""
    seen: set[str] = set()
    changes: list[Change] = []
    content = 0
    pending = [work]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                if directory == work and entry.name == ".git":
                    continue
                relative = path.relative_to(work).as_posix()
                found = found_entry(path)
                if found is None:
                    pending.append(path)
                    continue
                seen.add(relative)
                if manifest.get(relative) == found:
                    continue
                if len(changes) == MAX_CHANGED:
                    raise PatchRefused(f"refused: the agent changed more than {MAX_CHANGED} paths")
                data = changed_content(path, found[0])
                content += len(data)
                if content > MAX_CONTENT:
                    raise PatchRefused(
                        f"refused: the agent's changes hold more than {MAX_CONTENT} bytes of new content"
                    )
                changes.append(Change(relative, "write", found[0], data))
    changes += [
        Change(path, "delete", mode)
        for path, (mode, _) in manifest.items()
        if path not in seen and mode not in ("120000", "160000")
    ]
    return sorted(changes, key=lambda change: change.path)


def git_env(token: str = "") -> dict[str, str]:
    """An environment for the worker's own git: no user or system configuration, no
    prompt, and the token (when given) only in the process environment, never on disk."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env |= {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraheader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
        }
    return env


async def git(*args: str, token: str = "", seconds: int = GIT_SECONDS) -> tuple[int, bytes]:
    """Run the worker's own git; its exit code and output. Never used in a directory the
    agent has had."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        env=git_env(token),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), seconds)
    except BaseException:
        # Ended early: kill git's whole group (its remote helpers too), then finish within a
        # bound even if a process that left the group holds the pipe (:func:`reap`).
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await reap(proc)
        raise
    return proc.returncode or 0, output


def tree_entries(listing: bytes) -> dict[str, tuple[str, str]]:
    """``git ls-tree -r -z`` output as path → ``(mode, object id)``."""
    tree = {}
    for record in filter(None, listing.split(b"\0")):
        meta, path = record.split(b"\t", 1)
        mode, _kind, sha = meta.decode().split(" ")
        tree[os.fsdecode(path)] = (mode, sha)
    return tree


def copy_blob(source, size: int, target: Path, mode: str) -> str:
    """Write the next ``size`` bytes of ``source`` (``git cat-file --batch``'s output) to
    the new file ``target`` exactly; the blob id of them."""
    digest = hashlib.sha1(b"blob %d\0" % size)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        remaining = size
        while remaining:
            chunk = source.read(min(remaining, 65536))
            if not chunk:
                raise RuntimeError("git ended a blob early")
            digest.update(chunk)
            handle.write(chunk)
            remaining -= len(chunk)
    target.chmod(0o755 if mode == "100755" else 0o644)
    source.read(1)  # The newline after each object.
    return digest.hexdigest()


def materialise(work: Path, tree: dict[str, tuple[str, str]]) -> dict[str, tuple[str, str]]:
    """Write every regular file of ``tree`` into ``work`` byte for byte, as git stores it:
    no line-ending, ``ident``, encoding or filter conversion, whatever the tree's
    ``.gitattributes`` say. Submodules and symlinks are recorded, not written; a path that is not plain
    is left out. The tree as written: path → ``(mode, blob id of the bytes written)``."""
    written: dict[str, tuple[str, str]] = {}
    with subprocess.Popen(
        ["git", "-C", str(work), "cat-file", "--batch"],
        env=git_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        assert proc.stdin is not None and proc.stdout is not None
        for path, (mode, sha) in sorted(tree.items()):
            if mode in ("120000", "160000"):
                written[path] = (mode, sha)
                continue
            if mode not in ("100644", "100755") or unsafe_path(path, tree):
                continue
            directory = real_directory(work, path)
            if directory is None:
                continue
            proc.stdin.write(f"{sha}\n".encode())
            proc.stdin.flush()
            header = proc.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                raise RuntimeError(f"git has no blob for {sha[:7]}")
            written[path] = (
                mode,
                copy_blob(proc.stdout, int(header[2]), directory / path.rsplit("/", 1)[-1], mode),
            )
        proc.stdin.close()
    return written


async def prepare_workspace(work: Path, *, url: str, head: str, token: str) -> dict[str, tuple[str, str]]:
    """Write ``head`` into the new directory ``work`` for the agent, and return the tree it
    is given (path → ``(mode, blob id)``, taken from the bytes written). The commit is
    fetched by its id with the token in git's process environment only; the files are then
    written from git's raw blobs, so no ``.gitattributes`` conversion, filter or hook runs
    and nothing the agent did not change can differ. The checkout has no remote, no
    ``FETCH_HEAD`` and neither the token nor the address anywhere; ``.git/HEAD`` names
    ``head``. Agent instruction files are removed and are not part of the returned tree,
    so they do not count as deleted."""
    if work.exists() or work.is_symlink():
        raise RuntimeError(f"the fix workspace {work} already exists")
    work.mkdir(parents=True)
    code, _ = await git("init", "-q", "--template=", str(work))
    if not code:
        code, _ = await git(
            "-C",
            str(work),
            "fetch",
            "-q",
            "--no-tags",
            "--depth=1",
            url,
            head,
            token=token,
            seconds=FETCH_SECONDS,
        )
    if not code:
        code, listing = await git("-C", str(work), "ls-tree", "-r", "-z", "--full-tree", head)
    if code:
        raise RuntimeError(f"fetching {head[:7]} for the fix failed")
    (work / ".git" / "FETCH_HEAD").unlink(missing_ok=True)
    (work / ".git" / "HEAD").write_text(f"{head}\n")
    written = await asyncio.to_thread(materialise, work, tree_entries(listing))
    removed = await asyncio.to_thread(remove_agent_configuration, work)
    return {
        path: entry
        for path, entry in written.items()
        if not any(path == gone or path.startswith(gone + "/") for gone in removed)
    }


def pull_changed(now: dict, head: str, base: str) -> str:
    """Why a pull request read just now no longer fits a decision made for ``head`` on
    ``base``, or ``""``."""
    current = (now.get("base") or {}).get("ref") or ""
    if now.get("state") != "open":
        return "it was closed"
    if now.get("draft") is not False:
        return "it became a draft"
    if current != base:
        return f"its base changed to {current or 'an unknown branch'}"
    if (now.get("head") or {}).get("sha") != head:
        return "its head moved"
    return ""


async def write_tree(github, repo: str, patch: AcceptedPatch, base: str) -> str:
    """One blob per written file, then one tree on ``base``'s tree: writes in order, then
    deletions (``sha: null``)."""
    tree = await github.tree_of(repo, base)
    entries = []
    for change in patch.changes:
        if change.action == "write":
            sha = await github.create_blob(repo, change.data)
            entries.append({"path": change.path, "mode": change.mode, "type": "blob", "sha": sha})
    entries += [
        {"path": change.path, "mode": change.mode, "type": "blob", "sha": None}
        for change in patch.changes
        if change.action == "delete"
    ]
    return await github.create_tree(repo, tree, entries)


async def push_changes(
    github,
    repo: str,
    number: int,
    patch: AcceptedPatch,
    *,
    head: str,
    staging: str,
    message: str,
    default: str = "",
    lanes: Collection[str] = (),
    on_commit: Callable[[str], Awaitable[None]] | None = None,
) -> str:
    """Push ``patch`` as one commit whose only parent is ``head`` onto the pull request's own
    head branch, and return the commit. The pull request is read first: closed, a draft, on
    another base, at another head or with its head in another repository raises
    :class:`HeadMoved` before anything is written. The branch moves only as a fast forward;
    GitHub's refusal (HTTP 422 or 409) raises :class:`HeadMoved` and leaves the new commit
    unreferenced. A head branch that is not safe to write (:func:`unsafe_branch`, with the
    default branch as the fresh read reports it, ``default`` and the staging branch counted
    too) raises :class:`UnsafeBranch` before anything is written. ``on_commit`` is told the
    new commit before the branch is moved. Any other GitHub error propagates unchanged."""
    if not isinstance(patch, AcceptedPatch):
        raise TypeError("push_changes takes a patch lane_fix.accept returned")
    now = await github.pull(repo, number)
    changed = pull_changed(now, head, staging)
    if changed:
        raise HeadMoved(f"{changed} before the push; nothing was pushed")
    head_ref = now.get("head") or {}
    if ((head_ref.get("repo") or {}).get("full_name") or "").casefold() != repo.casefold():
        raise HeadMoved("its head branch is in another repository; nothing was pushed")
    branch = str(head_ref.get("ref") or "")
    reported = ((now.get("base") or {}).get("repo") or {}).get("default_branch") or ""
    why = unsafe_branch(branch, default=default or reported, lanes={staging, reported, *lanes})
    if why:
        raise UnsafeBranch(f"my-ci changes nothing on its head branch {branch}: {why}; nothing was pushed")
    tree = await write_tree(github, repo, patch, head)
    commit = await github.create_commit(repo, message, tree, [head])
    if on_commit is not None:
        # Before the move: if its answer is lost, the head it made is still known.
        await on_commit(commit)
    try:
        await github.update_ref(repo, branch, commit)
    except GitHubError as exc:
        if exc.status in (409, 422):
            raise HeadMoved(
                f"GitHub refused to move {branch} as not a fast forward (HTTP {exc.status}); "
                "nothing was overwritten"
            ) from None
        raise
    try:
        await github.branch_tip(repo, branch)
    except (RuntimeError, httpx.HTTPError):
        # GitHub took the fast forward; a failed read-back does not undo it.
        log.warning("Lanes %s could not read %s back after pushing %s", repo, branch, commit[:12])
    return commit


# Agent text that would act on GitHub in a commit message or a pull request body:
# a mention, an issue or pull request reference, a link (closing keywords take one too).
REFERENCES = [
    (re.compile(r"@(?=[A-Za-z0-9])"), "[@]"),
    (re.compile(r"#(?=[0-9])"), "[#]"),
    (re.compile(r"\b(GH)-(?=[0-9])", re.IGNORECASE), r"\1[-]"),
    (re.compile(r"://"), "[:]//"),
]


def visible(text: str) -> str:
    """``text`` without format characters (bidi overrides and isolates, zero-width
    characters) or control characters other than line breaks and tabs."""
    return "".join(char for char in text if char in "\n\t" or unicodedata.category(char) not in ("Cc", "Cf"))


def neutral(text: str) -> str:
    """Agent text that shows what it says, mentions nobody and references or closes nothing
    on GitHub: hidden characters are dropped (:func:`visible`) and each such marker is
    bracketed (``[@]name``, ``[#]12``, ``GH[-]12``, ``https[:]//``)."""
    text = visible(text)
    for pattern, replacement in REFERENCES:
        text = pattern.sub(replacement, text)
    return text


PLAIN_LINE = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9 .,;:'\"()/_%+=-]*)?")


def markdown_text(text: str) -> str:
    """Agent text for a pull request body: :func:`neutral`, and in a fenced code block
    unless every line is plain words and punctuation, so it adds no Markdown."""
    text = neutral(text)
    if all(PLAIN_LINE.fullmatch(line) for line in text.splitlines()):
        return text
    fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    return f"{fence}text\n{text}\n{fence}"


def fix_title(summary: str) -> str:
    """The first non-empty line of the agent's summary, at most 72 characters."""
    line = next((line.strip() for line in summary.splitlines() if line.strip()), "")
    return neutral(line[:72]) or "repair the failing checks"


def commit_message(lane_id: str, summary: str, attempt_id: str) -> str:
    """``fix(<lane>): <title>``, the rest of the summary as the body, and the trailer that
    names the attempt. The agent's text is :func:`neutral`."""
    lines = summary.splitlines()
    first = next((index for index, line in enumerate(lines) if line.strip()), len(lines))
    rest = neutral("\n".join(lines[first + 1 :]).strip())
    body = f"\n\n{rest}" if rest else ""
    return f"fix({lane_id}): {fix_title(summary)}{body}\n\nMy-CI-Lane-Attempt: {attempt_id}"


async def push_staging_fix(
    github,
    repo: str,
    patch: AcceptedPatch,
    *,
    tip: str,
    staging: str,
    branch: str,
    message: str,
    title: str,
    body: str,
    on_commit: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[str, dict]:
    """Push ``patch`` as one commit on the staging branch's ``tip`` onto the new branch
    ``branch``, and open a pull request from it into the staging branch: the commit and the
    pull request. The staging branch is read first: when it is no longer at ``tip``,
    :class:`HeadMoved` is raised before anything is written. A pull request that cannot be
    opened takes its new branch with it."""
    if not isinstance(patch, AcceptedPatch):
        raise TypeError("push_staging_fix takes a patch lane_fix.accept returned")
    if await github.branch_tip(repo, staging) != tip:
        raise HeadMoved(f"the staging branch {staging} moved before the push; nothing was pushed")
    tree = await write_tree(github, repo, patch, tip)
    commit = await github.create_commit(repo, message, tree, [tip])
    if on_commit is not None:
        await on_commit(commit)
    await github.create_branch(repo, branch, commit)
    try:
        pull = await github.open_pull(repo, head=branch, base=staging, title=title, body=body)
    except (RuntimeError, httpx.HTTPError):
        with contextlib.suppress(RuntimeError, httpx.HTTPError):
            await github.delete_branch(repo, branch)
        raise
    return commit, pull if isinstance(pull, dict) else {}


def staging_fix_body(staging: str, numbers: list[int], summary: str, attempt: str) -> str:
    """The body of a pull request that fixes the staging branch: the pull requests it
    unblocks, the agent's summary as text, and the attempt."""
    unblocks = ", ".join(f"#{number}" for number in numbers)
    parts = [
        f"Fixes the check failing on the staging branch {staging} for {unblocks}.",
        markdown_text(summary),
    ]
    return "\n\n".join([*filter(None, parts), f"My-CI-Lane-Attempt: {attempt}"])


# What a fix attempt may take and keep (spec §9.1, §9.2).
FIX_SECONDS = 20 * 60
SUMMARY_BYTES = 2048
LOG_BYTES = 65_536


@dataclass(frozen=True)
class Outcome:
    """How a fix attempt ended (``lane_attempts.outcome``), or ``accepted``: the agent's
    change set passed the guard and ``patch`` is ready to push. ``started`` is whether a
    container may have run. It counts even when the worker reconciles a lower charge
    from provider usage. Missing usage keeps the full reservation."""

    outcome: str
    summary: str
    started: bool = True
    patch: AcceptedPatch | None = None
    head_after: str = ""
    # A fix of the staging branch: the pull request it opened.
    number: int = 0
    charge_usd: float | None = None


def redacted(outcome: Outcome, secrets: list[str]) -> Outcome:
    """``outcome`` with its summary redacted (:func:`runner.redact`). Every summary of a fix
    attempt may hold text the agent controls (a path it chose, its summary, an error naming
    a file it made), and it is stored, logged, served and put in a pull request's reason:
    each one passes through here first."""
    summary = redact(outcome.summary, secrets)
    return outcome if summary == outcome.summary else dataclasses.replace(outcome, summary=summary)


def failure_text(exc: BaseException, secrets: list[str]) -> str:
    """An exception for the log, redacted: its type and message, without the traceback
    (whose lines may quote what the agent named)."""
    return redact(f"{type(exc).__name__}: {exc}", secrets)


def raw_summary(out: Path) -> str:
    """The first 64 KB of the agent's ``summary.md`` as it wrote it: a regular file only,
    never through a link. Nothing else in ``out`` is read."""
    try:
        fd = os.open(out / "summary.md", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ""
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return ""
        return handle.read(LOG_BYTES).decode(errors="replace")


def read_summary(out: Path, secrets: list[str]) -> str:
    """The agent's ``summary.md`` (:func:`raw_summary`), sanitised and without hidden
    characters, then cut to 2 KB."""
    text = visible(sanitize(raw_summary(out), secrets))
    return text.encode()[:SUMMARY_BYTES].decode(errors="ignore").strip()


# How long an attempt waits for the worker's start-up to remove old fix containers; a
# start-up that failed before that starts no fix.
READY_SECONDS = 300
NOT_READY = "the worker's start-up has not removed old fix containers yet; no fix started"

# What an attempt's directory holds only while it runs (the env file is in ``private``).
SCRATCH = ("work", "control", "out", "private")


def remove_scratch(directory: Path):
    """Remove what a fix attempt held only while it ran, keeping its log and result."""
    for name in SCRATCH:
        shutil.rmtree(directory / name, ignore_errors=True)


def attempt_directories(root: Path) -> list[Path]:
    """The attempts' directories under ``$LOCALCI_DATA/lanes``: real directories only."""
    lanes = root / "lanes"
    if lanes.is_symlink() or not lanes.is_dir():
        return []
    return [path for path in lanes.iterdir() if path.is_dir() and not path.is_symlink()]


def sweep_attempts(root: Path):
    """At the worker's start no attempt runs: remove every attempt's scratch, the
    decrypted env file of one a crash interrupted included."""
    for directory in attempt_directories(root):
        remove_scratch(directory)


def github_clone_url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


class Fixer:
    """Runs one fix attempt in the engine's container and judges what it left.

    ``root`` is ``$LOCALCI_DATA``: an attempt works under ``lanes/<attempt id>/``, and only
    its ``agent.log`` stays. ``secrets(repo, scope)`` reads a repository's stored
    credentials: the worker selects one review key for inference and both scopes are
    redacted from everything kept. ``token()`` is the host's GitHub token, used for nothing
    but fetching the head into the work directory."""

    def __init__(
        self,
        root: Path,
        engine: FixEngine,
        secrets: Callable[[str, str], dict[str, str]],
        token: Callable[[], str],
        clone_url: Callable[[str], str] = github_clone_url,
        ready: Callable[[], Awaitable[object]] | None = None,
    ):
        self.root, self.engine, self.secrets, self.token, self.clone_url = (
            root,
            engine,
            secrets,
            token,
            clone_url,
        )
        # Awaited before an attempt starts: the worker's own start-up removes leftover
        # containers by their label, which must not take a new fix's container.
        self.ready = ready

    def credentials(self, repo: str) -> dict[str, str]:
        """Review-scope candidates for worker-side model selection."""
        return self.secrets(repo, "review")

    def redaction(self, repo: str) -> list[str]:
        return redaction_values(self.secrets(repo, "ci"), self.secrets(repo, "review"))

    def directory(self, attempt: str) -> Path:
        return self.root / "lanes" / attempt

    async def propose(
        self,
        attempt: str,
        *,
        repo: str,
        head: str,
        lane: dict,
        task: dict,
        evidence: dict,
        model: str,
        env: dict[str, str],
        precedents: Selection | None = None,
    ) -> Outcome:
        """Let the agent work on ``head`` and judge the result: ``accepted`` with the patch
        and the agent's summary, or the outcome that ends the attempt here, its summary
        redacted (:func:`redacted`). The work, control and out directories are removed on
        every path. ``precedents`` is what :func:`localci.lane_precedents.select` found."""
        secrets = await asyncio.to_thread(self.redaction, repo)
        outcome = await self.attempt(
            attempt,
            repo=repo,
            head=head,
            lane=lane,
            task=task,
            evidence=evidence,
            model=model,
            env=env,
            secrets=secrets,
            precedents=precedents,
        )
        return redacted(outcome, secrets)

    async def attempt(
        self,
        attempt: str,
        *,
        repo: str,
        head: str,
        lane: dict,
        task: dict,
        evidence: dict,
        model: str,
        env: dict[str, str],
        secrets: list[str],
        precedents: Selection | None = None,
    ) -> Outcome:
        directory = self.directory(attempt)
        work, control, out = directory / "work", directory / "control", directory / "out"
        if self.ready is not None:
            try:
                await asyncio.wait_for(self.ready(), READY_SECONDS)
            except TimeoutError:
                return Outcome("error", NOT_READY, started=False)
        try:
            try:
                manifest = await prepare_workspace(
                    work, url=self.clone_url(repo), head=head, token=await asyncio.to_thread(self.token)
                )
            except (RuntimeError, OSError) as exc:
                reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
                return Outcome("error", f"preparing the fix failed: {redact(reason, secrets)}", started=False)
            (control / "evidence").mkdir(parents=True)
            (control / "task.json").write_text(json.dumps(task))
            (control / "evidence" / "evidence.json").write_text(json.dumps(evidence))
            if precedents is not None and lane["fix"]["precedents"] == "on":
                (control / "evidence" / "precedents.json").write_text(
                    render(precedents.body), encoding="utf-8"
                )
            out.mkdir()
            limits = Limits(
                seconds=FIX_SECONDS,
                usd=lane["fix"]["max_usd_per_attempt"],
                model=model,
                container=f"localci-lane-fix-{attempt}",
            )
            try:
                result = await self.engine.run(work, control, out, limits, env=selected_key(model, env))
            except TimeoutError:
                return Outcome("error", f"the fix agent did not finish within {FIX_SECONDS // 60} minutes")
            except WorkTooLarge as exc:
                return Outcome("refused", f"refused: {exc}")
            except Exception as exc:
                log.warning("Lane fix attempt %s failed: %s", attempt, failure_text(exc, secrets))
                return Outcome("error", f"the fix agent failed ({type(exc).__name__})")
            text = sanitize(result.log, secrets).encode()[-LOG_BYTES:]
            await asyncio.to_thread((directory / "agent.log").write_bytes, text)
            # Shown to people only: the container wrote it, so it never lowers a charge.
            reported: dict[str, object] = {"reported_cost_usd": result.cost_usd}
            if precedents is not None:
                reported["precedents"] = lane["fix"]["precedents"]
                reported["precedent_ids"] = [item["record_id"] for item in precedents.body["results"]]
                reported["precedents_compared"] = precedents.compared
            await asyncio.to_thread((directory / "result.json").write_text, json.dumps(reported))
            judged = await self.judge(result, work, out, manifest, lane, secrets)
            return dataclasses.replace(judged, charge_usd=result.charge_usd)
        finally:
            await asyncio.to_thread(remove_scratch, directory)

    async def judge(
        self,
        result: EngineResult,
        work: Path,
        out: Path,
        manifest: dict[str, tuple[str, str]],
        lane: dict,
        secrets: list[str],
    ) -> Outcome:
        if result.budget_exhausted:
            limit = lane["fix"]["max_usd_per_attempt"]
            return Outcome(
                "budget",
                f"the fix agent reached the attempt's limit of ${limit:.2f}; nothing was pushed",
            )
        if result.exit_code:
            return Outcome("error", f"the fix agent exited with code {result.exit_code}")
        if holds_credential(await asyncio.to_thread(raw_summary, out), credentials(secrets)):
            return Outcome("refused", "refused: the agent's summary holds a stored credential")
        summary = await asyncio.to_thread(read_summary, out, secrets)
        try:
            changes = await asyncio.to_thread(collect_changes, work, manifest)
            patch = accept(changes, lane, manifest, secrets=secrets)
        except OSError as exc:
            return Outcome("error", f"reading the agent's changes failed ({type(exc).__name__})")
        except PatchRefused as exc:
            return Outcome("no-change" if str(exc) == NO_CHANGE else "refused", str(exc))
        return Outcome("accepted", summary, patch=patch)
