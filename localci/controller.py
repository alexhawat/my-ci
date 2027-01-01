import asyncio
import contextlib
import json
import logging
import os
import shutil
import sqlite3
import time
from functools import partial
from pathlib import Path

import httpx
from cryptography.fernet import Fernet

from localci import backup_ci, failure_memory, key_backups, updater
from localci.dependency_cache import apply_purges
from localci.github import GitHub
from localci.github_snapshot import GITHUB_CHECKS_REFRESH_SECONDS, compact_github_checks
from localci.job_storage import job_storage
from localci.lane_fix import attempt_directories, remove_scratch
from localci.log_context import log_context
from localci.log_timeline import index_legacy_run
from localci.policy import BOT_HOLD, bot_pr, eligible
from localci.reporting import comment_body, reports
from localci.review_reconcile import reconcile_legacy_reviews
from localci.run_limits import fits_host, has_memory, has_space
from localci.runner import Runner, discard_credentials, redaction_values
from localci.storage_budget import GIB, Lease, Pressure, Storage
from localci.store import FAILURE_MEMORY_DAYS, HISTORY_SECONDS, PR_PAUSED, Store

log = logging.getLogger(__name__)

PUBLISH_ATTEMPTS = 3  # Only permanent failures of a final publication count toward abandonment.
NETWORK_SWEEP_SECONDS = 600


# The review-image probe is a heartbeat step: bound it, and do not repeat it every pass.
REVIEW_IMAGE_TIMEOUT = 5.0
REVIEW_IMAGE_REFRESH_SECONDS = 30.0


def worker_instance() -> str:
    """Bind the health record to this container, including restarts of the same ID."""
    stat = Path("/proc/1/stat")
    started = stat.read_text().rsplit(")", 1)[1].split()[19] if stat.exists() else ""
    return f"{os.environ.get('HOSTNAME', '')}:{started}"


