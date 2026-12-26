"""Merge labelled pull requests once GitHub and my-ci both say they are ready.

Off by default and switched on per repository in the dashboard. The execution worker
runs :meth:`AutoMerger.loop`, so exactly one process merges. Every interval it reads each
enabled repository's open PRs and merges one only when :func:`merge_refusal` (and, with an
allowed path prefix, :func:`path_refusal`) finds no reason not to. The merge is pinned to
the head commit the gate saw, and a PR counts as merged only when GitHub reads it back as
merged: a merge queue may accept the request and merge later, or never.

This job only merges. It never approves, closes, comments on or reruns anything.
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Collection
from typing import Literal, NamedTuple

import httpx
from pydantic import BaseModel, Field, field_validator

from localci.github import CHECK_NAME, GitHub, GitHubError, github_session
from localci.log_context import log_context
from localci.patch_approval import approval_refusal

log = logging.getLogger(__name__)

DEFAULT_LABEL = "execution-files"
DEFAULT_INTERVAL = 60
PASSING = {"SUCCESS", "SKIPPED", "NEUTRAL"}
ADMIN_WARNING = (
    "GitHub reports ADMIN access, which may bypass branch protections. "
    "Use the Write role or disable administrator bypass in repository rules."
)
WRITE_PERMISSIONS = {"ADMIN", "MAINTAIN", "WRITE"}
# The repository field that says whether GitHub allows each merge method.
MERGE_ALLOWED = {
    "merge": "mergeCommitAllowed",
    "squash": "squashMergeAllowed",
    "rebase": "rebaseMergeAllowed",
}
# How strict a mergeCraft failure threshold is: a review that passed a stricter threshold
# also passes a looser one, never the other way round.
THRESHOLD_STRICTNESS = {"major": 0, "minor": 1, "trivial": 2}
MISSING_PERMISSION = (
    "the GitHub login my-ci uses cannot merge pull requests in {repo}. Merging needs write "
    "access to the repository: Contents: Read and write for a fine-grained token, or the repo "
    "scope for a classic token (gh auth login grants it). Grant it to that login on the worker "
    "host; my-ci does not add credentials."
)


class AutoMergeConfig(BaseModel):
    """Per-repository auto-merge options, saved with the repository's settings."""

    enabled: bool = False
    # GitHub labels are at most 50 characters.
    label: str = Field(default=DEFAULT_LABEL, min_length=1, max_length=50)
    # Every changed file (and a renamed file's old path) must sit under it; empty: any path.
    path_prefix: str = Field(default="", max_length=200)
    method: Literal["merge", "squash", "rebase"] = "merge"
    delete_branch: bool = True

    @field_validator("label")
    @classmethod
    def label_text(cls, value):
        value = value.strip()
        if not value or any(ord(c) < 32 for c in value):
            raise ValueError("Enter the label as it appears on GitHub")
        return value

    @field_validator("path_prefix")
    @classmethod
    def prefix(cls, value):
        return normalize_prefix(value)


def normalize_prefix(value: str) -> str:
    """``execution_files``, ``./execution_files`` and ``/execution_files/`` all mean the
    directory ``execution_files/``: a prefix always ends at a path separator, so it never
    also admits ``execution_files_other/``."""
    value = value.strip()
    if any(ord(c) < 32 for c in value) or "\\" in value:
        raise ValueError("Use a repository path with forward slashes, such as execution_files/")
    while value.startswith("./"):
        value = value[2:]
    value = value.lstrip("/")
    if not value:
        return ""
    if any(part in ("", ".", "..") for part in value.rstrip("/").split("/")):
        raise ValueError("Use a plain repository directory, such as execution_files/")
    return value if value.endswith("/") else value + "/"


def repo_auto_merge(config: dict) -> dict:
    """The saved auto-merge options of a repository, with defaults for anything unset."""
    try:
        return AutoMergeConfig(**(config.get("auto_merge") or {})).model_dump()
    except ValueError:
        return AutoMergeConfig().model_dump()  # Unreadable options: off.


