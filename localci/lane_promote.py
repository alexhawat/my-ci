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
import json
import logging
import re
import time
from typing import TYPE_CHECKING

import httpx

from localci.auto_merge import delete_branch_outcome, head_refusal
from localci.github import GitHubError
from localci.lanes import lane_state
from localci.log_context import log_context

if TYPE_CHECKING:
    from localci.github import GitHub
    from localci.lane_engine import LaneEngine, Pass

log = logging.getLogger(__name__)

READY = "ready; waiting for the operator to merge"
NOT_AHEAD = "nothing to promote: {staging} is not ahead of the target branch"
CONFLICT = "staging branch conflicts with {target}; merge {target} into it by hand"
# ``POST merges`` refused otherwise (403, 404, 422): recorded once, not sent again.
SYNC_REFUSED = (
    "staging branch {staging} could not be brought level with {target} (HTTP {status}): a rule that "
    "requires pull requests on {staging} causes this; merge {target} into {staging} through a pull "
    "request, or allow my-ci's login to bypass that rule"
)
# Why a squash or rebase promotion's reset of the staging branch did not happen.
RESET_OPEN = (
    "staging branch {staging} must be reset to {target} after a {method} promotion, but pull "
    "requests are open against it: {numbers}; reset it by hand"
)
RESET_MOVED = (
    "staging branch {staging} has commits the promotion did not include; reset it to {target} by hand"
)
RESET_MISSING = "staging branch {staging} does not exist; create it at {target} by hand"
# Ends every reason the lane engine pauses a lane for.
RESUME = (
    "; then resume the lane with Resume on the Lanes screen or POST /api/repos/{repo}/lanes/{lane}/resume"
)
RESET_REFUSED = (
    "staging branch {staging} could not be reset to {target} (HTTP {status}): branch protection that "
    "blocks force pushes to {staging} causes this; reset it to {target} by hand or switch the lane's "
    "promotion method to merge"
)
RESET_UNREAD = (
    "staging branch {staging} is at {tip} after my-ci reset it to {target} ({new}); check it by hand"
)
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
    """The lane's pull requests merged into the staging branch that no merged promotion of
    the lane carried, by number. Decided from the promotions' ``included`` lists, not from
    when a row was last updated, so a row touched later is not listed again. A promotion
    that closed unmerged carried nothing to the target, so its pull requests are listed
    again."""
    promoted: set[int] = set()
    for row in promotions:
        if row["lane"] == lane_id and row["state"] == "merged":
            try:
                included = json.loads(row["included"] or "[]")
            except ValueError:
                included = []
            if isinstance(included, list):
                promoted.update(number for number in included if isinstance(number, int))
    return sorted(
        (
            row
            for row in rows
            if row["lane"] == lane_id
            and row["kind"] in ("routed", "base-fix")
            and row["state"] == "merged"
            and row["number"] not in promoted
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


async def branch_tip_or_empty(github: "GitHub", repo: str, branch: str) -> str:
    """The branch's tip, or ``""`` when it does not exist."""
    try:
        return await github.branch_tip(repo, branch)
    except GitHubError as exc:
        if exc.status == 404:
            return ""
        raise


def permanent(exc: GitHubError) -> bool:
    """Whether sending the same write again cannot help: the engine's ``refused`` (422, or
    403 or 404 that is not a rate limit), or any other 4xx except 401 (credentials), 408
    and 429 (transient)."""
    from localci.lane_engine import refused

    return refused(exc) or (
        400 <= exc.status < 500 and exc.status not in (401, 408, 429) and exc.retry_after is None
    )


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
        # Lanes this pass paused.
        self.paused: set[str] = set()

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
            # A refused sync-back, which does not pause the lane, stays shown until the next
            # promotion opens. A reason the lane paused for is shown from the lane's pause
            # reasons while it is paused (``LaneEngine.summary``) and is gone after Resume.
            own = [row for row in promotions if row["lane"] == lane["id"]]
            if own and own[-1]["state"] == "merged" and own[-1]["reason"] and not own[-1]["paused"]:
                self.current.errors.setdefault(lane["id"], own[-1]["reason"])
            paused = lane["paused"] or lane["id"] in self.paused
            self.current.next_promotion[lane["id"]] = next_promotion(
                {**lane, "paused": paused}, promotions, ahead_by=self.ahead.get(lane["id"]), now=self.now
            )

    async def save(self):
        await asyncio.to_thread(self.store.save_lane_promotion_work, self.repo, self.work)

    async def lane(self, lane: dict, target: str):
        lane_id = lane["id"]
        if await asyncio.to_thread(self.store.clamp_lane_promotions, self.repo, lane_id, self.now):
            message = f"lane {lane_id} had a promotion recorded in the future; it counts from now"
            self.engine.log_once(self.repo, 0, message, warning=True)
        promotions = await asyncio.to_thread(self.store.lane_promotions, self.repo)
        open_ = next((row for row in promotions if row["lane"] == lane_id and row["state"] == "open"), None)
        if open_ is not None:
            await self.settle(lane, target, open_)
        # A queued staging branch reset is done, or pauses the lane, before anything else;
        # a transient failure raises and holds the lane until the next pass.
        await self.finish_reset(lane)
        await self.clean_up(lane_id)
        if open_ is not None or lane_id in self.paused:
            return
        pending = self.work["pending"].get(lane_id)
        if pending is not None and await self.resume(lane, target, pending, promotions):
            return
        await self.open_if_due(lane, target, promotions)

    async def tip(self, branch: str) -> str:
        return await branch_tip_or_empty(self.github, self.repo, branch)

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
        # Both rows in one transaction: an open promotion is never stored untracked.
        await asyncio.to_thread(
            self.store.open_lane_promotion,
            self.repo,
            lane=lane_id,
            branch=branch,
            number=number,
            head=pending["sha"],
            included=pending["included"],
            created=pending["created"],
            pr_head=head or pending["sha"],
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
                deletion = await delete_branch_outcome(
                    self.github, self.repo, pr, self.current.repository, self.current.bases()
                )
                outcome, retry = deletion.message, deletion.outcome == "failed"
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

    # ---------------------------------------------------------------- settling (spec §10.4)

    async def settle(self, lane: dict, target: str, promotion: dict):
        """Record what became of an open promotion once it is no longer open, read from
        GitHub: merged (sync-back or reset of the staging branch), merged into another
        branch, or closed. A failed read or sync-back changes nothing; the next pass tries
        again. The snapshot branch is queued for deletion in every case."""
        number = promotion["number"]
        if any(pr["number"] == number for pr in self.current.prs):
            return  # Still open: ``track`` judges it.
        now = await self.github.pull(self.repo, number)
        head = (now.get("head") or {}).get("sha") or ""
        base = (now.get("base") or {}).get("ref") or ""
        if now.get("merged"):
            if base != target:
                reason = f"merged into {base or 'an unknown branch'} outside the lane"
                await self.settled(lane, promotion, head, "closed", reason, ("released", reason))
            elif lane["promote"]["method"] == "merge":
                await self.sync_back(lane, target, promotion, head)
            else:
                await self.reset(lane, target, promotion, head)
        elif now.get("state") == "closed":
            await self.settled(
                lane, promotion, head, "closed", "closed without merging", ("released", "closed")
            )

    async def sync_back(self, lane: dict, target: str, promotion: dict, head: str):
        """``POST merges {base: staging, head: target}``: fix commits made on the snapshot
        and anything else that landed on the target reach the staging branch. A conflict
        pauses the lane; another refusal is recorded and not sent again."""
        from localci.lane_engine import refused

        staging = lane["staging_branch"]
        try:
            await self.github.merge_branches(self.repo, staging, target)
        except GitHubError as exc:
            if exc.status == 409:
                reason = CONFLICT.format(target=target)
            elif refused(exc):
                reason = SYNC_REFUSED.format(staging=staging, target=target, status=exc.status)
            else:
                raise
        else:
            reason = ""
        await self.settled(lane, promotion, head, "merged", reason, ("merged", f"merged into {target}"))
        if reason == CONFLICT.format(target=target):
            await self.pause(lane, reason, promotion=promotion)
        elif reason:
            self.current.errors[lane["id"]] = reason
            self.engine.log_once(self.repo, promotion["number"], reason, warning=True)

    async def reset(self, lane: dict, target: str, promotion: dict, head: str):
        """After a squash or rebase promotion, queue the staging branch's reset to the
        target's tip when this pass's read shows no pull request open against it and the
        branch still at the snapshot; :meth:`finish_reset` checks both again with fresh
        reads just before the write. Otherwise the lane pauses with what the operator has
        to do."""
        lane_id, staging, method = lane["id"], lane["staging_branch"], lane["promote"]["method"]
        merged = ("merged", f"merged into {target}")
        rows = await asyncio.to_thread(self.store.lane_prs, self.repo)
        # Routed in this pass: the candidate read still shows their old base.
        routed = {
            row["number"] for row in rows if row["lane"] == lane_id and row["number"] in self.current.routed
        }
        against = sorted(
            {pr["number"] for pr in self.current.prs if pr.get("baseRefName") == staging} | routed
        )
        if against:
            numbers = ", ".join(f"#{number}" for number in against)
            reason = RESET_OPEN.format(staging=staging, target=target, method=method, numbers=numbers)
        elif (tip := await self.github.branch_tip(self.repo, staging)) != promotion["head"]:
            reason = RESET_MOVED.format(staging=staging, target=target)
        else:
            new = await self.github.branch_tip(self.repo, target)
            self.work["reset"][lane_id] = {"branch": staging, "target": target, "old": tip, "new": new}
            await self.settled(lane, promotion, head, "merged", "", merged)
            return
        await self.settled(lane, promotion, head, "merged", reason, merged)
        await self.pause(lane, reason, promotion=promotion)

    async def finish_reset(self, lane: dict):
        """Carry out a queued reset of the lane's staging branch: one forced ref update to
        the target's tip, the lanes' only non-fast-forward write. It never deletes the
        branch, so it closes no pull request. Just before it, the branch is read again
        (still at the snapshot) and its open pull requests listed again (none); after it,
        the branch is read back. Any check failing, or GitHub refusing the write (branch
        protection that blocks force pushes; any 4xx that is not a rate limit, 401 or 408),
        pauses the lane; a transient failure raises
        and the next pass tries again. GitHub cannot make the update conditional on the
        old tip, so a merge by someone else between the check and the write is dropped
        from the branch (its commit stays reachable from its pull request)."""
        lane_id = lane["id"]
        entry = self.work["reset"].get(lane_id)
        if entry is None:
            return
        staging, old, new = entry["branch"], entry["old"], entry["new"]
        target = entry.get("target") or new[:12]
        tip = await self.tip(staging)
        if tip == new != old:
            await self.reset_done(lane_id, staging, new)  # An earlier pass's answer was lost.
            return
        if not tip:
            reason = RESET_MISSING.format(staging=staging, target=target)
        elif tip != old:
            reason = RESET_MOVED.format(staging=staging, target=target)
        elif against := sorted(set(await self.github.open_pulls_into(self.repo, staging))):
            numbers = ", ".join(f"#{number}" for number in against)
            method = lane["promote"]["method"]
            reason = RESET_OPEN.format(staging=staging, target=target, method=method, numbers=numbers)
        else:
            log.warning(
                "Lanes %s resets branch %s from %s to %s after a promotion",
                self.repo,
                staging,
                old[:12],
                new[:12],
                extra=log_context("lanes", repo=self.repo),
            )
            try:
                await self.github.force_update_ref(self.repo, staging, new)
            except GitHubError as exc:
                if not permanent(exc):
                    raise
                reason = RESET_REFUSED.format(staging=staging, target=target, status=exc.status)
            else:
                tip = await self.tip(staging)
                if tip == new:
                    await self.reset_done(lane_id, staging, new)
                    return
                reason = RESET_UNREAD.format(
                    staging=staging, tip=tip[:12] or "no commit", target=target, new=new[:12]
                )
        del self.work["reset"][lane_id]
        await self.save()
        await self.pause(lane, reason)

    async def reset_done(self, lane_id: str, staging: str, tip: str):
        del self.work["reset"][lane_id]
        await self.save()
        self.engine.log_once(self.repo, 0, f"lane {lane_id} reset staging branch {staging} to {tip[:12]}")

    async def settled(
        self, lane: dict, promotion: dict, head: str, state: str, reason: str, pr: tuple[str, str]
    ):
        """Record the promotion's end (``pr``: its ``lane_prs`` state and reason) and queue
        its snapshot branch for deletion; the queue is saved first, so the deletion is never
        lost."""
        self.work["cleanup"][promotion["branch"]] = {"lane": lane["id"], "head": head}
        await self.save()
        await asyncio.to_thread(self.store.finish_lane_promotion, promotion["id"], state, reason, self.now)
        await asyncio.to_thread(self.store.set_lane_pr_state, self.repo, promotion["number"], *pr)
        self.engine.log_once(
            self.repo, promotion["number"], f"promotion {state}" + (f": {reason}" if reason else "")
        )

    async def pause(self, lane: dict, reason: str, *, promotion: dict | None = None):
        """Pause the lane in the stored repository config, keeping the reason, which gains
        how to resume it (an operator does). The ``promotion`` that led to it, already
        settled, records the same reason."""
        lane_id = lane["id"]
        reason += RESUME.format(repo=self.repo, lane=lane_id)
        if promotion is not None:
            await asyncio.to_thread(
                self.store.finish_lane_promotion, promotion["id"], "merged", reason, self.now, paused=True
            )
        self.paused.add(lane_id)
        if await asyncio.to_thread(self.store.pause_lane, self.repo, lane_id, reason=reason):
            self.current.errors[lane_id] = reason
        else:
            self.current.errors[lane_id] = f"{reason}; pausing the lane failed"
        self.engine.log_once(self.repo, 0, f"lane {lane_id} paused: {reason}", warning=True)
