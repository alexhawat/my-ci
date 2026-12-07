"""Run the lanes: route matching pull requests to each lane's staging branch, follow
their checks, and merge the green ones there.

The execution worker runs :meth:`LaneEngine.loop`, so exactly one process acts for a lane.
Every interval it reads the open pull requests of each repository that has an enabled,
unpaused lane, once, and runs the steps of a pass in order: ``route``, ``track``, ``act``,
``merge``, ``promote``. ``act`` diagnoses red pull requests and applies the remedies that
need no agent; ``promote`` (:mod:`localci.lane_promote`) opens, watches and finalises the
promotion of the staging branch. Fixing with an agent is a placeholder a later lane stage
fills in.

A lane works on a repository my-ci only watches. It never queues a run, never lifts the
hold on bot-authored pull requests and never holds ``Controller.lock``. Every change it
asks GitHub for is read back, and only what GitHub reports afterwards is recorded.
"""

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import httpx

from localci.auto_merge import (
    MERGE_ALLOWED,
    WRITE_PERMISSIONS,
    delete_merged_branch,
    local_refusal,
    merge_error,
)
from localci.github import GitHubError
from localci.lane_diagnose import MAX_UPDATES, Diagnosis, classify, required, rerunnable
from localci.lane_promote import LanePromoter, promotion_refusal, promotion_state
from localci.lanes import author_login, lane_for, lane_refusal, lane_state, matches, repo_lanes
from localci.log_context import log_context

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
# An attempt open longer than this is not in flight: the fix container's wall-clock limit
# (spec §9.1) is 20 minutes, so its worker stopped tending it.
ATTEMPT_IN_FLIGHT_FOR = 3600
# What ``act`` adds to the reason of a red pull request it cannot help without an agent.
NO_FIX = "no automatic fix: fixing is off for this lane"
NO_FIXER = "no automatic fix: fixing is not active yet"
PENDING_NOTE = "diagnosis waits for pending checks and GitHub's mergeability"


def failure(exc: Exception) -> str:
    """A failed read in words, without GitHub's or the network's own text."""
    if isinstance(exc, GitHubError):
        return f"HTTP {exc.status}"
    return str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__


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
    # Merge requests sent whose outcome is not read yet, by number (see ``merge_pr``).
    merge_requests: dict[str, dict] = field(default_factory=dict)
    # Green promotion pull requests of lanes with ``promote.auto_merge``, with their lane.
    green_promotions: list[tuple[dict, dict]] = field(default_factory=list)
    # Per lane, when it may open its next promotion (see ``lane_promote.next_promotion``).
    next_promotion: dict[str, float | None] = field(default_factory=dict)

    def bases(self) -> set[str]:
        """The base branches of the open pull requests, for the branch-deletion rules."""
        return {pr.get("baseRefName") or "" for pr in self.prs}

    def active(self, lane: dict) -> bool:
        return lane["enabled"] and not lane["paused"]

    def refuse(self, lane: dict, number: int, reason: str) -> dict:
        decision = {"pr": number, "reason": reason}
        self.decisions.setdefault(lane["id"], []).append(decision)
        return decision


