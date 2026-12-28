"""Shared enqueue/retry and repository config updates for dashboard and agent APIs."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Collection
from functools import partial

from fastapi import HTTPException

from localci.policy import BOT_HOLD, bot_pr, eligible
from localci.review_pipeline import pipeline_v2
from localci.store import PullRequestPaused, RetryLimitReached, RevisionChanged, lane_pauses, save_lane_pauses


async def retry_pull_request_run(controller, run_id: str, *, force_full_ci: bool = False) -> str:
    rows = controller.store.rows("SELECT * FROM runs WHERE id=?", (run_id,))
    if not rows:
        raise HTTPException(404, "Unknown run")
    run = rows[0]
    if not controller.store.repo(run["repo"])["enabled"]:
        raise HTTPException(400, "Enable the repository before retrying")
    paused, generation = await asyncio.to_thread(controller.store.pr_execution_state, run["repo"], run["pr"])
    if paused:
        raise HTTPException(409, "Resume the pull request before retrying")
    pr = await controller.github.request("GET", f"repos/{run['repo']}/pulls/{run['pr']}")
    [pr] = await controller.github.resolve_bases(run["repo"], [pr])
    if not eligible(pr, run["repo"]):
        raise HTTPException(400, "Only open, non-draft, same-repository PRs can run")
    config = json.loads(controller.store.repo(run["repo"])["config"])
    if force_full_ci:
        config = {**config, "force_full_ci": True}
    try:
        new_id = await asyncio.to_thread(
            partial(
                controller.store.enqueue,
                run["repo"],
                pr,
                config,
                retry=True,
                require_enabled=True,
                pr_generation=generation,
                bot_hold=BOT_HOLD if bot_pr(pr) else None,
                reviewed=(run["head"], run["base"]),
            )
        )
    except (PullRequestPaused, RetryLimitReached, RevisionChanged) as exc:
        raise HTTPException(409, str(exc)) from None
    if new_id is None:
        if not controller.store.repo(run["repo"])["enabled"]:
            raise HTTPException(400, "Enable the repository before retrying")
        raise HTTPException(409, "Could not queue retry")
    controller.notify()
    return new_id


def persist_repo_config(
    controller,
    name: str,
    config,
    *,
    expected_review_revision: str | None = None,
    only_keys: Collection[str] | None = None,
) -> None:
    """Store a repository's configuration, refusing what my-ci does not allow.

    ``only_keys`` makes this a partial save: the stored configuration becomes the row's own
    values for every key outside it, overwritten by ``config``'s values for the keys inside,
    validated again through ``RepoConfig``. The overlay happens inside the transaction and
    after the row is read, so a save that landed between the caller's read and this
    transaction keeps its non-listed keys (F9). Without it the configuration is stored as
    given.
    """
    from localci.app import RepoConfig

    if not isinstance(config, RepoConfig):
        config = RepoConfig(**config)
    controller.store.keep_integrations()
    with controller.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        active = json.loads(db.execute("SELECT value FROM settings WHERE key='integrations'").fetchone()[0])
        current = json.loads(db.execute("SELECT config FROM repos WHERE name=?", (name,)).fetchone()[0])
        if expected_review_revision is not None:
            # Inside the transaction and before any write: a caller that read the
            # settings earlier must not overwrite a save that landed in between (D6).
            from localci.editor_model import ReviewRevisionChanged, review_revision

            current_revision = review_revision(current)
            if current_revision != expected_review_revision:
                raise ReviewRevisionChanged(current_revision)
        if only_keys is not None:
            # The row, not the caller's read, is the base of a partial save: keys the save
            # does not own keep the value the row holds now, and the merged result goes
            # through ``RepoConfig`` like every other write (F9).
            sent = config.model_dump()
            updates = config.review_key_updates
            config = RepoConfig(**{**current, **{key: sent[key] for key in only_keys}})
            # Private values are never a stored key, so they never enter the overlay.
            config.review_key_updates = updates
        # These refusals describe the configuration about to be stored, so a partial save
        # is judged on the row it is merged into, not on the values it read before (F9).
        if config.review and not active["mergecraft"]:
            raise HTTPException(
                400, "Add mergeCraft review in Settings before turning it on for a repository"
            )
        if config.enabled and not config.workflows and not config.review:
            raise HTTPException(
                400,
                "Select at least one CI workflow" + (" or mergeCraft review" if active["mergecraft"] else ""),
            )
        saved = config.model_dump()
        for key in ("ci_requires_review", "require_previous_workflow_success"):
            if key not in config.model_fields_set:
                saved[key] = current.get(key, False)
        if saved["ci_requires_review"] and not config.review:
            raise HTTPException(400, "Enable mergeCraft review or remove the CI prerequisite")
        for key in ("backup_workflow", "backup_delay_minutes"):
            if key not in config.model_fields_set:
                saved[key] = current.get(key, saved[key])
        if not config.enabled or saved["backup_workflow"] != current.get("backup_workflow", ""):
            db.execute("DELETE FROM backup_ci WHERE repo=?", (name,))
        if "github_actions_pause" not in config.model_fields_set:
            saved["github_actions_pause"] = current.get("github_actions_pause", False)
        if "review_pipeline" not in config.model_fields_set:
            saved["review_pipeline"] = current.get("review_pipeline", [])
        if "auto_merge" not in config.model_fields_set:
            # A client that does not know about auto-merge must not switch it off.
            saved["auto_merge"] = current.get("auto_merge", saved["auto_merge"])
        if "lanes" not in config.model_fields_set:
            # Nor may one that does not know about lanes remove them.
            saved["lanes"] = current.get("lanes", [])
        # ``paused`` is written only by ``Store.pause_lane`` and ``Store.resume_lane``: a
        # saved lane keeps its stored value, so a form loaded before the lane engine paused
        # it cannot lift the pause. A lane new in the request starts as it is sent.
        stored = {
            lane.get("id"): lane.get("paused", False)
            for lane in current.get("lanes") or []
            if isinstance(lane, dict)
        }
        for lane in saved["lanes"]:
            if lane["id"] in stored:
                lane["paused"] = bool(stored[lane["id"]])
        # A pause's stored reason goes with its lane: not kept for a lane removed, or added
        # anew, by this save.
        pauses = lane_pauses(db, name)
        kept = {lane["id"] for lane in saved["lanes"] if lane["id"] in stored and lane["paused"]}
        if set(pauses) - kept:
            save_lane_pauses(db, name, {lane: entry for lane, entry in pauses.items() if lane in kept})
        if not active["mergecraft"] and (
            config.review_key_updates or saved["review_pipeline"] != current.get("review_pipeline", [])
        ):
            raise HTTPException(400, "Enable the mergeCraft integration to edit its pipeline")
        keys = {
            slot.credential for reviewer in pipeline_v2(saved["review_pipeline"]) for slot in reviewer.chain
        }
        # Deprecated: PUT /api/repos still accepts review_key_updates for one release; the
        # mergeCraft tab no longer sends it. New keys use the secrets route.
        for key, secret_value in config.review_key_updates.items():
            raw = secret_value.get_secret_value()
            if key not in keys or not raw.strip() or len(raw) > 20000 or any(c in raw for c in "\0\n\r"):
                raise HTTPException(400, "Enter a single-line API key for a credential used in the pipeline")
            db.execute(
                "INSERT INTO secrets VALUES(?,?,?) ON CONFLICT(repo,name) DO UPDATE SET ciphertext=excluded.ciphertext",
                (name, f"review:{key}", controller.cipher.encrypt(raw.encode()).decode()),
            )
        if "review_pipeline" in config.model_fields_set:
            existing = {row[0] for row in db.execute("SELECT name FROM secrets WHERE repo=?", (name,))}
            for key in sorted(keys):
                if f"review:{key}" not in existing:
                    raise HTTPException(400, f"Enter a private value for {key}")
        db.execute(
            "UPDATE repos SET enabled=?,config=? WHERE name=?",
            (int(config.enabled), json.dumps(saved), name),
        )
    if not config.enabled:
        for row in controller.store.rows(
            "SELECT id FROM runs WHERE repo=? AND state IN ('queued','running')", (name,)
        ):
            controller.store.request_cancel(row["id"], "repo_disabled", "Repository disabled")
    controller.notify()
