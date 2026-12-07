"""Run the lanes: route matching pull requests to each lane's staging branch.

The execution worker runs :meth:`LaneEngine.loop`, so exactly one process acts for a lane.
Every interval it reads the open pull requests of each repository that has an enabled,
unpaused lane, once, and runs the steps of a pass in order: ``route``, ``track``, ``act``,
``merge``, ``promote``. Only ``route`` acts so far; the other steps are placeholders the
later lane stages fill in.

A lane works on a repository my-ci only watches. It never queues a run, never lifts the
hold on bot-authored pull requests and never holds ``Controller.lock``. Every change it
asks GitHub for is read back, and only what GitHub reports afterwards is recorded.
"""

import asyncio
import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from localci.auto_merge import WRITE_PERMISSIONS
from localci.github import GitHubError
from localci.lanes import author_login, lane_for, matches, repo_lanes
from localci.log_context import log_context

log = logging.getLogger(__name__)

MISSING_PERMISSION = (
    "lanes do nothing: the GitHub login my-ci uses cannot write to {repo}. Lanes need write access to "
    "the repository: Contents and Pull requests: Read and write for a fine-grained token, or the repo "
    "scope for a classic token. Grant it to that login on the worker host; my-ci does not add "
    "credentials. GitHub reports {permission} access."
)
UNWATCHED = "my-ci neither runs nor watches {repo}; its lanes do nothing until it does"


@dataclass
class Pass:
    """One repository's pass: the candidate read every step decides from, and what the
    steps found per lane."""

    repo: str
    repository: dict
    prs: list[dict]
    lanes: list[dict]
    errors: dict[str, str] = field(default_factory=dict)
    decisions: dict[str, list[dict]] = field(default_factory=dict)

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
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.store, self.github = store, github
        # Starts fix containers; the fix stage is not active yet, so nothing calls it.
        self.runner_factory = runner_factory
        self.clock, self.sleep = clock, sleep
        self.last_started: float | None = None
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
        repos = await asyncio.to_thread(self.store.rows, "SELECT name,config FROM repos ORDER BY name")
        watched = {repo["name"] for repo in await asyncio.to_thread(self.store.watched_repos)}
        for repo in repos:
            name = repo["name"]
            try:
                lanes = repo_lanes(json.loads(repo["config"]))
            except ValueError:
                continue  # Unreadable config: no lanes.
            if not any(lane["enabled"] and not lane["paused"] for lane in lanes):
                continue
            if name not in watched:
                message = UNWATCHED.format(repo=name)
                self.log_once(name, 0, message)
                result = {"error": message, "permission": "", "lanes": {}}
            else:
                try:
                    result = await self.repository(name, lanes)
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

    async def repository(self, name: str, lanes: list[dict]) -> dict:
        repository, prs = await self.github.lane_candidates(name)
        current = Pass(name, repository, prs, lanes)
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
        return {
            lane["id"]: {
                "error": current.errors.get(lane["id"], ""),
                "counts": dict(Counter(row["state"] for row in rows if row["lane"] == lane["id"])),
                "decisions": current.decisions.get(lane["id"], []),
                "next_promotion": None,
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
            ):
                continue
            lane = lane_for(pr, current.lanes)
            if lane is None or lane["id"] not in targets:
                continue  # No lane, or one that is paused, disabled or cannot route.
            if base == lane["staging_branch"]:
                # The author, or Dependabot's target-branch, already put it there.
                await self.routed(name, pr, lane)
            elif base == targets[lane["id"]]:
                moves.setdefault(lane["id"], []).append(pr)
        for lane_id, prs in moves.items():
            lane = lanes[lane_id]
            if not await self.staging_branch(current, lane, targets[lane_id]):
                continue
            for pr in prs:
                await self.retarget(current, lane, pr)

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

    async def retarget(self, current: Pass, lane: dict, pr: dict):
        name, number, staging = current.repo, pr["number"], lane["staging_branch"]
        try:
            reported = await self.github.retarget(name, number, staging)
        except GitHubError as exc:
            reason = f"not routed: GitHub refused to retarget it to {staging} (HTTP {exc.status})"
            self.log_once(name, number, current.refuse(lane, number, reason)["reason"], warning=True)
            return
        if reported != staging:
            reason = f"not routed: GitHub still reports base {reported or 'unknown'} after the retarget"
            self.log_once(name, number, current.refuse(lane, number, reason)["reason"], warning=True)
            return
        await self.routed(name, pr, lane)

    async def routed(self, name: str, pr: dict, lane: dict):
        number = pr["number"]
        await asyncio.to_thread(
            self.store.upsert_lane_pr,
            name,
            number,
            lane=lane["id"],
            state="waiting",
            head=pr.get("headRefOid") or "",
            base=lane["staging_branch"],
            title=pr.get("title") or "",
            author=author_login(pr),
        )
        self.log_once(name, number, f"routed to {lane['staging_branch']} by lane {lane['id']}")

    async def release(self, name: str, number: int, reason: str):
        await asyncio.to_thread(self.store.set_lane_pr_state, name, number, "released", reason)
        self.log_once(name, number, f"released: {reason}")

    async def track(self, current: Pass):
        """Follow each routed pull request's checks (not active yet)."""

    async def act(self, current: Pass):
        """Diagnose a red pull request and apply a remedy (not active yet)."""

    async def merge(self, current: Pass):
        """Merge a green pull request into the staging branch (not active yet)."""

    async def promote(self, current: Pass):
        """Open the promotion pull request into the target branch (not active yet)."""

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