def check_outcomes(pr: dict) -> tuple[list[tuple[str, str]], bool]:
    """Each check and status on the PR's last commit as (name, outcome), and whether
    GitHub listed them all. A check that has not finished, or has no conclusion or state,
    is ``PENDING``."""
    commits = (pr.get("commits") or {}).get("nodes") or []
    commit = (commits[0] or {}).get("commit") or {} if commits else {}
    contexts = (commit.get("statusCheckRollup") or {}).get("contexts") or {}
    nodes = [node for node in contexts.get("nodes") or [] if node]
    outcomes = []
    for node in nodes:
        if node.get("__typename") == "CheckRun":
            name = node.get("name") or ""
            outcome = (
                (node.get("conclusion") or "PENDING") if node.get("status") == "COMPLETED" else "PENDING"
            )
        else:
            name, outcome = node.get("context") or "", node.get("state") or "PENDING"
        outcomes.append((name, str(outcome).upper()))
    return outcomes, (contexts.get("totalCount") or 0) <= len(nodes)


def local_refusal(run: dict | None, *, head: str, base: str, review: bool, threshold: str) -> str | None:
    """Why my-ci's own result does not allow the merge: its latest run of this PR must be
    of exactly this head and base, have passed, and, when my-ci reviews the repository,
    include a mergeCraft review that passed at least the repository's current threshold."""
    if not run:
        return "my-ci has not run this pull request yet"
    if (run["head"], run["base"]) != (head, base):
        return f"my-ci has not finished a run of head {head[:7]} on base {base[:7]} yet"
    if run["state"] != "success":
        return f"my-ci's run of this revision is {run['state']}"
    if not review:
        return None
    steps = json.loads(run["steps"]) if isinstance(run["steps"], str) else run["steps"]
    step = next((s for s in steps if s.get("name") == "mergeCraft"), None)
    if not step:
        return "my-ci's run of this revision has no mergeCraft review"
    if step.get("state") == "skipped" and step.get("skipped_by_policy"):
        # The trusted base's review.skipWhenOnly policy: no review exists to fail the threshold.
        return None
    if step.get("state") != "success":
        return f"mergeCraft review is {step.get('state')}"
    used = step.get("review_failure_threshold") or "major"
    if THRESHOLD_STRICTNESS.get(used, -1) < THRESHOLD_STRICTNESS.get(threshold, 0):
        return f"mergeCraft review ran with the {used} threshold; the repository now fails at {threshold}"
    return None


def merge_refusal(
    pr: dict,
    *,
    repo: str,
    config: dict,
    repository: dict,
    local: str | None = None,
    require_my_ci: bool = False,
) -> str | None:
    """Why the loop must not merge this open PR, or None when it may (paths aside: see
    :func:`path_refusal`). ``local`` is :func:`local_refusal`'s answer for a repository
    that runs checks on this worker; ``require_my_ci`` then also asks for the published
    ``my-ci`` result on the head."""
    default = ((repository.get("defaultBranchRef") or {}).get("name")) or ""
    refusal = origin_refusal(pr, repo=repo)
    if refusal:
        return refusal
    if not default or pr.get("baseRefName") != default:
        return (
            f"targets {pr.get('baseRefName') or 'an unknown branch'}, not the default branch {default or '?'}"
        )
    labels = {(label or {}).get("name") for label in (pr.get("labels") or {}).get("nodes") or []}
    if config["label"] not in labels:
        return f"no {config['label']} label"
    return head_refusal(
        pr,
        repo=repo,
        repository=repository,
        method=config["method"],
        local=local,
        require_my_ci=require_my_ci,
    )


def origin_refusal(pr: dict, *, repo: str) -> str | None:
    """Why the PR is not one either loop acts on: a draft, or a head outside the repository."""
    head_repo = ((pr.get("headRepository") or {}).get("nameWithOwner")) or ""
    if pr.get("isDraft"):
        return "draft"
    if pr.get("isCrossRepository") is not False or head_repo.casefold() != repo.casefold():
        return "not a same-repository pull request"
    return None


