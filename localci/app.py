import asyncio
import json
import logging
import os
import re
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import httpx
import yaml
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr, field_validator

from localci import github_status
from localci.agent_api import EDITOR_MOUNT, register_agent_api
from localci.agent_dashboard import register_agent_dashboard
from localci.agent_mcp import build_mcp_app
from localci.agent_operations import persist_repo_config, retry_pull_request_run
from localci.agent_tokens import token_store_from_controller
from localci.auth_middleware import enforce_dashboard_access
from localci.auth_routes import register_auth_routes
from localci.auth_service import AuthService
from localci.auth_session import session_from_request
from localci.auto_merge import AutoMergeConfig
from localci.controller import Controller
from localci.dashboard import enrich_run, register_dashboard
from localci.decisions import list_ranked_decisions
from localci.github import GitHubError, app_jwt
from localci.lanes import MAX_LANES, LaneConfig, validate_lanes
from localci.log_context import log_context
from localci.policy import (
    WORKFLOW_PATH_HELP,
    eligible,
    is_local_workflow,
    is_pr_workflow,
    uses_review_action,
    valid_workflow_path,
    workflow,
)
from localci.request_limits import RequestLimits
from localci.review_pipeline import pipeline_v2, validate_stored_pipeline
from localci.store import DASHBOARD_LATEST_RUNS

logger = logging.getLogger(__name__)

ROOT = Path(os.environ.get("LOCALCI_DATA", "/data"))

DASHBOARD_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; "
    "frame-ancestors 'none'; base-uri 'none'"
)


class RepoConfig(BaseModel):
    backup_workflow: str = Field(
        default="", max_length=160, pattern=r"^(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*\.ya?ml)?$"
    )
    backup_delay_minutes: int = Field(default=10, ge=1, le=1440)
    github_actions_pause: bool = False
    enabled: bool = False
    # Show the repository's PRs and GitHub's own checks without running anything locally.
    watch_only: bool = False
    workflows: list[str] = Field(default_factory=list, max_length=30)
    require_previous_workflow_success: bool = False
    ci_requires_review: bool = False
    review: bool = False
    review_failure_threshold: Literal["major", "minor", "trivial"] = "major"
    github_auth: Literal["none", "gh"] = "none"
    job_parallelism: int = Field(default=1, ge=1, le=8)
    variables: dict[str, str] = Field(default_factory=dict)
    timeout: int = Field(default=7200, ge=60, le=14400)
    review_timeout: int = Field(default=3000, ge=60, le=3000)
    review_token_ceiling: int | None = Field(default=None, strict=True, ge=1, le=100_000_000)
    # One stored field, two shapes (D1): a list of chains (shape 1) or a list of
    # reviewer mappings (shape 2).  The reader decides which by element type; the
    # value is stored exactly as it was sent (D3).
    review_pipeline: list = Field(default_factory=list, max_length=16)
    review_key_updates: dict[str, SecretStr] = Field(default_factory=dict, exclude=True)
    _pipeline = field_validator("review_pipeline")(validate_stored_pipeline)

    # Bot-authored PRs carry third-party content; they wait for an operator unless enabled.
    run_bot_prs: bool = False
    # Reuse dependency downloads across CI runs (off by default). See docs/reference/configuration.md.
    dependency_cache_enabled: bool = False
    # With native review off, publish the mergeCraft review report a CI workflow uploaded
    # (artifact mergecraft-agents-sdk-review) as this run's review message.
    publish_workflow_review: bool = False
    # Merge PRs carrying a label once they are green (localci.auto_merge). Off by default.
    auto_merge: AutoMergeConfig = Field(default_factory=AutoMergeConfig)
    # Retarget matching PRs to a staging branch (localci.lanes). Works on watched-only repos.
    lanes: list[LaneConfig] = Field(default_factory=list, max_length=MAX_LANES)
    _lanes = field_validator("lanes")(validate_lanes)

    @field_validator("workflows")
    @classmethod
    def paths(cls, values):
        if any(not valid_workflow_path(v) for v in values):
            raise ValueError(WORKFLOW_PATH_HELP)
        if len(set(values)) != len(values):
            raise ValueError("Duplicate workflow path")
        return values

    @field_validator("variables")
    @classmethod
    def vars(cls, values):
        if any(
            not re.fullmatch(r"[A-Z][A-Z0-9_]{0,100}", k) or "\n" in v or "\r" in v for k, v in values.items()
        ):
            raise ValueError("Variables require uppercase identifiers and single-line values")
        return values


