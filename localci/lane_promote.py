"""Promote a lane's staging branch to its target branch (spec §10).

Every ``promote.every_hours`` a lane whose staging branch is ahead of its target creates a
snapshot branch ``promote/<staging>-<YYYYMMDD-HHMM>`` at the staging tip and opens one pull
request from it to the target. The snapshot, not the staging branch, is the pull request's
head, so lane merges that land meanwhile restart neither its checks nor its review.

Intervals are counted from the stored ``lane_promotions.created`` wall-clock times, never
from process state, so a restarted worker opens no second promotion. Work started on
GitHub but not yet recorded (a snapshot branch whose pull request is not read back yet) is
stored before the write and finished by a later pass (:class:`LanePromoter`).
"""

import asyncio
import logging
import re
import time
from typing import TYPE_CHECKING

import httpx

from localci.auto_merge import delete_merged_branch, head_refusal
from localci.github import GitHubError
from localci.lanes import lane_state

if TYPE_CHECKING:
    from localci.lane_engine import LaneEngine, Pass

log = logging.getLogger(__name__)

READY = "ready; waiting for the operator to merge"
NOT_AHEAD = "nothing to promote: {staging} is not ahead of the target branch"
# Pull requests listed in a promotion's body; the rest are counted.
MAX_LISTED = 60
# Snapshot names tried for one stamp: the stamp itself, then ``-2`` to ``-9``.
MAX_NAMES = 9
# CommonMark's backslash-escapable characters: all ASCII punctuation.
PUNCTUATION = re.compile(r"([!-/:-@\[-`{-~])")


def due(
    lane: dict,
    promotions: list[dict],
    rows: list[dict],
    *,
    ahead_by: int,
    now: float,
    requested: bool = False,
) -> str | None:
    """None when the lane should open a promotion now, else why not (spec §10.1).

    ``promotions`` are ``lane_promotions`` rows and ``rows`` ``lane_prs`` rows (any lane);
    ``ahead_by`` is GitHub's count of staging commits the target lacks. An operator's
    promote-now (``requested``) skips only the interval. Never reads the clock."""
    lane_id, promote = lane["id"], lane["promote"]
    if not lane["enabled"]:
        return "the lane is off"
    if lane["paused"]:
        return "the lane is paused"
    if not promote["enabled"]:
        return "promotion is off for this lane"
    own = [row for row in promotions if row["lane"] == lane_id]
    for row in own:
        if row["state"] == "open":
            return f"promotion #{row['number']} is open"
    for row in rows:
        if row["lane"] == lane_id and row["kind"] == "base-fix" and row["state"] == "fixing":
            return f"waiting for the staging-branch fix #{row['number']}"
    if ahead_by <= 0:
        return NOT_AHEAD.format(staging=lane["staging_branch"])
    hours = promote["every_hours"]
    if not requested and own and now - max(row["created"] for row in own) < hours * 3600:
        return f"the last promotion was opened less than {hours} h ago"
    return None


def next_promotion(lane: dict, promotions: list[dict], *, ahead_by: int | None, now: float) -> float | None:
    """When the lane may open its next promotion: None while one is open, while it cannot
    promote, or when the staging branch is known not to be ahead; ``now`` when it has
    never promoted (and is known to be ahead); else the last promotion's creation plus
    the interval."""
    if not lane["enabled"] or lane["paused"] or not lane["promote"]["enabled"]:
        return None
    own = [row for row in promotions if row["lane"] == lane["id"]]
    if any(row["state"] == "open" for row in own) or (ahead_by is not None and ahead_by <= 0):
        return None
    if not own:
        return now if ahead_by else None
    return max(row["created"] for row in own) + lane["promote"]["every_hours"] * 3600


def snapshot_name(staging: str, created: float, attempt: int) -> str:
    """``promote/<staging>-<YYYYMMDD-HHMM>`` in UTC, with ``-<attempt>`` from the second."""
    name = f"promote/{staging}-{time.strftime('%Y%m%d-%H%M', time.gmtime(created))}"
    return name if attempt == 1 else f"{name}-{attempt}"


def escape(text: str) -> str:
    """One line of plain text for Markdown: whitespace runs collapsed, punctuation escaped."""
    return PUNCTUATION.sub(r"\\\1", " ".join(text.split()))


