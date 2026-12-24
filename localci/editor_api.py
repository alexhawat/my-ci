"""The editor API (spec §3): what my-ci stores for review and what a run would use.

Every route answers under ``/api/editor/v1`` from the dashboard process, through the
same access middleware as every other dashboard route, so the Tailscale identity,
the login session, the CSRF token and the request origin are checked as they are for
the Configure dialog (spec §1.1 principle 2).

Three rules shape this module:

- With the mergeCraft add-on off the dashboard access guard answers exactly what an
  unknown path answers, so the tab and its API are absent together (principle 1).
- The repository of a request is always the one in its address, resolved through
  :func:`resolve_repository`; no body names a repository (principle 4).
- A save goes through ``RepoConfig`` and ``persist_repo_config`` like the Configure
  dialog (principle 5), and its audit row names keys, never values (spec §2).
"""

from __future__ import annotations

import json
import logging
import math
import re
from time import monotonic
from typing import Any

import yaml
from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
)

from localci.agent_operations import persist_repo_config, retry_pull_request_run
from localci.app import RepoConfig, SecretInput
from localci.editor_base_pull import (
    BASE_PATH,
    MAX_SUMMARY_LINE,
    MAX_SUMMARY_LINES,
    READ_ONLY,
    TOO_LARGE,
    BasePullRefused,
    open_base_pull,
    validate_text,
)
from localci.editor_base_pull import (
    MAX_BYTES as MAX_BASE_BYTES,
)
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
from localci.policy import bot_pr
from localci.review_config import (
    NO_REVIEW_CREDENTIAL,
    Blocker,
    EffectiveReview,
    effective_review_config,
)

logger = logging.getLogger(__name__)

# The number my-ci's editor API, the shell's message set and mergeCraft's compute API share.
EDITOR_CONTRACT = 2

PREFIX = "/api/editor/v1"
# The one sentence an oversized base configuration is refused with lives with the cap it
# is formatted from (``localci.editor_base_pull.TOO_LARGE``), so the load path and the
# preview path cannot drift apart (spec §3).

# One real base-config pull request per repository per window (D10). The dashboard is one
# process, so the times live here, keyed by the repository of the request.
BASE_PULL_WINDOW = 30.0
RATE_LIMITED = "Only one pull request can be opened per repository every 30 seconds"
# Try has the same one-request-per-repository window as base-pull, with its own dictionary (D7).
TRY_WINDOW = 30.0
TRY_RATE_LIMITED = "Only one review can be started per repository every 30 seconds"


