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
import fnmatch
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from localci.github import GitHubError
from localci.runner import remove_agent_configuration

NO_CHANGE = "the agent changed no file"
LINKS = "symlinks, submodules and file modes other than 100644 and 100755 are not allowed"
FILE_MODES = ("100644", "100755")
TEST_DIRECTORIES = {"tests", "test", "__tests__"}
TEST_NAMES = ("test_*.py", "*_test.*", "*.test.*", "*.spec.*")
# A changed file is read up to one byte past the largest ``fix.max_bytes`` a lane allows:
# a larger one is refused for its size whatever the lane says, so its tail is never needed.
MAX_READ = 1_000_000 + 1
GIT_SECONDS = 600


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


def patch_refusal(changes: list[Change], lane: dict, head_tree: dict[str, tuple[str, str]]) -> str | None:
    """Why the change set must not be pushed, or ``None``. Pure. ``lane`` is the lane as
    ``repo_lanes`` returns it; ``head_tree`` maps each path of the head the agent was given
    to ``(mode, blob id)``. The rules are tried in order, each over every change, and the
    first that matches refuses the whole set (spec §9.3)."""
    fix = lane["fix"]
    if not changes:
        return NO_CHANGE
    for change in changes:
        if unsafe_path(change.path, head_tree):
            return f"refused {json.dumps(change.path)}: not a plain relative path inside the checkout"
    for change in changes:
        if change.action != "write":
            continue
        if change.mode not in FILE_MODES:
            return f"refused {change.path}: {LINKS}"
        old = head_tree.get(change.path)
        if old is not None and old[0] != change.mode:
            return f"refused {change.path}: its mode would change from {old[0]} to {change.mode}"
    for change in changes:
        prefix = denied_prefix(change.path, fix["deny_paths"])
        if prefix is not None:
            return f"refused {change.path}: it is under the denied path {prefix}"
    for change in changes:
        emptied = change.action == "write" and not change.data and change.path in head_tree
        if (change.action == "delete" or emptied) and is_test(change.path):
            return f"refused {change.path}: it deletes or empties a test file"
    if len(changes) > fix["max_files"]:
        return f"refused: {len(changes)} files changed; the lane allows at most {fix['max_files']}"
    written = sum(len(change.data) for change in changes if change.action == "write")
    if written > fix["max_bytes"]:
        return f"refused: {written} bytes of new content; the lane allows at most {fix['max_bytes']}"
    for change in changes:
        if change.action == "write" and not utf8(change.data):
            return f"refused {change.path}: its new content is not UTF-8 text"
    return None


def accept(changes: list[Change], lane: dict, head_tree: dict[str, tuple[str, str]]) -> AcceptedPatch:
    """The change set as an :class:`AcceptedPatch`, or :class:`PatchRefused` with the
    guard's message. The patch keeps its own copy of the changes."""
    refusal = patch_refusal(changes, lane, head_tree)
    if refusal is not None:
        raise PatchRefused(refusal)
    return AcceptedPatch._accepted(tuple(changes))


def read_bounded(path: Path) -> tuple[bytes, str]:
    """A regular file's first ``MAX_READ`` bytes and the git blob id of all of it."""
    digest = hashlib.sha1()
    data = bytearray()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        digest.update(b"blob %d\0" % os.fstat(handle.fileno()).st_size)
        while chunk := handle.read(65536):
            digest.update(chunk)
            data += chunk[: MAX_READ - len(data)]
    return bytes(data), digest.hexdigest()


def found_entry(path: Path) -> tuple[str, bytes, str] | None:
    """``(mode, data, blob id)`` of one entry of the work directory, without following a
    link; ``None`` for a directory. Anything that is not a file or link is reported with
    no mode, never opened."""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        target = os.fsencode(os.readlink(path))
        return "120000", target, blob_id(target)
    if stat.S_ISDIR(info.st_mode):
        return None
    if not stat.S_ISREG(info.st_mode):
        return "", b"", ""
    data, blob = read_bounded(path)
    return ("100755" if info.st_mode & stat.S_IXUSR else "100644"), data, blob