class Controller:
    def __init__(self, root: Path, *, failure_memory_days: int = FAILURE_MEMORY_DAYS):
        self.root = root
        self.storage = Storage(root)
        self.leases: dict[str, Lease] = {}
        # The execution worker's setting; the dashboard reads it from the worker's status.
        self.failure_memory_days = failure_memory_days
        # Whether the prune leaves what the failure memory has yet to read, and since when
        # its sweep has failed.
        self.hold_uncaptured = False
        self.capture_failing_since: float | None = None
        root.mkdir(parents=True, exist_ok=True)
        self.store = Store(root / "localci.db")
        self.github = GitHub(Path(os.environ.get("LOCALCI_TOKEN_FILE", "/run/secrets/github-token")))
        key = root / "encryption.key"
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not os.path.lexists(key):
                if (
                    db.execute(
                        "SELECT 1 FROM secrets UNION ALL SELECT 1 FROM agent_tokens LIMIT 1"
                    ).fetchone()
                    or db.execute("SELECT 1 FROM sqlite_master WHERE name='credential_key'").fetchone()
                ):
                    raise RuntimeError("Restore the missing encryption.key before restarting")
                fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(Fernet.generate_key())
                    f.flush()
                    os.fsync(f.fileno())
            master = key_backups.read_key(key)
            key_backups.check_credentials(db, master, migrate=True)
        self.cipher = key_backups.cipher(master)
        self.agent_pepper = key_backups.derive(master, b"agent-auth")
        self.legacy_pepper = master[:32]
        self.github.app_credentials = lambda: self.secrets("__github_app__", "app")
        self.capacity: dict = {}
        self.login = ""
        # Separate sources so one cannot overwrite or prematurely clear another.
        self.poll_error = self.capacity_error = ""
        # Finalization failures by run id, with the time they happened.
        self.run_errors: dict[str, tuple[str, float]] = {}
        self.next_reclaim = 0.0
        self.last_poll = 0.0
        self.last_discovery = 0.0
        self.last_dashboard_pr_sync = float("-inf")
        self.lock = asyncio.Lock()
        self.publish_lock = asyncio.Lock()
        # Permanent final failures and transient/pending backoff have separate budgets.
        self.publish_retries: dict[str, tuple[int, float]] = {}
        self.publish_backoff: dict[str, tuple[int, float]] = {}
        self.wake = asyncio.Event()
        self.containers_swept = asyncio.Event()
        self.base_url = os.environ.get("LOCALCI_URL", "http://localhost:8787").rstrip("/")
        self.host_label = os.environ.get("LOCALCI_HOST_LABEL", "local worker")
        # Set by the execution worker once it has inspected its own container.
        self.deployment: dict | None = None
        # The review image the worker runs, with the editor contract it speaks (spec §5.3).
        # None means "not known": no probe has succeeded yet, or the image reference changed.
        self.review_image: dict | None = None
        self._review_image_ref: str | None = None
        self._review_image_at = 0.0
        self.update_unavailable = "The execution worker has not started yet."

    @property
    def error(self) -> str:
        # A copy: expire_run_errors() removes entries from a worker thread.
        failures = [message for message, _ in list(self.run_errors.values())]
        return "; ".join(e for e in (self.poll_error, self.capacity_error, *failures) if e)

    def expire_run_errors(self):
        """Keep a finalization failure visible while its run is still marked active
        (stuck until the worker restarts), and for a few minutes after it is not."""
        for rid, (_, since) in list(self.run_errors.items()):
            stuck = self.store.rows("SELECT 1 FROM runs WHERE id=? AND state IN ('queued','running')", (rid,))
            if not stuck and time.time() - since > 300:
                self.run_errors.pop(rid, None)

    def status(self):
        rows = self.store.rows("SELECT value FROM settings WHERE key='worker_status'")
        status = (
            json.loads(rows[0]["value"])
            if rows
            else {
                "login": self.login,
                "error": self.error,
                "last_poll": self.last_poll,
                "capacity": self.capacity,
                "heartbeat": 0,
            }
        )
        status["online"] = bool(status.get("heartbeat") and 0 <= time.time() - status["heartbeat"] < 30)
        return status

    def notify(self, *, discover=False):
        # Durable requests cross the dashboard/worker process boundary.
        import uuid

        with self.store.connect() as db:
            for key in ["worker_wake", "worker_sync"] if discover else ["worker_wake"]:
                db.execute(
                    "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, uuid.uuid4().hex),
                )
        self.wake.set()

    async def read_review_image(self, ref: str) -> dict | None:
        """Inspect ``ref`` for its id and editor contract label, or ``None``.

        ``None`` means "could not inspect" (missing CLI, daemon error, non-zero exit,
        or a probe that outlived its deadline), which is not the same as "inspected,
        no label". The dashboard has no Docker socket; this record is how
        ``editor_state()`` learns that the image predates hosted mode (spec §5.3).
        """
        try:
            code, output = await updater.docker(
                "image",
                "inspect",
                "--format",
                '{{.Id}} {{index .Config.Labels "org.my-ci.editor-contract"}}',
                ref,
                max_seconds=REVIEW_IMAGE_TIMEOUT,
            )
        except OSError:
            return None
        if code:
            return None
        image_id, _, label = output.strip().partition(" ")
        label = label.strip()
        return {
            "id": image_id,
            "editor_contract": label if label and label != "<no value>" else None,
        }

    async def refresh_review_image(self, *, force: bool = False) -> None:
        """Refresh the reported image at most once per interval, or when ``ref`` changes.

        A failed probe never downgrades a successful observation: the last value is
        kept. When the reference itself changed, the old value belongs to another
        image, so it becomes unknown until the new one answers.
        """
        ref = os.environ.get("LOCALCI_REVIEW_IMAGE", "localci-review:1")
        now = time.monotonic()
        changed = ref != self._review_image_ref
        if not force and not changed and now - self._review_image_at < REVIEW_IMAGE_REFRESH_SECONDS:
            return
        if changed:
            self.review_image = None
        record = await self.read_review_image(ref)
        self._review_image_ref = ref
        self._review_image_at = now
        if record is not None:
            self.review_image = record

    async def heartbeat(self, seen):
        """Publish progress only after completing a scheduler pass."""
        rows = await asyncio.to_thread(
            self.store.rows, "SELECT key,value FROM settings WHERE key IN ('worker_wake','worker_sync')"
        )
        for row in rows:
            if seen.get(row["key"]) != row["value"]:
                seen[row["key"]] = row["value"]
                if row["key"] == "worker_sync":
                    self.last_discovery = 0
                self.wake.set()
        await self.refresh_review_image()
        await asyncio.to_thread(
            self.store.execute,
            "INSERT INTO settings VALUES('worker_status',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (
                json.dumps(
                    {
                        "login": self.login,
                        "error": self.error,
                        "last_poll": self.last_poll,
                        "capacity": self.capacity,
                        "version": updater.version(),
                        "update_unavailable": self.update_unavailable,
                        "update_protocol": updater.PROTOCOL,
                        "review_image": self.review_image,
                        "failure_memory_days": self.failure_memory_days,
                        "heartbeat": time.time(),
                        "instance": worker_instance(),
                    }
                ),
            ),
        )

    def secrets(self, repo: str, scope: str) -> dict[str, str]:
        return {
            row["name"].split(":", 1)[1]: self.cipher.decrypt(row["ciphertext"].encode()).decode()
            for row in self.store.rows(
                "SELECT * FROM secrets WHERE repo=? AND name LIKE ?", (repo, scope + ":%")
            )
        }

    async def discover(self):
        self.login, repos = await self.github.discover()
        await asyncio.to_thread(self.store.discover, repos)
        self.last_discovery = time.time()
        log.info("Discovered %d GitHub repositories", len(repos), extra=log_context("github-sync"))

    async def cache_github_checks(self, repo: str):
        snapshots = await asyncio.to_thread(self.store.github_checks_snapshots)
        previous = snapshots.get(repo, {})
        if time.time() - float(previous.get("saved") or 0) < GITHUB_CHECKS_REFRESH_SECONDS:
            return
        try:
            data = await self.github.pull_request_checks(repo)
        except Exception:
            log.warning(
                "GitHub pull request check snapshot failed for %s",
                repo,
                exc_info=True,
                extra=log_context("github-sync", repo=repo),
            )
            return
        prs = compact_github_checks(data)
        await asyncio.to_thread(self.store.save_github_checks_snapshot, repo, prs)

    async def poll(self):
        async with self.lock:
            if time.time() - self.last_discovery > 600:
                await self.discover()
            watched = await asyncio.to_thread(self.store.watched_repos)
            watched_names = {repo["name"] for repo in watched}
            stale_snapshots = await asyncio.to_thread(self.store.github_checks_snapshots)
            for repo_name in stale_snapshots:
                if repo_name not in watched_names:
                    await asyncio.to_thread(self.store.delete_github_checks_snapshot, repo_name)
            for repo in watched:
                try:
                    generations = await asyncio.to_thread(self.store.pr_execution_generations, repo["name"])
                    # Oldest first: a PR closing between page requests then shifts later
                    # pages toward newer PRs less often than the default newest-first order.
                    prs = await self.github.pages(
                        f"repos/{repo['name']}/pulls?state=open&sort=created&direction=asc"
                    )
                    # Before anything compares or stores revisions: see GitHub.resolve_bases.
                    prs = await self.github.resolve_bases(repo["name"], prs)
                    if not repo["enabled"]:
                        # Watched only: list its PRs for the dashboard, never run or report.
                        await asyncio.to_thread(self.store.replace_prs, repo["name"], prs)
                        await asyncio.to_thread(
                            self.store.prune_github_checks_snapshot,
                            repo["name"],
                            {pr["number"] for pr in prs},
                        )
                        await self.cache_github_checks(repo["name"])
                        await asyncio.to_thread(
                            self.store.execute, "UPDATE repos SET error='' WHERE name=?", (repo["name"],)
                        )
                        continue
                    await asyncio.to_thread(
                        self.store.cancel_stale, repo["name"], prs, pr_generations=generations
                    )
                    await asyncio.to_thread(self.store.replace_prs, repo["name"], prs)
                    await asyncio.to_thread(
                        self.store.prune_github_checks_snapshot,
                        repo["name"],
                        {pr["number"] for pr in prs},
                    )
                    await self.cache_github_checks(repo["name"])
                    config = json.loads(repo["config"])
                    for pr in prs:
                        if eligible(pr, repo["name"]):
                            if workflow := config.get("backup_workflow"):
                                state = await backup_ci.hosted_state(self.github, repo["name"], workflow, pr)
                                if not await asyncio.to_thread(
                                    backup_ci.observe, self.store, repo["name"], pr, config, state
                                ):
                                    continue
                            # Bot PRs run privileged CI only after an operator starts them,
                            # unless the repository allows it when the run is enqueued.
                            await asyncio.to_thread(
                                partial(
                                    self.store.enqueue,
                                    repo["name"],
                                    pr,
                                    config,
                                    bot_hold=BOT_HOLD if bot_pr(pr) else None,
                                    require_enabled=True,
                                    pr_generation=generations.get(pr["number"], 0),
                                )
                            )
                    await asyncio.to_thread(
                        self.store.execute, "UPDATE repos SET error='' WHERE name=?", (repo["name"],)
                    )
                except Exception as exc:
                    log.warning(
                        "Pull request sync failed for %s",
                        repo["name"],
                        exc_info=True,
                        extra=log_context("github-sync", repo=repo["name"]),
                    )
                    await asyncio.to_thread(
                        self.store.execute, "UPDATE repos SET error=? WHERE name=?", (str(exc), repo["name"])
                    )
            self.last_poll = time.time()
            self.poll_error = ""
            await self.publish()

    async def sync_dashboard_pr_statuses(self):
        if time.monotonic() - self.last_dashboard_pr_sync < 60:
            return
        self.last_dashboard_pr_sync = time.monotonic()
        candidates = await asyncio.to_thread(self.store.dashboard_pr_status_candidates, time.time() - 3600)

        async def check(candidate):
            repo, number = candidate["repo"], candidate["pr"]
            try:
                pr = await self.github.request("GET", f"repos/{repo}/pulls/{number}", timeout=5)
            except (RuntimeError, httpx.HTTPError, OSError):
                merged = False
            else:
                merged = bool(pr and (pr.get("merged_at") or pr.get("merged")))
            await asyncio.to_thread(self.store.record_dashboard_pr_status, repo, number, merged)
            if merged:
                log.info(
                    "GitHub reported this pull request as merged",
                    extra=log_context("merge", repo=repo, pr=number, merge=pr.get("merge_commit_sha") or ""),
                )

        await asyncio.gather(*map(check, candidates))

    def redaction(self, repo: str) -> list[str]:
        """What to redact from the repository's output: its credentials and the host's token."""
        values = redaction_values(self.secrets(repo, "ci"), self.secrets(repo, "review"))
        if self.github.token_path.is_file():
            values.append(self.github.token())
        return values

    def reports(self, run):
        if run["end_reason"] == "awaiting_approval":
            return {}  # Nothing ran; the commit status alone explains the hold.
        return reports(run, self.root, self.store, self.redaction(run["repo"]))

    async def publish(self):
        async with self.publish_lock:
            await self._publish()

    async def _publish(self):
        await asyncio.to_thread(
            self.store.execute,
            """UPDATE runs SET published=1 WHERE state NOT IN ('queued','running') AND EXISTS (
            SELECT 1 FROM runs newer WHERE newer.repo=runs.repo AND newer.pr=runs.pr AND newer.created>runs.created)""",
        )
        # Only the newest attempt for a PR may update its aggregate status. Old completions never overwrite it.
        for run in await asyncio.to_thread(
            self.store.rows,
            """SELECT r.* FROM runs r WHERE r.published=0 AND NOT EXISTS (
                SELECT 1 FROM runs newer WHERE newer.repo=r.repo AND newer.pr=r.pr AND newer.created>r.created)
                ORDER BY r.created DESC LIMIT 50""",
        ):
            retry_at = max(
                self.publish_retries.get(run["id"], (0, 0))[1],
                self.publish_backoff.get(run["id"], (0, 0))[1],
            )
            if time.time() < retry_at:
                continue
            state = {
                "queued": "pending",
                "running": "pending",
                "success": "success",
                "failure": "failure",
            }.get(run["state"], "error")
            description = run["message"] or f"my-ci {run['state']} on {self.host_label}"
            try:
                evidence = await asyncio.to_thread(self.reports, run)
                # Recheck before final phase comments as well as aggregate results.
                if state != "pending" or evidence:
                    current = await self.github.request("GET", f"repos/{run['repo']}/pulls/{run['pr']}")
                    [current] = await self.github.resolve_bases(run["repo"], [current])
                    if (current["head"]["sha"], current["base"]["sha"]) != (run["head"], run["base"]):
                        await asyncio.to_thread(
                            self.store.execute,
                            "UPDATE runs SET published=1,publish_error='Superseded revision; not published' WHERE id=?",
                            (run["id"],),
                        )
                        self.publish_retries.pop(run["id"], None)
                        self.publish_backoff.pop(run["id"], None)
                        continue
                reporting = await self.github.status(
                    run, state, description, f"{self.base_url}/?run={run['id']}"
                )
                order = list(evidence)
                if evidence.get("review", {}).get("source") == "workflow" and "ci" in evidence:
                    # The CI comment links the review a workflow reported, so post that first.
                    order = ["review", "ci"]
                for kind in order:
                    report = evidence[kind]
                    published = await self.github.comment(
                        run, kind, comment_body(run, kind, report, f"{self.base_url}/?run={run['id']}")
                    )
                    if (
                        kind == "review"
                        and report.get("source") == "workflow"
                        and "ci" in evidence
                        and isinstance(published, dict)
                        and str(published.get("html_url", "")).startswith("https://github.com/")
                    ):
                        evidence["ci"]["review_url"] = published["html_url"]
                if reporting:
                    await asyncio.to_thread(
                        self.store.execute,
                        "INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (f"reporting:{run['repo']}", json.dumps(reporting)),
                    )
                await asyncio.to_thread(
                    self.store.execute,
                    "UPDATE runs SET published=1,publish_error='' WHERE id=? AND state=? AND steps=?",
                    (run["id"], run["state"], run["steps"]),
                )
                self.publish_retries.pop(run["id"], None)
                self.publish_backoff.pop(run["id"], None)
            except Exception as exc:
                final = state != "pending"
                permanent = final and getattr(exc, "status", None) in (404, 410, 422)
                failures = self.publish_retries.get(run["id"], (0, 0))[0] + int(permanent)
                if permanent:
                    self.publish_retries[run["id"]] = (failures, 0.0)
                log.warning(
                    "GitHub publication failed for run %s",
                    run["id"],
                    exc_info=True,
                    extra=log_context("github-report", run=run),
                )
                if failures >= PUBLISH_ATTEMPTS:
                    # Only a final target that is missing or invalid is unrecoverable.
                    # Network, authentication, server and rate-limit failures keep retrying.
                    self.publish_retries.pop(run["id"], None)
                    self.publish_backoff.pop(run["id"], None)
                    await asyncio.to_thread(
                        self.store.execute,
                        "UPDATE runs SET published=1,publish_error=? WHERE id=? AND state=? AND steps=?",
                        (
                            f"{exc}; not published after {failures} permanent failures",
                            run["id"],
                            run["state"],
                            run["steps"],
                        ),
                    )
                    continue
                # Honour GitHub's requested wait (rate limits) when it is longer than ours.
                transient = self.publish_backoff.get(run["id"], (0, 0))[0] + 1
                delay = max(min(300, 5 * 2 ** (transient - 1)), getattr(exc, "retry_after", None) or 0)
                self.publish_backoff[run["id"]] = (transient, time.time() + delay)
                await asyncio.to_thread(
                    self.store.execute,
                    "UPDATE runs SET publish_error=? WHERE id=?",
                    (f"{exc}; retrying with backoff", run["id"]),
                )

    async def monitor(self):
        while True:
            self.wake.clear()
            try:
                await self.poll()
                await self.capture_failures()  # Before the prune deletes what it reads.
                await asyncio.to_thread(self.prune)
                await self.sync_dashboard_pr_statuses()
            except Exception as exc:
                if not self.poll_error or self.poll_error != str(exc):
                    log.warning("GitHub monitor failed", exc_info=True, extra=log_context("github-sync"))
                self.poll_error = str(exc)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), 60)

    async def capture_failures(self):
        now = time.time()
        try:
            await asyncio.to_thread(failure_memory.capture, self, now)
            self.capture_failing_since = None
        except Exception as exc:
            if self.capture_failing_since is None:
                self.capture_failing_since = now
            log.warning(
                "The failure memory sweep failed (%s)",
                type(exc).__name__,
                extra=log_context("failure-memory"),
            )
        # A sweep that works catches up. One that keeps failing must not keep history for good.
        failing = self.capture_failing_since
        self.hold_uncaptured = self.failure_memory_days > 0 and (failing is None or now - failing < 86400)

    def prune(self):
        now = time.time()
        cutoff = now - HISTORY_SECONDS
        expired, finished = self.store.prune_history(
            now, cutoff, self.failure_memory_days, hold_uncaptured=self.hold_uncaptured
        )
        for rid in expired:
            self.publish_retries.pop(rid, None)
            self.publish_backoff.pop(rid, None)
            (self.root / "logs" / f"{rid}.log").unlink(missing_ok=True)
            shutil.rmtree(self.root / "artifacts" / rid, ignore_errors=True)
        for directory in attempt_directories(self.root):
            if directory.name not in finished:
                continue
            if finished[directory.name] < cutoff:
                shutil.rmtree(directory, ignore_errors=True)
            else:
                remove_scratch(directory)
        try:
            for repo, size in apply_purges(self.store, self.root).items():
                log.info(
                    "Cleared the dependency cache (%s bytes)",
                    size,
                    extra=log_context("dependency-cache-purge", repo=repo),
                )
        except OSError:
            log.warning("Could not clear a dependency cache; retrying", exc_info=True)
        if now >= self.next_reclaim:
            self.next_reclaim = now + 86400
            try:
                self.store.reclaim_space()
            except (OSError, sqlite3.Error):
                log.warning("Database compaction deferred", exc_info=True)

    async def index_legacy_logs(self):
        while True:
            try:
                imported = await asyncio.to_thread(index_legacy_run, self.root, self.store)
            except (OSError, sqlite3.Error):
                log.warning(
                    "Could not index legacy run output", exc_info=True, extra=log_context("log-index")
                )
                imported = False
            await asyncio.sleep(1 if imported else 60)

    async def worker(self):
        # Only the exclusive worker service may recover runs and manage containers.
        def discard_work():
            work = self.root / "work"
            for directory in work.glob("*"):
                if directory.is_dir() and not directory.is_symlink():
                    discard_credentials(directory)
            shutil.rmtree(work, ignore_errors=True)

        await asyncio.to_thread(discard_work)
        await asyncio.to_thread(self.store.reconcile_results)
        await asyncio.to_thread(reconcile_legacy_reviews, self.store, self.root)
        runner = Runner(self.store, self.github, self.root, self.secrets)
        # Allow a cold daemon the worker health check's startup grace period.
        code, output = await updater.docker("info", "--format", "{{json .}}", max_seconds=30)
        if code:
            raise RuntimeError("Could not read Docker capacity")
        info = json.loads(output)
        self.capacity = {
            "cpus": info["NCPU"],
            "memory_gb": int(info["MemTotal"] / 2**30),
            **job_storage().capacity(),
        }
        log.info("Docker capacity: %s CPUs, %s GiB RAM", self.capacity["cpus"], self.capacity["memory_gb"])
        await runner.cleanup_networks(startup=True)
        await self.storage.configure(info)
        self.containers_swept.set()
        self.deployment, self.update_unavailable = await updater.detect()
        await updater.reconcile(self.store)  # The helper that replaced the previous worker.
        for row in await asyncio.to_thread(self.store.rows, "SELECT id FROM runs WHERE state='running'"):
            await asyncio.to_thread(
                partial(
                    self.store.finish,
                    row["id"],
                    "error",
                    "Execution worker restarted before this run completed",
                    reason="worker_interrupted",
                )
            )
        await self.schedule()

    async def execute_run(self, run):
        runner = Runner(self.store, self.github, self.root, self.secrets)
        runner.lease = self.leases.get(run["id"])
        log.info("Execution started", extra=log_context("run-start", run=run))
        try:
            try:
                await runner.execute(run)
            finally:
                if lease := self.leases.get(run["id"]):
                    await self.storage.clean(lease.slot)
        except Exception:
            log.exception("Run execution failed", extra=log_context("run-failure", run=run))
            await asyncio.to_thread(
                self.store.finish, run["id"], "error", "Worker setup failed; inspect execution worker logs"
            )
        log.info("Execution finalized", extra=log_context("run-finish", run=run))
        # Resume may already have triggered a poll before cancellation finished.
        if await asyncio.to_thread(
            self.store.rows,
            "SELECT 1 FROM runs r JOIN pr_execution p ON p.repo=r.repo AND p.number=r.pr "
            "WHERE r.id=? AND r.end_reason=? AND r.state='cancelled' AND p.paused=0",
            (run["id"], PR_PAUSED),
        ):
            self.wake.set()
        await self.publish()

    async def schedule(self):
        seen = {}
        active = {}
        swept = checked = time.monotonic()
        sweep: asyncio.Future = asyncio.get_running_loop().create_future()
        sweep.set_result(None)
        try:
            while True:
                done = {t for t in active if t.done()}
                for task in done:
                    try:
                        task.result()
                    except Exception as exc:
                        run = active[task]["run"]
                        rid = run["id"]
                        log.exception("Could not finalize the run", extra=log_context("run-failure", run=run))
                        self.run_errors[rid] = (f"Run {rid[:8]} finalization failed: {exc}", time.time())
                    if lease := self.leases.pop(active[task]["run"]["id"], None):
                        self.storage.budget.release(lease.slot)
                    del active[task]
                await asyncio.to_thread(self.expire_run_errors)
                if time.monotonic() - swept > NETWORK_SWEEP_SECONDS and sweep.done():
                    # Check leases in the background so Docker cannot delay new claims.
                    if sweep.exception() is not None:
                        log.warning("Previous worker resource sweep failed")
                    swept = time.monotonic()
                    sweep = asyncio.create_task(
                        Runner(self.store, self.github, self.root, self.secrets).cleanup_networks()
                    )
                settings = await asyncio.to_thread(self.store.settings, self.capacity)
                update = await asyncio.to_thread(updater.load, self.store)
                if update.get("state") == "requested" and not active:
                    await updater.start(self.store, self.deployment, self.update_unavailable)
                elif update.get("state") == "running" and time.monotonic() - checked > 5:
                    checked = time.monotonic()
                    await updater.reconcile(self.store)
                unfit = False
                low_disk = False
                storage_error = ""
                low_memory = False
                # Lowering the limit drains existing runs; it never kills them. A requested
                # update drains them the same way before it restarts the services.
                while updater.admits_runs(settings, update) and len(active) < settings["max_parallel_runs"]:
                    # In-flight runs retain their old limits after a settings change.
                    if not all(fits_host(self.capacity, [*active.values(), settings])):
                        unfit = bool(
                            await asyncio.to_thread(
                                self.store.rows,
                                "SELECT id FROM runs WHERE state='queued' AND cancel=0 LIMIT 1",
                            )
                        )
                        break
                    if not await asyncio.to_thread(has_space, self.root, GIB * (1 + len(active))):
                        self.storage.budget.report("data", "Insufficient free space on the data volume")
                        low_disk = True
                        break
                    self.storage.budget.report("data", "")
                    # With hybrid storage more runs share the host, and other programs use
                    # its memory too. A run with the host to itself always starts.
                    job_memory = self.capacity.get("job_memory_gb", 0)
                    if (
                        active
                        and job_memory
                        and not await asyncio.to_thread(
                            has_memory, settings["memory_gb_per_run"] + job_memory
                        )
                    ):
                        low_memory = True
                        break
                    if self.storage.policy.required and not await asyncio.to_thread(
                        self.store.rows, "SELECT id FROM runs WHERE state='queued' AND cancel=0 LIMIT 1"
                    ):
                        break
                    try:
                        lease = await self.storage.acquire()
                    except (Pressure, OSError):
                        storage_error = "Check storage mounts, disk space and surviving worker containers."
                        self.storage.budget.report("admission", storage_error)
                        break
                    self.storage.budget.report("admission", "")
                    try:
                        run = await asyncio.to_thread(self.store.claim, settings)
                        if not run:
                            break
                        if lease:
                            self.leases[run["id"]] = lease
                            lease = None
                    finally:
                        if lease:
                            self.storage.budget.release(lease.slot)
                    active[asyncio.create_task(self.execute_run(run))] = {**settings, "run": run}
                # Recheck on each pass so the warning clears when capacity recovers.
                self.capacity_error = (
                    "Low disk space. Free worker storage before starting new runs."
                    if low_disk
                    else "Queued run does not fit configured host capacity; reduce CPU/memory limits "
                    "or free an active run"
                    if unfit
                    else "Waiting for free host memory before starting another run."
                    if low_memory
                    else storage_error
                )
                await self.heartbeat(seen)
                await asyncio.sleep(1)
        finally:
            sweep.cancel()
            for task in active:
                task.cancel()
            await asyncio.gather(sweep, *active, return_exceptions=True)
            for lease in self.leases.values():
                self.storage.budget.release(lease.slot)
            self.leases.clear()