def included_rows(lane_id: str, promotions: list[dict], rows: list[dict]) -> list[dict]:
    """The lane's pull requests merged into the staging branch since its last merged
    promotion was opened, by number. A promotion that closed unmerged carried nothing to
    the target, so it does not cut the list."""
    merged = [row["created"] for row in promotions if row["lane"] == lane_id and row["state"] == "merged"]
    since = max(merged, default=None)
    return sorted(
        (
            row
            for row in rows
            if row["lane"] == lane_id
            and row["kind"] in ("routed", "base-fix")
            and row["state"] == "merged"
            and (since is None or row["updated"] > since)
        ),
        key=lambda row: row["number"],
    )


def promotion_title(lane_id: str, staging: str, count: int) -> str:
    return f"chore({lane_id}): promote {staging} ({count} pull request{'' if count == 1 else 's'})"


def promotion_body(staging: str, target: str, branch: str, sha: str, rows: list[dict]) -> str:
    intro = f"Promotes `{staging}` to `{target}` from the snapshot branch `{branch}` at {sha}."
    if not rows:
        return f"{intro}\n\nNo lane pull request was merged into `{staging}` since the last promotion."
    # Authors without ``@``, so the body mentions nobody.
    lines = [
        f"- #{row['number']} {escape(row['title'])} by {escape(row['author'])}" for row in rows[:MAX_LISTED]
    ]
    if len(rows) > MAX_LISTED:
        lines.append(f"- and {len(rows) - MAX_LISTED} more")
    return "\n".join([intro, "", f"Merged into `{staging}` since the last promotion:", "", *lines])


def promotion_refusal(
    pr: dict,
    lane: dict,
    *,
    target: str,
    repo: str,
    repository: dict,
    local: str | None = None,
    require_my_ci: bool = False,
) -> str | None:
    """Why the lane must not merge its promotion pull request, or None when it may: the
    gate of :func:`localci.lanes.lane_refusal` with the target branch as base, the
    promotion's merge method and no ignored checks (spec §10.3)."""
    if pr.get("baseRefName") != target:
        return f"targets {pr.get('baseRefName') or 'an unknown branch'}, not the target branch {target}"
    return head_refusal(
        pr,
        repo=repo,
        repository=repository,
        method=lane["promote"]["method"],
        local=local,
        require_my_ci=require_my_ci,
    )


def promotion_state(pr: dict, lane: dict, refusal: str | None) -> tuple[str, str]:
    """The state and reason of a promotion pull request, as :func:`localci.lanes.lane_state`
    gives them for a lane that ignores no check. Without ``promote.auto_merge`` a green
    promotion waits for the operator."""
    state, reason = lane_state(pr, {**lane, "green": {**lane["green"], "ignore_checks": []}}, refusal)
    if state == "green" and not lane["promote"]["auto_merge"]:
        reason = READY
    return state, reason


def failure(exc: Exception) -> str:
    if isinstance(exc, GitHubError):
        return f"HTTP {exc.status}"
    return str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__


