"""The proxy to the hosted editor's Unix socket (spec §5.2, §6) and its state (§5.3).

The editor container holds nothing: it listens on ``<directory>/friend.sock`` and writes
``<directory>/token`` before it listens. The dashboard process is the only client. It
reads the token when the socket's inode or the token file's mtime changes, keeps it in
memory and never logs it, forwards a fixed set of compute routes and the editor's static
files, and adds exactly two headers to a compute request: ``Content-Type`` and
``Authorization``. Nothing from the browser's request is copied.

``python -m localci.editor_proxy --state`` prints one JSON line for host-side tools that
cannot read the add-on flag from the database (spec §5.1).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

SOCKET_NAME = "friend.sock"
TOKEN_NAME = "token"
STATE_CACHE_SECONDS = 5.0
TIMEOUT_SECONDS = 10.0
MAX_REQUEST_BYTES = 1024 * 1024
MAX_ANSWER_BYTES = 8 * 1024 * 1024
MAX_TOKEN_LENGTH = 200

COMPUTE_PREFIX = "/api/editor/v1/compute"
STATIC_PREFIX = "/mergecraft/static"
UPSTREAM_PREFIX = "/api/hosted"

# D4: every compute message is a POST with a JSON body, except the meta GET.
COMPUTE_ROUTES = {
    "check": f"{UPSTREAM_PREFIX}/check",
    "edit": f"{UPSTREAM_PREFIX}/edit",
    "view": f"{UPSTREAM_PREFIX}/view",
    "route": f"{UPSTREAM_PREFIX}/route",
    "stage-schema": f"{UPSTREAM_PREFIX}/stages/schema",
    "stage-render": f"{UPSTREAM_PREFIX}/stages/render",
    "stage-parse": f"{UPSTREAM_PREFIX}/stages/parse",
    "plan": f"{UPSTREAM_PREFIX}/plan",
    "catalog": f"{UPSTREAM_PREFIX}/catalog",
}

STAGE_ID = re.compile(r"^[a-z][a-z-]{0,30}$")
ASSET_PART = re.compile(r"[A-Za-z0-9_-]+")
ASSET_EXTENSIONS = {"js", "mjs", "css", "svg", "png", "ico", "woff", "woff2"}
FRAME_PREFIX = "_frame/"
SANDBOX = re.compile(r"(?i)(^|;)\s*sandbox\b[^;]*")

DETAIL_MISSING = "The editor socket is not there"
DETAIL_REFUSED = "The editor socket refused the connection"
DETAIL_OLD_IMAGE = "The review image has no hosted editor"
DETAIL_UNKNOWN_IMAGE = "The review image could not be inspected"
DETAIL_TIMEOUT = "The editor did not answer"
DETAIL_TOKEN = "The editor token is missing or invalid"

DASHBOARD_DETAIL_503 = "The editor service is not running"


class EditorTimeout(Exception):
    """The editor did not answer inside the total timeout."""


class EditorAnswerTooLarge(Exception):
    """The editor's answer passed the 8 MiB cap."""


@dataclass(frozen=True)
class UpstreamAnswer:
    status: int
    body: bytes
    headers: dict[str, str]

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


def editor_directory() -> Path:
    """The socket and token directory; ``/run/editor`` unless the environment names another."""
    return Path(os.environ.get("LOCALCI_EDITOR_DIR", "/run/editor"))


_proxy: EditorProxy | None = None


def configure(directory: Path) -> EditorProxy:
    """Build and remember the process-wide proxy for ``create_app``."""
    global _proxy
    _proxy = EditorProxy(directory)
    return _proxy


def configured() -> EditorProxy:
    """The proxy ``create_app`` configured; one from the environment for direct callers."""
    global _proxy
    if _proxy is None:
        _proxy = EditorProxy(editor_directory())
    return _proxy


def _not_running(detail: str, *, contract: int | None = None) -> dict:
    return {"state": "not-running", "detail": detail, "contract": contract}


