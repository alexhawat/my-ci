"""Run the lanes: route matching pull requests to each lane's staging branch, follow
their checks, and merge the green ones there.

The execution worker runs :meth:`LaneEngine.loop`, so exactly one process acts for a lane.
Every interval it reads the open pull requests of each repository that has an enabled,
unpaused lane, once, and runs the steps of a pass in order: ``route``, ``track``, ``act``,
``merge``, ``promote``. ``act`` diagnoses red pull requests, applies the remedies that
need no agent and starts a fix agent (``localci.lane_fix``) where one fits; ``promote``
(:mod:`localci.lane_promote`) opens, watches and finalises the promotion of the staging
branch.

A lane works on a repository my-ci only watches. It never queues a run, never lifts the
hold on bot-authored pull requests and never holds ``Controller.lock``. Every change it
asks GitHub for is read back, and only what GitHub reports afterwards is recorded.
"""

import asyncio
import dataclasses
import hashlib
import json
import logging
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

import httpx

from localci import failure_memory, lane_precedents
from localci.auto_merge import (
    ADMIN_WARNING,
    MERGE_ALLOWED,
    WRITE_PERMISSIONS,
    delete_merged_branch,
    local_refusal,
    merge_error,
)
from localci.github import GitHubError, github_session
from localci.lane_agent import RATES_V1, fix_model
from localci.lane_diagnose import (
    MAX_UPDATES,
    Diagnosis,
    attempted,
    classify,
    failing,
    failure_evidence,
    required,
    rerunnable,
    updates_since_push,
)
from localci.lane_fix import (
    Fixer,
    HeadMoved,
    Outcome,
    UnsafeBranch,
    commit_message,
    failure_text,
    fix_title,
    pull_changed,
    push_changes,
    push_staging_fix,
    redacted,
    staging_fix_body,
)
from localci.lane_promote import LanePromoter, promotion_refusal, promotion_state
from localci.lanes import (
    author_login,
    failing_checks,
    lane_branches,
    lane_for,
    lane_refusal,
    lane_state,
    matches,
    repo_lanes,
    unsafe_branch,
    unsafe_head,
)
from localci.log_context import log_context
from localci.patch_approval import approval_refusal, remember
from localci.runner import redact

log = logging.getLogger(__name__)

MISSING_PERMISSION = (
    "lanes do nothing: the GitHub login my-ci uses cannot write to {repo}. Lanes need write access to "
    "the repository: Contents and Pull requests: Read and write for a fine-grained token, or the repo "
    "scope for a classic token. Grant it to that login on the worker host; my-ci does not add "
    "credentials. GitHub reports {permission} access."
)
UNWATCHED = "my-ci neither runs nor watches {repo}; its lanes do nothing until it does"
# A retarget GitHub refused is sent again only for a new head, a changed lane, or after this.
RETRY_REFUSED_AFTER = 24 * 3600
# States a routed pull request never leaves.
FINISHED = {"merged", "released"}
# Why a routed pull request of a lane taken out of the rules was released.
LANE_REMOVED = "its lane was removed"
# A re-run or update open longer than this is not in flight: its worker stopped tending it.
# A fix attempt is in flight for as long as this engine runs it (``LaneEngine.in_flight``).
ATTEMPT_IN_FLIGHT_FOR = 3600
# What ``act`` adds to the reason of a red pull request it cannot help without an agent.
NO_FIX = "no automatic fix: fixing is off for this lane"
NO_FIXER = "no automatic fix: fixing is not active yet"
PENDING_NOTE = "diagnosis waits for pending checks and GitHub's mergeability"
# Why ``act`` starts no fix agent for a pull request it would fix: the lane's daily budget,
# missing model credentials, or a fix or queued runs already using the worker (spec §9.5).
DAILY = "the lane's fix budget of ${limit:.2f} for today (UTC) is spent; fixing resumes after midnight UTC"
NO_CREDENTIALS = "no model credentials are stored for this repository's review scope"
NO_MODEL = (
    "no model to fix with: name one in the repository's reviewer pipeline, or store "
    "OPENAI_API_KEY, ANTHROPIC_API_KEY or GEMINI_API_KEY in its review scope"
)
WAIT_FIX = "a fix waits: another fix is running on this worker"
WAIT_QUEUE = "a fix waits: runs are queued for execution"
STOPPED = "the worker stopped before the fix finished"
CRASHED = "the worker that ran it stopped before it finished"
WITHHELD = (
    "the attempt ended; its message is withheld because the stored credentials to redact it could not be read"
)
# An attempt that could not start (its head unfetchable, its evidence unreadable) is not
# tried again for the same head sooner than this.
START_RETRY_AFTER = 3600
# How long a fix waits for its precedents before it starts without them.
PRECEDENT_SECONDS = 2


def failure(exc: Exception) -> str:
    """A failed read in words, without GitHub's or the network's own text."""
    if isinstance(exc, GitHubError):
        return f"HTTP {exc.status}"
    return str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__


def behind_refusal(status: int) -> str:
    """The reason a sync pull request is red when GitHub refused its merge because its head
    is behind the staging branch (``GitHubError.behind``); ``promote`` rebuilds such a sync."""
    return f"GitHub refused the merge (HTTP {status}): the head branch is not up to date with the base branch"


def refused(exc: GitHubError) -> bool:
    """Whether GitHub refused the change itself (422, or 403/404 that is not a rate limit),
    so sending it again for the same pull request will not help. Server errors, rate
    limits (429, and 403 with a requested wait) and authentication failures are transient:
    as for publication (``Controller.publish``), they are tried again."""
    return exc.status == 422 or (exc.status in (403, 404) and exc.retry_after is None)


@dataclass
class Pass:
    """One repository's pass: the candidate read every step decides from, and what the
    steps found per lane."""

    repo: str
    repository: dict
    prs: list[dict]
    lanes: list[dict]
    # The repository's saved config, and whether my-ci runs it here (not only watches it).
    config: dict = field(default_factory=dict)
    runs_here: bool = False
    errors: dict[str, str] = field(default_factory=dict)
    decisions: dict[str, list[dict]] = field(default_factory=dict)
    # Remembered refused retargets of the pull requests still open, by number.
    refusals: dict[str, dict] = field(default_factory=dict)
    # Pull requests routed in this pass: their candidate read predates the retarget.
    routed: set[int] = field(default_factory=set)
    # Per lane, the pull requests ``track`` found green in this pass, in candidate order.
    green: dict[str, list[dict]] = field(default_factory=dict)
    base_fixes: set[int] = field(default_factory=set)
    # Merge requests sent whose outcome is not read yet, by number (see ``merge_pr``).
    merge_requests: dict[str, dict] = field(default_factory=dict)
    # Green promotion pull requests of lanes with ``promote.auto_merge``, with their lane.
    green_promotions: list[tuple[dict, dict]] = field(default_factory=list)
    # Green sync pull requests (spec §10.5), by number: merged with a merge commit.
    syncs: set[int] = field(default_factory=set)
    # Per lane, when it may open its next promotion (see ``lane_promote.next_promotion``).
    next_promotion: dict[str, float | None] = field(default_factory=dict)

    def default_branch(self) -> str:
        return (self.repository.get("defaultBranchRef") or {}).get("name") or ""

    def lane_branches(self) -> set[str]:
        """Every lane's staging and target branch: never a head a lane adopts or changes."""
        return lane_branches(self.lanes, self.default_branch())

    def head_refusal(self, pr: dict, kind: str = "routed") -> str:
        """Why a lane must leave the pull request's head branch alone (``lanes.unsafe_head``)."""
        return unsafe_head(
            pr, repo=self.repo, default=self.default_branch(), lanes=self.lane_branches(), kind=kind
        )

    def bases(self) -> set[str]:
        """The base branches of the open pull requests, for the branch-deletion rules."""
        return {pr.get("baseRefName") or "" for pr in self.prs}

    def active(self, lane: dict) -> bool:
        return lane["enabled"] and not lane["paused"]

    def refuse(self, lane: dict, number: int, reason: str) -> dict:
        decision = {"pr": number, "reason": reason}
        self.decisions.setdefault(lane["id"], []).append(decision)
        return decision


def utc_midnight(now: float | None = None) -> float:
    """The start of the current UTC day: when the lanes' daily fix budgets start again."""
    return (time.time() if now is None else now) // 86400 * 86400


