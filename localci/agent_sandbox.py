"""Worker-owned provider selection and isolated inference transport."""

import asyncio
import base64
import json
import os
import re
import uuid
from collections.abc import Collection

import httpx

from localci.review_pipeline import BUILTIN_KEYS

DEFAULT_MODELS = "anthropic/claude-sonnet-4-5,openai/gpt-5,google/gemini-2.5-pro"
# Fixes need a price per token, so they stay on the providers lane_agent can price.
FIX_PROVIDERS = frozenset({"openai", "anthropic", "google"})
REVIEW_PROVIDERS = FIX_PROVIDERS | {"opencode-go", "mistral"}
# Not in BUILTIN_KEYS: mergeCraft knows Mistral only as a provider the base configuration registers.
RELAY_KEYS = {**BUILTIN_KEYS, "mistral": "MISTRAL_API_KEY"}


def provider(model: str, allowed: Collection[str] = FIX_PROVIDERS) -> str:
    label, _, name = model.partition("/")
    if label not in allowed or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", name):
        raise ValueError("unsupported provider or model")
    return label


def fallback_models() -> list[str]:
    """Ordered comma-separated provider/model names. Validate the entire setting before use."""
    models = [m.strip() for m in os.environ.get("LOCALCI_FIX_MODELS", DEFAULT_MODELS).split(",")]
    try:
        for model in models:
            provider(model)
    except ValueError:
        raise ValueError(
            "invalid LOCALCI_FIX_MODELS: expected openai, anthropic or google provider/model entries"
        ) from None
    if len(set(models)) != len(models):
        raise ValueError("duplicate LOCALCI_FIX_MODELS entry")
    return models


def selected_key(
    model: str, credentials: dict[str, str], allowed: Collection[str] = FIX_PROVIDERS
) -> dict[str, str]:
    key = RELAY_KEYS[provider(model, allowed)]
    value = credentials.get(key, "")
    if not value.strip() or not value.isascii() or not value.isprintable():
        raise ValueError("missing or invalid fix provider credential")
    return {key: value}


# The only interface between the networkless agent and the worker is a framed
# inference request over docker attach. Never forward a supplied URL or headers.
NETWORK_POLICY = ("--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--log-driver=none")
MAX_FRAME = 16 * 1024 * 1024
BASES = {
    "openai": ("https://api.openai.com", "/v1"),
    "anthropic": ("https://api.anthropic.com", "/v1"),
    "google": ("https://generativelanguage.googleapis.com", "/v1beta"),
    # Only Go's OpenAI-format endpoint. Its Anthropic- and Google-format models are denied.
    "opencode-go": ("https://opencode.ai", "/inference/go/openai/v1"),
    "mistral": ("https://api.mistral.ai", "/v1"),
}
# OpenCode Go asks clients to name themselves and send a stable ID per conversation.
GO_USER_AGENT = "my-ci-review/1.0"
SESSION = re.compile(r"[a-zA-Z0-9_-]{1,128}")


class ProviderRelay:
    def __init__(
        self,
        model: str,
        credentials: dict[str, str],
        *,
        allowed: Collection[str] = FIX_PROVIDERS,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.provider = provider(model, allowed)
        self.model = model.split("/", 1)[1]
        self.key, self._secret = next(iter(selected_key(model, credentials, allowed).items()))
        self.origin, self.prefix = BASES[self.provider]
        self.transport = transport
        # Used when a request names no valid conversation of its own.
        self.session = uuid.uuid4().hex
        # One entry per accepted request. None means unknown usage, never free.
        self.usage: list[dict | None] = []

    def headers(self, session: str = "") -> dict[str, str]:
        if self.provider == "anthropic":
            return {"x-api-key": self._secret, "anthropic-version": "2023-06-01"}
        if self.provider == "google":
            return {"x-goog-api-key": self._secret}
        if self.provider == "opencode-go":
            return {
                "authorization": "Bearer " + self._secret,
                "user-agent": GO_USER_AGENT,
                "x-opencode-session": session if SESSION.fullmatch(session) else self.session,
            }
        return {"authorization": "Bearer " + self._secret}

    def permits(self, path: str, body: dict) -> bool:
        if self.provider == "google":
            endpoint = f"/v1beta/models/{self.model}"
            return path in (endpoint + ":generateContent", endpoint + ":streamGenerateContent?alt=sse")
        if body.get("model") != self.model:
            return False
        if self.provider in ("openai", "opencode-go"):
            return path in (self.prefix + "/responses", self.prefix + "/chat/completions")
        if self.provider == "mistral":
            return path == self.prefix + "/chat/completions"
        # OpenCode uses this exact query on Anthropic Messages requests.
        return path in ("/v1/messages", "/v1/messages?beta=true")

    def record(self, data: bytes):
        """Read only the provider's JSON response or event stream, before returning it."""
        events = [line[5:] for line in data.splitlines() if line.startswith(b"data:")] or [data]
        for raw in events:
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            for record in (event, event.get("response"), event.get("message")):
                if isinstance(record, dict):
                    usage = record.get("usage") or record.get("usageMetadata")
                    if isinstance(usage, dict) and usage:
                        self.usage[-1] = {**(self.usage[-1] or {}), **usage}

    async def post(self, path: str, raw: bytes, session: str = "") -> tuple[int, str, bytes]:
        try:
            body = json.loads(raw)
        except ValueError:
            return 400, "text/plain", b"Invalid request"
        if not isinstance(body, dict) or not self.permits(path, body):
            return 403, "text/plain", b"Denied"
        self.usage.append(None)
        try:
            return await self._request(path, body, session)
        except httpx.TimeoutException:
            return 504, "text/plain", b"Provider timeout"
        except httpx.HTTPError:
            return 502, "text/plain", b"Provider unavailable"

    async def _request(self, path: str, body: dict, session: str) -> tuple[int, str, bytes]:
        headers = self.headers(session)
        if self.provider == "anthropic" and path == "/v1/messages?beta=true":
            # The pinned OpenCode client sends thinking.block_binding. Supply
            # its protocol flags here, never headers chosen by the sandbox.
            headers["anthropic-beta"] = "interleaved-thinking-2025-05-14,thinking-binding-controls-2026-08-01"
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, transport=self.transport, timeout=120
        ) as client:
            async with client.stream("POST", self.origin + path, headers=headers, json=body) as response:
                if not response.is_success and not response.is_error:
                    return 502, "text/plain", b"Provider request failed"
                # Keep retry and context-limit signals without forwarding headers or redirects.
                limit = 64 * 1024 if response.is_error else MAX_FRAME
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > limit:
                        status = response.status_code if response.is_error else 502
                        return status, "text/plain", b"Provider response exceeds limit"
                    data.extend(chunk)
                content_type = (
                    "text/event-stream"
                    if response.headers.get("content-type", "").startswith("text/event-stream")
                    else "application/json"
                )
                result = bytes(data)
                if response.is_success:
                    self.record(result)
                redacted = result.replace(self._secret.encode(), b"[redacted]")
                if len(redacted) > limit:
                    return (
                        response.status_code if response.is_error else 502,
                        "text/plain",
                        b"Response too large",
                    )
                return response.status_code, content_type, redacted

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        while frame := await reader.readline():
            path, encoded = json.loads(frame)
            code, mime, body = await self.post(path, base64.b64decode(encoded, validate=True))
            writer.write(json.dumps([code, mime, base64.b64encode(body).decode()]).encode() + b"\n")
            await writer.drain()
