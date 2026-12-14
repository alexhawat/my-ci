"""An in-process stand-in for the hosted mergeCraft editor (plan 0003, W1.1).

It listens on a temporary Unix socket in a thread, writes its token file before it
listens, and answers the compute routes from mergeCraft's recorded answers in
``tests/fixtures/editor-contract/mergecraft/compute/``.  Static files come from
``tests/fixtures/editor-stub-static/`` and carry the headers friend spec §4 names.
Every request is recorded, so a test can assert what the proxy sent — and, more
importantly, what it did not send.

Switches turn it into each state the proxy must handle: no ``meta`` route, another
contract number, a wrong token, a slow answer, an oversized answer and a plain
``500``.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import uvicorn

# A Unix socket path is limited to about 103 bytes on macOS; pytest's tmp_path is longer.
MAX_SOCKET_PATH = 100


def short_directory() -> Path:
    """A temporary directory whose socket path fits; the caller owns it."""
    return Path(tempfile.mkdtemp(prefix="editor-stub-"))


FIXTURES = Path(__file__).parent / "fixtures"
COMPUTE_ANSWERS = FIXTURES / "editor-contract" / "mergecraft" / "compute"
STATIC_FILES = FIXTURES / "editor-stub-static"
FRAME_ANCESTOR = "http://localhost:8787"

STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
}

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    f"connect-src 'none'; frame-ancestors {FRAME_ANCESTOR}; base-uri 'none'; "
    "form-action 'none'"
)


def _canonical(body: Any) -> str:
    return json.dumps(body, sort_keys=True, separators=(",", ":"))


def recorded_answers() -> dict[tuple[str, str, str], tuple[int, Any]]:
    """The recorded request → (status, body) map, keyed by method, path and body."""
    answers: dict[tuple[str, str, str], tuple[int, Any]] = {}
    for request_path in sorted(COMPUTE_ANSWERS.glob("*.request.json")):
        answer_path = request_path.with_name(request_path.name.replace(".request.", ".answer."))
        request = json.loads(request_path.read_text())
        answer = json.loads(answer_path.read_text())
        answers[(request["method"], request["path"], _canonical(request["body"]))] = (
            answer["status"],
            answer["body"],
        )
    return answers


@dataclass
class StubRequest:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body) if self.body else None


@dataclass
class RecordedCall:
    """One request the stub answered, as the proxy sent it."""

    method: str
    path: str
    headers: dict[str, str]
    body: bytes


@dataclass
class _App:
    stub: EditorStub

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":  # pragma: no cover - the stub only serves HTTP
            return
        method = scope["method"]
        path = scope["path"]
        headers = {key.decode().lower(): value.decode() for key, value in scope["headers"]}
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        self.stub.requests.append(RecordedCall(method, path, headers, body))
        await self.stub.respond(method, path, headers, body, send)


class EditorStub:
    """A hosted editor on a Unix socket, with switches for the proxy's states."""

    def __init__(
        self,
        directory: Path,
        *,
        token: str = "hosted-stub-token",
        frame_ancestor: str = FRAME_ANCESTOR,
        contract: int = 2,
        serve_meta: bool = True,
        meta_status: int = 200,
        wrong_token: bool = False,
        slow_seconds: float = 0.0,
        oversized_bytes: int = 0,
        answer_status: int | None = None,
        answer_body: Any = None,
        static_csp: str | None = None,
    ):
        self.directory = directory
        self._owns_directory = False
        if len(str(directory / "friend.sock")) > MAX_SOCKET_PATH:
            self.directory = short_directory()
            self._owns_directory = True
        self.directory.mkdir(parents=True, exist_ok=True)
        self.token = token
        self.frame_ancestor = frame_ancestor
        self.contract = contract
        self.serve_meta = serve_meta
        self.meta_status = meta_status
        self.wrong_token = wrong_token
        self.slow_seconds = slow_seconds
        self.oversized_bytes = oversized_bytes
        self.answer_status = answer_status
        self.answer_body = answer_body
        self.static_csp = static_csp
        self.requests: list[RecordedCall] = []
        self.answers = recorded_answers()
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def socket_path(self) -> Path:
        return self.directory / "friend.sock"

    @property
    def token_path(self) -> Path:
        return self.directory / "token"

    def start(self) -> EditorStub:
        self.directory.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(self.token + "\n")
        config = uvicorn.Config(_App(self), uds=str(self.socket_path), log_level="error")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        if not self._server.started:  # pragma: no cover - a broken environment
            raise RuntimeError("the editor stub did not start")
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)
        self._server = None
        self._thread = None
        for path in (self.socket_path, self.token_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        if self._owns_directory:
            shutil.rmtree(self.directory, ignore_errors=True)
            self._owns_directory = False

    def restart(self, *, token: str | None = None) -> EditorStub:
        self.stop()
        if token is not None:
            self.token = token
        return self.start()

    def __enter__(self) -> EditorStub:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    def calls(self, path: str | None = None) -> list[RecordedCall]:
        return [call for call in self.requests if path is None or call.path == path]

    def _authorized(self, headers: dict[str, str]) -> bool:
        expected = "Bearer other-token" if self.wrong_token else f"Bearer {self.token}"
        return headers.get("authorization", "") == expected

    async def respond(self, method, path, headers, body, send) -> None:
        if path.startswith("/api/"):
            if not self._authorized(headers):
                await self._json(send, 401, {"error": {"code": "unauthorized", "message": "unauthorized"}})
                return
            if self.slow_seconds:
                await asyncio.sleep(self.slow_seconds)
            if path == "/api/hosted/meta":
                if not self.serve_meta:
                    await self._json(send, 404, {"error": {"code": "not-found", "message": "not found"}})
                    return
                if self.meta_status != 200:
                    await self._json(send, self.meta_status, {"error": {"code": "stub", "message": "stub"}})
                    return
                await self._json(
                    send,
                    200,
                    {"contract": self.contract, "version": "stub", "features": ["check", "edit"]},
                )
                return
            if self.oversized_bytes:
                await self._bytes(
                    send,
                    200,
                    b"x" * self.oversized_bytes,
                    "application/json",
                    {},
                )
                return
            parsed = json.loads(body) if body else None
            if self.answer_status is not None:
                await self._json(send, self.answer_status, self.answer_body)
                return
            status, answer = self.answers.get((method, path, _canonical(parsed)), (200, None))
            if answer is None:
                answer = {"ok": True, "path": path, "body": parsed}
            if isinstance(answer, dict) and answer.get("version") == "<version>":
                answer = {**answer, "version": "stub"}
            await self._json(send, status, answer)
            return

        if path == "/host-origin.js":
            await self._bytes(
                send,
                200,
                f"export const HOST_ORIGIN = {json.dumps(self.frame_ancestor)};\n".encode(),
                "text/javascript; charset=utf-8",
                self._static_headers(),
            )
            return
        name = path.lstrip("/")
        if not name or "/" in name or name.startswith("."):
            await self._json(send, 404, {"error": {"code": "not-found", "message": "not found"}})
            return
        target = STATIC_FILES / name
        if not target.is_file():
            await self._json(send, 404, {"error": {"code": "not-found", "message": "not found"}})
            return
        await self._bytes(
            send,
            200,
            target.read_bytes(),
            STATIC_TYPES.get(target.suffix, "application/octet-stream"),
            self._static_headers(),
        )

    def _static_headers(self) -> dict[str, str]:
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
            "Access-Control-Allow-Origin": "*",
        }
        csp = self.static_csp
        if csp is None:
            csp = (
                "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                f"connect-src 'none'; frame-ancestors {self.frame_ancestor}; base-uri 'none'; "
                "form-action 'none'"
            )
        if csp:
            headers["Content-Security-Policy"] = csp
        return headers

    async def _json(self, send, status: int, payload: Any) -> None:
        await self._bytes(
            send,
            status,
            json.dumps(payload).encode(),
            "application/json",
            {},
        )

    async def _bytes(self, send, status: int, payload: bytes, content_type: str, extra) -> None:
        headers = [(b"content-type", content_type.encode()), (b"content-length", str(len(payload)).encode())]
        for name, value in extra.items():
            headers.append((name.lower().encode(), value.encode()))
        if content_type == "application/json":
            # The proxy must not copy these: only status, body and Content-Type cross it.
            headers.append((b"x-upstream", b"not-copied"))
            headers.append((b"set-cookie", b"upstream=1"))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": payload})


def stale_socket(directory: Path) -> Path:
    """Leave a bound-then-closed socket file: a connection to it is refused."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "friend.sock"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    sock.close()
    return path


__all__ = ["CSP", "EditorStub", "RecordedCall", "StubRequest", "stale_socket", "recorded_answers"]
