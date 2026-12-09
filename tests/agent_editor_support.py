"""The agent editor surface (spec §8) over the synthetic editor installation.

``tests/editor_support.py`` owns the one repository set, base file, pipeline and key
value; this module adds the two things an agent test needs on top of it: agent tokens
from the controller's own store, and the full stored configuration the dashboard
writes (``materialize``), so a save can be checked for "differs only in the review
keys" rather than for defaults the fixture never stored.

Everything here is synthetic (``o/r``, ``synthetic-review-key``, ``a``*40 commits).
No test contacts github.com and no Docker process is started.
"""

import json
from contextlib import contextmanager
from types import SimpleNamespace

from editor_support import editor_harness

from localci.agent_tokens import token_store_from_controller

AGENT = "/api/agent/v1"
EDITOR = "/api/editor/v1"


def auth(raw: str) -> dict:
    """The bearer header of one agent token."""
    return {"Authorization": f"Bearer {raw}"}


def agent_url(repo: str = "", suffix: str = "") -> str:
    """A route of the agent editor API, with an optional ``owner/name`` repository."""
    path = f"{AGENT}/editor"
    if repo:
        path += f"/repos/{repo}"
    return path + suffix


@contextmanager
def agent_editor_harness(
    tmp_path,
    monkeypatch,
    *,
    mergecraft: bool = True,
    agent_access: bool = True,
    **kwargs,
):
    """The editor harness plus a token factory: ``harness.token(["read"])``."""
    with editor_harness(
        tmp_path,
        monkeypatch,
        mergecraft=mergecraft,
        agent_access=agent_access,
        **kwargs,
    ) as harness:
        token_store = token_store_from_controller(harness.controller)

        def token(scopes, name: str | None = None):
            return token_store.create(name or "+".join(scopes), list(scopes))

        yield SimpleNamespace(
            **vars(harness),
            token_store=token_store,
            token=token,
        )


def materialize(controller, name: str) -> dict:
    """Store the repository's configuration as the dashboard writes it.

    The fixture repositories hold only the keys a test seeded.  The dashboard saves a
    full ``RepoConfig``, so a save that keeps non-review keys must be checked against a
    row that already holds them.  Returns the stored configuration.
    """
    from localci.app import RepoConfig

    stored = json.loads(controller.store.repo(name)["config"])
    full = RepoConfig(**stored).model_dump()
    controller.store.execute(
        "UPDATE repos SET enabled=?,config=? WHERE name=?",
        (int(full["enabled"]), json.dumps(full), name),
    )
    return full


def stored_config(controller, name: str) -> dict:
    return json.loads(controller.store.repo(name)["config"])


def secret_rows(controller) -> list[tuple]:
    return [
        (row["repo"], row["name"], row["ciphertext"])
        for row in controller.store.rows("SELECT repo,name,ciphertext FROM secrets ORDER BY repo,name")
    ]


def editor_audit_rows(controller) -> list[tuple]:
    return [
        (row["actor"], row["repo"], row["action"], row["changed"], row["result"])
        for row in controller.store.rows("SELECT * FROM editor_audit ORDER BY id")
    ]


def run_count(controller) -> int:
    return controller.store.rows("SELECT COUNT(*) AS n FROM runs")[0]["n"]


def agent_audit_count(controller) -> int:
    return controller.store.rows("SELECT COUNT(*) AS n FROM agent_token_audit")[0]["n"]
