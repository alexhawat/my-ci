"""The editor API (spec §3): what my-ci stores for review and what a run would use.

Every route answers under ``/api/editor/v1`` from the dashboard process, through the
same access middleware as every other dashboard route, so the Tailscale identity,
the login session, the CSRF token and the request origin are checked as they are for
the Configure dialog (spec §1.1 principle 2).

Three rules shape this module:

- With the mergeCraft add-on off the router's dependency answers exactly what an
  unknown path answers, so the tab and its API are absent together (principle 1).
- The repository of a request is always the one in its address, resolved through the
  dashboard's own ``repo_name``; no body names a repository (principle 4).
- A save goes through ``RepoConfig`` and ``persist_repo_config`` like the Configure
  dialog (principle 5), and its audit row names keys, never values (spec §2).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import yaml
from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from localci.agent_operations import persist_repo_config
from localci.app import RepoConfig, SecretInput
from localci.editor_model import (
    REVIEW_KEYS,
    MyCiPipeline,
    MyCiSettings,
    ReviewRevisionChanged,
    changed_review_keys,
    pipeline_from_config,
    review_keys,
    review_revision,
    settings_from_config,
)
from localci.github import GitHubError
from localci.log_context import log_context
from localci.review_config import EffectiveReview, effective_review_config

logger = logging.getLogger(__name__)

# The number my-ci's editor API, the shell's message set and mergeCraft's compute API share.
EDITOR_CONTRACT = 1

PREFIX = "/api/editor/v1"
BASE_PATH = ".mergecraft/config.yaml"
MAX_BASE_BYTES = 512 * 1024
# The one sentence an oversized base configuration is refused with, formatted from the cap
# so the load path and the preview path cannot drift apart (spec §3).
BASE_TOO_LARGE = f"The base configuration is larger than {MAX_BASE_BYTES // 1024} KiB"


class EditorError(Exception):
    """One editor API refusal: the code of spec §3 and the sentence the operator sees.

    ``revision`` is carried by ``stale`` alone, so a caller can reload and retry.
    """

    def __init__(self, status: int, code: str, detail: str, *, revision: str | None = None):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        self.revision = revision


class EffectiveBody(BaseModel):
    """``POST …/effective``: the base text and settings being previewed (spec §3)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    base_text: str | None = Field(default=None, alias="baseText")
    settings: MyCiSettings
    pipeline: MyCiPipeline


class ReviewSaveBody(BaseModel):
    """``PUT …/review``: the revision read, and the review settings to store (D7)."""

    model_config = ConfigDict(extra="forbid")

    revision: str
    settings: MyCiSettings
    pipeline: MyCiPipeline


class KeyAuditBody(BaseModel):
    """``POST …/key-audit``: the name of a key the shell just stored (D13)."""

    model_config = ConfigDict(extra="forbid")

    name: str


def _secret_name_pattern() -> str:
    """The name pattern of the secrets route, read from ``SecretInput`` (never copied)."""
    for item in SecretInput.model_fields["name"].metadata:
        pattern = getattr(item, "pattern", None)
        if isinstance(pattern, str):
            return pattern
    raise RuntimeError("SecretInput.name lost its name pattern")


_SECRET_NAME = re.compile(_secret_name_pattern())


def editor_state() -> dict:
    """The editor container's state (spec §5.3).

    Plan 0003 replaces this one function with the proxy's answer; until then the
    editor service does not exist, so every installation reports ``not-running``.
    """
    return {
        "state": "not-running",
        "detail": "The editor service arrives with the proxy",
        "contract": None,
    }


def parse_body[ModelT: BaseModel](model: type[ModelT], payload: object) -> ModelT:
    """Validate a request body with its model, refusing anything else as ``422 invalid``.

    The body is read raw and validated here so that every refusal carries a ``code``
    and a private value can never reach an answer: ``review_key_updates`` is refused
    before the model sees it (D7), whatever it holds.
    """
    if not isinstance(payload, dict):
        raise EditorError(422, "invalid", "The request body must be a JSON object")
    if "review_key_updates" in payload:
        raise EditorError(422, "invalid", "The editor API does not accept key values")
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        error = exc.errors()[0]
        where = ".".join(str(part) for part in error["loc"])
        message = str(error["msg"])
        raise EditorError(422, "invalid", f"{where}: {message}" if where else message) from None


def mergecraft_enabled(controller) -> bool:
    """Whether the mergeCraft add-on is on; one read for every gate and answer (D3)."""
    return bool(controller.store.integrations().get("mergecraft"))


