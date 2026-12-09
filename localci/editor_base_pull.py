"""The base-config pull request's steps (spec §3.2).

The dashboard route in :mod:`localci.editor_api` owns the add-on gate, the session, the
body shape, the rate limit and the audit row. This module owns everything after that:

- :func:`validate_text` — the five content refusals of spec §3.2 step 2 that need no
  network;
- :func:`config_diff` — my-ci's own unified diff, the only one it shows or publishes;
- :func:`pull_body` — the escaped summary, the fenced diff and the fixed sentence;
- :func:`open_base_pull` — steps 1–5 in the order of D2: tip and staleness, current file
  and no-change, the diff (then stop for a dry run), one blob, one tree, one commit, one
  branch and one pull request.

Only the four Git Data writes and ``open_pull`` are reached; a ref update, a force
update, a merge and a branch deletion are never called from here. Every refusal is a
:class:`BasePullRefused`, which the route turns into its ``{"detail", "code"}`` answer.
"""

from __future__ import annotations

import difflib
import logging

import httpx
import yaml

from localci.github import GitHub, GitHubError
from localci.log_context import log_context

logger = logging.getLogger(__name__)

# D1: nothing in a request can name a path, a branch, a base or a title.
BASE_PATH = ".mergecraft/config.yaml"
BRANCH_PREFIX = "my-ci/reviewers-"
TITLE = "Update the mergeCraft review pipeline"
MADE_IN = "This change was made in my-ci's mergeCraft tab."

MAX_BYTES = 512 * 1024
MAX_SUMMARY_LINES = 50
MAX_SUMMARY_LINE = 200
DIFF_LIMIT = 60_000
BODY_LIMIT = 65_536

TOO_LARGE = f"The base configuration is larger than {MAX_BYTES // 1024} KiB"
NOT_UTF8 = "The base configuration is not valid UTF-8"
NOT_A_MAPPING = "The base configuration is not a YAML mapping"
NO_CHANGE = "The base configuration has not changed"
STALE = "The base branch moved since the configuration was loaded"
READ_ONLY = "Only a repository my-ci runs can open a pull request"
NOT_UTF8_CURRENT_NOTE = "The current base configuration is not valid UTF-8; the diff is from an empty file."
CUT_NOTE = "\n... the diff is longer than 60,000 characters and was cut.\n"
BODY_CUT_NOTE = (
    "\n... the diff was cut further to keep the pull request under GitHub's 65,536-character limit.\n"
)


class BasePullRefused(Exception):
    """One refusal of the steps: the status, the spec's code and the sentence."""

    def __init__(self, status: int, code: str, detail: str, *, extra: dict | None = None):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        self.extra = extra or {}


def validate_text(text: str) -> bytes:
    """The UTF-8 bytes of a base text, or one of the network-free refusals (D4)."""
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        raise BasePullRefused(422, "not-utf8", NOT_UTF8) from None
    if len(data) > MAX_BYTES:
        raise BasePullRefused(422, "too-large", TOO_LARGE)
    try:
        parsed = yaml.safe_load(text)
    except (yaml.YAMLError, RecursionError):
        raise BasePullRefused(422, "not-a-mapping", NOT_A_MAPPING) from None
    if not isinstance(parsed, dict):
        raise BasePullRefused(422, "not-a-mapping", NOT_A_MAPPING)
    return data


def config_diff(old: str | None, new: str) -> str:
    """The unified diff from ``old`` (``None`` is the empty file) to ``new`` (D9)."""
    old_text = "" if old is None else old
    return "".join(
        difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new.splitlines(keepends=True),
            f"a/{BASE_PATH}",
            f"b/{BASE_PATH}",
        )
    )


def _longest_backtick_run(text: str) -> int:
    longest = run = 0
    for char in text:
        if char == "`":
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    return longest


# GitHub reads an unescaped @ as a mention, # as an issue reference and the Markdown
# metacharacters as markup. A backslash is GitHub's own escape for every one of them;
# a newline would start a second list item, so it becomes a space.
_ESCAPED = set("\\`*_{}[]()<>#+-.!|>~@&")


def _escape_summary(line: str) -> str:
    line = line.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ")
    return "".join(f"\\{char}" if char in _ESCAPED else char for char in line)


def _cut(text: str, limit: int, note: str) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - len(note))] + note


def pull_body(summary: list[str], diff: str) -> str:
    """The pull-request body: escaped summary list, fenced diff, fixed sentence (D9)."""
    listed = "\n".join(f"- {_escape_summary(line)}" for line in summary[:MAX_SUMMARY_LINES])
    head = f"{listed}\n\n{MADE_IN}\n\n" if listed else f"{MADE_IN}\n\n"
    cut = _cut(diff, DIFF_LIMIT, CUT_NOTE)
    # The fence depends on the text that is actually published, and the published text
    # depends on the fence: shrink until both fit. A pathological backtick run is cut
    # away rather than allowed to push the body over GitHub's limit.
    for _ in range(6):
        fence = "`" * max(3, _longest_backtick_run(cut) + 1)
        budget = BODY_LIMIT - 1 - len(head) - 2 * len(fence) - 6
        if len(cut) <= budget:
            break
        smaller = _cut(cut, budget, BODY_CUT_NOTE)
        if len(smaller) >= len(cut):
            break
        cut = smaller
    else:
        cut = BODY_CUT_NOTE.strip()
    fence = "`" * max(3, _longest_backtick_run(cut) + 1)
    body = f"{head}{fence}diff\n{cut}\n{fence}"
    if len(body) >= BODY_LIMIT:  # pragma: no cover - the loop leaves room unless head changed
        cut = BODY_CUT_NOTE.strip()
        body = f"{head}```diff\n{cut}\n```"
    return body