class SecretInput(BaseModel):
    name: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,100}$")
    value: str = Field(min_length=1, max_length=20000)
    scope: Literal["ci", "review"] = "review"

    @field_validator("value")
    @classmethod
    def single_line(cls, value):
        if "\n" in value or "\r" in value:
            raise ValueError("Use a single-line value; JSON credentials must be compact JSON")
        return value


class AppInput(BaseModel):
    app_id: str = Field(pattern=r"^[0-9]{1,20}$")
    private_key: str = Field(min_length=100, max_length=20000)


class Integrations(BaseModel):
    mergecraft: bool = False
    agent_access: bool = False


class IntegrationsUpdate(BaseModel):
    mergecraft: bool | None = None
    agent_access: bool | None = None


def create_app(root: Path = ROOT, *, background: bool = False) -> FastAPI:
    if background:
        raise ValueError("Execution is a separate service; run python -m localci.worker")
    controller = Controller(root)
    token_store = token_store_from_controller(controller)
    # Imported inside create_app: localci.editor_api reads RepoConfig from this module.
    from localci.editor_api import PREFIX as EDITOR_PREFIX

    def addon_enabled() -> bool:
        return bool(controller.store.integrations().get("agent_access", False))

    mcp_asgi, mcp_sessions = build_mcp_app(controller, token_store, addon_enabled)
    auth = AuthService.from_controller(controller)

    @asynccontextmanager
    async def lifespan(app):
        # The web process never starts, recovers, cancels, or publishes execution tasks.
        if auth is not None:
            await asyncio.to_thread(auth.seed_admin)
            await asyncio.to_thread(auth.store.prune_auth_data)
        async with mcp_sessions.run():
            yield
        await asyncio.to_thread(controller.store.close)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.controller = controller

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if isinstance(exc.body, dict) and "review_key_updates" in exc.body:
            # FastAPI normally echoes the rejected input, including malformed private values.
            details = [{"loc": error["loc"], "msg": error["msg"]} for error in exc.errors()]
            return JSONResponse({"detail": details}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    app.add_middleware(RequestLimits, token_store=token_store)

    @app.middleware("http")
    async def access(request: Request, call_next):
        denied = await enforce_dashboard_access(
            request,
            controller=controller,
            auth=auth,
            addon_enabled=addon_enabled,
            editor_prefixes=(EDITOR_PREFIX, EDITOR_MOUNT),
        )
        response = denied if denied is not None else await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            getattr(request.state, "editor_upstream_csp", None) or DASHBOARD_CSP
        )
        return response

    @app.get("/healthz")
    async def health():
        return {"ok": True}

    def github_app_info():
        credentials = controller.secrets("__github_app__", "app")
        if not credentials:
            return None
        rows = controller.store.rows("SELECT value FROM settings WHERE key='github_app'")
        # Connected before the name was recorded: the App ID alone identifies it.
        return {"app_id": credentials.get("app_id", ""), **(json.loads(rows[0]["value"]) if rows else {})}

    @app.get("/api/state")
    def state(request: Request):
        # Fetch shared dashboard metadata once instead of reopening SQLite for every repo.
        secret_labels = {}
        for row in controller.store.rows("SELECT repo,name FROM secrets"):
            secret_labels.setdefault(row["repo"], []).append(row["name"])
        pr_execution = controller.store.dashboard_pr_execution()
        auto_merge_results = controller.store.auto_merge_results()
        pr_data = {}
        for row in controller.store.rows("SELECT repo,data FROM prs"):
            pr_data.setdefault(row["repo"], []).append(json.loads(row["data"]))
        status_feed = github_status.snapshot(controller.store)
        repos = []
        for repo in controller.store.rows("SELECT * FROM repos ORDER BY enabled DESC,name COLLATE NOCASE"):
            data = json.loads(repo.pop("data"))
            repo.update(
                private=data["private"],
                description=data.get("description"),
                url=data["html_url"],
                config=json.loads(repo["config"]),
                default_branch=data["default_branch"],
            )
            repo["secrets"] = secret_labels.get(repo["name"], [])
            repo["auto_merge_result"] = auto_merge_results.get(repo["name"])
            repo["prs"] = [
                {
                    "number": p["number"],
                    "title": p["title"],
                    "head": p["head"]["sha"],
                    "draft": p["draft"],
                    "eligible": eligible(p, repo["name"]),
                    "paused": bool(pr_execution.get((repo["name"], p["number"]), {}).get("paused")),
                }
                for p in pr_data.get(repo["name"], [])
            ]
            repo["github_incident_notes"] = github_status.related(
                status_feed,
                github_status.API_COMPONENTS,
                "Repository sync failed"
                if repo["error"] and (repo["enabled"] or repo["config"].get("watch_only"))
                else "",
            )
            repos.append(repo)
        runs = controller.store.rows("SELECT * FROM runs ORDER BY created DESC,rowid DESC LIMIT 100")
        # Deduplicate before limiting so a busy PR cannot hide other PRs' latest runs.
        latest = controller.store.rows(DASHBOARD_LATEST_RUNS)

        def dashboard_run(run):
            return enrich_run(run, controller.store, pr_execution=pr_execution.get((run["repo"], run["pr"])))

        recent = {run["id"]: dashboard_run(run) for run in runs}
        latest = [recent[run["id"]] if run["id"] in recent else dashboard_run(run) for run in latest]
        merged = {
            (row["repo"], row["number"])
            for row in controller.store.rows("SELECT repo,number FROM dashboard_pr_status WHERE merged=1")
        }
        runs = list(recent.values())
        for run in [*runs, *latest]:
            run["pr_merged"] = (run["repo"], run["pr"]) in merged
        disk = shutil.disk_usage(controller.root)
        worker = controller.status()
        queue = {"queued": 0, "running": 0}
        for row in controller.store.rows(
            "SELECT state, COUNT(*) AS count FROM runs WHERE state IN ('queued','running') GROUP BY state"
        ):
            queue[row["state"]] = row["count"]
        dashboard_auth = {"enabled": False, "session": False}
        if auth is not None:
            session = getattr(request.state, "auth_session", None)
            if session is None:
                session = session_from_request(request, auth.config, auth.store)
            dashboard_auth = {"enabled": True, "session": session is not None}
        needs_decision = list_ranked_decisions(controller.store, now=time.time())
        return {
            "github_status": status_feed,
            "login": worker["login"],
            "repos": repos,
            "runs": runs,
            "latest_runs": latest,
            "error": worker["error"],
            "last_poll": worker["last_poll"],
            "disk_free": disk.free,
            "poll_seconds": 60,
            "github_app": github_app_info(),
            "integrations": controller.store.integrations(),
            "host": controller.host_label,
            "retention_days": 14,
            # Unknown until the worker, which owns the setting, has reported it.
            "failure_memory_days": worker.get("failure_memory_days"),
            "queue": queue,
            "execution": controller.store.settings(worker["capacity"]),
            "capacity": worker["capacity"],
            "worker": worker,
            "dashboard_auth": dashboard_auth,
            "needs_decision": needs_decision,
        }

    def repo_name(owner: str, repo: str):
        name = f"{owner}/{repo}"
        try:
            controller.store.repo(name)
        except KeyError:
            raise HTTPException(404, "Unknown repository") from None
        return name

    @app.get("/api/repos/{owner}/{repo}/workflows")
    async def workflows(owner: str, repo: str, include: list[str] = Query(default=[], max_length=30)):
        """Workflow choices: .github/workflows/ on the default branch, then other repository
        files that are selected or being added (``include``), then local-only workflows."""
        name = repo_name(owner, repo)
        if any(not valid_workflow_path(path) for path in include):
            raise HTTPException(400, WORKFLOW_PATH_HELP)
        record = controller.store.repo(name)
        data, config = json.loads(record["data"]), json.loads(record["config"])
        branch = data["default_branch"]
        try:
            entries = await controller.github.request(
                "GET", f"repos/{name}/contents/.github/workflows", params={"ref": branch}
            )
        except RuntimeError as exc:
            if "HTTP 404" not in str(exc):
                raise HTTPException(502, str(exc)) from None
            entries = []
        paths = [
            entry["path"]
            for entry in entries
            if entry["type"] == "file" and entry["name"].endswith((".yml", ".yaml"))
        ]
        overrides = {
            row["path"]: row
            for row in controller.store.rows(
                "SELECT path,version,content FROM workflow_versions WHERE repo=? AND active=1", (name,)
            )
        }
        local = sorted(path for path in overrides if is_local_workflow(path))
        for path in [*config.get("workflows", []), *include, *local]:
            if path not in paths and valid_workflow_path(path):
                paths.append(path)
        result = []
        for path in paths:
            override = overrides.get(path)
            item = {
                "path": path,
                "name": path.rsplit("/", 1)[-1],
                "source": "local"
                if is_local_workflow(path)
                else "workflows"
                if path.startswith(".github/workflows/") and path.count("/") == 2
                else "repository",
                "pr": False,
                "review": False,
                "local_version": override["version"] if override else None,
            }
            if override:
                text = override["content"]
            elif item["source"] == "local":
                result.append({**item, "error": "This local workflow was deleted"})
                continue
            else:
                try:
                    text = await controller.github.content(name, path, branch)
                except GitHubError as exc:
                    if exc.status != 404:
                        raise HTTPException(502, str(exc)) from None
                    result.append({**item, "error": f"Not found on {branch}"})
                    continue
                except (KeyError, TypeError, ValueError):
                    result.append({**item, "error": "Not a readable text file"})
                    continue
            try:
                parsed = workflow(text)
            except (RuntimeError, yaml.YAMLError):
                result.append({**item, "error": "Not a GitHub Actions workflow: it needs a jobs mapping"})
                continue
            result.append(
                {
                    **item,
                    "name": parsed.get("name", item["name"]),
                    "pr": is_pr_workflow(parsed),
                    "review": uses_review_action(parsed),
                    "variables": sorted(set(re.findall(r"vars\.([A-Za-z_][A-Za-z0-9_]*)", text))),
                    "secrets": sorted(
                        set(re.findall(r"secrets\.([A-Za-z_][A-Za-z0-9_]*)", text))
                        - {"GITHUB_TOKEN", "GH_TOKEN"}
                    ),
                    "jobs": list(parsed.get("jobs", {})),
                }
            )
        return result

    @app.get("/api/repos/{owner}/{repo}/workflow-audit")
    async def workflow_audit_get(owner: str, repo: str):
        name = await asyncio.to_thread(repo_name, owner, repo)
        from localci.workflow_audit import load_cached
        from localci.workflow_audit_fetch import audit_repository

        cached = await asyncio.to_thread(load_cached, controller.store, name)
        if cached:
            return cached
        return await audit_repository(controller, name)

    @app.post("/api/repos/{owner}/{repo}/workflow-audit")
    async def workflow_audit_refresh(owner: str, repo: str):
        name = await asyncio.to_thread(repo_name, owner, repo)
        from localci.workflow_audit_fetch import audit_repository

        return await audit_repository(controller, name)

    @app.get("/api/repos/{owner}/{repo}/lane-choices")
    async def lane_choices(owner: str, repo: str):
        """What the lane rules editor offers as choices: the repository's branches and labels
        (read from GitHub with the login my-ci already uses), and the authors of the pull
        requests my-ci has seen, newest first. Read-only. When GitHub cannot be read, the
        lists it would fill are empty and ``error`` says why, so the editor falls back to
        free text."""
        name = repo_name(owner, repo)
        errors: list[str] = []

        async def names(path: str) -> list[str]:
            try:
                items = await controller.github.pages(f"repos/{name}/{path}", max_pages=3, truncate=True)
            except (RuntimeError, httpx.HTTPError) as exc:
                errors.append(
                    str(exc) if isinstance(exc, RuntimeError) else f"GitHub could not be reached for {path}"
                )
                return []
            return sorted(
                {item["name"] for item in items if isinstance(item, dict) and item.get("name")},
                key=str.casefold,
            )

        branches, labels = await asyncio.gather(names("branches"), names("labels"))
        authors: dict[str, None] = {}
        pulls = [
            json.loads(row["data"])
            for row in controller.store.rows("SELECT data FROM prs WHERE repo=?", (name,))
        ]
        for pull in sorted(pulls, key=lambda pull: pull.get("number", 0), reverse=True):
            login = (pull.get("user") or {}).get("login")
            if isinstance(login, str) and login:
                authors.setdefault(login, None)
        for row in reversed(controller.store.lane_prs(name)):
            if row.get("author"):
                authors.setdefault(row["author"], None)
        return {
            "default_branch": json.loads(controller.store.repo(name)["data"])["default_branch"],
            "branches": branches,
            "labels": labels,
            "authors": list(authors)[:30],
            "error": "; ".join(errors),
        }

    @app.put("/api/repos/{owner}/{repo}")
    def configure(owner: str, repo: str, config: RepoConfig):
        name = repo_name(owner, repo)
        if config.watch_only and config.enabled:
            raise HTTPException(
                400, "Just watch this repo runs nothing locally; turn it off to run PR checks here"
            )
        persist_repo_config(controller, name, config)
        if config.review_key_updates:
            safe_name = name.replace("\r", "").replace("\n", "")
            safe_keys = ", ".join(sorted(config.review_key_updates)).replace("\r", "").replace("\n", "")
            logger.warning(
                "Repository %s used the deprecated review_key_updates field for %s; "
                "store review keys through the secrets route with scope review instead",
                safe_name,
                safe_keys,
                extra=log_context("repository-config", repo=name),
            )
            return {"ok": True, "deprecated": ["review_key_updates"]}
        return {"ok": True}

    @app.put("/api/repos/{owner}/{repo}/secrets")
    def secret(owner: str, repo: str, value: SecretInput):
        name = repo_name(owner, repo)
        if value.name in {"GITHUB_TOKEN", "GH_TOKEN"}:
            raise HTTPException(
                400, "Use the repository GitHub authentication selector to reuse the host gh login"
            )
        ciphertext = controller.cipher.encrypt(value.value.encode()).decode()
        controller.store.execute(
            "INSERT INTO secrets VALUES(?,?,?) ON CONFLICT(repo,name) DO UPDATE SET ciphertext=excluded.ciphertext",
            (name, f"{value.scope}:{value.name}", ciphertext),
        )
        return {"ok": True}

    @app.delete("/api/repos/{owner}/{repo}/secrets/{scope}/{name}")
    def delete_secret(owner: str, repo: str, scope: str, name: str):
        repository = repo_name(owner, repo)
        with controller.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if scope == "review":
                row = db.execute("SELECT config FROM repos WHERE name=?", (repository,)).fetchone()
                stored = json.loads(row[0]).get("review_pipeline", [])
                if any(
                    slot.credential == name for reviewer in pipeline_v2(stored) for slot in reviewer.chain
                ):
                    raise HTTPException(
                        409, "Save the pipeline with a replacement credential before deleting this key"
                    )
            db.execute("DELETE FROM secrets WHERE repo=? AND name=?", (repository, f"{scope}:{name}"))
        return {"ok": True}

    @app.post("/api/sync")
    async def sync():
        controller.notify(discover=True)
        logger.info("GitHub sync requested from the dashboard", extra=log_context("github-sync"))
        return {"ok": True}

    @app.put("/api/github-app")
    async def github_app(value: AppInput):
        try:
            credential = app_jwt(value.app_id, value.private_key)
            info = await controller.github.request("GET", "app", credential=credential)
            if str(info["id"]) != value.app_id:
                raise ValueError("App ID does not match this private key")
        except (ValueError, RuntimeError):
            raise HTTPException(400, "GitHub could not validate that App ID and private key") from None
        with controller.store.connect() as db:
            for name, text in value.model_dump().items():
                db.execute(
                    "INSERT INTO secrets VALUES(?,?,?) ON CONFLICT(repo,name) DO UPDATE SET ciphertext=excluded.ciphertext",
                    ("__github_app__", f"app:{name}", controller.cipher.encrypt(text.encode()).decode()),
                )
            # Display only, so the Settings page can name the connected App.
            db.execute(
                "INSERT INTO settings VALUES('github_app',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps({"name": str(info.get("name", "")), "slug": str(info.get("slug", ""))}),),
            )
        return {"ok": True, "name": info["name"]}

    @app.delete("/api/github-app")
    def disconnect_github_app():
        # Later results are published as commit statuses with the worker's GitHub login.
        with controller.store.connect() as db:
            db.execute("DELETE FROM secrets WHERE repo='__github_app__'")
            db.execute("DELETE FROM settings WHERE key='github_app'")
        return {"ok": True}

    @app.put("/api/integrations")
    def integrations(value: IntegrationsUpdate):
        current = controller.store.integrations()
        payload = {**current, **value.model_dump(exclude_unset=True)}
        try:
            changed = controller.store.save_integrations(payload)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        controller.notify()
        return {"integrations": controller.store.integrations(), "review_turned_off": changed}

    def get_run(rid: str):
        if not re.fullmatch("[0-9a-f]{32}", rid):
            raise HTTPException(404)
        rows = controller.store.rows("SELECT * FROM runs WHERE id=?", (rid,))
        if not rows:
            raise HTTPException(404)
        return rows[0]

    @app.get("/api/runs/{rid}/artifacts")
    def artifacts(rid: str):
        get_run(rid)
        directory = root / "artifacts" / rid
        return [
            {"path": str(p.relative_to(directory)), "bytes": p.stat().st_size}
            for p in directory.rglob("*")
            if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(directory.resolve())
        ][:500]

    @app.get("/api/runs/{rid}/artifact")
    def artifact(rid: str, path: str):
        get_run(rid)
        directory = (root / "artifacts" / rid).resolve()
        target = (directory / path).resolve()
        if not target.is_relative_to(directory) or not target.is_file():
            raise HTTPException(404)
        return FileResponse(target, filename=target.name, media_type="application/octet-stream")

    @app.post("/api/runs/{rid}/cancel")
    def cancel(rid: str):
        run = get_run(rid)
        # An operator's cancel is final for this revision until the operator retries it.
        controller.store.request_cancel(rid, "operator", "Cancelled by operator")
        logger.info("Run cancellation requested from the dashboard", extra=log_context("run-cancel", run=run))
        controller.notify()
        return {"ok": True}

    @app.post("/api/runs/{rid}/retry")
    async def retry(rid: str, force_full_ci: bool = False):
        get_run(rid)
        new_id = await retry_pull_request_run(controller, rid, force_full_ci=force_full_ci)
        return {"id": new_id}

    register_dashboard(app, controller, repo_name, get_run)
    # Imported here because localci.editor_api reads RepoConfig from this module.
    from localci import editor_proxy
    from localci.editor_api import register_editor_api

    editor = editor_proxy.configure(editor_proxy.editor_directory())
    app.state.editor_proxy = editor
    register_editor_api(app, controller)
    editor_proxy.register_editor_proxy(app, controller, editor)

    register_agent_dashboard(app, controller)
    register_agent_api(app, controller, token_store)
    app.mount("/agent/mcp", mcp_asgi)
    if auth is not None:
        app.state.auth = auth
        register_auth_routes(app, auth)

    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/")
    def index():
        return FileResponse(static / "index.html")

    return app