CONTRACT_LABEL = re.compile(r"^[0-9]{1,4}$")


def _worker_status(database: Path) -> dict | None:
    """The worker's last status record, or ``None`` when it has not written one.

    A read-only connection: the dashboard never migrates or writes this record.
    """
    connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
    try:
        row = connection.execute("SELECT value FROM settings WHERE key='worker_status'").fetchone()
        return json.loads(row[0]) if row and isinstance(json.loads(row[0]), dict) else None
    finally:
        connection.close()


def _reported_contract(database: Path) -> tuple[bool, bool | None]:
    """``(record, label)`` for the worker's last image report.

    ``label`` is ``True`` for a valid integer contract, ``False`` for an image that
    was inspected and has no usable label, and ``None`` when the worker could not
    inspect the image (or has not yet). D7: a value that is not an integer is
    treated as missing.
    """
    try:
        status = _worker_status(database)
    except (OSError, sqlite3.Error, ValueError):
        return False, None
    if status is None:
        return False, None
    review_image = status.get("review_image", "missing")
    if review_image is None:
        # The new worker reports an explicit null when a probe failed; that is an
        # unknown image, not evidence that it is older than the editor.
        return True, None
    contract = review_image.get("editor_contract") if isinstance(review_image, dict) else None
    if isinstance(contract, int) and not isinstance(contract, bool):
        return True, contract >= 0
    if isinstance(contract, str):
        return True, CONTRACT_LABEL.fullmatch(contract) is not None
    return True, False


def _ready(contract: int) -> dict:
    return {"state": "ready", "detail": "", "contract": contract}