def gate_mergecraft(app, controller, prefix: str) -> None:
    """Off is the unknown-path 404, before FastAPI reads a body or matches a method (D3).

    A router dependency runs after the request body is parsed, so an absent surface
    would still answer 422 for a malformed body and 405 for a wrong method.  This
    middleware is the one gate for the dashboard editor prefix and the agent mirror.
    """

    @app.middleware("http")
    async def _gate(request: Request, call_next):
        path = request.scope.get("path", "")
        if (path == prefix or path.startswith(prefix + "/")) and not mergecraft_enabled(controller):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        return await call_next(request)


def resolve_repository(controller, name: str) -> str:
    """The repository of a request, or ``404 unknown-repo`` (never from a body)."""
    try:
        controller.store.repo(name)
    except KeyError:
        raise EditorError(404, "unknown-repo", "Unknown repository") from None
    return name


def _mode(config: dict) -> str:
    """``run`` when my-ci runs the repository, ``watch`` when it only watches, else ``off``."""
    if config.get("enabled"):
        return "run"
    if config.get("watch_only"):
        return "watch"
    return "off"


def _secret_names(controller, repo: str) -> list[str]:
    """The stored review-scope key names of one repository, without decrypting them."""
    rows = controller.store.rows("SELECT name FROM secrets WHERE repo=? AND name LIKE 'review:%'", (repo,))
    return sorted({row["name"].split(":", 1)[1] for row in rows})


def _stored_key(controller, repo: str, name: str) -> bool:
    rows = controller.store.rows(
        "SELECT 1 AS present FROM secrets WHERE repo=? AND name=?", (repo, f"review:{name}")
    )
    return bool(rows)


def _over_base_limit(text: str) -> bool:
    """Whether a base configuration is larger than ``MAX_BASE_BYTES``, in UTF-8 bytes.

    The one place the cap is measured: the load path reports the refusal in ``base.error``
    (D10) and the preview path refuses the body with ``BASE_TOO_LARGE`` (spec §3).
    """
    return len(text.encode("utf-8")) > MAX_BASE_BYTES


def _base_mapping(text: str | None) -> object:
    """The base configuration text as a mapping; ``{}`` when there is no base file.

    A text that is not YAML, or that is not a mapping, is returned as it is: the one
    function for the review config reports it as ``invalid-base-config`` (D3).
    """
    if text is None:
        return {}
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError:
        return text
    return {} if parsed is None else parsed


def _blocker(blocker) -> dict:
    entry: dict = {"code": blocker.code, "message": blocker.message}
    if blocker.agent is not None:
        entry["agent"] = blocker.agent
    if blocker.slot is not None:
        entry["slot"] = blocker.slot
    return entry


def _effective_answer(effective: EffectiveReview, secret_names: list[str], base: dict) -> dict:
    """``Effective`` (friend spec §3.2): what a run would use, and why."""
    return {
        "config": effective.config,
        "origins": {"agents": effective.origins.agents, "keys": effective.origins.keys},
        "fixed": [
            {"key": entry.key, "value": entry.value, "reason": entry.reason} for entry in effective.fixed
        ],
        "blockers": [_blocker(blocker) for blocker in effective.blockers],
        "secretNames": secret_names,
        "base": base,
    }


def _actor(request: Request) -> str:
    """Who made the change: the session's user id, or the Tailscale identity (D12)."""
    session = getattr(request.state, "auth_session", None)
    if session is not None:
        return session.user_id
    login = request.headers.get("tailscale-user-login", "").strip()
    return f"tailscale:{login}" if login else "dashboard"


def _audit(controller, actor: str, repo: str, action: str, changed: list[str], result: str) -> None:
    controller.store.record_editor_audit(actor, repo, action, changed, result)


def detail_text(exc: HTTPException | EditorError) -> str:
    """A refusal's sentence, from an HTTP or an editor exception."""
    return exc.detail if isinstance(exc.detail, str) else str(exc.detail)