class LanePromoter:
    """The ``promote`` step of one repository's lane pass. Per active lane with
    ``promote.enabled``: finish the branch work earlier passes left, settle an open
    promotion once it is no longer open, or open a new one when the lane is due."""

    def __init__(self, engine: "LaneEngine", current: "Pass"):
        self.engine, self.current = engine, current
        self.store, self.github, self.repo = engine.store, engine.github, current.repo
        self.now = engine.wall_clock()
        self.work: dict[str, dict] = {}
        self.requests: set[str] = set()
        # GitHub's ahead_by per lane, when this pass compared.
        self.ahead: dict[str, int] = {}

    async def run(self):
        self.work = await asyncio.to_thread(self.store.lane_promotion_work, self.repo)
        self.requests = await asyncio.to_thread(self.store.lane_promotion_requests, self.repo)
        default = (self.current.repository.get("defaultBranchRef") or {}).get("name") or ""
        for lane in self.current.lanes:
            target = lane["target_branch"] or default
            # A lane that cannot route (no target) has its error from ``route``.
            if not self.current.active(lane) or not lane["promote"]["enabled"]:
                continue
            if not target or target == lane["staging_branch"]:
                continue
            try:
                await self.lane(lane, target)
            except (RuntimeError, httpx.HTTPError) as exc:
                message = f"promotion: {failure(exc)}; the next pass tries again"
                self.current.errors.setdefault(lane["id"], message)
                self.engine.log_once(self.repo, 0, f"lane {lane['id']} {message}", warning=True)
        promotions = await asyncio.to_thread(self.store.lane_promotions, self.repo)
        for lane in self.current.lanes:
            self.current.next_promotion[lane["id"]] = next_promotion(
                lane, promotions, ahead_by=self.ahead.get(lane["id"]), now=self.now
            )

    async def save(self):
        await asyncio.to_thread(self.store.save_lane_promotion_work, self.repo, self.work)

    async def lane(self, lane: dict, target: str):
        lane_id = lane["id"]
        promotions = await asyncio.to_thread(self.store.lane_promotions, self.repo)
        open_ = next((row for row in promotions if row["lane"] == lane_id and row["state"] == "open"), None)
        await self.clean_up(lane_id)
        if open_ is not None:
            return
        pending = self.work["pending"].get(lane_id)
        if pending is not None and await self.resume(lane, target, pending, promotions):
            return
        await self.open_if_due(lane, target, promotions)

    async def tip(self, branch: str) -> str:
        """The branch's tip, or ``""`` when it does not exist."""
        try:
            return await self.github.branch_tip(self.repo, branch)
        except GitHubError as exc:
            if exc.status == 404:
                return ""
            raise

    # ---------------------------------------------------------------- opening (spec §10.2)

    async def open_if_due(self, lane: dict, target: str, promotions: list[dict]):
        lane_id, staging = lane["id"], lane["staging_branch"]
        compared = await self.github.compare(self.repo, target, staging)
        ahead_by = compared.get("ahead_by")
        if not isinstance(ahead_by, int):
            raise RuntimeError(f"GitHub reported no comparison of {target} and {staging}")
        self.ahead[lane_id] = ahead_by
        rows = await asyncio.to_thread(self.store.lane_prs, self.repo)
        requested = lane_id in self.requests
        reason = due(lane, promotions, rows, ahead_by=ahead_by, now=self.now, requested=requested)
        if reason == NOT_AHEAD.format(staging=staging) and requested:
            await self.consume(lane_id)
        if reason is not None:
            return
        sha = await self.github.branch_tip(self.repo, staging)
        included = included_rows(lane_id, promotions, rows)
        await self.create_snapshot(
            lane,
            target,
            {
                "sha": sha,
                "created": self.now,
                "included": [row["number"] for row in included],
                "rows": [
                    {"number": r["number"], "title": r["title"], "author": r["author"]} for r in included
                ],
            },
        )

    async def create_snapshot(self, lane: dict, target: str, pending: dict):
        """Create the snapshot branch under the first free name and open its pull request.
        The pending entry is stored before each write, so a lost answer is finished by
        :meth:`resume`, never repeated under another name."""
        lane_id, staging = lane["id"], lane["staging_branch"]
        for attempt in range(1, MAX_NAMES + 1):
            branch = snapshot_name(staging, pending["created"], attempt)
            pending.update(
                branch=branch,
                title=promotion_title(lane_id, staging, len(pending["included"])),
                body=promotion_body(staging, target, branch, pending["sha"], pending["rows"]),
            )
            self.work["pending"][lane_id] = pending
            await self.save()
            try:
                await self.github.create_branch(self.repo, branch, pending["sha"])
            except GitHubError as exc:
                if exc.status not in (409, 422):
                    raise
                if await self.tip(branch):
                    continue  # The name is taken; never touch that branch.
                await self.drop_pending(lane_id)
                await self.record_failure(
                    lane,
                    pending,
                    f"GitHub refused to create the snapshot branch {branch} (HTTP {exc.status})",
                )
                return
            tip = await self.tip(branch)
            if tip != pending["sha"]:
                await self.moved(lane_id, branch)
                return
            await self.open_pull(lane, target, pending)
            return
        await self.drop_pending(lane_id)
        first = snapshot_name(staging, pending["created"], 1)
        await self.record_failure(
            lane, pending, f"snapshot branch {first} and its numbered variants all exist"
        )

    async def resume(self, lane: dict, target: str, pending: dict, promotions: list[dict]) -> bool:
        """Finish a promotion an earlier pass started: adopt the pull request GitHub opened
        from the snapshot, or open it when the snapshot is there at its commit. Returns
        False when nothing was created, so the lane may start afresh."""
        lane_id, branch = lane["id"], pending["branch"]
        if any(row["branch"] == branch for row in promotions):
            await self.drop_pending(lane_id)  # Recorded already.
            return True
        opened = next(
            (
                pr
                for pr in self.current.prs
                if pr.get("headRefName") == branch and pr.get("baseRefName") == target
            ),
            None,
        )
        if opened is not None:
            await self.record(lane, target, pending, opened["number"], opened.get("headRefOid") or "")
            return True
        tip = await self.tip(branch)
        if not tip:
            await self.drop_pending(lane_id)
            return False
        if tip != pending["sha"]:
            await self.moved(lane_id, branch)
            return True
        await self.open_pull(lane, target, pending)
        return True

    async def open_pull(self, lane: dict, target: str, pending: dict):
        """Open the promotion pull request from the snapshot, read it back, and record it.
        A refusal deletes the snapshot and records why; any other failure leaves the
        pending entry for the next pass."""
        from localci.lane_engine import refused

        branch = pending["branch"]
        try:
            opened = await self.github.open_pull(
                self.repo, head=branch, base=target, title=pending["title"], body=pending["body"]
            )
        except GitHubError as exc:
            if not refused(exc):
                raise
            self.work["cleanup"][branch] = {"lane": lane["id"], "head": pending["sha"]}
            await self.drop_pending(lane["id"])
            await self.record_failure(
                lane, pending, f"GitHub refused to open the promotion pull request (HTTP {exc.status})"
            )
            await self.clean_up(lane["id"])
            return
        number = opened.get("number")
        if not isinstance(number, int):
            raise RuntimeError("GitHub answered opening the promotion pull request without a number")
        now = await self.github.pull(self.repo, number)
        head = now.get("head") or {}
        if (
            now.get("state") != "open"
            or head.get("ref") != branch
            or (now.get("base") or {}).get("ref") != target
        ):
            raise RuntimeError(f"GitHub does not report pull request #{number} open from {branch}")
        await self.record(lane, target, pending, number, head.get("sha") or "")

    async def record(self, lane: dict, target: str, pending: dict, number: int, head: str):
        lane_id, branch = lane["id"], pending["branch"]
        await asyncio.to_thread(
            self.store.add_lane_promotion,
            self.repo,
            lane=lane_id,
            branch=branch,
            number=number,
            head=pending["sha"],
            state="open",
            included=pending["included"],
            created=pending["created"],
        )
        await asyncio.to_thread(
            self.store.upsert_lane_pr,
            self.repo,
            number,
            lane=lane_id,
            kind="promotion",
            state="waiting",
            head=head or pending["sha"],
            base=target,
            reason=f"opened from {branch}; checks are read at the next pass",
            title=pending["title"],
        )
        await self.drop_pending(lane_id)
        await self.consume(lane_id)
        self.engine.log_once(
            self.repo, number, f"lane {lane_id} opened promotion from {branch} into {target}"
        )

    async def record_failure(self, lane: dict, pending: dict, reason: str):
        await asyncio.to_thread(
            self.store.add_lane_promotion,
            self.repo,
            lane=lane["id"],
            branch=pending["branch"],
            number=None,
            head=pending["sha"],
            state="failed",
            included=pending["included"],
            created=pending["created"],
            reason=reason,
            finished=self.now,
        )
        await self.consume(lane["id"])
        self.current.errors.setdefault(lane["id"], reason)
        self.engine.log_once(self.repo, 0, f"lane {lane['id']} {reason}", warning=True)

    async def moved(self, lane_id: str, branch: str):
        """Someone else moved the snapshot branch: it is no longer my-ci's to use or delete."""
        await self.drop_pending(lane_id)
        self.engine.log_once(
            self.repo, 0, f"lane {lane_id} left snapshot branch {branch} alone: it moved", warning=True
        )

    async def drop_pending(self, lane_id: str):
        self.work["pending"].pop(lane_id, None)
        await self.save()

    async def consume(self, lane_id: str):
        if lane_id in self.requests:
            self.requests.discard(lane_id)
            await asyncio.to_thread(self.store.consume_lane_promotion_request, self.repo, lane_id)

    # ---------------------------------------------------------------- snapshot branches

    async def clean_up(self, lane_id: str):
        """Delete the lane's snapshot branches that are done with, under the branch rules
        of spec §7.2 (a snapshot pushed to after its head is kept). One GitHub could not
        delete for a transient reason is tried again next pass."""
        for branch, entry in list(self.work["cleanup"].items()):
            if entry.get("lane") != lane_id:
                continue
            pr = {"headRefName": branch, "headRefOid": entry.get("head") or ""}
            try:
                outcome = await delete_merged_branch(
                    self.github, self.repo, pr, self.current.repository, self.current.bases()
                )
                # How ``delete_merged_branch`` reports a read or delete GitHub failed.
                retry = outcome.startswith(f"branch {branch} kept: GitHub returned")
            except (RuntimeError, httpx.HTTPError) as exc:
                outcome, retry = f"branch {branch} kept: deleting it failed ({failure(exc)})", True
            if retry:
                self.engine.log_once(
                    self.repo, 0, f"lane {lane_id} {outcome}; trying again next pass", warning=True
                )
                continue
            del self.work["cleanup"][branch]
            await self.save()
            self.engine.log_once(self.repo, 0, f"lane {lane_id} {outcome}")