class EditorProxy:
    """One dashboard's view of the editor socket: token cache, state cache and requests."""

    def __init__(
        self,
        directory: Path,
        *,
        clock=time.monotonic,
        timeout: float | None = None,
    ):
        self.directory = Path(directory)
        self._frames: OrderedDict[str, tuple[float, str]] = OrderedDict()
        self.clock = clock
        self.timeout = TIMEOUT_SECONDS if timeout is None else timeout
        self._state: dict | None = None
        self._state_at = 0.0
        self._token: str | None = None
        self._token_key: tuple[int, int] | None = None

    def frame_redirect(self, session_id: str) -> RedirectResponse:
        # The opaque sandbox omits cookies for relative imports. Give this load
        # a short-lived asset-only URL, never the dashboard session credential.
        key = secrets.token_urlsafe(32)
        self._frames[key] = (self.clock() + 60, session_id)
        if len(self._frames) > 1024:
            self._frames.popitem(last=False)
        return RedirectResponse(f"{STATIC_PREFIX}/{FRAME_PREFIX}{key}/hosted.html")

    def frame_session_id(self, path: str) -> str | None:
        key, _, asset = path.removeprefix(FRAME_PREFIX).partition("/")
        grant = self._frames.get(key)
        if grant is None or grant[0] <= self.clock() or not _valid_static_path(asset):
            return None
        return grant[1]

    @property
    def socket_path(self) -> Path:
        return self.directory / SOCKET_NAME

    @property
    def token_path(self) -> Path:
        return self.directory / TOKEN_NAME

    def invalidate(self) -> None:
        self._state = None

    async def state(self) -> dict:
        """The cached state of spec §5.3; the socket is probed at most once per 5 s."""
        now = self.clock()
        if self._state is not None and now - self._state_at < STATE_CACHE_SECONDS:
            return self._state
        answer = await self._probe()
        self._state = answer
        self._state_at = now
        return answer

    async def _probe(self) -> dict:
        if not self.socket_path.exists():
            # Spec §5.3: with no socket the worker's reported image label decides
            # whether the image is older than the editor. The dashboard has no
            # Docker socket, so this field is the only evidence available.
            record, label = await asyncio.to_thread(
                _reported_contract, Path(os.environ.get("LOCALCI_DATA", "/data")) / "localci.db"
            )
            if record and label is None:
                return _not_running(DETAIL_UNKNOWN_IMAGE)
            if record and not label:
                return {"state": "image-too-old", "detail": DETAIL_OLD_IMAGE, "contract": None}
            return _not_running(DETAIL_MISSING)
        token = self._read_token()
        if token is None:
            # A live socket without a usable token is not running; a stale socket file
            # answers the connection attempt instead, so the two details stay distinct.
            result = await self._meta("")
            if result == "refused":
                return _not_running(DETAIL_REFUSED)
            if result == "timeout":
                return _not_running(DETAIL_TIMEOUT)
            return _not_running(DETAIL_TOKEN)
        result = await self._meta(token)
        if result == "unauthorized":
            result = await self._meta(self._read_token(force=True) or "")
            if result == "unauthorized":
                return _not_running("The editor refused the token: 401")
        if result == "missing":
            return {"state": "image-too-old", "detail": DETAIL_OLD_IMAGE, "contract": None}
        if isinstance(result, dict):
            contract = result.get("contract")
            if not isinstance(contract, int) or isinstance(contract, bool):
                return _not_running("The editor answered with status 200 and no contract")
            from localci.editor_api import EDITOR_CONTRACT

            if contract != EDITOR_CONTRACT:
                return {
                    "state": "contract-mismatch",
                    "detail": (
                        f"my-ci speaks editor contract {EDITOR_CONTRACT} "
                        f"and the review image speaks {contract}"
                    ),
                    "contract": contract,
                }
            return _ready(contract)
        if result == "timeout":
            return _not_running(DETAIL_TIMEOUT)
        if result == "refused":
            return _not_running(DETAIL_REFUSED)
        return _not_running(f"The editor answered with status {result}")

    async def _meta(self, token: str) -> dict | str | int:
        """The meta answer, ``"missing"`` for a 404, or a failure token."""
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            answer = await self.request("GET", f"{UPSTREAM_PREFIX}/meta", headers=headers)
        except EditorTimeout:
            return "timeout"
        except EditorAnswerTooLarge:
            return 502
        except httpx.TransportError:
            return "refused"
        except OSError:
            return "refused"
        if answer.status == 401:
            return "unauthorized"
        if answer.status == 404:
            return "missing"
        if answer.status != 200:
            return answer.status
        try:
            return json.loads(answer.body)
        except ValueError:
            return answer.status

    def _read_token(self, *, force: bool = False) -> str | None:
        """The token, re-read when the socket inode or the token mtime changes (D11)."""
        try:
            key = (self.socket_path.stat().st_ino, self.token_path.stat().st_mtime_ns)
        except OSError:
            self._token = None
            self._token_key = None
            return None
        if not force and key == self._token_key:
            return self._token
        try:
            text = self.token_path.read_text().strip()
        except OSError:
            self._token = None
            self._token_key = key
            return None
        self._token = text if text and len(text) <= MAX_TOKEN_LENGTH else None
        self._token_key = key
        return self._token

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> UpstreamAnswer:
        """One request over a fresh client, under the total timeout and the answer cap."""
        transport = httpx.AsyncHTTPTransport(uds=str(self.socket_path))
        try:
            async with asyncio.timeout(self.timeout):
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://editor", timeout=None
                ) as client:
                    async with client.stream(method, path, content=body, headers=headers or {}) as answer:
                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in answer.aiter_bytes():
                            total += len(chunk)
                            if total > MAX_ANSWER_BYTES:
                                raise EditorAnswerTooLarge
                            chunks.append(chunk)
                        return UpstreamAnswer(
                            status=answer.status_code,
                            body=b"".join(chunks),
                            headers={key.lower(): value for key, value in answer.headers.items()},
                        )
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise EditorTimeout from exc

    async def compute(self, name: str, body: bytes) -> UpstreamAnswer:
        token = self._read_token()
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return await self.request("POST", COMPUTE_ROUTES[name], body=body, headers=headers)

    async def meta(self) -> UpstreamAnswer:
        token = self._read_token() or ""
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return await self.request("GET", f"{UPSTREAM_PREFIX}/meta", headers=headers)

    async def static(self, path: str) -> UpstreamAnswer:
        return await self.request("GET", f"/{path}")