class LaneEngine:
    def __init__(
        self,
        store,
        github,
        runner_factory,
        *,
        on_merged: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        wall_clock: Callable[[], float] = time.time,
    ):
        self.store, self.github = store, github
        # Every promotion time (stamp, interval, created, finished) comes from it.
        self.wall_clock = wall_clock
        # Starts fix containers; the fix stage is not active yet, so nothing calls it.
        self.runner_factory = runner_factory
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
        while True:
            try:
                await self.tick()
            except Exception:
                log.warning("Lane pass failed", exc_info=True, extra=log_context("lanes"))
            # Short, so a changed interval or newly enabled lane applies quickly.
            await self.sleep(1)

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
        if permission not in WRITE_PERMISSIONS:
            message = MISSING_PERMISSION.format(repo=name, permission=permission)
            self.log_once(name, 0, message, warning=True)
            return {"error": message, "permission": message, "lanes": await self.summary(current)}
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
            if not target:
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
                elif base != row["base"]:
                    await self.release(name, number, f"base changed to {base or 'an unknown branch'}")
                continue
            head_repo = (pr.get("headRepository") or {}).get("nameWithOwner") or ""
            if (
                pr.get("isDraft")
                or pr.get("isCrossRepository") is not False
                or head_repo.casefold() != name.casefold()
                # my-ci's own promotion and fix branches never go to a staging branch.
                or (pr.get("headRefName") or "").startswith(("promote/", "lane-fix/"))
            ):
                continue
            lane = lane_for(pr, current.lanes)
            if lane is None or lane["id"] not in targets:
                continue  # No lane, or one that is paused, disabled or cannot route.
            if base == lane["staging_branch"]:
                # The author, or Dependabot's target-branch, already put it there.
                await self.routed(current, pr, lane)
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
        base = (now.get("base") or {}).get("ref") or ""
        if now.get("state") != "open":
            return "it was closed"
        if now.get("draft") is not False:
            return "it became a draft"
        if base != target:
            return f"its base changed to {base or 'an unknown branch'}"
        if (now.get("head") or {}).get("sha") != pr.get("headRefOid"):
            return "its head moved"
        return ""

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
        """Give each routed pull request of an active lane a state and a reason (spec §4):
        from the gate while it is open, from GitHub's own record once it is not. A
        ``fixing`` row is left alone while its attempt is in flight (see :meth:`in_flight`)."""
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
            if row["kind"] in ("routed", "promotion")
            and row["state"] not in FINISHED
            and row["lane"] in lanes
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
                # A promotion that is no longer open is settled by ``promote``.
                if row["kind"] == "routed":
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
        """Whether a lane attempt on the pull request is in flight: a ``lane_attempts`` row
        for it with no ``finished`` time, started by this engine (not before it started)
        and less than ``ATTEMPT_IN_FLIGHT_FOR`` seconds ago."""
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
        # A promotion is gated against its target branch with the promotion's method.
        promotion = row["kind"] == "promotion"
        base = row["base"] if promotion else lane["staging_branch"]
        method = lane["promote" if promotion else "merge"]["method"]
        if row["state"] == "parked" and not pushed:
            state, reason = "parked", row["reason"]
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
                    lane,
                    repo=name,
                    repository=current.repository,
                    local=local,
                    require_my_ci=current.runs_here,
                )
                state, reason = lane_state(pr, lane, refusal)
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
        if state == "green" and not promotion:
            current.green.setdefault(lane["id"], []).append(pr)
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
        list, and a branch update would change the frozen snapshot. Diagnosing and fixing it
        on its snapshot branch (spec §10.3) is for the fixing stage."""
        name = current.repo
        lanes = {lane["id"]: lane for lane in current.lanes if current.active(lane)}
        candidates = {pr["number"]: pr for pr in current.prs}
        rows = [
            row
            for row in await asyncio.to_thread(self.store.lane_prs, name)
            if row["kind"] == "routed" and row["lane"] in lanes and row["state"] not in FINISHED
        ]
        for row in rows:
            await self.expire(name, row["number"])
            if row["state"] == "fixing":
                await self.settle(name, lanes[row["lane"]], row, candidates.get(row["number"]))
        # The staging tip's checks, read once per lane per pass, or why they are unreadable.
        tips: dict[str, dict | str] = {}
        for row in rows:
            pr = candidates.get(row["number"])
            if row["state"] != "red" or pr is None or row["number"] in current.routed:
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
            await self.diagnosed(name, lane, row, pr, diagnosis)

    async def attempts(self, name: str, number: int) -> list[dict]:
        return await asyncio.to_thread(
            self.store.rows,
            "SELECT * FROM lane_attempts WHERE repo=? AND number=? ORDER BY started,rowid",
            (name, number),
        )

    async def diagnosed(self, name: str, lane: dict, row: dict, pr: dict, diagnosis: Diagnosis):
        """Record the class and what follows from it; apply the remedy that needs no agent."""
        number, staging = row["number"], lane["staging_branch"]
        if diagnosis.remedy in ("rerun", "update"):
            await self.remedy(name, lane, row, pr, diagnosis)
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
        for lane_id, prs in current.green.items():
            requested = None
            for pr in prs:
                if requested is not None:
                    reason = f"#{requested} merged first; checking again next interval"
                    await self.set_state(name, pr["number"], "green", reason)
                elif await self.merge_pr(current, lanes[lane_id], pr):
                    requested = pr["number"]
        for lane, pr in current.green_promotions:
            await self.merge_pr(current, lane, pr, promotion=True)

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
        method = lane["promote" if promotion else "merge"]["method"]
        head = pr.get("headRefOid") or ""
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
            decision["reason"] = merge_error(exc, name)
            await self.set_state(name, number, "green", decision["reason"], warning=True)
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
        await self.merged(current, lane, number, pr, decision, delete=not promotion)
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
        if delete and lane["merge"]["delete_branch"]:
            try:
                decision["branch"] = await delete_merged_branch(
                    self.github, name, pr, current.repository, current.bases()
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
