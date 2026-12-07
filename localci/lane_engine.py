"""Run the lanes: route matching pull requests to each lane's staging branch, follow
their checks, and merge the green ones there.

The execution worker runs :meth:`LaneEngine.loop`, so exactly one process acts for a lane.
Every interval it reads the open pull requests of each repository that has an enabled,
unpaused lane, once, and runs the steps of a pass in order: ``route``, ``track``, ``act``,
``merge``, ``promote`` (:mod:`localci.lane_promote`). ``act`` is a placeholder a later
lane stage fills in.

A lane works on a repository my-ci only watches. It never queues a run, never lifts the
hold on bot-authored pull requests and never holds ``Controller.lock``. Every change it
asks GitHub for is read back, and only what GitHub reports afterwards is recorded.
"""

import asyncio
import hashlib
import json
import logging
import time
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
# An attempt open longer than this is not in flight: the fix container's wall-clock limit
# (spec §9.1) is 20 minutes, so its worker stopped tending it.
ATTEMPT_IN_FLIGHT_FOR = 3600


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

    async def in_flight(self, name: str, number: int) -> bool:
        """Whether a lane attempt on the pull request is in flight: a ``lane_attempts`` row
        for it with no ``finished`` time, started by this engine (not before it started)
        and less than ``ATTEMPT_IN_FLIGHT_FOR`` seconds ago."""
        since = max(self.started_at, time.time() - ATTEMPT_IN_FLIGHT_FOR)
        return await asyncio.to_thread(self.store.lane_attempt_open, name, number, since)

    async def save_merge_requests(self, current: Pass):
        await asyncio.to_thread(self.store.save_lane_merge_requests, current.repo, current.merge_requests)

    async def track_open(self, current: Pass, lane: dict, row: dict, pr: dict, tips: dict[str, str]):
        name, number = current.repo, pr["number"]
        # Still open: an earlier merge request did not merge it.
        current.merge_requests.pop(str(number), None)
        head = pr.get("headRefOid") or ""
        # A head no lane attempt made: someone else changed the pull request (spec §4).
        pushed = head != row["head"] and not await asyncio.to_thread(
            self.store.lane_attempt_head, name, number, head
        )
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
        """Diagnose a red pull request and apply a remedy (not active yet)."""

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
