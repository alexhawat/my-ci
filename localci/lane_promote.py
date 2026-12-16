"""Promote a lane's staging branch to its target branch (spec §10).

Every ``promote.every_hours`` a lane whose staging branch is ahead of its target creates a
snapshot branch ``promote/<staging>-<YYYYMMDD-HHMM>`` at the staging tip and opens one pull
request from it to the target. The snapshot, not the staging branch, is the pull request's
head, so lane merges that land meanwhile restart neither its checks nor its review.

Intervals are counted from the stored ``lane_promotions.created`` wall-clock times, never
from process state, so a restarted worker opens no second promotion. Work started on
GitHub but not yet recorded (a snapshot branch whose pull request is not read back yet) is
stored before the write and finished by a later pass (:class:`LanePromoter`).

When the staging branch refuses the direct merge that brings it level with the target
after a promotion (a rule that requires pull requests on it), a snapshot branch
``lane-sync/<staging>-<YYYYMMDD-HHMM>`` is created at the staging branch's tip, the target
merged into it on GitHub, and one pull request opened from it into the staging branch
(spec §10.5): its head contains the staging tip, so it opens up to date with its base. It
is tracked as ``kind = sync``, gated by the lane's own rules and merged with a merge commit;
the target branch itself is never a pull request head and never deleted.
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
HISTORY_ONLY = "nothing to promote: {staging} differs from the target branch only by merge history"
CONFLICT = "staging branch conflicts with {target}; merge {target} into it by hand"
# Bringing the staging branch level through a pull request (spec §10.5).
SYNC_PREFIX = "lane-sync/"
SYNC_OPENED = "opened from {branch}; checks are read at the next pass"
SYNC_NO_MERGE_COMMITS = (
    "a sync pull request into {staging} needs merge commits, which the repository does not allow; "
    "allow merge commits, or merge {target} into {staging} by hand"
)
# Recorded once, not sent again; shown until the next promotion opens.
SYNC_PR_REFUSED = (
    "GitHub refused to open the sync pull request from {branch} into {staging} (HTTP {status}); "
    "merge {target} into {staging} by hand"
)
SYNC_BRANCH_REFUSED = (
    "GitHub refused to create the sync branch {branch} (HTTP {status}); merge {target} into {staging} by hand"
)
SYNC_MERGE_REFUSED = (
    "GitHub refused to merge {what} into the sync branch {branch} (HTTP {status}); "
    "merge {target} into {staging} by hand"
)
# The staging branch's own commits conflict with the target: pauses the lane.
SYNC_CONFLICT = (
    "staging branch {staging} conflicts with {target}, so no sync pull request can bring it level; "
    "merge {target} into {staging} by hand"
)
# A sync pull request GitHub refuses as behind the staging branch is closed and built again
# on the new staging tip at most this many times per need; then the lane pauses.
MAX_SYNC_REBUILDS = 2
SYNC_BEHIND = (
    "sync pull request #{number} into {staging} fell behind {staging} {times} times while its checks "
    "ran, because pull requests keep merging into {staging}; merge {target} into {staging} by hand "
    "and close #{number}"
)
SYNC_REBUILT = "closed by my-ci: behind {staging} after a merge into it; a new sync pull request replaces it"
SYNC_NAMES_TAKEN = (
    "sync branch {branch} and its numbered variants all exist; merge {target} into {staging} by hand"
)
SYNC_NAMES_LEFT = (
    "sync branch {branch} and its numbered variants all exist; my-ci left {count} of them alone "
    "(listed on the Lanes screen; delete them when convenient); merge {target} into {staging} by hand"
)
# How often the sync branches my-ci left alone are checked for, with one read for all.
LEFT_CHECK_SECONDS = 3600
# A stored need to bring the staging branch level, held while the lane does not promote.
SYNC_WAITS = (
    "{staging} is behind {target} after a promotion; the sync pull request that brings it level opens "
    "once promotion is on again for this lane, or merge {target} into {staging} by hand"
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
SYNC_RED = (
    "sync pull request #{number} into {staging} cannot be merged: {reason}; bring {staging} level "
    "with {target} by hand, or close #{number}"
)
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
    changed: bool = True,
) -> str | None:
    """None when the lane should open a promotion now, else why not (spec §10.1).

    ``promotions`` are ``lane_promotions`` rows and ``rows`` ``lane_prs`` rows (any lane);
    ``ahead_by`` is GitHub's count of staging commits the target lacks, and ``changed``
    whether those commits change any file: commits that only merge the target back in
    (a sync) are nothing to promote. An operator's promote-now (``requested``) skips only
    the interval. Never reads the clock."""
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
        if row["lane"] == lane_id and row["kind"] == "sync" and row["state"] not in ("merged", "released"):
            return f"sync pull request #{row['number']} is open"
    for row in rows:
        if row["lane"] == lane_id and row["kind"] == "base-fix" and row["state"] == "fixing":
            return f"waiting for the staging-branch fix #{row['number']}"
    if ahead_by <= 0:
        return NOT_AHEAD.format(staging=lane["staging_branch"])
    if not changed:
        return HISTORY_ONLY.format(staging=lane["staging_branch"])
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


def snapshot_name(staging: str, created: float, attempt: int, prefix: str = "promote/") -> str:
    """``<prefix><staging>-<YYYYMMDD-HHMM>`` in UTC (``promote/`` or ``lane-sync/``), with
    ``-<attempt>`` from the second."""
    name = f"{prefix}{staging}-{time.strftime('%Y%m%d-%H%M', time.gmtime(created))}"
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


def sync_title(lane_id: str, staging: str, target: str) -> str:
    return f"chore({lane_id}): bring {staging} level with {target}"


def sync_body(staging: str, target: str, branch: str, sha: str, base: str, head: str) -> str:
    return (
        f"Brings `{staging}` level with `{target}` from the snapshot branch `{branch}` at {sha}, "
        f"after `{staging}` refused a direct merge. The snapshot starts at `{staging}` ({base}) "
        f"with `{target}` ({head}) merged into it, so it is up to date with `{staging}`. my-ci "
        "merges it with a merge commit once its checks pass, and deletes the snapshot branch "
        "afterwards."
    )


def drop_branch(entry: dict):
    """Forget a stored sync's branch and how far it got; the need itself stays."""
    for key in ("branch", "base", "head", "sha", "merging", "level"):
        entry.pop(key, None)