class EditorError(Exception):
    """One editor API refusal: the code of spec §3 and the sentence the operator sees.

    ``revision`` is carried by ``stale`` alone, so a caller can reload and retry.
    """

    def __init__(
        self,
        status: int,
        code: str,
        detail: str,
        *,
        revision: str | None = None,
        extra: dict | None = None,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        self.revision = revision
        # ``stale`` of the base-pull route names the branch and commit that moved (D5).
        self.extra = extra or {}
        # The rate limit's ``Retry-After`` (D10).
        self.headers = headers


class BasePullBody(BaseModel):
    """``POST …/base-pull``: the tip the page read and the text to publish (D3)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    base_commit: str = Field(alias="baseCommit", pattern=r"^[0-9a-f]{40}$")
    config_text: str = Field(alias="configText")
    summary: list[str] = Field(max_length=MAX_SUMMARY_LINES)
    dry_run: StrictBool = Field(alias="dryRun")

    @field_validator("summary")
    @classmethod
    def _summary_lines(cls, value: list[str]) -> list[str]:
        for line in value:
            if len(line) > MAX_SUMMARY_LINE:
                raise ValueError(f"Each summary line must be at most {MAX_SUMMARY_LINE} characters")
            try:
                line.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError("Each summary line must be valid UTF-8") from None
        return value


class EffectiveBody(BaseModel):
    """``POST …/effective``: the base text and settings being previewed (spec §3)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    base_text: str | None = Field(default=None, alias="baseText")
    settings: MyCiSettings
    pipeline: MyCiPipeline


class PreviewBody(BaseModel):
    """``POST …/preview``: the chosen pull request and the draft being edited (D3)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    pull: StrictInt | None
    base_text: str | None = Field(alias="baseText")
    settings: MyCiSettings
    pipeline: MyCiPipeline


class TryBody(BaseModel):
    """``POST …/try``: the stored pull request whose latest run is retried (D6)."""

    model_config = ConfigDict(extra="forbid")

    pull: StrictInt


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


async def editor_state() -> dict:
    """The editor container's state (spec §5.3), answered by the socket proxy."""
    from localci import editor_proxy

    return await editor_proxy.configured().state()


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
    (D10) and the preview path refuses the body with ``TOO_LARGE`` (spec §3).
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


def review_blockers(settings, effective: EffectiveReview, secret_names: list[str]) -> list[Blocker]:
    """Every reason the next review would be blocked, the missing credential included.

    The runner blocks a review that has no stored provider credential before it resolves
    any configuration. A my-ci pipeline already reports each missing slot key, so the
    general reason is added only when nothing else names a credential.
    """
    blockers = list(effective.blockers)
    if settings.review and not secret_names and not any(b.code == "missing-credential" for b in blockers):
        blockers.insert(0, Blocker("no-review-credential", NO_REVIEW_CREDENTIAL))
    return blockers


def _blocker(blocker) -> dict:
    entry: dict = {"code": blocker.code, "message": blocker.message}
    if blocker.agent is not None:
        entry["agent"] = blocker.agent
    if blocker.slot is not None:
        entry["slot"] = blocker.slot
    return entry


def _effective_answer(
    effective: EffectiveReview, blockers: list[Blocker], secret_names: list[str], base: dict
) -> dict:
    """``Effective`` (friend spec §3.2): what a run would use, and why."""
    return {
        "config": effective.config,
        "origins": {"agents": effective.origins.agents, "keys": effective.origins.keys},
        "fixed": [
            {"key": entry.key, "value": entry.value, "reason": entry.reason} for entry in effective.fixed
        ],
        "blockers": [_blocker(blocker) for blocker in blockers],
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


def _audit_safely(controller, actor: str, repo: str, result: str) -> None:
    """Record one base-pull row; a storage failure is logged, never allowed to mask the answer."""
    try:
        _audit(controller, actor, repo, "open-base-pull", [BASE_PATH], result)
    except Exception:
        logger.exception(
            "Could not record the base-pull audit row",
            extra=log_context("editor-api", repo=repo),
        )


def _audit_try_safely(controller, actor: str, repo: str, changed: list[str], result: str) -> None:
    """Record one try row; a storage failure is logged, never allowed to mask the answer."""
    try:
        _audit(controller, actor, repo, "try", changed, result)
    except Exception:
        logger.exception(
            "Could not record the try audit row",
            extra=log_context("editor-api", repo=repo),
        )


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
        base["error"] = TOO_LARGE
        return None, base
    return text, base


async def index_answer() -> dict:
    """The editor's state answer (spec §3), shared with the agent API (D2)."""
    return {"contract": EDITOR_CONTRACT, "editor": await editor_state()}


def repos_answer(controller) -> list[dict]:
    """The repository list the tab and an agent read (spec §3, D2)."""
    items: list[dict] = []
    with_credentials = {
        row["repo"]
        for row in controller.store.rows("SELECT DISTINCT repo FROM secrets WHERE name LIKE 'review:%'")
    }
    for row in controller.store.rows("SELECT name,config FROM repos ORDER BY name"):
        config = json.loads(row["config"])
        settings = settings_from_config(config)
        pipeline = pipeline_from_config(config)
        record = controller.store.editor_load(row["name"])
        blockers: list[str] = []
        # A recorded blocker belongs to the revision it was computed for (spec §3).
        if record is not None and record.get("revision") == review_revision(config):
            blockers = [b for b in record.get("blockers") or [] if b != NO_REVIEW_CREDENTIAL]
        # Credentials can change without advancing the configuration revision.
        if settings.review and row["name"] not in with_credentials and not blockers:
            blockers = [NO_REVIEW_CREDENTIAL]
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
            "blockers": [blocker.message for blocker in review_blockers(settings, effective, secret_names)],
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
        raise EditorError(422, "invalid", TOO_LARGE)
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
    return _effective_answer(result, review_blockers(body.settings, result, secret_names), secret_names, base)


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


def _stored_open_pulls(controller, name: str) -> list[dict]:
    """The stored open pull requests of one repository, newest first."""
    pulls: list[dict] = []
    for row in controller.store.rows("SELECT data FROM prs WHERE repo=?", (name,)):
        try:
            data = json.loads(row["data"])
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("state") == "open" and isinstance(data.get("number"), int):
            pulls.append(data)
    pulls.sort(
        key=lambda data: (str(data.get("updated_at") or ""), int(data["number"])),
        reverse=True,
    )
    return pulls


def _pull_labels(pull: dict) -> list[str]:
    labels: list[str] = []
    for label in pull.get("labels") or []:
        if isinstance(label, dict) and isinstance(label.get("name"), str):
            labels.append(label["name"])
    return labels


def _pull_author(pull: dict) -> str:
    user = pull.get("user") or {}
    login = user.get("login") if isinstance(user, dict) else None
    return login if isinstance(login, str) else ""


def preview_answer(controller, name: str, body: PreviewBody) -> dict:
    """The preview answer (spec §3, D3–D5), read from the database and no network."""
    if body.base_text is not None and _over_base_limit(body.base_text):
        raise EditorError(422, "invalid", TOO_LARGE)
    stored = _stored_open_pulls(controller, name)
    pulls = [
        {
            "number": pull["number"],
            "title": pull.get("title") if isinstance(pull.get("title"), str) else "",
            "author": _pull_author(pull),
            "labels": _pull_labels(pull),
        }
        for pull in stored[:100]
    ]
    if body.pull is None:
        return {"skip": None, "pulls": pulls, "pull": None}
    chosen = next((pull for pull in stored if pull["number"] == body.pull), None)
    if chosen is None:
        raise EditorError(404, "unseen-pull", "my-ci has not seen that open pull request")
    from localci.editor_preview import skip_decision

    skip = skip_decision(body.settings, body.base_text, chosen)
    if skip is None or skip["code"] == "skip-paths-undetermined":
        # No rule skips it for certain, so the next thing that can stop it is a blocked run.
        secret_names = _secret_names(controller, name)
        effective = effective_review_config(
            _base_mapping(body.base_text),
            pipeline=body.pipeline.model_dump(),
            secret_names=set(secret_names),
            token_ceiling=body.settings.token_ceiling,
        )
        blockers = review_blockers(body.settings, effective, secret_names)
        if blockers:
            skip = {"code": blockers[0].code, "message": blockers[0].message}
    return {
        "skip": skip,
        "pulls": pulls,
        "pull": {
            "author": _pull_author(chosen),
            "labels": _pull_labels(chosen),
            "bot": bot_pr(chosen),
        },
    }


def register_editor_api(app, controller) -> None:
    """Register the editor routes and their refusal handler; the access guard gates them."""

    router = APIRouter(prefix=PREFIX)

    # D10: a dictionary of monotonic times in the one dashboard process, keyed by repository.
    base_pull_times: dict[str, float] = {}
    # D7: try has the same window with its own dictionary, separate from base-pull's.
    try_times: dict[str, float] = {}

    def base_pull_wait(name: str) -> float | None:
        """Seconds still to wait before another real request, or ``None`` when allowed."""
        last = base_pull_times.get(name)
        if last is None:
            return None
        wait = BASE_PULL_WINDOW - (monotonic() - last)
        return wait if wait > 0 else None

    def base_pull_started(name: str) -> float:
        """Reserve the window now and return the token a rollback must match."""
        now = monotonic()
        base_pull_times[name] = now
        return now

    def base_pull_clear(name: str, token: float) -> None:
        """Roll back a reservation only if it is still the one this request took."""
        if base_pull_times.get(name) == token:
            base_pull_times.pop(name, None)

    def try_wait(name: str) -> float | None:
        last = try_times.get(name)
        if last is None:
            return None
        wait = TRY_WINDOW - (monotonic() - last)
        return wait if wait > 0 else None

    def try_started(name: str) -> float:
        now = monotonic()
        try_times[name] = now
        return now

    @router.get("")
    @router.get("/")
    async def index() -> dict:
        return await index_answer()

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

    @router.post("/repos/{owner}/{repo}/preview")
    async def preview(owner: str, repo: str, payload: Any = Body(default=None)) -> dict:
        name = resolve_repository(controller, f"{owner}/{repo}")
        return preview_answer(controller, name, parse_body(PreviewBody, payload))

    @router.post("/repos/{owner}/{repo}/try")
    async def try_review(owner: str, repo: str, request: Request, payload: Any = Body(default=None)) -> dict:
        name = resolve_repository(controller, f"{owner}/{repo}")
        body = parse_body(TryBody, payload)
        actor = _actor(request)
        changed = [f"pull:{body.pull}"]
        result = "ok"
        try:
            wait = try_wait(name)
            if wait is not None:
                result = "refused:rate-limited"
                raise EditorError(
                    429,
                    "rate-limited",
                    TRY_RATE_LIMITED,
                    headers={"Retry-After": str(math.ceil(wait))},
                )
            try_started(name)
            seen = controller.store.rows(
                "SELECT 1 AS present FROM prs WHERE repo=? AND number=?", (name, body.pull)
            )
            if not seen:
                result = "refused:unseen-pull"
                raise EditorError(404, "unseen-pull", "my-ci has not seen that pull request")
            latest = controller.store.rows(
                "SELECT id FROM runs WHERE repo=? AND pr=? ORDER BY created DESC, rowid DESC LIMIT 1",
                (name, body.pull),
            )
            if not latest:
                result = "refused:unseen-pull"
                raise EditorError(404, "unseen-pull", "my-ci has no run for that pull request")
            try:
                new_id = await retry_pull_request_run(controller, latest[0]["id"])
            except HTTPException as exc:
                result = "refused:refused"
                raise EditorError(exc.status_code, "refused", detail_text(exc)) from None
            return {"run": new_id}
        except EditorError:
            raise
        except Exception:
            result = "refused:error"
            raise
        finally:
            _audit_try_safely(controller, actor, name, changed, result)

    @router.post("/repos/{owner}/{repo}/base-pull")
    async def base_pull(owner: str, repo: str, request: Request, payload: Any = Body(default=None)) -> dict:
        name = resolve_repository(controller, f"{owner}/{repo}")
        record = controller.store.repo(name)
        stored = json.loads(record["config"])
        data = json.loads(record["data"]) or {}
        branch = data.get("default_branch") or ""
        # Read before the body is validated only to know whether this is a dry run: a dry
        # run writes no audit row even when it is refused for read-only (D3).
        dry_run = isinstance(payload, dict) and payload.get("dryRun") is True
        actor = _actor(request)
        if _mode(stored) != "run":
            if not dry_run:
                _audit_safely(controller, actor, name, "refused:read-only")
            raise EditorError(409, "read-only", READ_ONLY)
        body = parse_body(BasePullBody, payload)

        result = "ok"
        token: float | None = None
        try:
            # The three network-free refusals happen before the rate limit and before any
            # GitHub call (D2, D4); ``open_base_pull`` validates again for a direct caller.
            validate_text(body.config_text)
            if not body.dry_run:
                wait = base_pull_wait(name)
                if wait is not None:
                    result = "refused:rate-limited"
                    raise EditorError(
                        429,
                        "rate-limited",
                        RATE_LIMITED,
                        headers={"Retry-After": str(math.ceil(wait))},
                    )
                # Reserve before the first await: two concurrent requests cannot both pass
                # the check and then both write.
                token = base_pull_started(name)
            answer = await open_base_pull(
                controller.github,
                name,
                branch,
                body.base_commit,
                body.config_text,
                body.summary,
                dry_run=body.dry_run,
            )
            return answer
        except BasePullRefused as exc:
            result = f"refused:{exc.code}"
            # ``no-change`` is a D4 refusal: it must not consume the operator's window.
            if exc.code == "no-change" and token is not None:
                base_pull_clear(name, token)
            raise EditorError(exc.status, exc.code, exc.detail, extra=exc.extra) from None
        except EditorError:
            raise
        except Exception:
            # An unexpected failure is not a GitHub refusal; keep the audit row honest.
            result = "refused:error"
            raise
        finally:
            if not body.dry_run:
                _audit_safely(controller, actor, name, result)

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
    """``{"detail", "code"}``, plus ``stale``'s revision and the route's extra fields."""
    body: dict = {"detail": exc.detail, "code": exc.code}
    if exc.revision is not None:
        body["revision"] = exc.revision
    for key, value in exc.extra.items():
        body.setdefault(key, value)
    return JSONResponse(body, status_code=exc.status, headers=exc.headers)