def _github_refused(exc: GitHubError, branch: str | None = None) -> BasePullRefused:
    detail = {
        403: "GitHub refused: the worker's GitHub login may not write to this repository",
        404: "GitHub could not find this repository, or the login cannot access it",
        422: "GitHub rejected the request",
    }.get(exc.status, f"GitHub refused the request (HTTP {exc.status})")
    if branch is not None:
        detail += f" The branch {branch} was kept in place."
    return BasePullRefused(exc.status, "github-refused", detail)


def _unavailable(exc: Exception, branch: str | None = None) -> BasePullRefused:
    detail = "GitHub did not answer; check the repository before trying again"
    if branch is not None:
        detail = f"GitHub did not answer; the branch {branch} was kept in place."
    logger.warning(
        "The base-config pull request could not reach GitHub: %s: %s",
        type(exc).__name__,
        exc,
        extra=log_context("editor-api"),
    )
    return BasePullRefused(502, "github-unavailable", detail)


def _pull_answer(pull: dict) -> dict:
    url = pull.get("html_url") if isinstance(pull, dict) else None
    number = pull.get("number") if isinstance(pull, dict) else None
    if not isinstance(url, str) or not isinstance(number, int):
        raise BasePullRefused(502, "github-unavailable", "GitHub did not confirm the pull request")
    return {"url": url, "number": number}


async def open_base_pull(
    github: GitHub,
    repo: str,
    branch: str,
    base_commit: str,
    text: str,
    summary: list[str],
    *,
    dry_run: bool,
    data: bytes | None = None,
) -> dict:
    """Run spec §3.2 steps 1–5 and answer the dry-run diff or the pull request.

    ``github`` is the dashboard's ``controller.github``. The route has already checked
    the add-on, the session, the repository mode and the body shape; the rate limit is
    the route's because it is process state, not a step. ``data`` is the route's already
    validated UTF-8 bytes, so a request parses and encodes its text once.
    """
    if data is None:
        data = validate_text(text)

    try:
        tip = await github.branch_tip(repo, branch)
    except GitHubError as exc:
        raise _github_refused(exc) from None
    except (httpx.HTTPError, OSError, RuntimeError) as exc:
        raise _unavailable(exc) from None
    if tip != base_commit:
        raise BasePullRefused(409, "stale", STALE, extra={"branch": branch, "commit": tip})

    unreadable = False
    try:
        old = await github.content(repo, BASE_PATH, ref=tip)
    except GitHubError as exc:
        if exc.status != 404:
            raise _github_refused(exc) from None
        old = None
    except UnicodeDecodeError:
        old = None
        unreadable = True
    except (httpx.HTTPError, OSError, RuntimeError) as exc:
        raise _unavailable(exc) from None

    if old is not None and old.encode("utf-8") == data:
        raise BasePullRefused(422, "no-change", NO_CHANGE)
    diff = config_diff(old, text)
    if unreadable:
        diff = f"{NOT_UTF8_CURRENT_NOTE}\n{diff}"
    if dry_run:
        return {"diff": diff, "branch": branch}

    branch_name: str | None = None
    branch_kept: str | None = None
    try:
        blob = await github.create_blob(repo, data)
        base_tree = await github.tree_of(repo, tip)
        tree = await github.create_tree(
            repo,
            base_tree,
            [{"path": BASE_PATH, "mode": "100644", "type": "blob", "sha": blob}],
        )
        commit = await github.create_commit(repo, TITLE, tree, [tip])
        branch_name = f"{BRANCH_PREFIX}{commit[:8]}"
        try:
            await github.create_branch(repo, branch_name, commit)
        except GitHubError as exc:
            if exc.status != 422:
                raise
            try:
                existing = await github.branch_tip(repo, branch_name)
            except GitHubError:
                raise exc from None
            if existing != commit:
                raise exc
        branch_kept = branch_name
        existing_pull = await github.open_pull_for_head(repo, branch_name)
        if existing_pull is not None:
            return _pull_answer(existing_pull)
        opened = await github.open_pull(
            repo,
            head=branch_name,
            base=branch,
            title=TITLE,
            body=pull_body(summary, diff),
        )
        return _pull_answer(opened)
    except GitHubError as exc:
        raise _github_refused(exc, branch_kept) from None
    except (httpx.HTTPError, OSError, RuntimeError) as exc:
        raise _unavailable(exc, branch_kept) from None