async def _base_file(controller, name: str, branch: str) -> tuple[str | None, dict]:
    """The base configuration at the default branch tip, with what the dashboard may say about it.

    A 404 means the repository has no base file; an oversized, non-UTF-8 or otherwise
    unreadable file keeps its identity in the answer and puts the reason in ``error``
    (D10).  A branch tip read that fails is reported the same way: nothing is present and
    ``error`` carries the reason.  The file is read at the tip commit, never at the branch
    name, so the answer is about the bytes that were actually read.
    """
    try:
        commit = await controller.github.branch_tip(name, branch)
    except Exception as exc:  # A tip read that fails in any way is reported, never raised (D10).
        base = {
            "branch": branch,
            "commit": None,
            "present": False,
            "error": f"Could not read the branch tip: {exc}",
        }
        logger.warning(
            "Could not read the branch tip of %s: %s: %s",
            name,
            type(exc).__name__,
            exc,
            extra=log_context("editor-api", repo=name),
        )
        return None, base
    base = {"branch": branch, "commit": commit, "present": True, "error": None}
    try:
        text = await controller.github.content(name, BASE_PATH, ref=commit)
    except GitHubError as exc:
        if exc.status == 404:
            base["present"] = False
            return None, base
        base["error"] = f"Could not read the base configuration: {exc}"
        logger.warning(
            "Could not read the base configuration of %s: %s",
            name,
            exc,
            extra=log_context("editor-api", repo=name),
        )
        return None, base
    except UnicodeDecodeError:
        base["error"] = "The base configuration is not valid UTF-8"
        return None, base
    except Exception as exc:  # A read that fails in any other way is reported, never raised.
        base["error"] = f"Could not read the base configuration: {exc}"
        logger.warning(
            "Could not read the base configuration of %s: %s: %s",
            name,
            type(exc).__name__,
            exc,
            extra=log_context("editor-api", repo=name),
        )
        return None, base
    if _over_base_limit(text):
        base["error"] = BASE_TOO_LARGE
        return None, base
    return text, base


def index_answer() -> dict:
    """The editor's state answer (spec §3), shared with the agent API (D2)."""
    return {"contract": EDITOR_CONTRACT, "editor": editor_state()}


def repos_answer(controller) -> list[dict]:
    """The repository list the tab and an agent read (spec §3, D2)."""
    items: list[dict] = []
    for row in controller.store.rows("SELECT name,config FROM repos ORDER BY name"):
        config = json.loads(row["config"])
        settings = settings_from_config(config)
        pipeline = pipeline_from_config(config)
        record = controller.store.editor_load(row["name"])
        blockers: list[str] = []
        # A recorded blocker belongs to the revision it was computed for (spec §3).
        if record is not None and record.get("revision") == review_revision(config):
            blockers = record.get("blockers") or []
        items.append(
            {
                "repo": row["name"],
                "mode": _mode(config),
                "review": settings.review,
                "reviewers": "my-ci" if pipeline.root else "base" if settings.review else "none",
                "threshold": settings.failure_threshold,
                "blockers": blockers,
            }
        )
    return items


async def load_answer(controller, name: str) -> dict:
    """What the tab loads for one repository (spec §3), shared with the agent API (D2, D9)."""
    record = controller.store.repo(name)
    stored = json.loads(record["config"])
    branch = (json.loads(record["data"]) or {}).get("default_branch") or ""
    settings = settings_from_config(stored)
    pipeline = pipeline_from_config(stored)
    secret_names = _secret_names(controller, name)
    base_text, base = await _base_file(controller, name, branch)
    revision = review_revision(stored)
    effective = effective_review_config(
        _base_mapping(base_text),
        pipeline=pipeline.model_dump(),
        secret_names=set(secret_names),
        token_ceiling=settings.token_ceiling,
    )
    controller.store.record_editor_load(
        name,
        {
            "revision": revision,
            "branch": branch,
            "commit": base["commit"],
            "present": base["present"],
            "blockers": [blocker.message for blocker in effective.blockers],
        },
    )
    return {
        "repo": name,
        "revision": revision,
        "settings": settings.model_dump(by_alias=True),
        "pipeline": pipeline.model_dump(),
        "secretNames": secret_names,
        "baseText": base_text,
        "base": base,
    }


async def effective_answer(controller, name: str, body: EffectiveBody) -> dict:
    """The preview of a draft (spec §3), shared with the agent API (D2)."""
    if body.base_text is not None and _over_base_limit(body.base_text):
        # The cap and the sentence the load path applies to the base file, so the
        # preview never hands an unbounded text to the parser (spec §3, F8).
        raise EditorError(422, "invalid", BASE_TOO_LARGE)
    record = controller.store.editor_load(name)
    if record is None:
        raise EditorError(409, "not-loaded", "Load the repository before previewing a review")
    secret_names = _secret_names(controller, name)
    # No network: the base this answer reports is the one the last load read (D11).
    result = effective_review_config(
        _base_mapping(body.base_text),
        pipeline=body.pipeline.model_dump(),
        secret_names=set(secret_names),
        token_ceiling=body.settings.token_ceiling,
    )
    base = {"branch": record["branch"], "commit": record["commit"], "present": record["present"]}
    return _effective_answer(result, secret_names, base)


