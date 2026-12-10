"""A synthetic dashboard for the editor API tests.

One repository set, one base configuration, one pipeline and one key value, so
``tests/test_editor_api.py`` and ``tests/test_editor_contract.py`` drive the same
synthetic installation and the recorded contract answers stay reproducible.

Everything here is synthetic: ``owner@example.com``, ``o/r``, ``a``*40 style
commits and ``synthetic-review-key``.  No test contacts github.com.
"""

import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from localci.app import create_app

API = "/api/editor/v1"
LOGIN = "owner@example.com"
SECRET = "synthetic-review-key"
TIP = "c" * 40
API_KEY = "OPENAI_API_KEY"

BASE_TEXT = (
    "agents:\n"
    "  verifier: {role: verifier}\n"
    "providers:\n"
    "  - {label: acme, envIndex: 3}\n"
    "runBounds: {tokenBudget: 2000000, tokenBudgetTolerance: 0.1}\n"
)

SETTINGS = {
    "review": True,
    "failureThreshold": "major",
    "ciRequiresReview": False,
    "timeoutSeconds": 3000,
    "tokenCeiling": None,
    "publishWorkflowReview": False,
    "runBotPrs": False,
}

PIPELINE = [[{"label": "Primary", "model": "openai/gpt-5", "credential": API_KEY}]]

# The shape 2 answer the load route gives for the shape 1 pipeline above (D3).
PIPELINE_V2 = [
    {
        "name": "reviewer",
        "label": "Primary",
        "after": None,
        "lens": None,
        "required": True,
        "timeoutSeconds": None,
        "chain": [{"label": "Primary", "model": "openai/gpt-5", "credential": API_KEY}],
    }
]

# The stored configurations, one per mode of GET /repos.
REPO_CONFIG = {
    "o/off": {},
    "o/other": {"enabled": True, "review": False, "workflows": [".github/workflows/ci.yml"]},
    "o/r": {
        "enabled": True,
        "review": True,
        "workflows": [".github/workflows/ci.yml"],
        "review_pipeline": [],
    },
    "o/watch": {"watch_only": True, "review": False, "review_pipeline": []},
}


def repository(name: str) -> dict:
    return {
        "full_name": name,
        "private": True,
        "html_url": f"https://github.com/{name}",
        "default_branch": "main",
    }


def url(repo: str, suffix: str = "") -> str:
    return f"{API}/repos/{repo}{suffix}"


async def base_tip(repo: str, branch: str) -> str:
    """The load route must read the stored default branch, whatever the caller names."""
    assert branch == "main", f"the base file is read from the default branch, not {branch!r}"
    return TIP


async def base_file(repo: str, path: str, ref: str) -> str:
    assert path == ".mergecraft/config.yaml", f"the base file is .mergecraft/config.yaml, not {path!r}"
    assert ref == TIP, f"the base file is read at the branch tip, not {ref!r}"
    return BASE_TEXT


def reviewed(http, repo: str = "o/r") -> dict:
    """Save ``settings`` + ``pipeline`` on ``repo`` through the real route."""
    loaded = http.get(url(repo)).json()
    response = http.put(
        url(repo, "/review"),
        json={"revision": loaded["revision"], "settings": SETTINGS, "pipeline": PIPELINE},
    )
    return response


@contextmanager
def editor_harness(
    tmp_path: Path,
    monkeypatch,
    *,
    mergecraft: bool = True,
    agent_access: bool = False,
    login: str | None = LOGIN,
    identity_header: bool = True,
    secret: bool = True,
):
    if login is None:
        monkeypatch.delenv("LOCALCI_TAILSCALE_LOGIN", raising=False)
    else:
        monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", login)
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.capacity = {"cpus": 32, "memory_gb": 125}
    controller.store.save_integrations({"mergecraft": mergecraft, "agent_access": agent_access})
    controller.store.discover([repository(name) for name in sorted(REPO_CONFIG)])
    for name, config in REPO_CONFIG.items():
        controller.store.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps(config), name))
    if secret:
        ciphertext = controller.cipher.encrypt(SECRET.encode()).decode()
        for name in ("o/r", "o/other"):
            controller.store.execute(
                "INSERT INTO secrets VALUES(?,?,?)", (name, f"review:{API_KEY}", ciphertext)
            )
    controller.github.branch_tip = AsyncMock(side_effect=base_tip)
    controller.github.content = AsyncMock(side_effect=base_file)
    headers = {"Origin": controller.base_url}
    if login is not None and identity_header:
        headers["Tailscale-User-Login"] = login
    with TestClient(app, headers=headers) as http:
        yield SimpleNamespace(
            http=http,
            controller=controller,
            github=controller.github,
            base_url=controller.base_url,
        )
