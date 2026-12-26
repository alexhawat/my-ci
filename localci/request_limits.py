"""Bound the actual wire body before FastAPI, form parsers or MCP can consume it."""

from starlette._utils import get_route_path
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from localci.agent_api import audit_oversized_agent_request
from localci.agent_tokens import AgentTokenStore

MAX_AGENT_BODY_BYTES = 1024 * 1024
MAX_FORM_BODY_BYTES = 16 * 1024
_AUTH_FORMS = {"/auth/login", "/auth/signup", "/auth/signup/verify"}
_AGENT_PREFIXES = ("/api/agent/", "/agent/mcp/", "/api/agent-tokens/")


class RequestLimits:
    def __init__(self, app: ASGIApp, token_store: AgentTokenStore):
        self.token_store = token_store
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = get_route_path(scope).rstrip("/")
        if scope["method"] == "POST" and path in _AUTH_FORMS:
            limit = MAX_FORM_BODY_BYTES
            detail = "The request body is larger than 16 KiB"
        elif (path + "/").startswith(_AGENT_PREFIXES):
            limit = MAX_AGENT_BODY_BYTES
            detail = "The request body is larger than 1 MiB"
        else:
            return await self.app(scope, receive, send)

        # Do not rely on Content-Length or retain an unbounded list of tiny chunks.
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > limit:
                if path.startswith(("/api/agent/", "/agent/mcp")):
                    await audit_oversized_agent_request(Request(scope), self.token_store)
                response = JSONResponse({"code": "too-large", "detail": detail}, status_code=413)
                return await response(scope, receive, send)
            body.extend(chunk)
            if not message.get("more_body", False):
                break

        async def replay() -> Message:
            nonlocal body
            if body is None:
                return await receive()
            data = bytes(body)
            body = None
            return {"type": "http.request", "body": data, "more_body": False}

        await self.app(scope, replay, send)