def own_pull(prs: list[dict], repo: str, *, branch: str, base: str, sha: str) -> dict | None:
    """The open pull request my-ci opened from its own snapshot ``branch`` into ``base``:
    from this repository (never a fork's branch of the same name) and with its head still at
    the commit my-ci created the snapshot at. None when there is no such pull request."""
    return next(
        (
            pr
            for pr in prs
            if pr.get("headRefName") == branch
            and pr.get("baseRefName") == base
            and pr.get("isCrossRepository") is False
            and ((pr.get("headRepository") or {}).get("nameWithOwner") or "").casefold() == repo.casefold()
            and pr.get("headRefOid") == sha
        ),
        None,
    )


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
    promotion once it is no longer open, or open a new one when the lane is due. An
    active lane that does not promote only finishes what its promotions left
    (:meth:`idle`)."""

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
            if lane.get("hourly_dependabot") or not self.current.active(lane):
                continue
            # A lane that cannot route (no target) has its error from ``route``.
            promoting = lane["promote"]["enabled"] and bool(target) and target != lane["staging_branch"]
            try:
                if promoting:
                    await self.lane(lane, target)
                else:
                    await self.idle(lane, target)
            except (RuntimeError, httpx.HTTPError) as exc:
                message = f"promotion: {failure(exc)}; the next pass tries again"
                self.current.errors.setdefault(lane["id"], message)
                self.engine.log_once(self.repo, 0, f"lane {lane['id']} {message}", warning=True)
        await self.forget_gone()
        promotions = await asyncio.to_thread(self.store.lane_promotions, self.repo)
        for lane in self.current.lanes:
            # A refused sync-back, which does not pause the lane, stays shown until the next
            # promotion opens. A reason the lane paused for is shown from the lane's pause
            # reasons while it is paused (``LaneEngine.summary``) and is gone after Resume.
            own = [row for row in promotions if row["lane"] == lane["id"]]
            if own and own[-1]["state"] == "merged" and own[-1]["reason"] and not own[-1]["paused"]:
                self.current.errors.setdefault(lane["id"], own[-1]["reason"])
            paused = lane["paused"] or lane["id"] in self.paused
            # A sync being opened or open holds the next promotion; a refused one does not.
            entry = self.work["sync"].get(lane["id"])
            syncing = entry is not None and not entry.get("refused")
            self.current.next_promotion[lane["id"]] = (
                None
                if syncing
                else next_promotion(
                    {**lane, "paused": paused}, promotions, ahead_by=self.ahead.get(lane["id"]), now=self.now
                )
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
        if lane_id in self.paused:
            return
        # A staging branch being brought level holds the next promotion (spec §10.5).
        if await self.sync(lane, target) or open_ is not None:
            return
        pending = self.work["pending"].get(lane_id)
        if pending is not None and await self.resume(lane, target, pending, promotions):
            return
        await self.open_if_due(lane, target, promotions)

    async def idle(self, lane: dict, target: str):
        """An active lane that does not promote (promotion turned off, or no target to
        promote to) still finishes what its promotions left, as if it promoted: an open
        promotion or sync pull request that someone merged or closed is settled, a queued
        staging reset is carried out (it holds the lane's merges), and snapshot branches
        that are done with are deleted. It never opens a sync or a promotion: a stored need
        to bring the staging branch level waits for promotion, and the lane says so."""
        lane_id = lane["id"]
        promotions = await asyncio.to_thread(self.store.lane_promotions, self.repo)
        open_ = next((row for row in promotions if row["lane"] == lane_id and row["state"] == "open"), None)
        if open_ is not None:
            rows = await asyncio.to_thread(self.store.lane_prs, self.repo)
            # Settled against the target it was opened into.
            base = next((row["base"] for row in rows if row["number"] == open_["number"]), "")
            await self.settle(lane, base or target, open_)
        await self.finish_reset(lane)
        await self.clean_up(lane_id)
        entry = self.work["sync"].get(lane_id)
        if entry is None or lane_id in self.paused:
            return
        if entry.get("refused"):
            self.current.errors.setdefault(lane_id, str(entry["refused"]))
        elif isinstance(entry.get("number"), int):
            await self.watch_sync(lane, str(entry.get("target") or target), entry)
        else:
            reason = SYNC_WAITS.format(staging=lane["staging_branch"], target=entry.get("target") or target)
            self.current.errors.setdefault(lane_id, reason)

    async def tip(self, branch: str) -> str:
        return await branch_tip_or_empty(self.github, self.repo, branch)

    # ---------------------------------------------------------------- opening (spec §10.2)

    async def open_if_due(self, lane: dict, target: str, promotions: list[dict]):
        lane_id, staging = lane["id"], lane["staging_branch"]
        compared = await self.github.compare(self.repo, target, staging)
        ahead_by = compared.get("ahead_by")
        if not isinstance(ahead_by, int):
            raise RuntimeError(f"GitHub reported no comparison of {target} and {staging}")
        # Only an empty file list says the commits ahead change nothing (merges of the target
        # back in); without one the staging branch counts as changed, as before.
        files = compared.get("files")
        changed = not isinstance(files, list) or bool(files)
        self.ahead[lane_id] = ahead_by if changed else 0
        rows = await asyncio.to_thread(self.store.lane_prs, self.repo)
        requested = lane_id in self.requests
        reason = due(
            lane, promotions, rows, ahead_by=ahead_by, now=self.now, requested=requested, changed=changed
        )
        if requested and reason in (NOT_AHEAD.format(staging=staging), HISTORY_ONLY.format(staging=staging)):
            await self.consume(lane_id)
        if reason is not None:
            return
        behind = compared.get("behind_by")
        if requested and isinstance(behind, int) and behind > 0 and lane_id not in self.work["sync"]:
            # Promote-now finds the staging branch behind the target: bring it level first, so
            # the promotion does not carry conflicts with what already landed (spec §10.5).
            await self.bring_level(lane, target)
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
                await self.moved(lane, branch)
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
        opened = own_pull(self.current.prs, self.repo, branch=branch, base=target, sha=pending["sha"])
        if opened is not None:
            await self.record(lane, target, pending, opened["number"], opened.get("headRefOid") or "")
            return True
        tip = await self.tip(branch)
        if not tip:
            await self.drop_pending(lane_id)
            return False
        if tip != pending["sha"]:
            await self.moved(lane, branch)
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
        self.work["sync"].pop(lane_id, None)  # A refused sync is shown until now.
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

    async def moved(self, lane: dict, branch: str):
        """Someone else moved the snapshot branch: it is no longer my-ci's to use or delete.
        The lane's error names it and any pull request from it, as for a sync's snapshot."""
        await self.drop_pending(lane["id"])
        note = self.left_note("snapshot", branch)
        self.current.errors.setdefault(lane["id"], note)
        self.engine.log_once(self.repo, 0, f"lane {lane['id']} {note}", warning=True)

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
                    self.github,
                    self.repo,
                    pr,
                    self.current.repository,
                    self.current.bases(),
                    protected=self.current.lane_branches(),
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
        pauses the lane. Another refusal (a rule that requires pull requests on the staging
        branch) is not sent again: the staging branch is brought level through a sync pull
        request instead (:meth:`sync`), whose need is stored with the settled promotion."""
        from localci.lane_engine import refused

        staging = lane["staging_branch"]
        reason = ""
        try:
            await self.github.merge_branches(self.repo, staging, target)
        except GitHubError as exc:
            if exc.status == 409:
                reason = CONFLICT.format(target=target)
            elif refused(exc):
                self.work["sync"][lane["id"]] = {"target": target, "created": self.now}
                self.engine.log_once(
                    self.repo,
                    promotion["number"],
                    f"lane {lane['id']}: {staging} refused a direct merge of {target} (HTTP {exc.status}); "
                    "bringing it level through a pull request",
                )
            else:
                raise
        await self.settled(lane, promotion, head, "merged", reason, ("merged", f"merged into {target}"))
        if reason:
            await self.pause(lane, reason, promotion=promotion)

    async def bring_level(self, lane: dict, target: str):
        """The direct merge of the target into the staging branch, first; a conflict pauses
        the lane, a permanent refusal opens a sync pull request (:meth:`open_sync`), and a
        transient failure raises so the next pass tries again. The promote-now request stays
        until the promotion opens."""
        from localci.lane_engine import refused

        lane_id, staging = lane["id"], lane["staging_branch"]
        try:
            await self.github.merge_branches(self.repo, staging, target)
        except GitHubError as exc:
            if exc.status == 409:
                await self.pause(lane, CONFLICT.format(target=target))
                return
            if not refused(exc):
                raise
            self.work["sync"][lane_id] = {"target": target, "created": self.now}
            await self.save()
            await self.open_sync(lane, target, self.work["sync"][lane_id])
            return
        self.engine.log_once(self.repo, 0, f"lane {lane_id} merged {target} into {staging} before promoting")

    # ---------------------------------------------------------------- sync by pull request (spec §10.5)

    async def sync(self, lane: dict, target: str) -> bool:
        """Bring the staging branch level with the target through a pull request when a
        stored need says so: open it, or adopt the one an earlier pass opened. Returns
        whether the lane's next promotion must wait for it."""
        entry = self.work["sync"].get(lane["id"])
        if entry is None:
            return False
        if entry.get("refused"):
            self.current.errors.setdefault(lane["id"], str(entry["refused"]))
            return False
        target = str(entry.get("target") or target)
        if isinstance(entry.get("number"), int):
            return await self.watch_sync(lane, target, entry)
        return await self.open_sync(lane, target, entry)

    async def open_sync(self, lane: dict, target: str, entry: dict) -> bool:
        """Create the ``lane-sync/`` snapshot at the staging branch's tip under the first free
        name, merge the target into it on GitHub, and open its pull request into the staging
        branch: its head then contains the staging tip, so it opens up to date with its base.
        Every step is stored before its write, so a restart finishes the same pull request,
        never a second one, and never opens one from a branch the target is not merged into.
        my-ci only ever goes on from the exact commit it created the branch at or GitHub
        named in an answer to it; a branch at any other commit is left alone and a new one
        built. Returns whether the lane's next promotion must wait.

        The stored entry holds ``branch``; ``base``, the staging commit it was created at;
        ``head``, the target commit merged into it; ``sha``, its tip as GitHub last named it
        to my-ci; ``merging``, a commit whose merge into ``sha`` was asked for and not
        answered (a record for whoever reads the stored work; never a reason to take up
        another commit); ``level`` once ``head`` is merged; and ``rebuilt``, how many sync pull
        requests of this need were closed for falling behind the staging branch."""
        lane_id, staging = lane["id"], lane["staging_branch"]
        if entry.get("branch") and "base" not in entry:
            if await self.legacy_sync(lane, entry):
                return True
        if entry.get("branch"):
            going = await self.resume_sync(lane, target, entry)
            if going is not None:
                return going
        if not self.current.repository.get("mergeCommitAllowed"):
            reason = SYNC_NO_MERGE_COMMITS.format(staging=staging, target=target)
            self.current.errors[lane_id] = reason
            self.engine.log_once(self.repo, 0, f"lane {lane_id} {reason}", warning=True)
            return True
        compared = await self.github.compare(self.repo, target, staging)
        behind = compared.get("behind_by")
        if not isinstance(behind, int):
            raise RuntimeError(f"GitHub reported no comparison of {target} and {staging}")
        if behind <= 0:
            # The staging branch already has every commit of the target: nothing to open.
            del self.work["sync"][lane_id]
            await self.save()
            self.engine.log_once(
                self.repo, 0, f"lane {lane_id}: {staging} already has everything in {target}"
            )
            return False
        head = await self.github.branch_tip(self.repo, target)
        base = await self.github.branch_tip(self.repo, staging)
        created = entry.get("created")
        created = float(created) if isinstance(created, int | float) else self.now
        for attempt in range(1, MAX_NAMES + 1):
            branch = snapshot_name(staging, created, attempt, SYNC_PREFIX)
            drop_branch(entry)
            entry.update(branch=branch, base=base, head=head, sha=base)
            await self.save()
            try:
                await self.github.create_branch(self.repo, branch, base)
            except GitHubError as exc:
                if exc.status not in (409, 422):
                    raise
                if await self.tip(branch):
                    continue  # The name is taken; never touch that branch.
                await self.sync_refused(
                    lane,
                    SYNC_BRANCH_REFUSED.format(
                        branch=branch, status=exc.status, target=target, staging=staging
                    ),
                )
                return False
            if not await self.still_at(lane, entry):
                return True
            return await self.build_sync(lane, target, entry)
        first = snapshot_name(staging, created, 1, SYNC_PREFIX)
        names = {snapshot_name(staging, created, attempt, SYNC_PREFIX) for attempt in range(1, MAX_NAMES + 1)}
        count = sum(
            1 for name, item in self.work["left"].items() if name in names and item.get("lane") == lane_id
        )
        message = SYNC_NAMES_LEFT if count else SYNC_NAMES_TAKEN
        await self.sync_refused(
            lane, message.format(branch=first, target=target, staging=staging, count=count)
        )
        return False

    async def legacy_sync(self, lane: dict, entry: dict) -> bool:
        """A sync an earlier version of my-ci began from the target's tip (no ``base``): its
        pull request, when GitHub opened one, is taken up as before; otherwise its branch is
        deleted (when still at the commit my-ci created it at) and the sync starts afresh on
        the staging tip. Returns whether a pull request was taken up."""
        branch, sha = str(entry["branch"]), str(entry.get("sha") or "")
        opened = own_pull(self.current.prs, self.repo, branch=branch, base=lane["staging_branch"], sha=sha)
        if opened is not None:
            await self.record_sync(lane, entry, opened["number"])
            return True
        tip = await self.tip(branch)
        if tip and tip == sha:
            self.work["cleanup"][branch] = {"lane": lane["id"], "head": sha}
        elif tip:
            self.left_alone(lane, entry, branch)
        drop_branch(entry)
        await self.save()
        await self.clean_up(lane["id"])
        return False

    async def resume_sync(self, lane: dict, target: str, entry: dict) -> bool | None:
        """Finish the sync branch an earlier pass started: take up the pull request GitHub
        opened from it at the stored commit, or go on from where it stopped while the branch
        is still at that commit. None when the branch is gone or at any other commit (moved
        by someone, or by a merge whose answer was lost, which cannot be told apart): the
        stored branch is dropped and the caller starts afresh under the next free name."""
        branch, sha = str(entry["branch"]), str(entry.get("sha") or "")
        if entry.get("level"):
            opened = own_pull(
                self.current.prs, self.repo, branch=branch, base=lane["staging_branch"], sha=sha
            )
            if opened is not None:
                await self.record_sync(lane, entry, opened["number"])
                return True
        tip = await self.tip(branch)
        if tip and tip == sha:
            # A merge asked for and not answered did not happen: it is sent again.
            entry.pop("merging", None)
            return await self.build_sync(lane, target, entry)
        if tip:
            # Anything else on the branch, even a commit with the parents a lost merge would
            # have had, may be someone else's: my-ci takes up only a commit GitHub named to it.
            self.left_alone(lane, entry, branch)
        drop_branch(entry)
        await self.save()
        return None

    async def still_at(self, lane: dict, entry: dict) -> bool:
        """Read the sync branch back: still at the stored ``sha``, or left alone (someone
        else moved it) with the stored branch dropped, so the next pass starts afresh."""
        branch = str(entry["branch"])
        if await self.tip(branch) == entry.get("sha"):
            return True
        self.left_alone(lane, entry, branch)
        drop_branch(entry)
        await self.save()
        return False

    async def build_sync(self, lane: dict, target: str, entry: dict) -> bool:
        """Merge the target's stored commit into the sync branch, then the staging branch's
        tip when it moved since the branch was made, then open the pull request. Returns
        whether the lane's next promotion must wait."""
        staging, branch = lane["staging_branch"], str(entry["branch"])
        if not entry.get("level"):
            outcome = await self.merge_into_sync(lane, target, entry, str(entry["head"]))
            if outcome == "contained":
                # The staging branch had the target already: no pull request is needed.
                await self.sync_not_needed(lane, entry)
                return False
            if outcome != "merged":
                return True  # Paused, or refused: shown until the next promotion opens.
            if not await self.still_at(lane, entry):
                return True
        # Something merged into the staging branch since: take it too, so the pull request
        # opens up to date with its base.
        compared = await self.github.compare(self.repo, staging, branch)
        behind = compared.get("behind_by")
        if not isinstance(behind, int):
            raise RuntimeError(f"GitHub reported no comparison of {staging} and {branch}")
        if behind > 0:
            moved = await self.github.branch_tip(self.repo, staging)
            outcome = await self.merge_into_sync(lane, target, entry, moved)
            if outcome not in ("merged", "contained"):
                return True
            if outcome == "merged" and not await self.still_at(lane, entry):
                return True
        await self.open_sync_pull(lane, target, entry)
        return True

    async def merge_into_sync(self, lane: dict, target: str, entry: dict, head: str) -> str:
        """``POST merges {base: <sync branch>, head: <commit>}``: ``merged``, ``contained``
        (HTTP 204 with the branch still at the stored commit, which then has it already),
        ``moved`` (HTTP 204 but the branch is at another commit: left alone), ``conflict``
        (HTTP 409: the lane pauses) or ``refused`` (recorded once). The commit is stored before the request. A transient
        failure, or a 405 GitHub asks to retry, raises: a later pass that finds the branch
        still at the stored commit sends the same merge again, and one that finds it at any
        other commit leaves it alone (a merge whose answer was lost cannot be told from a
        push by someone else)."""
        lane_id, staging, branch = lane["id"], lane["staging_branch"], str(entry["branch"])
        entry["merging"] = head
        await self.save()
        try:
            result = await self.github.merge_branches(self.repo, branch, head)
        except GitHubError as exc:
            if exc.status == 409:
                # The need stays, without the branch: a Resume before the conflict is
                # resolved by hand finds it again and pauses again.
                self.work["cleanup"][branch] = {"lane": lane_id, "head": entry["sha"]}
                drop_branch(entry)
                await self.save()
                await self.pause(lane, SYNC_CONFLICT.format(staging=staging, target=target))
                await self.clean_up(lane_id)
                return "conflict"
            if exc.retryable or not permanent(exc):
                raise
            self.work["cleanup"][branch] = {"lane": lane_id, "head": entry["sha"]}
            await self.sync_refused(
                lane,
                SYNC_MERGE_REFUSED.format(
                    what=target if head == entry.get("head") else f"the new tip of {staging}",
                    target=target,
                    branch=branch,
                    status=exc.status,
                    staging=staging,
                ),
            )
            await self.clean_up(lane_id)
            return "refused"
        if result is None:
            # "Nothing to merge" says something about the branch as GitHub saw it: only while
            # it is still my-ci's own commit does it say the staging branch has ``head``.
            if await self.tip(branch) != entry["sha"]:
                self.left_alone(lane, entry, branch)
                drop_branch(entry)
                await self.save()
                return "moved"
            entry.pop("merging", None)
            await self.save()
            return "contained"
        sha = result.get("sha") if isinstance(result, dict) else None
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise RuntimeError(f"GitHub answered the merge into {branch} without its commit")
        entry["sha"] = sha
        entry.pop("merging", None)
        if head == entry.get("head"):
            entry["level"] = True
        await self.save()
        self.engine.log_once(self.repo, 0, f"lane {lane_id} merged {head[:12]} into sync branch {branch}")
        return "merged"

    async def sync_not_needed(self, lane: dict, entry: dict):
        """The staging branch has the target already: delete the sync branch, drop the need."""
        lane_id, branch = lane["id"], str(entry["branch"])
        self.work["cleanup"][branch] = {"lane": lane_id, "head": entry["sha"]}
        self.work["sync"].pop(lane_id, None)
        await self.save()
        self.engine.log_once(
            self.repo, 0, f"lane {lane_id}: {lane['staging_branch']} already has everything to sync"
        )
        await self.clean_up(lane_id)

    def left_alone(self, lane: dict, entry: dict, branch: str):
        """my-ci's snapshot ``branch`` moved after it created it: the branch, and any pull
        request from it, are no longer my-ci's. Said in the lane's error now and in the
        reason of the sync my-ci opens instead, so a stray pull request is explained."""
        note = self.left_note("sync", branch)
        entry["left"] = note
        # Listed until the branch is gone (:meth:`forget_gone`); my-ci never deletes it.
        self.work["left"][branch] = {"lane": lane["id"], "at": self.now, "why": note, "checked": self.now}
        self.current.errors.setdefault(lane["id"], note)
        self.engine.log_once(self.repo, 0, f"lane {lane['id']} {note}", warning=True)

    def left_note(self, kind: str, branch: str) -> str:
        """Names the moved ``branch`` and the numbers of this repository's own pull requests
        from it; nothing else from those pull requests (a title, say) goes in."""
        numbers = sorted(
            pr["number"]
            for pr in self.current.prs
            if pr.get("headRefName") == branch
            and pr.get("isCrossRepository") is False
            and ((pr.get("headRepository") or {}).get("nameWithOwner") or "").casefold()
            == self.repo.casefold()
        )
        prs = f" and pull request {', '.join(f'#{n}' for n in numbers)}" if numbers else ""
        return f"left {kind} branch {branch}{prs} alone: the branch moved after my-ci created it"

    async def open_sync_pull(self, lane: dict, target: str, entry: dict):
        """Open the sync pull request from the stored snapshot, read it back, and record it.
        A refusal deletes the snapshot and records why, once; any other failure leaves the
        stored entry for the next pass."""
        from localci.lane_engine import refused

        lane_id, staging, branch = lane["id"], lane["staging_branch"], str(entry["branch"])
        try:
            opened = await self.github.open_pull(
                self.repo,
                head=branch,
                base=staging,
                title=sync_title(lane_id, staging, target),
                body=sync_body(
                    staging, target, branch, str(entry["sha"]), str(entry["base"]), str(entry["head"])
                ),
            )
        except GitHubError as exc:
            if not refused(exc):
                raise
            self.work["cleanup"][branch] = {"lane": lane_id, "head": entry["sha"]}
            await self.sync_refused(
                lane,
                SYNC_PR_REFUSED.format(branch=branch, staging=staging, status=exc.status, target=target),
            )
            await self.clean_up(lane_id)
            return
        number = opened.get("number")
        if not isinstance(number, int):
            raise RuntimeError("GitHub answered opening the sync pull request without a number")
        now = await self.github.pull(self.repo, number)
        if (
            now.get("state") != "open"
            or (now.get("head") or {}).get("ref") != branch
            or (now.get("base") or {}).get("ref") != staging
        ):
            raise RuntimeError(f"GitHub does not report pull request #{number} open from {branch}")
        await self.record_sync(lane, entry, number)

    async def record_sync(self, lane: dict, entry: dict, number: int):
        """Track the sync pull request (``kind = sync``) at the snapshot's commit, then store
        its number: a restart in between adopts it again, never opens a second one."""
        lane_id, staging, branch = lane["id"], lane["staging_branch"], str(entry["branch"])
        target = str(entry.get("target") or "")
        await asyncio.to_thread(
            self.store.upsert_lane_pr,
            self.repo,
            number,
            lane=lane_id,
            kind="sync",
            state="waiting",
            head=str(entry["sha"]),
            base=staging,
            reason="; ".join(filter(None, [SYNC_OPENED.format(branch=branch), str(entry.get("left") or "")])),
            title=sync_title(lane_id, staging, target),
        )
        entry["number"] = number
        await self.save()
        self.engine.log_once(self.repo, number, f"lane {lane_id} opened sync from {branch} into {staging}")

    async def sync_refused(self, lane: dict, reason: str):
        """GitHub refused part of opening a sync: recorded once, shown until the next
        promotion opens, never sent again."""
        self.work["sync"][lane["id"]] = {"refused": reason}
        await self.save()
        self.current.errors[lane["id"]] = reason
        self.engine.log_once(self.repo, 0, f"lane {lane['id']} {reason}", warning=True)

    async def watch_sync(self, lane: dict, target: str, entry: dict) -> bool:
        """Follow the open sync pull request. ``track`` gates it and ``merge`` merges it; here
        a red or conflicting one pauses the lane, naming it (it is never re-run, updated or
        fixed), and one that is no longer open is settled from GitHub's own record: merged,
        merged elsewhere, or closed. Its snapshot branch is then queued for deletion and the
        need dropped. Returns whether the lane's next promotion must still wait."""
        staging, number = lane["staging_branch"], int(entry["number"])
        row = next(
            (
                row
                for row in await asyncio.to_thread(self.store.lane_prs, self.repo)
                if row["number"] == number
            ),
            None,
        )
        if row is not None and row["state"] in ("merged", "released"):
            await self.finish_sync(lane, entry)  # Merged by this pass's ``merge``.
            return False
        pr = next((pr for pr in self.current.prs if pr["number"] == number), None)
        if pr is not None:
            if row is not None and row["state"] == "red":
                if await self.fell_behind(lane, entry, row):
                    return await self.rebuild_sync(lane, target, entry, row)
                reason = SYNC_RED.format(number=number, staging=staging, target=target, reason=row["reason"])
                await self.pause(lane, reason)
            return True
        now = await self.github.pull(self.repo, number)
        base = (now.get("base") or {}).get("ref") or ""
        if now.get("merged"):
            if base == staging:
                state, reason = "merged", f"merged into {staging}"
            else:
                state, reason = "released", f"merged into {base or 'an unknown branch'} outside the lane"
        elif now.get("state") == "closed" and entry.get("closing") == number:
            await self.retired(lane, entry, number)  # my-ci's own close; its answer was lost
            return True
        elif now.get("state") == "closed":
            state, reason = "released", "closed"
        else:
            return True  # Open on GitHub; the next candidate read sees it.
        await asyncio.to_thread(self.store.set_lane_pr_state, self.repo, number, state, reason)
        self.engine.log_once(self.repo, number, f"sync {state}: {reason}")
        await self.finish_sync(lane, entry)
        return False

    async def fell_behind(self, lane: dict, entry: dict, row: dict) -> bool:
        """Whether GitHub refused to merge the open sync pull request saying it is not up to
        date with the staging branch (``localci.github.NOT_UP_TO_DATE``), and a comparison
        confirms the staging branch has commits the sync's head lacks. Any other red sync
        (failing checks, a missing approval, a head someone moved, which ``track`` marks red
        with its own reason first) is not this, and pauses the lane as before."""
        from localci.lane_engine import behind_refusal

        sha = str(entry.get("sha") or "")
        if row["reason"] not in {behind_refusal(405), behind_refusal(422)} or not sha:
            return False
        compared = await self.github.compare(self.repo, lane["staging_branch"], sha)
        behind = compared.get("behind_by")
        return isinstance(behind, int) and behind > 0

    async def rebuild_sync(self, lane: dict, target: str, entry: dict, row: dict) -> bool:
        """Retire a sync pull request left behind the staging branch: close it (never update
        it), queue its ``lane-sync/`` branch for deletion and keep the need, so the next pass
        builds a new one on the staging tip. After :data:`MAX_SYNC_REBUILDS` rebuilds for one
        need, or when GitHub refuses to close it, the lane pauses instead."""
        staging, number = lane["staging_branch"], int(entry["number"])
        # A close sent before (its answer lost, or failed) is not counted again.
        times = int(entry.get("rebuilt") or 0) + (0 if entry.get("closing") == number else 1)
        if times > MAX_SYNC_REBUILDS:
            reason = SYNC_BEHIND.format(number=number, staging=staging, times=times, target=target)
            await self.pause(lane, reason)
            return True
        # Stored first: a later pass that finds it closed knows the close was my-ci's.
        entry.update(closing=number, rebuilt=times)
        await self.save()
        try:
            await self.github.close_pull(self.repo, number)
        except GitHubError as exc:
            if not permanent(exc):
                raise
            await self.pause(
                lane, SYNC_RED.format(number=number, staging=staging, target=target, reason=row["reason"])
            )
            return True
        await self.retired(lane, entry, number)
        return True

    async def retired(self, lane: dict, entry: dict, number: int):
        """my-ci closed sync pull request ``number`` to rebuild it: record it, queue its
        ``lane-sync/`` branch for deletion and keep the need for a new one, with a new stamp."""
        lane_id = lane["id"]
        reason = SYNC_REBUILT.format(staging=lane["staging_branch"])
        await asyncio.to_thread(self.store.set_lane_pr_state, self.repo, number, "released", reason)
        branch = str(entry.get("branch") or "")
        if branch.startswith(SYNC_PREFIX):
            self.work["cleanup"][branch] = {"lane": lane_id, "head": entry.get("sha") or ""}
        drop_branch(entry)
        for key in ("number", "closing", "left"):
            entry.pop(key, None)
        entry["created"] = self.now
        await self.save()
        self.engine.log_once(self.repo, number, f"sync {reason}", warning=True)
        await self.clean_up(lane_id)

    async def forget_gone(self):
        """Drop the sync branches my-ci left alone that no longer exist on GitHub. At most
        once per :data:`LEFT_CHECK_SECONDS`, with one listing of every ``lane-sync/`` branch; a
        failed read is tried at the next pass."""
        left = self.work["left"]
        if (
            not left
            or min(float(item.get("checked") or 0) for item in left.values()) > self.now - LEFT_CHECK_SECONDS
        ):
            return
        try:
            names = set(await self.github.matching_branches(self.repo, SYNC_PREFIX))
        except (RuntimeError, httpx.HTTPError) as exc:
            self.engine.log_once(
                self.repo, 0, f"branches left alone not checked: {failure(exc)}", warning=True
            )
            return
        for branch in list(left):
            if branch in names:
                left[branch]["checked"] = self.now
            else:
                del left[branch]
        await self.save()

    async def finish_sync(self, lane: dict, entry: dict):
        """Queue the sync's snapshot branch for deletion (only a ``lane-sync/`` branch this
        engine stored, at the commit it created it at) and drop the need."""
        branch = str(entry.get("branch") or "")
        if branch.startswith(SYNC_PREFIX):
            self.work["cleanup"][branch] = {"lane": lane["id"], "head": entry.get("sha") or ""}
        self.work["sync"].pop(lane["id"], None)
        await self.save()
        await self.clean_up(lane["id"])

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
        elif await self.github.branch_tip(self.repo, staging) != promotion["head"]:
            reason = RESET_MOVED.format(staging=staging, target=target)
        else:
            reason = ""
        # Queued in every case: a reset left undone by the pause stays pending through it,
        # so the first pass after Resume does it, finds it done by hand, or pauses again.
        new = await self.github.branch_tip(self.repo, target)
        self.work["reset"][lane_id] = {
            "branch": staging,
            "target": target,
            "old": promotion["head"],
            "new": new,
        }
        await self.settled(lane, promotion, head, "merged", reason, merged)
        if reason:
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
        if entry is None or lane_id in self.paused:
            return
        staging, old, new = entry["branch"], entry["old"], entry["new"]
        target = entry.get("target") or new[:12]
        tip = await self.tip(staging)
        if tip == new != old:
            # An earlier pass's answer was lost, or the operator reset the branch by hand.
            await self.reset_done(lane_id, staging, new)
            return
        if tip and tip != old and entry.get("target") and tip == await self.tip(entry["target"]):
            await self.reset_done(lane_id, staging, tip)  # Reset by hand to a newer target tip.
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
        # The reset stays pending through the pause; Resume tries it again.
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