def head_refusal(
    pr: dict,
    *,
    repo: str,
    repository: dict,
    method: str,
    ignore: frozenset[str] = frozenset(),
    local: str | None = None,
    require_my_ci: bool = False,
) -> str | None:
    """Why the PR's head may not be merged with ``method``, wherever it points: the part
    of the gate auto-merge and the lanes share. Checks named in ``ignore`` are not
    required, but still count towards the complete list, and a ``my-ci`` result is still
    required on the head with ``require_my_ci`` even when ``my-ci`` is ignored."""
    refusal = origin_refusal(pr, repo=repo)
    if refusal:
        return refusal
    if not repository.get(MERGE_ALLOWED[method]):
        return f"the repository does not allow {method} merges"
    head = pr.get("headRefOid") or ""
    commits = (pr.get("commits") or {}).get("nodes") or []
    checked = ((commits[0] or {}).get("commit") or {}).get("oid") if commits else None
    if not re.fullmatch(r"[0-9a-f]{40}", head) or checked != head:
        return "no head commit"
    outcomes, complete = check_outcomes(pr)
    if not complete:
        return "more than 100 checks on the head; cannot confirm them all"
    if require_my_ci and CHECK_NAME not in {name for name, _ in outcomes}:
        return f"no {CHECK_NAME} result on head {head[:7]} yet"
    outcomes = [(name, outcome) for name, outcome in outcomes if name not in ignore]
    if not any(outcome == "SUCCESS" for _, outcome in outcomes):
        return "no check has passed yet"
    waiting = sorted(
        {f"{name or '?'} {outcome.lower()}" for name, outcome in outcomes if outcome not in PASSING}
    )
    if waiting:
        return "checks pending or failing: " + ", ".join(waiting)
    if local:
        return local
    mergeable = pr.get("mergeable") or "UNKNOWN"
    if mergeable == "UNKNOWN":
        return "GitHub has not worked out whether it can merge yet (UNKNOWN); retrying next interval"
    if mergeable != "MERGEABLE":
        return f"GitHub reports it {mergeable}"
    status = pr.get("mergeStateStatus")
    if status not in ("CLEAN", "HAS_HOOKS"):
        return f"GitHub merge state is {status or 'unknown'}; waiting for CLEAN or HAS_HOOKS"
    # GitHub returns null when no review is required. An absent field proves nothing.
    if "reviewDecision" not in pr:
        return "GitHub omitted the review decision"
    if pr["reviewDecision"] not in (None, "APPROVED"):
        return f"GitHub review decision is {pr['reviewDecision']}; waiting for approval"
    return None


def path_refusal(files: list[dict], prefix: str) -> str | None:
    """Why the changed files rule the merge out: one of them, or a renamed file's old
    path, is outside ``prefix``."""
    if not prefix:
        return None
    if not files:
        return "GitHub listed no changed files"
    for entry in files:
        for path in (entry.get("filename"), entry.get("previous_filename")):
            if path is not None and not (isinstance(path, str) and path.startswith(prefix)):
                return f"changes {path}, outside {prefix}"
    return None


def merge_error(exc: GitHubError, repo: str) -> str:
    if exc.status == 403 and exc.retry_after is not None:
        return "GitHub rate limited the merge. Checking again after the cooldown."
    return {
        403: f"GitHub refused the merge (HTTP 403): {MISSING_PERMISSION.format(repo=repo)}",
        404: f"GitHub could not find the pull request (HTTP 404); {MISSING_PERMISSION.format(repo=repo)}",
        405: "GitHub refused the merge (HTTP 405): branch protection, required reviews or checks, "
        "or the merge method do not allow it",
        409: "the head changed before the merge (HTTP 409); checking the new head next interval",
        422: "GitHub rejected the merge request (HTTP 422)",
    }.get(exc.status, f"GitHub returned HTTP {exc.status} for the merge")