def _valid_static_path(path: str) -> bool:
    if path == "hosted.html":
        return True
    if len(path) > 200 or path.startswith(("api/", FRAME_PREFIX)):
        return False
    *folders, filename = path.split("/")
    stem, dot, extension = filename.rpartition(".")
    return (
        bool(dot)
        and extension in ASSET_EXTENSIONS
        and all(ASSET_PART.fullmatch(part) for part in (*folders, *stem.split(".")))
    )


def _with_sandbox(csp: str | None) -> str:
    """Force ``sandbox allow-scripts`` while keeping the other directives (D7, amended)."""
    if not csp:
        return "sandbox allow-scripts"
    if SANDBOX.search(csp):
        return SANDBOX.sub(lambda match: f"{match.group(1)} sandbox allow-scripts", csp, count=1).strip()
    return csp.rstrip().rstrip(";") + "; sandbox allow-scripts"


async def _read_limited(request: Request, limit: int) -> bytes | None:
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _refusal(status: int, code: str, detail: str, **extra) -> JSONResponse:
    return JSONResponse({"detail": detail, "code": code, **extra}, status_code=status)


def _answer(answer: UpstreamAnswer) -> Response:
    headers = {}
    content_type = answer.header("content-type")
    if content_type:
        headers["Content-Type"] = content_type
    return Response(content=answer.body, status_code=answer.status, headers=headers)


