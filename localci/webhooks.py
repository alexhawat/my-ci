"""Inbound webhooks with signature verification (no dashboard session)."""

from __future__ import annotations

import hashlib
import hmac

from fastapi import HTTPException, Request, Response


def _webhook_secret() -> str:
    import os

    return os.environ.get("MYCI_WEBHOOK_SECRET", "").strip()


async def read_body(request: Request) -> bytes:
    return await request.body()


def verify_github_signature(secret: str, body: bytes, header: str) -> bool:
    if not secret or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    supplied = header[7:]
    return hmac.compare_digest(expected, supplied)


def register_webhooks(app) -> None:
    @app.post("/webhooks/github")
    async def github_webhook(request: Request):
        secret = _webhook_secret()
        if not secret:
            raise HTTPException(503, "Webhooks are not configured")
        body = await read_body(request)
        signature = request.headers.get("x-hub-signature-256", "")
        if not verify_github_signature(secret, body, signature):
            raise HTTPException(401, "Invalid webhook signature")
        return Response(status_code=204)