class AutoMerger:
    def __init__(
        self,
        store,
        github,
        *,
        on_merged: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.store, self.github = store, github
        self.on_merged = on_merged
        self.clock, self.sleep = clock, sleep
        self.last_started: float | None = None
        # The last decision logged per PR, so an unchanged refusal is logged once.
        self.logged: dict[tuple[str, int], tuple[str, str]] = {}

    async def loop(self):
        while True:
            try:
                await self.tick()
            except Exception:
                log.warning("Auto-merge pass failed", exc_info=True, extra=log_context("auto-merge"))
            # Short, so a changed interval or newly enabled repository applies quickly.
            await self.sleep(1)

    async def tick(self) -> bool:
        """Run a pass when the configured interval has elapsed since the last one began."""
        interval = (await asyncio.to_thread(self.store.auto_merge_settings))["interval_seconds"]
        now = self.clock()
        if self.last_started is not None and now - self.last_started < interval:
            return False
        self.last_started = now
        await self.run_once()
        return True

    async def run_once(self):
        async with github_session(self.github):
            await self._run_once()

    async def _run_once(self):
        for repo in await asyncio.to_thread(self.store.watched_repos):
            config = repo_auto_merge(json.loads(repo["config"]))
            if not config["enabled"]:
                continue
            try:
                result = await self.repository(repo, config)
            except Exception as exc:
                log.warning(
                    "Auto-merge could not check %s",
                    repo["name"],
                    exc_info=True,
                    extra=log_context("auto-merge", repo=repo["name"]),
                )
                detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
                result = {
                    "decisions": [],
                    "unlabelled": 0,
                    "error": f"Could not check pull requests: {detail}",
                }
            await asyncio.to_thread(
                self.store.record_auto_merge_result, repo["name"], {**result, "checked": time.time()}
            )

    async def repository(self, repo: dict, config: dict) -> dict:
        name = repo["name"]
        repository, prs = await self.github.auto_merge_candidates(name)
        permission = repository.get("viewerPermission") or "NONE"
        if permission == "ADMIN":
            self.log_once(name, 0, "", ADMIN_WARNING, warning=True)
        if permission not in WRITE_PERMISSIONS:
            message = (
                f"not merged: {MISSING_PERMISSION.format(repo=name)} GitHub reports {permission} access."
            )
            self.log_once(name, 0, "", message, warning=True)
            return {"decisions": [], "unlabelled": 0, "error": message, "permission": message}
        bases = {pr.get("baseRefName") for pr in prs}
        repo_config = json.loads(repo["config"])
        decisions, unlabelled, merged = [], 0, None
        for pr in prs:
            labels = {(label or {}).get("name") for label in (pr.get("labels") or {}).get("nodes") or []}
            if config["label"] not in labels:
                unlabelled += 1
                continue
            if merged is not None:
                # The default branch just moved: what GitHub and my-ci said about the other
                # PRs was worked out against the old tip. Read them again next interval.
                decision = {
                    "pr": pr["number"],
                    "title": pr.get("title") or "",
                    "head": pr.get("headRefOid") or "",
                }
                decisions.append(
                    self.refuse(
                        name,
                        {**decision, "merged": False},
                        f"#{merged} merged first; checking again next interval",
                    )
                )
                continue
            decision = await self.pull_request(name, pr, config, repository, repo, repo_config, bases)
            decisions.append(decision)
            if decision.get("requested"):
                merged = pr["number"]
        result = {"decisions": decisions, "unlabelled": unlabelled, "error": ""}
        missing = next((d["reason"] for d in decisions if d.get("permission")), "")
        if missing:
            result["permission"] = missing
        return result

    async def pull_request(self, name, pr, config, repository, repo, repo_config, bases) -> dict:
        number, head = pr["number"], pr.get("headRefOid") or ""
        decision = {"pr": number, "title": pr.get("title") or "", "head": head, "merged": False}
        local = None
        if repo["enabled"]:
            base = (((repository.get("defaultBranchRef") or {}).get("target") or {}).get("oid")) or ""
            rows = await asyncio.to_thread(
                self.store.rows,
                "SELECT head,base,state,steps FROM runs WHERE repo=? AND pr=? ORDER BY created DESC,rowid DESC LIMIT 1",
                (name, number),
            )
            local = local_refusal(
                rows[0] if rows else None,
                head=head,
                base=base,
                review=bool(repo_config.get("review")),
                threshold=repo_config.get("review_failure_threshold") or "major",
            )
        refusal = merge_refusal(
            pr,
            repo=name,
            config=config,
            repository=repository,
            local=local,
            require_my_ci=bool(repo["enabled"]),
        )
        if not refusal and config["path_prefix"]:
            files = await self.github.pages(f"repos/{name}/pulls/{number}/files", max_pages=30)
            refusal = path_refusal(files, config["path_prefix"])
        if not refusal:
            refusal = await approval_refusal(self.store, self.github, name, pr)
        if refusal:
            return self.refuse(name, decision, refusal)
        try:
            await self.github.merge(name, number, head, config["method"])
        except GitHubError as exc:
            if exc.status in (403, 404) and exc.retry_after is None:
                decision["permission"] = True
            return self.refuse(name, decision, merge_error(exc, name), warning=True)
        except (RuntimeError, httpx.HTTPError, OSError) as exc:
            # The outcome is unknown: GitHub's own state below decides.
            log.warning(
                "Auto-merge request for %s #%s got no answer (%s)",
                name,
                number,
                type(exc).__name__,
                extra=log_context("auto-merge", repo=name, pr=number),
            )
        decision["requested"] = True
        # A merge queue accepts the request without merging; only GitHub's state counts.
        after = await self.github.request("GET", f"repos/{name}/pulls/{number}")
        state = "MERGED" if after.get("merged") else str(after.get("state") or "unknown").upper()
        if state != "MERGED":
            return self.refuse(name, decision, f"merge requested; GitHub says {state}")
        decision.update(merged=True, reason="merged", merge=after.get("merge_commit_sha") or "")
        log.info(
            "Auto-merged %s #%s at head %s",
            name,
            number,
            head[:12],
            extra=log_context("merge", repo=name, pr=number, merge=decision["merge"]),
        )
        self.logged[(name, number)] = (head, "merged")
        await asyncio.to_thread(
            self.store.execute, "DELETE FROM prs WHERE repo=? AND number=?", (name, number)
        )
        await asyncio.to_thread(self.store.record_dashboard_pr_status, name, number, True)
        if config["delete_branch"]:
            decision["branch"] = await self.delete_branch(name, pr, repository, bases)
        if self.on_merged:
            self.on_merged()
        return decision

    async def delete_branch(self, name: str, pr: dict, repository: dict, bases: set) -> str:
        return await delete_merged_branch(self.github, name, pr, repository, bases)

    def refuse(self, name: str, decision: dict, reason: str, *, warning: bool = False) -> dict:
        decision["reason"] = f"not merged: {reason}"
        self.log_once(name, decision["pr"], decision["head"], decision["reason"], warning=warning)
        return decision

    def log_once(self, name: str, number: int, head: str, message: str, *, warning: bool = False):
        if self.logged.get((name, number)) == (head, message):
            return
        self.logged[(name, number)] = (head, message)
        (log.warning if warning else log.info)(
            "Auto-merge %s%s %s",
            name,
            f" #{number}" if number else "",
            message,
            extra=log_context("auto-merge", repo=name, pr=number or None),
        )


class BranchDeletion(NamedTuple):
    """What became of a merged pull request's head branch: ``deleted`` (or already gone),
    ``kept`` by a rule, or ``failed`` because GitHub returned an error; and in words."""

    outcome: Literal["deleted", "kept", "failed"]
    message: str


async def delete_merged_branch(
    github: GitHub,
    repo: str,
    pr: dict,
    repository: dict,
    bases: set[str],
    *,
    protected: Collection[str] = frozenset(),
) -> str:
    """Delete a merged pull request's head branch, unless it is the default branch, one of
    ``protected`` (the lanes pass their staging and target branches), another open PR
    targets it (``bases``: the bases of the open PRs), or someone pushed to it after the
    merged head. Returns what happened, in words."""
    return (await delete_branch_outcome(github, repo, pr, repository, bases, protected=protected)).message


async def delete_branch_outcome(
    github: GitHub,
    repo: str,
    pr: dict,
    repository: dict,
    bases: set[str],
    *,
    protected: Collection[str] = frozenset(),
) -> BranchDeletion:
    """:func:`delete_merged_branch`, with the kind of outcome beside its words."""
    branch = pr.get("headRefName") or ""
    if not branch or branch == (repository.get("defaultBranchRef") or {}).get("name"):
        return BranchDeletion("kept", "branch kept: it is the default branch")
    if branch in protected:
        return BranchDeletion("kept", f"branch {branch} kept: it is a lane's staging or target branch")
    if branch in bases:
        return BranchDeletion("kept", f"branch {branch} kept: another open pull request targets it")
    try:
        tip = await github.branch_tip(repo, branch)
    except GitHubError as exc:
        if exc.status == 404:
            return BranchDeletion("deleted", f"branch {branch} already deleted")
        return BranchDeletion("failed", f"branch {branch} kept: GitHub returned HTTP {exc.status}")
    if tip != pr.get("headRefOid"):
        return BranchDeletion("kept", f"branch {branch} kept: it moved past the merged head")
    try:
        await github.delete_branch(repo, branch)
    except GitHubError as exc:
        if exc.status in (404, 422):
            return BranchDeletion("deleted", f"branch {branch} already deleted")
        return BranchDeletion("failed", f"branch {branch} kept: GitHub returned HTTP {exc.status}")
    return BranchDeletion("deleted", f"branch {branch} deleted")