def register_editor_proxy(app, controller, proxy: EditorProxy) -> None:
    """Register the compute and static routes (D4-D9) on the dashboard app."""

    def require_mergecraft() -> None:
        if not controller.store.integrations().get("mergecraft"):
            raise HTTPException(404)

    router = APIRouter(dependencies=[Depends(require_mergecraft)])

    async def unavailable() -> JSONResponse | None:
        state = await proxy.state()
        if state["state"] == "ready":
            return None
        return _refusal(
            503,
            "editor-unavailable",
            state.get("detail") or DASHBOARD_DETAIL_503,
            state=state["state"],
        )

    async def forwarded(call) -> Response:
        try:
            answer = await call()
        except EditorTimeout:
            proxy.invalidate()
            state = await proxy.state()
            return _refusal(
                503,
                "editor-unavailable",
                DETAIL_TIMEOUT,
                state=state["state"],
            )
        except EditorAnswerTooLarge:
            return _refusal(502, "editor-bad-answer", "The editor's answer is too large")
        except (httpx.TransportError, OSError):
            proxy.invalidate()
            state = await proxy.state()
            return _refusal(
                503,
                "editor-unavailable",
                DETAIL_REFUSED,
                state=state["state"],
            )
        return _answer(answer)

    @router.post(f"{COMPUTE_PREFIX}/{{name}}")
    async def compute(name: str, request: Request):
        if name not in COMPUTE_ROUTES:
            return _refusal(404, "unknown-compute", "Unknown compute route")
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            return _refusal(415, "not-json", "The request body must be JSON")
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                length = int(declared)
            except ValueError:
                return _refusal(413, "too-large", "The request body is too large")
            if length > MAX_REQUEST_BYTES:
                return _refusal(413, "too-large", "The request body is too large")
        body = await _read_limited(request, MAX_REQUEST_BYTES)
        if body is None or len(body) > MAX_REQUEST_BYTES:
            return _refusal(413, "too-large", "The request body is too large")
        if name == "stage-schema":
            try:
                parsed = json.loads(body)
            except ValueError:
                return _refusal(422, "invalid", "The request body must be a JSON object")
            stage = parsed.get("id") if isinstance(parsed, dict) else None
            if not isinstance(stage, str) or not STAGE_ID.fullmatch(stage):
                return _refusal(422, "invalid", "The stage id is not valid")
        refusal = await unavailable()
        if refusal is not None:
            return refusal
        return await forwarded(lambda: proxy.compute(name, body))

    @router.get(f"{COMPUTE_PREFIX}/meta")
    async def meta():
        refusal = await unavailable()
        if refusal is not None:
            return refusal
        return await forwarded(proxy.meta)

    @router.api_route(f"{STATIC_PREFIX}/{{path:path}}", methods=["GET", "HEAD"])
    async def static(path: str, request: Request):
        # Reject encoded separators and aliases before any socket probe.
        if request.scope.get("raw_path") != f"{STATIC_PREFIX}/{path}".encode():
            return _refusal(404, "not-found", "Not Found")
        if path.startswith(FRAME_PREFIX):
            if not getattr(request.state, "editor_frame", False):
                return _refusal(404, "not-found", "Not Found")
            path = path.removeprefix(FRAME_PREFIX).partition("/")[2]
        elif (
            path == "hosted.html"
            and request.method == "GET"
            and request.headers.get("sec-fetch-dest") == "iframe"
            and getattr(request.state, "auth_session", None)
        ):
            return proxy.frame_redirect(request.state.auth_session.id)
        if not _valid_static_path(path):
            return _refusal(404, "not-found", "Not Found")
        refusal = await unavailable()
        if refusal is not None:
            return refusal
        try:
            answer = await proxy.static(path)
        except EditorTimeout:
            proxy.invalidate()
            state = await proxy.state()
            return _refusal(503, "editor-unavailable", DETAIL_TIMEOUT, state=state["state"])
        except EditorAnswerTooLarge:
            return _refusal(502, "editor-bad-answer", "The editor's answer is too large")
        except (httpx.TransportError, OSError):
            proxy.invalidate()
            state = await proxy.state()
            return _refusal(503, "editor-unavailable", DETAIL_REFUSED, state=state["state"])
        csp = _with_sandbox(answer.header("content-security-policy"))
        request.state.editor_upstream_csp = csp
        headers = {"Content-Security-Policy": csp}
        content_type = answer.header("content-type")
        if content_type:
            headers["Content-Type"] = content_type
        allow_origin = answer.header("access-control-allow-origin")
        if allow_origin:
            headers["Access-Control-Allow-Origin"] = allow_origin
        content = b"" if request.method == "HEAD" else answer.body
        return Response(content=content, status_code=answer.status, headers=headers)

    app.include_router(router)


def _integrations(path: Path) -> dict:
    """Read the add-on flags without opening the schema or running a migration.

    The updater asks this immediately after the app starts, while the app may still be
    migrating; a read-only connection cannot collide with that writer.
    """
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=2)
    try:
        row = connection.execute("SELECT value FROM settings WHERE key='integrations'").fetchone()
        value = json.loads(row[0]) if row else {}
        if "mergecraft" not in value:
            value["mergecraft"] = any(
                json.loads(item[0]).get("review") for item in connection.execute("SELECT config FROM repos")
            )
        return value
    finally:
        connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Report the hosted editor's state")
    parser.add_argument("--state", action="store_true", help="print one JSON line")
    parser.add_argument(
        "--require-addon",
        action="store_true",
        help="exit 3 when the mergeCraft add-on is off",
    )
    args = parser.parse_args(argv)
    if not args.state:
        parser.error("--state is required")

    root = Path(os.environ.get("LOCALCI_DATA", "/data"))
    try:
        integrations = _integrations(root / "localci.db")
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"The editor state could not be read: {exc}", file=sys.stderr)
        return 1
    addon = bool(integrations.get("mergecraft"))
    if not addon:
        print(
            json.dumps(
                {
                    "addon": False,
                    "state": "off",
                    "detail": "The mergeCraft add-on is off",
                }
            )
        )
        return 3 if args.require_addon else 0
    state = asyncio.run(EditorProxy(editor_directory()).state())
    print(json.dumps({"addon": True, "state": state["state"], "detail": state["detail"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