def save_answer(controller, name: str, actor: str, body: ReviewSaveBody) -> dict:
    """The review save (spec §3, D5), shared with the agent API (D2, D6)."""
    stored = json.loads(controller.store.repo(name)["config"])
    keys = review_keys(body.settings, body.pipeline)
    changed = changed_review_keys(stored, {**stored, **keys})
    if _mode(stored) != "run":
        _audit(controller, actor, name, "save-review", changed, "refused:read-only")
        raise EditorError(409, "read-only", "Only a repository my-ci runs can change its review settings")
    try:
        config = RepoConfig(**{**stored, **keys})
    except ValidationError:
        _audit(controller, actor, name, "save-review", changed, "refused:invalid")
        raise EditorError(422, "invalid", "The review settings are not valid for this repository") from None
    try:
        persist_repo_config(
            controller, name, config, expected_review_revision=body.revision, only_keys=REVIEW_KEYS
        )
    except ReviewRevisionChanged as exc:
        _audit(controller, actor, name, "save-review", changed, "refused:stale")
        raise EditorError(
            409, "stale", "The review settings changed since they were loaded", revision=exc.current
        ) from None
    except HTTPException as exc:
        # The Configure path's own refusal: its status and its sentence, unchanged (D8).
        _audit(controller, actor, name, "save-review", changed, "refused:refused")
        raise EditorError(exc.status_code, "refused", detail_text(exc)) from None
    saved = json.loads(controller.store.repo(name)["config"])
    _audit(controller, actor, name, "save-review", changed_review_keys(stored, saved), "ok")
    return {"revision": review_revision(saved)}


def register_editor_api(app, controller) -> None:
    """Register the editor routes with their add-on gate and their refusal handler."""

    gate_mergecraft(app, controller, PREFIX)
    router = APIRouter(prefix=PREFIX)

    @router.get("")
    @router.get("/")
    async def index() -> dict:
        return index_answer()

    @router.get("/repos")
    async def repos() -> list[dict]:
        return repos_answer(controller)

    @router.get("/repos/{owner}/{repo}")
    async def load(owner: str, repo: str) -> dict:
        return await load_answer(controller, resolve_repository(controller, f"{owner}/{repo}"))

    @router.post("/repos/{owner}/{repo}/effective")
    async def effective(owner: str, repo: str, payload: Any = Body(default=None)) -> dict:
        name = resolve_repository(controller, f"{owner}/{repo}")
        return await effective_answer(controller, name, parse_body(EffectiveBody, payload))

    @router.put("/repos/{owner}/{repo}/review")
    async def save(owner: str, repo: str, request: Request, payload: Any = Body(default=None)) -> dict:
        name = resolve_repository(controller, f"{owner}/{repo}")
        return save_answer(controller, name, _actor(request), parse_body(ReviewSaveBody, payload))

    @router.post("/repos/{owner}/{repo}/key-audit")
    async def key_audit(owner: str, repo: str, request: Request, payload: Any = Body(default=None)) -> dict:
        name = resolve_repository(controller, f"{owner}/{repo}")
        body = parse_body(KeyAuditBody, payload)
        actor = _actor(request)
        if not _SECRET_NAME.fullmatch(body.name) or not _stored_key(controller, name, body.name):
            # The action vocabulary of spec §2 has no separate code for this refusal (D13).
            _audit(controller, actor, name, "set-key", [], "refused:invalid")
            raise EditorError(422, "invalid", "No review key of that name is stored for this repository")
        _audit(controller, actor, name, "set-key", [body.name], "ok")
        return {"ok": True}

    app.include_router(router)
    app.add_exception_handler(EditorError, render_editor_error)


async def render_editor_error(_request: Request, exc: EditorError) -> JSONResponse:
    """``{"detail", "code"}``, plus ``revision`` for ``stale`` (D8)."""
    body: dict = {"detail": exc.detail, "code": exc.code}
    if exc.revision is not None:
        body["revision"] = exc.revision
    return JSONResponse(body, status_code=exc.status)