class LaneEngine:
    def __init__(
        self,
        store,
        github,
        runner_factory,
        *,
        fixer: Fixer | None = None,
        on_merged: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        wall_clock: Callable[[], float] = time.time,
        failure_memory: bool = True,
    ):
        self.store, self.github = store, github
        # Whether the evidence of a fix also leaves a failure record.
        self.failure_memory = failure_memory
        # Every promotion time (stamp, interval, created, finished) comes from it.
        self.wall_clock = wall_clock
        # Unused: the fixer starts the fix containers.
        self.runner_factory = runner_factory
        # Runs fix agents; without one, red pull requests are only diagnosed.
        self.fixer = fixer
        # The fix attempts running in the background, by attempt id: at most one.
        self.fixes: dict[str, asyncio.Task] = {}
        self.write_lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
        # Called once per pull request GitHub reads back as merged.
        self.on_merged = on_merged
        self.clock, self.sleep = clock, sleep
        self.last_started: float | None = None
        # Attempts are run by this engine only: one left open from before it started
        # belongs to a worker that stopped, and is not in flight.
        self.started_at = time.time()
        # The last message logged per PR (0: the repository), so a repeat is logged once.
        self.logged: dict[tuple[str, int], str] = {}

    async def loop(self):
        try:
            while True:
                try:
                    await self.tick()
                except Exception:
                    log.warning("Lane pass failed", exc_info=True, extra=log_context("lanes"))
                # Short, so a changed interval or newly enabled lane applies quickly.
                await self.sleep(1)
        finally:
            # The worker is stopping: end the running fix, which records how it ended.
            for task in self.fixes.values():
                task.cancel()
            await self.drain()

    async def drain(self):
        """Wait for the fix attempts this engine started."""
        await asyncio.gather(*self.fixes.values(), return_exceptions=True)

    def writing(self) -> asyncio.Lock:
        """Held by a pass and by a fix while it writes to GitHub and records the result, so
        neither acts on what the other is changing."""
        loop = asyncio.get_running_loop()
        if self.write_lock is None or self.write_lock[0] is not loop:
            self.write_lock = (loop, asyncio.Lock())
        return self.write_lock[1]

    async def tick(self) -> bool:
        """Run a pass when the configured interval has elapsed since the last one began."""
        interval = (await asyncio.to_thread(self.store.lane_settings))["interval_seconds"]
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
        repos = await asyncio.to_thread(
            self.store.rows, "SELECT name,enabled,config FROM repos ORDER BY name"
        )
        watched = {repo["name"] for repo in await asyncio.to_thread(self.store.watched_repos)}
        for repo in repos:
            name = repo["name"]
            try:
                config = json.loads(repo["config"])
            except ValueError:
                continue  # Unreadable config: no lanes.
            lanes = repo_lanes(config)
            await self.release_removed(name, config, lanes)
            if not any(lane["enabled"] and not lane["paused"] for lane in lanes):
                continue
            if name in watched:
                for lane in lanes:
                    if lane["hourly_dependabot"] and lane["enabled"] and not lane["paused"]:
                        # Keep the lane in the routing order and protect its branches while
                        # it sleeps. This is a pass-local copy, never written to config.
                        if not await asyncio.to_thread(
                            self.store.claim_dependabot_hour, name, lane["id"], self.wall_clock()
                        ):
                            lane["paused"] = True
                if not any(lane["enabled"] and not lane["paused"] for lane in lanes):
                    continue
            if name not in watched:
                message = UNWATCHED.format(repo=name)
                self.log_once(name, 0, message)
                result = {"error": message, "permission": "", "lanes": {}}
            else:
                try:
                    result = await self.repository(
                        name, lanes, config=config, runs_here=bool(repo["enabled"])
                    )
                except Exception as exc:
                    log.warning(
                        "Lanes could not check %s",
                        name,
                        exc_info=True,
                        extra=log_context("lanes", repo=name),
                    )
                    detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
                    result = {
                        "error": f"Could not check pull requests: {detail}",
                        "permission": "",
                        "lanes": {},
                    }
            await asyncio.to_thread(self.store.record_lane_result, name, {**result, "checked": time.time()})

    async def release_removed(self, name: str, config: dict, lanes: list[dict]):
        """Release the routed pull requests of lanes no longer in the repository's rules,
        whether or not a lane is left to pass over it. Nothing is sent to GitHub: they stay
        on their staging branch. A lane list that cannot be read releases nothing."""
        value = config.get("lanes") if isinstance(config, dict) else None
        if not isinstance(value, list) or (value and not lanes):
            return
        ids = {lane["id"] for lane in lanes}
        for row in await asyncio.to_thread(self.store.lane_prs, name):
            if row["kind"] == "routed" and row["state"] not in FINISHED and row["lane"] not in ids:
                await self.release(name, row["number"], LANE_REMOVED)

    async def repository(self, name: str, lanes: list[dict], *, config: dict, runs_here: bool) -> dict:
        repository, prs = await self.github.lane_candidates(name)
        current = Pass(name, repository, prs, lanes, config=config, runs_here=runs_here)
        permission = repository.get("viewerPermission") or "NONE"
        if permission == "ADMIN":
            self.log_once(name, 0, ADMIN_WARNING, warning=True)
        if permission not in WRITE_PERMISSIONS:
            message = MISSING_PERMISSION.format(repo=name, permission=permission)
            self.log_once(name, 0, message, warning=True)
            return {"error": message, "permission": message, "lanes": await self.summary(current)}
        async with self.writing():
            for step in (self.route, self.track, self.act, self.merge, self.promote):
                await step(current)
        return {"error": "", "permission": "", "lanes": await self.summary(current)}

    async def summary(self, current: Pass) -> dict:
        rows = await asyncio.to_thread(self.store.lane_prs, current.repo)
        # A paused lane reports why it was paused, on every pass until it is resumed.
        pauses = await asyncio.to_thread(self.store.lane_pause_reasons, current.repo)
        return {
            lane["id"]: {
                "error": (lane["paused"] and (pauses.get(lane["id"]) or {}).get("reason"))
                or current.errors.get(lane["id"], ""),
                "counts": dict(Counter(row["state"] for row in rows if row["lane"] == lane["id"])),
                "decisions": current.decisions.get(lane["id"], []),
                "next_promotion": current.next_promotion.get(lane["id"]),
            }
            for lane in current.lanes
        }

    async def route(self, current: Pass):
        """Retarget each newly matching pull request from the lane's target branch to its
        staging branch, and release routed ones that stopped matching or were moved away."""
        name = current.repo
        known = {row["number"]: row for row in await asyncio.to_thread(self.store.lane_prs, name)}
        lanes = {lane["id"]: lane for lane in current.lanes}
        default = (current.repository.get("defaultBranchRef") or {}).get("name") or ""
        targets: dict[str, str] = {}
        for lane in filter(current.active, current.lanes):
            target = lane["target_branch"] or default
            if lane.get("hourly_dependabot"):
                # Direct mode never creates a branch or changes the PR base.
                targets[lane["id"]] = lane["staging_branch"]
            elif not target:
                current.errors[lane["id"]] = "GitHub reported no default branch; nothing is routed"
            elif target == lane["staging_branch"]:
                # Validation cannot see this when the target is the default branch.
                current.errors[lane["id"]] = (
                    f"staging branch {target} is the target branch; the staging branch must differ from it"
                )
            else:
                targets[lane["id"]] = target
        stored = await asyncio.to_thread(self.store.lane_refusals, name)
        open_prs = {str(pr["number"]) for pr in current.prs}
        current.refusals = {number: value for number, value in stored.items() if number in open_prs}
        try:
            await self.route_prs(current, known, lanes, targets)
        finally:
            if current.refusals != stored:
                await asyncio.to_thread(self.store.save_lane_refusals, name, current.refusals)

    async def route_prs(
        self, current: Pass, known: dict[int, dict], lanes: dict[str, dict], targets: dict[str, str]
    ):
        name = current.repo
        moves: dict[str, list[dict]] = {}
        for pr in current.prs:
            number, base = pr["number"], pr.get("baseRefName") or ""
            row = known.get(number)
            if row is not None:
                if row["kind"] != "routed" or row["state"] == "released":
                    continue
                own = lanes.get(row["lane"])
                if own is not None and not current.active(own):
                    continue  # A paused or disabled lane leaves its pull requests alone.
                # Only the row's own lane decides: a lane listed above it, paused or
                # not, never takes a routed pull request away.
                if own is None or not any(matches(pr, match) for match in own["match"]):
                    await self.release(name, number, "no longer matches the lane")
                elif own.get("hourly_dependabot") and base != own["staging_branch"]:
                    await self.release(name, number, "outside the configured Dependabot base")
                elif base != row["base"]:
                    await self.release(name, number, f"base changed to {base or 'an unknown branch'}")
                continue
            head_repo = (pr.get("headRepository") or {}).get("nameWithOwner") or ""
            if (
                pr.get("isDraft")
                or pr.get("isCrossRepository") is not False
                or head_repo.casefold() != name.casefold()
                # my-ci's own promotion, fix and sync branches never go to a staging branch.
                or (pr.get("headRefName") or "").startswith(("promote/", "lane-fix/", "lane-sync/"))
            ):
                continue
            lane = lane_for(pr, current.lanes)
            if lane is None or lane["id"] not in targets:
                continue  # No lane, or one that is paused, disabled or cannot route.
            unsafe = current.head_refusal(pr)
            if unsafe:
                # A lane would merge it and delete its head branch: never adopt it.
                self.not_routed(current, lane, number, unsafe)
                continue
            if base == lane["staging_branch"]:
                # The author, or Dependabot's target-branch, already put it there.
                await self.routed(current, pr, lane)
                if lane.get("hourly_dependabot"):
                    # No retarget: these checks are already for the right base.
                    current.routed.discard(number)
            elif base == targets[lane["id"]]:
                refused = self.remembered(current, lane, pr)
                if refused:
                    current.refuse(lane, number, refused)
                else:
                    moves.setdefault(lane["id"], []).append(pr)
        for lane_id, prs in moves.items():
            lane = lanes[lane_id]
            if not await self.staging_branch(current, lane, targets[lane_id]):
                continue
            for pr in prs:
                await self.retarget(current, lane, pr, targets[lane_id])

    async def staging_branch(self, current: Pass, lane: dict, target: str) -> bool:
        """Whether the lane's staging branch exists, creating it at the target's tip when
        the lane allows. A created branch counts only once GitHub reads it back."""
        name, staging = current.repo, lane["staging_branch"]
        if await self.branch_exists(name, staging):
            return True
        if not lane["create_branch"]:
            current.errors[lane["id"]] = f"staging branch {staging} does not exist"
            return False
        tip = await self.github.branch_tip(name, target)
        try:
            await self.github.create_branch(name, staging, tip)
        except GitHubError as exc:
            # Someone may have created it meanwhile; the read-back below decides.
            refused = f"GitHub refused to create staging branch {staging} (HTTP {exc.status})"
        else:
            refused = f"GitHub does not report staging branch {staging} after creating it"
        if not await self.branch_exists(name, staging):
            current.errors[lane["id"]] = refused
            self.log_once(name, 0, f"lane {lane['id']}: {refused}", warning=True)
            return False
        log.info(
            "Lanes %s created staging branch %s at %s",
            name,
            staging,
            tip[:12],
            extra=log_context("lanes", repo=name),
        )
        return True

    async def branch_exists(self, name: str, branch: str) -> bool:
        try:
            await self.github.branch_tip(name, branch)
        except GitHubError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    async def retarget(self, current: Pass, lane: dict, pr: dict, target: str):
        """Move the pull request's base to the staging branch. It is read again first, so a
        pull request moved, drafted, closed or pushed since the candidate read is left
        alone. A refusal is remembered (see :meth:`remembered`); a transient failure is not."""
        name, number, staging = current.repo, pr["number"], lane["staging_branch"]
        try:
            now = await self.github.pull(name, number)
        except GitHubError as exc:
            self.not_routed(
                current, lane, number, f"reading it before the retarget failed (HTTP {exc.status})"
            )
            return
        if not now:
            self.not_routed(
                current, lane, number, "reading it before the retarget returned no readable pull request"
            )
            return
        changed = self.changed(now, pr, target)
        if changed:
            self.not_routed(current, lane, number, f"{changed} before the retarget")
            return
        try:
            reported = await self.github.retarget(name, number, staging)
        except GitHubError as exc:
            if exc.method != "PATCH":
                # The base change went through; the next pass finds it on the staging branch.
                reason = (
                    f"GitHub took the retarget to {staging} but could not read it back (HTTP {exc.status})"
                )
                self.not_routed(current, lane, number, reason)
                return
            if not refused(exc):
                reason = f"retargeting it to {staging} failed (HTTP {exc.status}); the next pass tries again"
                self.not_routed(current, lane, number, reason)
                return
            reason = f"GitHub refused to retarget it to {staging} (HTTP {exc.status})"
            self.remember(current, lane, pr, self.not_routed(current, lane, number, reason))
            return
        if reported != staging:
            reason = f"GitHub still reports base {reported or 'unknown'} after the retarget"
            self.remember(current, lane, pr, self.not_routed(current, lane, number, reason))
            return
        current.refusals.pop(str(number), None)
        await self.routed(current, pr, lane)

    @staticmethod
    def changed(now: dict, pr: dict, target: str) -> str:
        """Why the pull request read just now no longer fits the decision, or ``""``."""
        return pull_changed(now, pr.get("headRefOid") or "", target)

    def not_routed(self, current: Pass, lane: dict, number: int, why: str) -> str:
        reason = current.refuse(lane, number, f"not routed: {why}")["reason"]
        self.log_once(current.repo, number, reason, warning=True)
        return reason

    def remember(self, current: Pass, lane: dict, pr: dict, reason: str):
        current.refusals[str(pr["number"])] = {
            "head": pr.get("headRefOid") or "",
            "lane": lane["id"],
            "config": fingerprint(lane),
            "at": time.time(),
            "reason": reason,
        }

    def remembered(self, current: Pass, lane: dict, pr: dict) -> str:
        """The reason GitHub refused this retarget before, while it still holds: the same
        head, the same lane rule and less than ``RETRY_REFUSED_AFTER`` ago. Stored, so a
        restarted worker does not send it again either."""
        refusal = current.refusals.get(str(pr["number"])) or {}
        if (
            refusal.get("head") == (pr.get("headRefOid") or "")
            and refusal.get("lane") == lane["id"]
            and refusal.get("config") == fingerprint(lane)
            and isinstance(refusal.get("at"), int | float)
            and 0 <= time.time() - refusal["at"] < RETRY_REFUSED_AFTER
        ):
            return str(refusal.get("reason") or "")
        return ""

    async def routed(self, current: Pass, pr: dict, lane: dict):
        name, number = current.repo, pr["number"]
        current.routed.add(number)
        await asyncio.to_thread(
            self.store.upsert_lane_pr,
            name,
            number,
            lane=lane["id"],
            state="waiting",
            head=pr.get("headRefOid") or "",
            base=lane["staging_branch"],
            # Its candidate read predates the new base, so ``track`` judges it next pass.
            reason=f"routed to {lane['staging_branch']}; checks are read at the next pass",
            title=pr.get("title") or "",
            author=author_login(pr),
        )
        self.log_once(name, number, f"routed to {lane['staging_branch']} by lane {lane['id']}")

    async def release(self, name: str, number: int, reason: str):
        await asyncio.to_thread(self.store.set_lane_pr_state, name, number, "released", reason)
        self.log_once(name, number, f"released: {reason}")

    async def track(self, current: Pass):
        """Give each routed pull request, and each of my-ci's fixes of the staging branch, of
        an active lane a state and a reason (spec §4): from the gate while it is open, from
        GitHub's own record once it is not. A row keeps its kind. A ``fixing`` row is left
        alone while its attempt is in flight (see :meth:`in_flight`)."""
        name = current.repo
        lanes = {lane["id"]: lane for lane in current.lanes if current.active(lane)}
        await self.requests(name, lanes)
        for lane in lanes.values():
            method = lane["merge"]["method"]
            if not current.repository.get(MERGE_ALLOWED[method]):
                current.errors.setdefault(lane["id"], f"the repository does not allow {method} merges")
        known = await asyncio.to_thread(self.store.lane_prs, name)
        rows = {
            row["number"]: row
            for row in known
            # my-ci's own fixes of the staging branch are gated and merged like routed ones.
            if row["kind"] in ("routed", "base-fix", "promotion", "sync")
            and row["state"] not in FINISHED
            and row["lane"] in lanes
            and (row["kind"] == "routed" or not lanes[row["lane"]].get("hourly_dependabot"))
            and row["number"] not in current.routed
            and not (row["state"] == "fixing" and await self.in_flight(name, row["number"]))
        }
        stored = await asyncio.to_thread(self.store.lane_merge_requests, name)
        tracked = {str(row["number"]) for row in known if row["state"] not in FINISHED}
        current.merge_requests = {number: value for number, value in stored.items() if number in tracked}
        try:
            tips: dict[str, str] = {}
            for pr in current.prs:
                row = rows.pop(pr["number"], None)
                if row is not None:
                    await self.track_open(current, lanes[row["lane"]], row, pr, tips)
            for row in rows.values():  # No longer open.
                # A promotion or sync that is no longer open is settled by ``promote``.
                if row["kind"] not in ("promotion", "sync"):
                    await self.track_closed(current, lanes[row["lane"]], row)
        finally:
            if current.merge_requests != stored:
                await self.save_merge_requests(current)

    async def requests(self, name: str, lanes: dict[str, dict]):
        """Apply the operator's requests (spec §5 step 2) on the routed pull requests of the
        active ``lanes``; a paused lane's wait until it is resumed. ``retry`` takes a parked
        pull request back to ``waiting`` with its fix attempts reset, so the gate below judges
        it in this pass; ``release`` stops tracking one that is still in the lane, leaving it
        on the staging branch. Neither sends anything to GitHub. A request that no longer
        fits the row's state is dropped."""
        for row in await asyncio.to_thread(self.store.lane_prs, name):
            request = row["request"]
            if not request or row["kind"] != "routed" or row["lane"] not in lanes:
                continue
            number = row["number"]
            if request == "retry" and row["state"] == "parked":
                await asyncio.to_thread(
                    self.store.apply_lane_pr_request,
                    name,
                    number,
                    "retry",
                    "waiting",
                    "retried by the operator",
                    attempts=True,
                )
                self.log_once(name, number, "retried by the operator")
            elif request == "release" and row["state"] not in FINISHED:
                await asyncio.to_thread(
                    self.store.apply_lane_pr_request,
                    name,
                    number,
                    "release",
                    "released",
                    "released by the operator",
                    attempts=False,
                )
                self.log_once(name, number, "released by the operator")
            else:
                await asyncio.to_thread(self.store.clear_lane_pr_request, name, number, request)

    async def in_flight(self, name: str, number: int) -> bool:
        """Whether a lane attempt on the pull request is in flight: a fix attempt this
        engine is still running, however long it takes, or a ``lane_attempts`` row for it
        with no ``finished`` time, started by this engine (not before it started) and less
        than ``ATTEMPT_IN_FLIGHT_FOR`` seconds ago (a re-run or update)."""
        if self.fixes:
            open_attempts = await asyncio.to_thread(
                self.store.rows,
                "SELECT id FROM lane_attempts WHERE repo=? AND number=? AND finished IS NULL",
                (name, number),
            )
            if any(attempt["id"] in self.fixes for attempt in open_attempts):
                return True
        since = max(self.started_at, time.time() - ATTEMPT_IN_FLIGHT_FOR)
        return await asyncio.to_thread(self.store.lane_attempt_open, name, number, since)

    async def made_by_lane(self, name: str, number: int, before: str, head: str) -> bool:
        """Whether a lane attempt made ``head``, the pull request's new head after ``before``:
        an attempt recorded it in ``head_after``, or it is the merge commit of a branch update
        of ``before`` whose new head no worker read (GitHub makes it after answering, and the
        worker that asked stopped first). That head has two parents, one of them ``before``;
        it is then recorded as the update's. When that one read fails, the head counts as
        someone else's push, as before."""
        if await asyncio.to_thread(self.store.lane_attempt_head, name, number, head):
            return True
        found = await asyncio.to_thread(
            self.store.rows,
            """SELECT id FROM lane_attempts WHERE repo=? AND number=? AND kind='update' AND head_before=?
            AND head_after='' ORDER BY started DESC,rowid DESC LIMIT 1""",
            (name, number, before),
        )
        if not found:
            return False
        try:
            parents = await self.github.commit_parents(name, head)
        except (RuntimeError, httpx.HTTPError):
            return False
        if len(parents) != 2 or before not in parents:
            return False
        await asyncio.to_thread(
            self.store.execute, "UPDATE lane_attempts SET head_after=? WHERE id=?", (head, found[0]["id"])
        )
        return True

    async def save_merge_requests(self, current: Pass):
        await asyncio.to_thread(self.store.save_lane_merge_requests, current.repo, current.merge_requests)

    async def track_open(self, current: Pass, lane: dict, row: dict, pr: dict, tips: dict[str, str]):
        name, number = current.repo, pr["number"]
        # Still open: an earlier merge request did not merge it.
        current.merge_requests.pop(str(number), None)
        head = pr.get("headRefOid") or ""
        # A head no lane attempt made: someone else changed the pull request (spec §4).
        pushed = head != row["head"] and not await self.made_by_lane(name, number, row["head"], head)
        if pushed:
            await asyncio.to_thread(self.store.reset_lane_pr_attempts, name, number)
        # A promotion is gated against its target branch with the promotion's method; a
        # sync by the lane's rules, always with a merge commit, at the commit it was opened at.
        promotion, sync = row["kind"] == "promotion", row["kind"] == "sync"
        base = row["base"] if promotion else lane["staging_branch"]
        method = "merge" if sync else lane["promote" if promotion else "merge"]["method"]
        unsafe = current.head_refusal(pr, row["kind"])
        if sync and head != row["head"]:
            state, reason = "red", f"its head moved off {row['head'][:12]}, the commit my-ci opened it at"
            head = row["head"]
        elif row["state"] == "parked" and not pushed:
            state, reason = "parked", row["reason"]
        elif unsafe:
            # Routed before lanes refused such heads: never merged, so never deleted.
            state, reason = "waiting", f"not merged: {unsafe}"
        elif not current.repository.get(MERGE_ALLOWED[method]):
            state, reason = "waiting", f"the repository does not allow {method} merges"
        else:
            local = None
            if current.runs_here:
                if base not in tips:
                    tips[base] = await self.github.branch_tip(name, base)
                local = local_refusal(
                    await self.latest_run(name, number),
                    head=head,
                    base=tips[base],
                    review=bool(current.config.get("review")),
                    threshold=current.config.get("review_failure_threshold") or "major",
                )
            if promotion:
                refusal = promotion_refusal(
                    pr,
                    lane,
                    target=base,
                    repo=name,
                    repository=current.repository,
                    local=local,
                    require_my_ci=current.runs_here,
                )
                state, reason = promotion_state(pr, lane, refusal)
            else:
                refusal = lane_refusal(
                    pr,
                    {**lane, "merge": {**lane["merge"], "method": method}},
                    repo=name,
                    repository=current.repository,
                    local=local,
                    require_my_ci=current.runs_here,
                )
                state, reason = lane_state(pr, lane, refusal)
                if sync and state == "waiting" and (failing := failing_checks(pr, lane)):
                    # A sync is never fixed by my-ci: a failed check it needs is red even
                    # when no other check has passed yet, so the lane pauses naming it.
                    state, reason = "red", "checks failing: " + ", ".join(failing)
        await asyncio.to_thread(
            self.store.upsert_lane_pr,
            name,
            number,
            lane=lane["id"],
            kind=row["kind"],
            state=state,
            head=head,
            base=base,
            reason=reason,
            title=pr.get("title") or "",
            author=author_login(pr),
        )
        if state == "green" and sync:
            # Merged first: it brings the staging branch level with the target.
            current.green.setdefault(lane["id"], []).insert(0, pr)
            current.syncs.add(number)
        elif state == "green" and lane.get("hourly_dependabot") and not lane["dependabot_auto_merge"]:
            await self.set_state(name, number, "green", "checks passed; automatic merging is off")
        elif state == "green" and not promotion:
            current.green.setdefault(lane["id"], []).append(pr)
            if row["kind"] == "base-fix":
                current.base_fixes.add(number)
        elif state == "green" and lane["promote"]["auto_merge"]:
            current.green_promotions.append((lane, pr))
        self.log_once(name, number, f"{state}: {reason}")

    async def latest_run(self, name: str, number: int) -> dict | None:
        """my-ci's latest run of the pull request, chosen as auto-merge chooses it."""
        rows = await asyncio.to_thread(
            self.store.rows,
            "SELECT head,base,state,steps FROM runs WHERE repo=? AND pr=? ORDER BY created DESC,rowid DESC LIMIT 1",
            (name, number),
        )
        return rows[0] if rows else None

    async def track_closed(self, current: Pass, lane: dict, row: dict):
        """Record what became of a routed pull request that is no longer open. A failed
        read changes nothing; the next pass reads it again. When the lane's own merge
        request merged it but reading that back failed, the merge's bookkeeping runs now."""
        name, number = current.repo, row["number"]
        try:
            now = await self.github.pull(name, number)
        except (GitHubError, httpx.HTTPError) as exc:
            detail = f"HTTP {exc.status}" if isinstance(exc, GitHubError) else type(exc).__name__
            self.log_once(name, number, f"could not read it now that it is not open ({detail})", warning=True)
            return
        requested = current.merge_requests.pop(str(number), None)
        base = (now.get("base") or {}).get("ref") or ""
        if now.get("merged"):
            head = (now.get("head") or {}).get("sha") or ""
            ours = (
                requested is not None
                and requested.get("head") == head
                and requested.get("lane") == lane["id"]
            )
            into = base == row["base"]
            reason = (
                f"merged into {base}"
                if into
                else f"merged into {base or 'an unknown branch'} outside the lane"
            )
            await self.set_state(name, number, "merged" if into else "released", reason)
            if ours:
                decision = {
                    "pr": number,
                    "title": row["title"],
                    "head": head,
                    "merged": into,
                    "reason": reason,
                    "merge": now.get("merge_commit_sha") or "",
                }
                current.decisions.setdefault(lane["id"], []).append(decision)
                branch = {"headRefName": (now.get("head") or {}).get("ref") or "", "headRefOid": head}
                await self.merged(current, lane, number, branch, decision, delete=into)
        elif now.get("state") == "closed":
            await self.set_state(name, number, "released", "closed")

    async def act(self, current: Pass):
        """Diagnose each red routed pull request of an active lane (spec §8.1), store its
        class and say in its reason what follows, and apply at most one remedy that needs no
        agent (§8.2): re-run interrupted jobs, or update a branch that is behind the staging
        branch, each at most once per head. An attempt this worker started stays open, and
        its pull request ``fixing``, until its checks have finished (:meth:`settle`); the
        next ``track`` judges it then.

        A promotion pull request is left alone: its gate is the target branch with no ignored
        checks, while the diagnosis judges against the staging branch and the lane's ignore
        list, and a branch update would change the frozen snapshot. No fix agent is started for
        it either: diagnosing and fixing it on its snapshot branch (spec §10.3) is not done."""
        name = current.repo
        lanes = {lane["id"]: lane for lane in current.lanes if current.active(lane)}
        candidates = {pr["number"]: pr for pr in current.prs}
        rows = [
            row
            for row in await asyncio.to_thread(self.store.lane_prs, name)
            # Only routed rows: never a promotion, nor my-ci's own fix of the staging branch.
            if row["kind"] == "routed" and row["lane"] in lanes and row["state"] not in FINISHED
        ]
        await self.expire_fixes(name)
        for row in rows:
            await self.expire(name, row["number"])
            if row["state"] == "fixing":
                await self.settle(name, lanes[row["lane"]], row, candidates.get(row["number"]))
        # The staging tip's checks, read once per lane per pass, or why they are unreadable.
        tips: dict[str, dict | str] = {}
        # Per lane, the base-wide pull requests one fix of the staging branch is for.
        base_wide: dict[str, list[tuple[dict, dict, Diagnosis]]] = {}
        for row in rows:
            pr = candidates.get(row["number"])
            if row["state"] != "red" or pr is None or row["number"] in current.routed:
                continue
            unsafe = current.head_refusal(pr)
            if unsafe:
                # No re-run, update or fix: an update or a fix would change that branch.
                await self.set_state(name, row["number"], "red", f"{row['reason']}; {unsafe}", warning=True)
                continue
            lane = lanes[row["lane"]]
            if lane["id"] not in tips:
                try:
                    tips[lane["id"]] = await self.github.branch_checks(name, lane["staging_branch"])
                except (RuntimeError, httpx.HTTPError) as exc:
                    tips[lane["id"]] = failure(exc)
            tip = tips[lane["id"]]
            if isinstance(tip, str):
                why = f"not diagnosed: reading the staging branch's checks failed ({tip})"
                await self.set_state(name, row["number"], "red", f"{row['reason']}; {why}", warning=True)
                continue
            peers = [
                candidates[other["number"]]
                for other in rows
                if other["lane"] == lane["id"]
                and other["number"] != row["number"]
                and other["number"] in candidates
                and other["number"] not in current.routed
            ]
            history = await self.attempts(name, row["number"])
            diagnosis = classify(pr, lane, peers=peers, staging=tip, history=history)
            if diagnosis.klass in ("stale", "own") and rerunnable(pr, lane, history):
                # Only the lane's own read of the head carries the workflow runs to re-run.
                try:
                    runs = await self.github.check_runs(name, pr.get("headRefOid") or "")
                except (RuntimeError, httpx.HTTPError) as exc:
                    why = f"not diagnosed: reading the head's check runs failed ({failure(exc)})"
                    await self.set_state(name, row["number"], "red", f"{row['reason']}; {why}", warning=True)
                    continue
                diagnosis = classify(pr, lane, peers=peers, staging=tip, history=history, runs=runs)
            if diagnosis.klass == "base-wide" and lane.get("hourly_dependabot"):
                # Restrict writes to the bot PR, even when multiple updates fail together.
                diagnosis = Diagnosis("own", diagnosis.checks, "fix")
            if diagnosis.klass == "base-wide" and await self.behind_a_base_fix(name, lane, pr, tip, history):
                diagnosis = Diagnosis("stale", diagnosis.checks, "update")
            if diagnosis.klass == "base-wide" and self.fixing(lane):
                base_wide.setdefault(lane["id"], []).append((row, pr, diagnosis))
                continue
            await self.diagnosed(current, lane, row, pr, diagnosis, history)
        for lane_id, items in base_wide.items():
            tip = tips[lane_id]
            assert isinstance(tip, dict)
            await self.base_fix(current, lanes[lane_id], items, tip["oid"])

    async def attempts(self, name: str, number: int) -> list[dict]:
        return await asyncio.to_thread(
            self.store.rows,
            "SELECT * FROM lane_attempts WHERE repo=? AND number=? ORDER BY started,rowid",
            (name, number),
        )

    async def diagnosed(
        self, current: Pass, lane: dict, row: dict, pr: dict, diagnosis: Diagnosis, history: list[dict]
    ):
        """Record the class and what follows from it; apply the remedy that needs no agent,
        or start a fix agent when the lane fixes and its budgets allow."""
        name, number, staging = current.repo, row["number"], lane["staging_branch"]
        if diagnosis.remedy in ("rerun", "update"):
            await self.remedy(name, lane, row, pr, diagnosis)
            return
        if diagnosis.remedy == "fix" and self.fixing(lane):
            await self.fix(current, lane, row, pr, diagnosis, history)
            return
        state = "red"
        if diagnosis.klass == "pending":
            state, note = "waiting", PENDING_NOTE
        elif diagnosis.klass == "base-wide":
            where = (
                f"the staging branch {staging}"
                if diagnosis.on_staging
                else f"{diagnosis.shared} pull requests of this lane"
            )
            note = f"the same check fails on {where}; fix the staging branch"
        elif diagnosis.klass == "stale":
            note = f"it is behind the staging branch {staging}; my-ci has stopped updating it after {MAX_UPDATES} updates"
        else:
            note = NO_FIXER if lane["fix"]["enabled"] else NO_FIX
        await self.set_diagnosis(name, number, state, f"{row['reason']}; {note}", diagnosis.klass)

    async def behind_a_base_fix(
        self, name: str, lane: dict, pr: dict, tip: dict, history: list[dict]
    ) -> bool:
        """Whether a base-wide pull request is updated instead: a fix of the staging branch
        was merged, and the pull request is not on the staging tip, so an update may bring
        it the fix. Once per head and within the update cap, as for class ``stale``."""
        head = pr.get("headRefOid") or ""
        if (
            pr.get("baseRefOid") == tip["oid"]
            or attempted(history, "update", head)
            or updates_since_push(history, head) >= MAX_UPDATES
        ):
            return False
        merged = await asyncio.to_thread(
            self.store.rows,
            "SELECT 1 FROM lane_prs WHERE repo=? AND lane=? AND kind='base-fix' AND state='merged' LIMIT 1",
            (name, lane["id"]),
        )
        return bool(merged)

    async def base_fix(self, current: Pass, lane: dict, items: list[tuple[dict, dict, Diagnosis]], tip: str):
        """One fix of the staging branch for the lane's base-wide pull requests (spec §8.4):
        each of them stays ``red`` and its reason says where that fix stands."""
        note = await self.base_fix_note(current, lane, items, tip)
        for row, _pr, diagnosis in items:
            await self.set_diagnosis(
                current.repo, row["number"], "red", f"{row['reason']}; {note}", diagnosis.klass
            )

    async def base_fix_note(
        self, current: Pass, lane: dict, items: list[tuple[dict, dict, Diagnosis]], tip: str
    ) -> str:
        """Start the lane's fix of the staging branch, or say why there is none: one is open
        or running (at most one per lane, across restarts too), the attempts at this staging
        tip are spent, or a budget, credential or capacity holds it."""
        assert self.fixer is not None
        name, staging = current.repo, lane["staging_branch"]
        running = f"a fix of the staging branch {staging} is running"
        found = await asyncio.to_thread(
            self.store.rows,
            """SELECT number FROM lane_prs WHERE repo=? AND lane=? AND kind='base-fix'
            AND state NOT IN ('merged','released') ORDER BY number DESC LIMIT 1""",
            (name, lane["id"]),
        )
        if found:
            return f"waiting for the staging-branch fix #{found[0]['number']}"
        history = await asyncio.to_thread(
            self.store.rows,
            "SELECT * FROM lane_attempts WHERE repo=? AND lane=? AND kind='base-fix' ORDER BY started,rowid",
            (name, lane["id"]),
        )
        if any(item["outcome"] == "running" for item in history):
            return running
        # A started attempt is charged at its ceiling; one that never started is charged 0.
        used = sum(item["head_before"] == tip and item["cost_usd"] > 0 for item in history)
        if used >= lane["fix"]["max_attempts"]:
            return (
                f"my-ci's fix of the staging branch {staging} was refused or changed nothing; "
                "fix the staging branch by hand"
            )
        backoff = await self.start_backoff(name, lane, "base-fix", tip)
        if backoff:
            return backoff
        env = await asyncio.to_thread(self.fixer.credentials, name)
        model = fix_model(current.config, env)
        why = await self.fix_held(name, lane, env, model)
        if why:
            return why
        numbers = [row["number"] for row, _pr, _diagnosis in items]
        shared = set.intersection(*(set(diagnosis.checks) for _row, _pr, diagnosis in items))
        checks = tuple(sorted(shared)) or items[0][2].checks
        diagnosis = Diagnosis("base-wide", checks, "base-fix")
        attempt = await self.attempt_started(name, 0, lane, "base-fix", tip, diagnosis)
        if not attempt:
            return DAILY.format(limit=lane["fix"]["daily_usd"])
        task = {
            "kind": "base-fix",
            "repo": name,
            "staging": staging,
            "head": tip,
            "class": "base-wide",
            "checks": list(checks),
            "pull_requests": numbers,
        }
        # The evidence comes from the first of the pull requests that fail.
        proposal = self.fix_proposal(
            name, lane, items[0][1], tip, checks, attempt, task, history, model=model, env=env
        )
        self.background(
            attempt,
            self.run_attempt(
                name,
                attempt,
                proposal,
                lambda outcome: self.push_base_fix(name, lane, tip, attempt, numbers, outcome),
                lambda outcome: self.base_fix_finished(name, lane, attempt, outcome),
            ),
        )
        return running

    async def push_base_fix(
        self, name: str, lane: dict, tip: str, attempt: str, numbers: list[int], outcome: Outcome
    ) -> Outcome:
        assert outcome.patch is not None and self.fixer is not None
        staging = lane["staging_branch"]
        secrets = await asyncio.to_thread(self.fixer.redaction, name)
        try:
            commit, pull = await push_staging_fix(
                self.github,
                name,
                outcome.patch,
                tip=tip,
                on_commit=lambda commit: self.attempt_made(name, 0, attempt, commit),
                staging=staging,
                branch=f"lane-fix/{lane['id']}-{attempt[:8]}",
                message=redact(commit_message(lane["id"], outcome.summary, attempt), secrets),
                title=redact(f"fix({lane['id']}): {fix_title(outcome.summary)}", secrets),
                body=redact(staging_fix_body(staging, numbers, outcome.summary, attempt), secrets),
            )
        except HeadMoved as exc:
            return Outcome("head-moved", str(exc))
        except (RuntimeError, httpx.HTTPError, OSError) as exc:
            return Outcome("error", f"pushing the fix failed ({failure(exc)})")
        number = pull.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            return Outcome("error", "GitHub returned no pull request for the fix", head_after=commit)
        await asyncio.to_thread(remember, self.store, name, number, commit)
        return Outcome("pushed", outcome.summary, head_after=commit, number=number)

    async def base_fix_finished(self, name: str, lane: dict, attempt: str, outcome: Outcome):
        """Record how a fix of the staging branch ended; a pushed one's pull request is
        tracked from now on (``kind = base-fix``), gated and merged like a routed one."""
        if not await self.attempt_finished(attempt, outcome, outcome.number or None):
            return
        self.log_once(
            name, outcome.number, f"fix attempt {attempt} ended {outcome.outcome}: {outcome.summary}"
        )
        if outcome.outcome != "pushed":
            return
        staging = lane["staging_branch"]
        await asyncio.to_thread(
            self.store.upsert_lane_pr,
            name,
            outcome.number,
            lane=lane["id"],
            kind="base-fix",
            state="waiting",
            head=outcome.head_after,
            base=staging,
            reason=f"opened to fix the staging branch {staging}; checks are read at the next pass",
            title=f"fix({lane['id']}): {fix_title(outcome.summary)}",
        )

    def fixing(self, lane: dict) -> bool:
        """Whether a fix agent may be started for the lane at all."""
        return self.fixer is not None and lane["fix"]["enabled"]

    async def fix(
        self, current: Pass, lane: dict, row: dict, pr: dict, diagnosis: Diagnosis, history: list[dict]
    ):
        """Start a fix agent on the pull request's head in the background, or say why not:
        its attempts are used up (``parked``), or the lane's daily budget, a missing
        credential or the worker's capacity holds it (``red``, tried again next pass)."""
        assert self.fixer is not None
        name, number = current.repo, row["number"]
        found = await asyncio.to_thread(
            self.store.rows, "SELECT fix_attempts FROM lane_prs WHERE repo=? AND number=?", (name, number)
        )
        used, allowed = found[0]["fix_attempts"], lane["fix"]["max_attempts"]
        if used >= allowed:
            reason = f"{used} fix attempts used (the lane allows {allowed})"
            await self.set_diagnosis(name, number, "parked", reason, diagnosis.klass, warning=True)
            return
        why = await self.start_backoff(name, lane, "fix", pr.get("headRefOid") or "", number)
        if why:
            await self.set_diagnosis(name, number, "red", f"{row['reason']}; {why}", diagnosis.klass)
            return
        env = await asyncio.to_thread(self.fixer.credentials, name)
        model = fix_model(current.config, env)
        why = await self.fix_held(name, lane, env, model)
        if why:
            await self.set_diagnosis(name, number, "red", f"{row['reason']}; {why}", diagnosis.klass)
            return
        head = pr.get("headRefOid") or ""
        attempt = await self.attempt_started(name, number, lane, "fix", head, diagnosis)
        if not attempt:
            why = DAILY.format(limit=lane["fix"]["daily_usd"])
            await self.set_diagnosis(name, number, "red", f"{row['reason']}; {why}", diagnosis.klass)
            return
        await self.set_diagnosis(
            name, number, "fixing", f"an agent is working on a fix (attempt {attempt[:8]})", diagnosis.klass
        )
        task = {
            "kind": "fix",
            "repo": name,
            "number": number,
            "head": head,
            "staging": lane["staging_branch"],
            "class": diagnosis.klass,
            "checks": list(diagnosis.checks),
            "title": pr.get("title") or "",
        }
        proposal = self.fix_proposal(
            name, lane, pr, head, diagnosis.checks, attempt, task, history, model=model, env=env
        )
        self.background(
            attempt,
            self.run_attempt(
                name,
                attempt,
                proposal,
                lambda outcome: self.push_fix(current, lane, number, head, attempt, outcome),
                lambda outcome: self.fix_finished(name, number, attempt, outcome),
            ),
        )

    async def start_backoff(
        self, name: str, lane: dict, kind: str, head: str, number: int | None = None
    ) -> str:
        """Why no attempt starts for ``head`` now, or ``""``: one for the same head could not
        start (it was charged nothing) less than ``START_RETRY_AFTER`` ago. Read from the
        stored attempts, so a restart does not retry sooner."""
        found = await asyncio.to_thread(
            self.store.rows,
            """SELECT summary,started FROM lane_attempts WHERE repo=? AND lane=? AND kind=?
            AND head_before=? AND (? IS NULL OR number=?) AND outcome='error' AND cost_usd=0
            AND finished IS NOT NULL AND started>=? ORDER BY started DESC LIMIT 1""",
            (name, lane["id"], kind, head, number, number, time.time() - START_RETRY_AFTER),
        )
        if not found:
            return ""
        again = time.strftime("%H:%M", time.gmtime(found[0]["started"] + START_RETRY_AFTER))
        return (
            f"a fix waits: the last attempt for this head could not start ({found[0]['summary']}); "
            f"it is tried again after {again} UTC"
        )

    async def fix_held(self, name: str, lane: dict, env: dict[str, str], model: str) -> str:
        """Why no fix agent may start for the lane now, or ``""``: daily configuration,
        credential, model and capacity checks. The store checks actual spending
        atomically when it reserves the attempt."""
        if lane["fix"]["daily_usd"] < lane["fix"]["max_usd_per_attempt"]:
            return DAILY.format(limit=lane["fix"]["daily_usd"])
        if not env:
            return NO_CREDENTIALS
        if not model:
            return NO_MODEL
        if model not in RATES_V1:
            return "no worker price or token bound for the selected fix model"
        if self.fixes:
            return WAIT_FIX
        queued = await asyncio.to_thread(
            self.store.rows, "SELECT 1 FROM runs WHERE state='queued' AND cancel=0 LIMIT 1"
        )
        return WAIT_QUEUE if queued else ""

    async def attempt_started(
        self, name: str, number: int, lane: dict, kind: str, head: str, diagnosis: Diagnosis
    ) -> str:
        """Record a fix attempt as running, charged at its ceiling until it reports less."""
        attempt = uuid.uuid4().hex
        if not await asyncio.to_thread(
            self.store.reserve_lane_attempt,
            attempt,
            name,
            number,
            lane,
            kind,
            head,
            diagnosis.klass,
            json.dumps(list(diagnosis.checks)),
        ):
            return ""
        self.log_once(name, number, f"started fix attempt {attempt} ({kind}) at {head[:12]}")
        return attempt

    def background(self, attempt: str, job: Coroutine[Any, Any, None]):
        task = asyncio.create_task(job)
        self.fixes[attempt] = task
        task.add_done_callback(lambda _: self.fixes.pop(attempt, None))

    async def evidence(self, name: str, pr: dict, checks: tuple[str, ...], history: list[dict]) -> dict:
        """What the agent starts from (spec §8.3), redacted with the repository's credentials."""
        assert self.fixer is not None
        runs = await self.github.check_runs(name, pr.get("headRefOid") or "")
        failed = [run for run in runs if run["name"] in checks and failing(run["outcome"])]
        secrets = await asyncio.to_thread(self.fixer.redaction, name)
        return await failure_evidence(self.github, name, pr, failed, secrets=secrets, attempts=history)

    async def remember_failure(self, name: str, attempt: str, evidence: dict):
        """Keep an excerpt of the failing logs, which are on the host only now. An error
        here never stops the fix."""
        if not self.failure_memory:
            return
        assert self.fixer is not None
        try:
            secrets = [*await asyncio.to_thread(self.fixer.redaction, name), self.fixer.token()]
            await asyncio.to_thread(
                failure_memory.attach_lane_excerpt, self.store, attempt, evidence, secrets=secrets
            )
        except Exception as exc:
            log.warning(
                "No failure excerpt for lane attempt %s (%s)",
                attempt,
                type(exc).__name__,
                extra=log_context("failure-memory", repo=name),
            )

    async def precedents(
        self, name: str, lane: dict, attempt: str, pulls: set[int]
    ) -> lane_precedents.Selection | None:
        """The fixed failures like the one ``attempt`` works on (``fix.precedents``), looked
        for here because the fix container has no database. An error or a slow search never
        stops the fix: it starts without them."""
        if not self.failure_memory or lane["fix"]["precedents"] == "off":
            return None
        fixer = self.fixer
        assert fixer is not None

        def redaction(repo: str) -> list[str]:
            return [*fixer.redaction(repo), fixer.token()]

        try:
            search = asyncio.to_thread(lane_precedents.select, self.store, redaction, attempt, pulls=pulls)
            return await asyncio.wait_for(search, PRECEDENT_SECONDS)
        except Exception as exc:
            log.warning(
                "No precedents for lane attempt %s (%s)",
                attempt,
                type(exc).__name__,
                extra=log_context("failure-memory", repo=name),
            )
            return None

    async def fix_proposal(
        self,
        name: str,
        lane: dict,
        pr: dict,
        head: str,
        checks: tuple[str, ...],
        attempt: str,
        task: dict,
        history: list[dict],
        *,
        model: str,
        env: dict[str, str],
    ) -> Outcome:
        """The evidence from ``pr``'s failing ``checks``, then the agent's proposal for
        ``head`` (the pull request's own, or the staging tip for a fix of the staging branch)."""
        assert self.fixer is not None
        try:
            evidence = await self.evidence(name, pr, checks, history)
        except (RuntimeError, httpx.HTTPError) as exc:
            return Outcome(
                "error", f"reading the failing checks for the fix failed ({failure(exc)})", started=False
            )
        await self.remember_failure(name, attempt, evidence)
        pulls = {pr["number"], *task.get("pull_requests", ())}
        precedents = await self.precedents(name, lane, attempt, pulls)
        return await self.fixer.propose(
            attempt,
            repo=name,
            head=head,
            lane=lane,
            task=task,
            evidence=evidence,
            model=model,
            env=env,
            precedents=precedents,
        )

    async def run_attempt(
        self,
        name: str,
        attempt: str,
        proposal: Awaitable[Outcome],
        push: Callable[[Outcome], Awaitable[Outcome]],
        finished: Callable[[Outcome], Awaitable[None]],
    ):
        """One fix attempt, in the background: the agent's proposal, then, under the pass's
        write lock, the push of an accepted patch and the record of how it ended. Every way
        it ends is recorded: a push under way when the worker stops is completed and
        recorded first; a stop before that records the stop. Every outcome is recorded
        through :meth:`record`, which redacts its summary."""
        outcome = Outcome("error", STOPPED)

        async def record(ended: Outcome):
            await finished(await self.record(name, dataclasses.replace(ended, charge_usd=outcome.charge_usd)))

        try:
            outcome = await proposal
            async with self.writing():
                done = asyncio.ensure_future(self.push_and_record(outcome, push, record))
                try:
                    await asyncio.shield(done)
                except asyncio.CancelledError:
                    await done
                    raise
        except asyncio.CancelledError:
            await record(Outcome("error", STOPPED, started=outcome.started))
            raise
        except Exception as exc:
            secrets = await self.redaction(name)
            log.warning(
                "Lane fix attempt %s failed: %s",
                attempt,
                failure_text(exc, secrets) if secrets is not None else type(exc).__name__,
                extra=log_context("lanes", repo=name),
            )
            await record(Outcome("error", f"the fix failed ({type(exc).__name__})", started=outcome.started))

    async def redaction(self, name: str) -> list[str] | None:
        """The repository's stored values to redact, or ``None`` when they cannot be read."""
        assert self.fixer is not None
        try:
            return await asyncio.to_thread(self.fixer.redaction, name)
        except Exception:
            return None

    async def record(self, name: str, outcome: Outcome) -> Outcome:
        """``outcome`` as a fix attempt's end may be stored, logged and served: its summary
        redacted with the repository's stored values. When they cannot be read, a summary
        that may hold the agent's text is withheld rather than kept unredacted."""
        secrets = await self.redaction(name)
        if secrets is None:
            return dataclasses.replace(outcome, summary=WITHHELD)
        return redacted(outcome, secrets)

    @staticmethod
    async def push_and_record(
        outcome: Outcome,
        push: Callable[[Outcome], Awaitable[Outcome]],
        finished: Callable[[Outcome], Awaitable[None]],
    ):
        if outcome.patch is not None:
            outcome = await push(outcome)
        await finished(outcome)

    def lane_rule_current(self, current: Pass, lane: dict) -> bool:
        """A long-running proposal must not outlive the operator's permission."""
        try:
            repo = self.store.repo(current.repo)
            config = json.loads(repo["config"])
            return (
                config == current.config
                and bool(repo["enabled"]) == current.runs_here
                and lane in repo_lanes(config)
                and bool(repo["enabled"] or config.get("watch_only"))
            )
        except (KeyError, ValueError):
            return False

    async def push_fix(
        self, current: Pass, lane: dict, number: int, head: str, attempt: str, outcome: Outcome
    ) -> Outcome:
        assert outcome.patch is not None
        assert self.fixer is not None
        if lane.get("hourly_dependabot") and not await asyncio.to_thread(
            self.lane_rule_current, current, lane
        ):
            return Outcome("refused", "Dependabot settings changed during repair")
        # The summary was redacted when read; agent text is redacted again on its way out.
        secrets = await asyncio.to_thread(self.fixer.redaction, current.repo)
        message = redact(commit_message(lane["id"], outcome.summary, attempt), secrets)
        try:
            commit = await push_changes(
                self.github,
                current.repo,
                number,
                outcome.patch,
                head=head,
                staging=lane["staging_branch"],
                message=message,
                default=current.default_branch(),
                lanes=current.lane_branches(),
                on_commit=lambda commit: self.attempt_made(current.repo, number, attempt, commit),
            )
        except HeadMoved as exc:
            return Outcome("head-moved", str(exc))
        except UnsafeBranch as exc:
            return Outcome("refused", str(exc))
        except (RuntimeError, httpx.HTTPError, OSError) as exc:
            return Outcome("error", f"pushing the fix failed ({failure(exc)})")
        return Outcome("pushed", outcome.summary, head_after=commit)

    async def fix_finished(self, name: str, number: int, attempt: str, outcome: Outcome):
        """Record how a fix attempt ended, once, and what it means for the pull request:
        ``pushed`` leaves it ``fixing`` until the new head's checks are judged, ``refused``
        parks it, anything else leaves it ``red``. An attempt that started a container uses up
        one of the pull request's attempts whatever its outcome."""
        if not await self.attempt_finished(attempt, outcome):
            return
        if outcome.outcome == "pushed":
            state, reason = "fixing", f"pushed a fix ({outcome.head_after[:7]}); waiting for its checks"
        elif outcome.outcome == "refused":
            state, reason = "parked", f"fix refused: {outcome.summary}"
        else:
            state, reason = "red", outcome.summary
        await asyncio.to_thread(
            self.store.execute,
            """UPDATE lane_prs SET state=?,reason=?,fix_attempts=fix_attempts+?,updated=?
            WHERE repo=? AND number=? AND state='fixing'""",
            (state, reason, int(outcome.started), time.time(), name, number),
        )
        self.log_once(name, number, f"fix attempt {attempt} ended {outcome.outcome}: {outcome.summary}")

    async def attempt_made(self, repo: str, number: int, attempt: str, commit: str):
        """Record the commit a running fix attempt is about to move a branch to, so that
        the head is known as my-ci's even if the answer to the move is lost."""
        await asyncio.to_thread(remember, self.store, repo, number, commit)
        await asyncio.to_thread(
            self.store.execute,
            "UPDATE lane_attempts SET head_after=? WHERE id=? AND outcome='running'",
            (commit, attempt),
        )

    async def attempt_finished(self, attempt: str, outcome: Outcome, number: int | None = None) -> bool:
        """Record the end of a running fix attempt; whether it was still running. An unknown
        cost stays charged at the ceiling it started with."""
        return await asyncio.to_thread(
            self.store.finish_lane_attempt,
            attempt,
            outcome.outcome,
            outcome.summary,
            outcome.head_after,
            number,
            outcome.charge_usd if outcome.started else 0.0,
        )

    async def expire_fixes(self, name: str):
        """Close the fix attempts a worker that stopped left running: outcome ``no-verdict``,
        cost kept, and each counts as one of its pull request's attempts (it may have spent
        money or pushed). Only attempts still ``running`` are touched."""
        found = await asyncio.to_thread(
            self.store.rows,
            """SELECT id,number,kind FROM lane_attempts WHERE repo=? AND kind IN ('fix','base-fix')
            AND outcome='running' AND finished IS NULL AND started<?""",
            (name, self.started_at),
        )
        for attempt in found:
            if attempt["id"] in self.fixes:
                continue  # This engine's own, still running.
            if not await asyncio.to_thread(
                self.store.finish_lane_attempt,
                attempt["id"],
                "no-verdict",
                CRASHED,
                "",
                None,
                None,
                expired=True,
            ):
                continue
            self.log_once(name, attempt["number"], f"fix attempt {attempt['id']} ended no-verdict: {CRASHED}")

    async def remedy(self, name: str, lane: dict, row: dict, pr: dict, diagnosis: Diagnosis):
        """Re-run the interrupted workflow runs, or update the branch, for the head they
        were decided for. The pull request is read again first, and nothing is sent when it
        changed. The attempt is recorded before the request and its outcome after: a
        refusal, or a request that got no answer, counts as this head's one attempt; a
        transient failure (``retry``) is tried again next pass."""
        number, staging = row["number"], lane["staging_branch"]
        head = pr.get("headRefOid") or ""
        rerun = diagnosis.remedy == "rerun"
        what = "re-run" if rerun else "branch update"
        try:
            now = await self.github.pull(name, number)
        except (GitHubError, httpx.HTTPError) as exc:
            why = f"reading it before the {what} failed ({failure(exc)}); the next pass tries again"
            await self.set_diagnosis(name, number, "red", f"{row['reason']}; {why}", diagnosis.klass)
            return
        changed = self.changed(now, pr, staging)
        if changed:
            why = f"{changed} before the {what}; the next pass decides again"
            await self.set_diagnosis(name, number, "red", f"{row['reason']}; {why}", diagnosis.klass)
            return
        attempt = uuid.uuid4().hex
        await asyncio.to_thread(
            self.store.execute,
            """INSERT INTO lane_attempts(id,repo,number,lane,kind,head_before,klass,checks,outcome,cost_usd,started)
            VALUES(?,?,?,?,?,?,?,?,'running',0,?)""",
            (
                attempt,
                name,
                number,
                lane["id"],
                diagnosis.remedy,
                head,
                diagnosis.klass,
                json.dumps(list(diagnosis.checks)),
                time.time(),
            ),
        )
        if rerun:
            (outcome, summary), head_after = await self.rerun(name, diagnosis.run_ids), ""
        else:
            outcome, summary, head_after = await self.update(name, number, head, staging)
        started = outcome in ("rerun-requested", "updated")
        # A started remedy stays open until its checks finish (see ``settle``).
        await asyncio.to_thread(
            self.store.execute,
            "UPDATE lane_attempts SET outcome=?,summary=?,head_after=?,finished=? WHERE id=?",
            (outcome, summary, head_after, None if started else time.time(), attempt),
        )
        if started:
            await self.set_diagnosis(name, number, "fixing", summary, diagnosis.klass)
        else:
            await self.set_diagnosis(
                name, number, "red", f"{row['reason']}; {summary}", diagnosis.klass, warning=True
            )

    async def rerun(self, name: str, run_ids: tuple[int, ...]) -> tuple[str, str]:
        """Ask GitHub to re-run the failed jobs of each workflow run: the outcome and summary."""
        for run_id in run_ids:
            try:
                await self.github.rerun_failed_jobs(name, run_id)
            except GitHubError as exc:
                if refused(exc):
                    return "error", f"GitHub refused to re-run workflow run {run_id} (HTTP {exc.status})"
                return (
                    "retry",
                    f"re-running workflow run {run_id} failed (HTTP {exc.status}); the next pass tries again",
                )
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # Nothing reached GitHub.
                return (
                    "retry",
                    f"re-running workflow run {run_id} failed ({type(exc).__name__}); the next pass tries again",
                )
            except (RuntimeError, httpx.HTTPError, OSError) as exc:
                # GitHub may have acted: the re-run is not sent again for this head.
                return "error", f"re-running workflow run {run_id} got no answer ({type(exc).__name__})"
        runs = "workflow run" + ("s" if len(run_ids) > 1 else "")
        return "rerun-requested", f"re-running failed jobs ({runs} {', '.join(map(str, run_ids))})"

    async def update(self, name: str, number: int, head: str, staging: str) -> tuple[str, str, str]:
        """Ask GitHub to update the branch from the staging branch at ``head``, then read the
        pull request back: the outcome, summary and the new head when GitHub reports one
        (it may make it later; ``settle`` reads it then)."""
        try:
            await self.github.update_branch(name, number, head)
        except GitHubError as exc:
            if exc.status == 422:
                return "head-moved", "GitHub refused to update the branch (HTTP 422)", ""
            if refused(exc):
                return "error", f"GitHub refused to update the branch (HTTP {exc.status})", ""
            return "retry", f"updating the branch failed (HTTP {exc.status}); the next pass tries again", ""
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            return (
                "retry",
                f"updating the branch failed ({type(exc).__name__}); the next pass tries again",
                "",
            )
        except (RuntimeError, httpx.HTTPError, OSError) as exc:
            return "error", f"updating the branch got no answer ({type(exc).__name__})", ""
        try:
            after = await self.github.pull(name, number)
        except (GitHubError, httpx.HTTPError):
            after = {}
        sha = (after.get("head") or {}).get("sha") or ""
        return "updated", f"updating the branch from {staging}", sha if sha != head else ""

    async def expire(self, name: str, number: int):
        """Close the open re-runs and updates on the pull request that are no longer in
        flight (see :meth:`in_flight`): started by a worker that stopped, or longer ago than
        ``ATTEMPT_IN_FLIGHT_FOR``. No verdict was seen for them, and the record says so; they
        still count as the head's one re-run or update."""
        since = max(self.started_at, time.time() - ATTEMPT_IN_FLIGHT_FOR)
        found = await asyncio.to_thread(
            self.store.rows,
            """SELECT id,summary,started FROM lane_attempts WHERE repo=? AND number=? AND finished IS NULL
            AND started<? AND kind IN ('rerun','update')""",
            (name, number, since),
        )
        for attempt in found:
            why = (
                "the worker that started it stopped"
                if attempt["started"] < self.started_at
                else f"its checks had not finished after {ATTEMPT_IN_FLIGHT_FOR // 60} minutes"
            )
            summary = "; ".join(filter(None, [attempt["summary"], f"no verdict was seen in time: {why}"]))
            await asyncio.to_thread(
                self.store.execute,
                "UPDATE lane_attempts SET outcome='no-verdict',summary=?,finished=? WHERE id=?",
                (summary, time.time(), attempt["id"]),
            )
            self.log_once(name, number, f"an attempt ended without a verdict: {summary}", warning=True)

    async def settle(self, name: str, lane: dict, row: dict, pr: dict | None):
        """End this worker's open re-run or update on a ``fixing`` pull request once there is
        a verdict to judge: the pull request is no longer open, its head moved on, or the
        head the remedy is about has no pending check the lane requires. An update's new
        head is recorded in ``head_after`` as soon as it is read, so ``track`` never takes
        it for someone else's push."""
        since = max(self.started_at, time.time() - ATTEMPT_IN_FLIGHT_FOR)
        found = await asyncio.to_thread(
            self.store.rows,
            """SELECT * FROM lane_attempts WHERE repo=? AND number=? AND finished IS NULL
            AND started>=? AND kind IN ('rerun','update') ORDER BY started DESC LIMIT 1""",
            (name, row["number"], since),
        )
        if not found:
            return
        attempt = found[0]
        if pr is not None:
            head = pr.get("headRefOid") or ""
            expected = attempt["head_after"] or attempt["head_before"]
            if attempt["kind"] == "update" and not attempt["head_after"]:
                if head == attempt["head_before"]:
                    return  # GitHub has not made the new head yet.
                expected = head
                await asyncio.to_thread(
                    self.store.execute,
                    "UPDATE lane_attempts SET head_after=? WHERE id=?",
                    (head, attempt["id"]),
                )
            if head == expected:
                checks, complete = required(pr, lane)
                if not complete or any(outcome == "PENDING" for _, _, outcome in checks):
                    return
        await asyncio.to_thread(
            self.store.execute, "UPDATE lane_attempts SET finished=? WHERE id=?", (time.time(), attempt["id"])
        )
        self.log_once(name, row["number"], f"the {attempt['kind']} attempt ended; judged again next pass")

    async def merge(self, current: Pass):
        """Merge the first green pull request of each lane into its staging branch. After a
        merge request whose outcome is not a GitHub refusal, the staging branch may have
        moved, so the lane's other green pull requests wait for the next pass (spec §1.1)."""
        name = current.repo
        lanes = {lane["id"]: lane for lane in current.lanes}
        # A staging branch whose reset after a squash or rebase promotion is still pending
        # takes no merge: it would land on history the target no longer has.
        resets = (await asyncio.to_thread(self.store.lane_promotion_work, name))["reset"]
        for lane_id, prs in current.green.items():
            requested = None
            for pr in prs:
                if lane_id in resets:
                    reason = "waiting for the staging branch's reset after the last promotion"
                    current.errors.setdefault(lane_id, f"merges {reason}")
                    await self.set_state(name, pr["number"], "green", reason)
                elif requested is not None:
                    reason = f"#{requested} merged first; checking again next interval"
                    await self.set_state(name, pr["number"], "green", reason)
                elif await self.merge_pr(current, lanes[lane_id], pr):
                    requested = pr["number"]
        for lane, pr in current.green_promotions:
            await self.merge_pr(current, lane, pr, promotion=True)

    async def refresh_refusal(
        self, current: Pass, lane: dict, pr: dict, *, promotion: bool, method: str
    ) -> str | None:
        """GitHub pins only the head SHA. Recheck all other conditions after the act step."""
        name, number = current.repo, pr["number"]
        repository, candidates = await self.github.lane_candidates(name)
        fresh = next((item for item in candidates if item["number"] == number), None)
        if not fresh:
            return "pull request no longer listed as open"
        if repository.get("viewerPermission") == "ADMIN":
            self.log_once(name, 0, ADMIN_WARNING, warning=True)
        if repository.get("viewerPermission") not in WRITE_PERMISSIONS:
            return "GitHub no longer confirms write permission"
        if (repository.get("defaultBranchRef") or {}).get("name") != current.default_branch():
            return "repository default branch changed"
        for key in ("headRefName", "headRefOid", "baseRefName", "baseRefOid", "labels"):
            if not fresh.get(key) or fresh[key] != pr.get(key):
                return f"pull request {key} changed or unavailable"
        if not await asyncio.to_thread(self.lane_rule_current, current, lane):
            return "lane settings changed"
        if lane.get("hourly_dependabot") and not lane["dependabot_auto_merge"]:
            return "Dependabot automatic merging is off"
        if not promotion and number not in current.syncs and number not in current.base_fixes:
            if not any(matches(fresh, rule) for rule in lane["match"]):
                return "no longer matches the lane"
        local = None
        if current.runs_here:
            local = local_refusal(
                await self.latest_run(name, number),
                head=fresh["headRefOid"],
                base=fresh["baseRefOid"],
                review=bool(current.config.get("review")),
                threshold=current.config.get("review_failure_threshold") or "major",
            )
        if refusal := await approval_refusal(self.store, self.github, name, fresh):
            return refusal
        if promotion:
            return promotion_refusal(
                fresh,
                lane,
                target=pr["baseRefName"],
                repo=name,
                repository=repository,
                local=local,
                require_my_ci=current.runs_here,
            )
        return lane_refusal(
            fresh,
            {**lane, "merge": {**lane["merge"], "method": method}},
            repo=name,
            repository=repository,
            local=local,
            require_my_ci=current.runs_here,
        )

    async def merge_pr(self, current: Pass, lane: dict, pr: dict, *, promotion: bool = False) -> bool:
        """Merge one green pull request at the head the gate passed. It counts as merged
        only when GitHub reads it back as merged into the staging branch. Returns whether
        the request may have changed the staging branch, that is, whether GitHub did not
        refuse it. Until its outcome is read, the request is stored, so a later pass that
        finds the pull request merged still does the merge's bookkeeping (``track_closed``).
        A ``promotion`` is merged into its target branch with the promotion's method, and
        its head branch is left to ``promote``, which deletes it after the sync-back."""
        name, number = current.repo, pr["number"]
        staging = (pr.get("baseRefName") or "") if promotion else lane["staging_branch"]
        # A sync pull request is always merged with a merge commit (spec §10.5) and its
        # snapshot branch is left to ``promote``.
        sync = number in current.syncs
        method = "merge" if sync else lane["promote" if promotion else "merge"]["method"]
        head = pr.get("headRefOid") or ""
        try:
            refusal = await self.refresh_refusal(current, lane, pr, promotion=promotion, method=method)
        except (RuntimeError, httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
            refusal = f"could not refresh merge conditions ({type(exc).__name__})"
        if refusal:
            await self.set_state(name, number, "waiting", refusal)
            return False
        decision = {"pr": number, "title": pr.get("title") or "", "head": head, "merged": False}
        current.decisions.setdefault(lane["id"], []).append(decision)
        current.merge_requests[str(number)] = {"head": head, "lane": lane["id"], "at": time.time()}
        await self.save_merge_requests(current)
        try:
            await self.github.merge(name, number, head, method)
        except GitHubError as exc:
            # Refused, or failed before GitHub acted: nothing landed, and nothing is
            # remembered, so the next pass decides again.
            current.merge_requests.pop(str(number), None)
            await self.save_merge_requests(current)
            decision["reason"] = behind_refusal(exc.status) if sync and exc.behind else merge_error(exc, name)
            # A sync GitHub refuses for good (required approvals, say) is red, so ``promote``
            # pauses the lane naming it instead of the merge being sent every pass.
            permanent = sync and ((exc.status == 405 and not exc.retryable) or refused(exc))
            await self.set_state(
                name, number, "red" if permanent else "green", decision["reason"], warning=True
            )
            return False
        except (RuntimeError, httpx.HTTPError, OSError) as exc:
            # The outcome is unknown: GitHub's own state below decides.
            self.log_once(name, number, f"merge request got no answer ({type(exc).__name__})", warning=True)
        try:
            after = await self.github.pull(name, number)
        except (GitHubError, httpx.HTTPError) as exc:
            detail = f"HTTP {exc.status}" if isinstance(exc, GitHubError) else type(exc).__name__
            decision["reason"] = (
                f"merge requested; reading it back failed ({detail}); checking again next interval"
            )
            await self.set_state(name, number, "green", decision["reason"], warning=True)
            return True
        if not after.get("merged"):
            # A merge queue accepts the request without merging; only GitHub's state counts.
            decision["reason"] = (
                f"merge requested; GitHub says {str(after.get('state') or 'unknown').upper()}"
            )
            await self.set_state(name, number, "green", decision["reason"])
            return True
        current.merge_requests.pop(str(number), None)
        await self.save_merge_requests(current)
        base = (after.get("base") or {}).get("ref") or ""
        decision["merge"] = after.get("merge_commit_sha") or ""
        if base != staging:
            # Someone changed its base between the candidate read and the merge.
            decision["reason"] = f"merged into {base or 'an unknown branch'} outside the lane"
            await self.set_state(name, number, "released", decision["reason"], warning=True)
            await self.merged(current, lane, number, pr, decision, delete=False)
            return True
        decision.update(merged=True, reason=f"merged into {staging}")
        await self.set_state(name, number, "merged", decision["reason"])
        await self.merged(current, lane, number, pr, decision, delete=not (promotion or sync))
        return True

    async def merged(self, current: Pass, lane: dict, number: int, pr: dict, decision: dict, *, delete: bool):
        """What follows a merge the lane asked for, once GitHub reports it merged: the
        dashboard's open-PR row goes, the merge is recorded, the head branch is deleted
        under the shared rules when ``delete`` and the lane says so, and the controller is
        woken. A failed deletion is recorded as the branch note; the merge stands."""
        name = current.repo
        log.info(
            "Lanes %s #%s %s at head %s",
            name,
            number,
            decision["reason"],
            str(decision["head"])[:12],
            extra=log_context("merge", repo=name, pr=number, merge=decision["merge"]),
        )
        await asyncio.to_thread(
            self.store.execute, "DELETE FROM prs WHERE repo=? AND number=?", (name, number)
        )
        await asyncio.to_thread(self.store.record_dashboard_pr_status, name, number, True)
        branch = pr.get("headRefName") or ""
        unsafe = unsafe_branch(branch, default=current.default_branch(), lanes=current.lane_branches())
        if delete and lane["merge"]["delete_branch"] and unsafe:
            decision["branch"] = f"branch {branch} kept: {unsafe}"
        elif delete and lane["merge"]["delete_branch"]:
            try:
                decision["branch"] = await delete_merged_branch(
                    self.github,
                    name,
                    pr,
                    current.repository,
                    current.bases(),
                    protected=current.lane_branches(),
                )
            except Exception as exc:
                decision["branch"] = (
                    f"branch {pr.get('headRefName') or ''} kept: deleting it failed ({type(exc).__name__})"
                )
                self.log_once(name, number, decision["branch"], warning=True)
        if self.on_merged:
            self.on_merged()

    async def set_state(self, name: str, number: int, state: str, reason: str, *, warning: bool = False):
        await asyncio.to_thread(self.store.set_lane_pr_state, name, number, state, reason)
        self.log_once(name, number, f"{state}: {reason}", warning=warning)

    async def set_diagnosis(
        self, name: str, number: int, state: str, reason: str, klass: str, *, warning: bool = False
    ):
        await asyncio.to_thread(
            self.store.execute,
            "UPDATE lane_prs SET state=?,reason=?,klass=?,updated=? WHERE repo=? AND number=?",
            (state, reason, klass, time.time(), name, number),
        )
        self.log_once(name, number, f"{state} ({klass}): {reason}", warning=warning)

    async def promote(self, current: Pass):
        """Open, settle and clean up each lane's promotion pull request (spec §10)."""
        await LanePromoter(self, current).run()

    def log_once(self, name: str, number: int, message: str, *, warning: bool = False):
        if self.logged.get((name, number)) == message:
            return
        self.logged[(name, number)] = message
        (log.warning if warning else log.info)(
            "Lanes %s%s %s",
            name,
            f" #{number}" if number else "",
            message,
            extra=log_context("lanes", repo=name, pr=number or None),
        )


def fingerprint(lane: dict) -> str:
    """Changes whenever anything in the lane's rule changes."""
    return hashlib.sha256(json.dumps(lane, sort_keys=True).encode()).hexdigest()[:16]