def collect_changes(work: Path, manifest: dict[str, tuple[str, str]]) -> list[Change]:
    """What the agent changed in ``work`` against ``manifest`` (the head tree it was given,
    path → ``(mode, blob id)``), sorted by path. Computed by walking the directory: git is
    never run and the checkout's own ``.git`` is never read. Links are reported as links
    (mode ``120000``, the target as content), never followed. A submodule of the head is not
    reported as deleted."""
    found: dict[str, tuple[str, bytes, str]] = {}
    pending = [work]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                if directory == work and entry.name == ".git":
                    continue
                relative = path.relative_to(work).as_posix()
                seen = found_entry(path)
                if seen is None:
                    pending.append(path)
                else:
                    found[relative] = seen
    changes = [
        Change(path, "write", mode, data)
        for path, (mode, data, blob) in found.items()
        if manifest.get(path) != (mode, blob)
    ]
    changes += [
        Change(path, "delete", mode)
        for path, (mode, _) in manifest.items()
        if path not in found and mode != "160000"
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


async def git(*args: str, token: str = "") -> tuple[int, bytes]:
    """Run the worker's own git; its exit code and output. Never used in a directory the
    agent has had."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        env=git_env(token),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), GIT_SECONDS)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return proc.returncode or 0, output


def tree_entries(listing: bytes) -> dict[str, tuple[str, str]]:
    """``git ls-tree -r -z`` output as path → ``(mode, object id)``."""
    tree = {}
    for record in filter(None, listing.split(b"\0")):
        meta, path = record.split(b"\t", 1)
        mode, _kind, sha = meta.decode().split(" ")
        tree[os.fsdecode(path)] = (mode, sha)
    return tree


async def prepare_workspace(work: Path, *, url: str, head: str, token: str) -> dict[str, tuple[str, str]]:
    """Check ``head`` out into the new directory ``work`` for the agent, and return the tree
    it is given (path → ``(mode, blob id)``). The commit is fetched by its id with the token
    in git's environment only; the checkout has no remote, no ``FETCH_HEAD`` and neither the
    token nor the address anywhere. Agent instruction files are removed and are not part of
    the returned tree, so they do not count as deleted."""
    if work.exists() or work.is_symlink():
        raise RuntimeError(f"the fix workspace {work} already exists")
    work.mkdir(parents=True)
    code, _ = await git("init", "-q", "--template=", str(work))
    if not code:
        code, _ = await git("-C", str(work), "fetch", "-q", "--no-tags", "--depth=1", url, head, token=token)
    if not code:
        code, _ = await git("-C", str(work), "checkout", "-q", "--detach", head)
    if code:
        raise RuntimeError(f"fetching {head[:7]} for the fix failed")
    (work / ".git" / "FETCH_HEAD").unlink(missing_ok=True)
    removed = await asyncio.to_thread(remove_agent_configuration, work)
    code, listing = await git("-C", str(work), "ls-tree", "-r", "-z", "--full-tree", "HEAD")
    if code:
        raise RuntimeError(f"listing {head[:7]} for the fix failed")
    return {
        path: entry
        for path, entry in tree_entries(listing).items()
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
    github, repo: str, number: int, patch: AcceptedPatch, *, head: str, staging: str, message: str
) -> str:
    """Push ``patch`` as one commit whose only parent is ``head`` onto the pull request's own
    head branch, and return the commit. The pull request is read first: closed, a draft, on
    another base, at another head or with its head in another repository raises
    :class:`HeadMoved` before anything is written. The branch moves only as a fast forward;
    GitHub's refusal (HTTP 422 or 409) raises :class:`HeadMoved` and leaves the new commit
    unreferenced. Any other GitHub error propagates unchanged."""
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
    tree = await write_tree(github, repo, patch, head)
    commit = await github.create_commit(repo, message, tree, [head])
    try:
        await github.update_ref(repo, branch, commit)
    except GitHubError as exc:
        if exc.status in (409, 422):
            raise HeadMoved(
                f"GitHub refused to move {branch} as not a fast forward (HTTP {exc.status}); "
                "nothing was overwritten"
            ) from None
        raise
    await github.branch_tip(repo, branch)
    return commit


# Agent text that would act on GitHub in a commit message or a pull request body:
# a mention, an issue or pull request reference, a link (closing keywords take one too).
REFERENCES = [
    (re.compile(r"@(?=[A-Za-z0-9])"), "[@]"),
    (re.compile(r"#(?=[0-9])"), "[#]"),
    (re.compile(r"\b(GH)-(?=[0-9])", re.IGNORECASE), r"\1[-]"),
    (re.compile(r"://"), "[:]//"),
]


def neutral(text: str) -> str:
    """Agent text that mentions nobody and references or closes nothing on GitHub: each
    such marker is bracketed (``[@]name``, ``[#]12``, ``GH[-]12``, ``https[:]//``)."""
    for pattern, replacement in REFERENCES:
        text = pattern.sub(replacement, text)
    return text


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
