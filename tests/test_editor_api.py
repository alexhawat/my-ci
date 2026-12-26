"""The editor API routes (spec §3), driven through the real dashboard app.

Every GitHub answer is faked and every request goes through the app's own
middleware, so the 404-when-off gate, the Tailscale/origin checks, the
``RepoConfig`` save path and the audit rows are exercised as the browser finds
them.
"""

import asyncio
import json
import secrets
from unittest.mock import AsyncMock

import httpx
import pytest
from editor_base_pull_support import BasePullGitHub, base_pull_harness
from editor_base_pull_support import body as base_pull_body
from editor_support import (
    API,
    API_KEY,
    BASE_TEXT,
    LOGIN,
    PIPELINE,
    PIPELINE_V2,
    REPO_CONFIG,
    SECRET,
    SETTINGS,
    TIP,
    editor_harness,
    repository,
    reviewed,
    url,
)

import localci.editor_api as editor_api
from localci.review_config import NO_REVIEW_CREDENTIAL

BODY = {"settings": SETTINGS, "pipeline": PIPELINE}
WRITE_BODY = {"revision": "0" * 16, **BODY}


@pytest.fixture
def editor(tmp_path, monkeypatch):
    with editor_harness(tmp_path, monkeypatch) as harness:
        yield harness


def test_index_reports_the_contract_and_the_editor_state(editor):
    body = editor.http.get(f"{API}/").json()
    assert body["contract"] == 2
    assert body["editor"] == {
        "state": "not-running",
        "detail": "The editor socket is not there",
        "contract": None,
    }


async def test_the_editor_state_comes_from_the_proxy():
    from localci.editor_api import editor_state

    assert await editor_state() == {
        "state": "not-running",
        "detail": "The editor socket is not there",
        "contract": None,
    }


@pytest.mark.parametrize(
    "method,path,body,on_status",
    [
        pytest.param("GET", f"{API}/", None, 200, id="index"),
        pytest.param("GET", f"{API}/repos", None, 200, id="repos"),
        pytest.param("GET", url("o/r"), None, 200, id="load"),
        pytest.param("POST", url("o/r", "/effective"), {"baseText": None, **BODY}, 409, id="effective"),
        pytest.param("PUT", url("o/r", "/review"), WRITE_BODY, 409, id="review"),
        pytest.param("POST", url("o/r", "/key-audit"), {"name": API_KEY}, 200, id="key-audit"),
    ],
)
def test_the_add_on_decides_whether_a_route_exists(tmp_path, monkeypatch, method, path, body, on_status):
    """Off means absent: the same body as an unknown path, while on answers the route."""
    with editor_harness(tmp_path, monkeypatch) as on:
        assert on.http.request(method, path, json=body).status_code == on_status
    with editor_harness(tmp_path / "off", monkeypatch, mergecraft=False) as off:
        response = off.http.request(method, path, json=body)
        assert response.status_code == 404
        assert response.json() == off.http.get(f"{API}/does-not-exist").json() == {"detail": "Not Found"}


def test_an_unknown_repository_is_404_unknown_repo(editor):
    response = editor.http.get(url("o/missing"))
    assert response.status_code == 404
    body = response.json()
    assert body["code"] == "unknown-repo"
    assert body["detail"]
    assert (
        editor.http.post(url("o/missing", "/effective"), json={"baseText": None, **BODY}).status_code == 404
    )


def test_repos_lists_modes_reviewers_threshold_and_no_blockers(editor):
    items = editor.http.get(f"{API}/repos").json()
    assert [item["repo"] for item in items] == sorted(REPO_CONFIG)
    by_repo = {item["repo"]: item for item in items}
    assert set(by_repo["o/r"]) == {"repo", "mode", "review", "reviewers", "threshold", "blockers"}
    assert by_repo["o/r"] == {
        "repo": "o/r",
        "mode": "run",
        "review": True,
        "reviewers": "base",
        "threshold": "major",
        "blockers": [],
    }
    assert by_repo["o/watch"]["mode"] == "watch"
    assert by_repo["o/watch"]["reviewers"] == "none"
    assert by_repo["o/off"]["mode"] == "off"
    assert by_repo["o/other"]["reviewers"] == "none"


def test_repos_names_the_reviewers_in_words(editor):
    reviewed(editor.http)
    by_repo = {item["repo"]: item for item in editor.http.get(f"{API}/repos").json()}
    assert by_repo["o/r"]["reviewers"] == "my-ci"


def test_repos_shows_blockers_only_for_the_current_revision(editor):
    # A pipeline whose provider the trusted base does not register makes one blocker.
    pipeline = [[{"label": "Second", "model": "nowhere/model-1", "credential": API_KEY}]]
    loaded = editor.http.get(url("o/r")).json()
    saved = editor.http.put(
        url("o/r", "/review"),
        json={"revision": loaded["revision"], "settings": SETTINGS, "pipeline": pipeline},
    )
    assert saved.status_code == 200

    # The load after the save records the blocker next to the saved revision.
    loaded = editor.http.get(url("o/r")).json()
    assert loaded["revision"] == saved.json()["revision"]
    by_repo = {item["repo"]: item for item in editor.http.get(f"{API}/repos").json()}
    assert by_repo["o/r"]["blockers"] == [
        "Register provider nowhere in the trusted base mergeCraft configuration"
    ]

    # A save that changes the revision makes the recorded blocker stale.
    response = editor.http.put(
        url("o/r", "/review"),
        json={
            "revision": loaded["revision"],
            "settings": {**SETTINGS, "failureThreshold": "trivial"},
            "pipeline": pipeline,
        },
    )
    assert response.status_code == 200
    by_repo = {item["repo"]: item for item in editor.http.get(f"{API}/repos").json()}
    assert by_repo["o/r"]["blockers"] == []
    assert by_repo["o/other"]["blockers"] == []


def test_the_load_route_reads_the_base_file_at_the_default_branch_tip(editor):
    body = editor.http.get(url("o/r")).json()
    assert body["repo"] == "o/r"
    assert body["revision"] == "a4ff1559f95837bf"
    assert body["settings"] == SETTINGS
    assert body["pipeline"] == []
    assert body["secretNames"] == [API_KEY]
    assert body["baseText"] == BASE_TEXT
    assert body["base"] == {"branch": "main", "commit": TIP, "present": True, "error": None}
    # The harness fakes assert the repository, the path the base file is read from and the
    # commit it is read at; reading another branch would have raised out of the route.
    editor.github.branch_tip.assert_awaited_once()
    editor.github.content.assert_awaited_once()


def test_the_load_route_records_the_last_load(editor):
    body = editor.http.get(url("o/r")).json()
    record = editor.controller.store.editor_load("o/r")
    assert record["revision"] == body["revision"]
    assert record["branch"] == "main"
    assert record["commit"] == TIP
    assert record["present"] is True
    assert record["blockers"] == []


def test_the_load_route_reports_an_absent_base_file(editor):
    from localci.github import GitHubError

    editor.github.content.side_effect = GitHubError(404, "GET", "repos/o/r/contents/.mergecraft/config.yaml")
    body = editor.http.get(url("o/r")).json()
    assert body["baseText"] is None
    assert body["base"] == {"branch": "main", "commit": TIP, "present": False, "error": None}
    assert editor.controller.store.editor_load("o/r")["present"] is False


def unusable_base_file(editor) -> dict:
    """The three answers that carry a base error keep the repository's identity."""
    response = editor.http.get(url("o/r"))
    assert response.status_code == 200
    body = response.json()
    assert body["repo"] == "o/r"
    assert body["baseText"] is None
    assert body["base"]["branch"] == "main"
    assert body["base"]["present"] is True
    assert isinstance(body["base"]["error"], str) and body["base"]["error"]
    assert editor.controller.store.editor_load("o/r")["present"] is True
    return body


def test_the_load_route_reports_a_base_file_over_512_kib(editor):
    oversized = "x" * (512 * 1024 + 1)
    editor.github.content = AsyncMock(return_value=oversized)
    unusable_base_file(editor)


def test_the_load_route_reports_a_base_file_that_is_not_utf8(editor):
    editor.github.content = AsyncMock(
        side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
    )
    unusable_base_file(editor)


def test_the_load_route_reports_any_other_github_failure(editor):
    from localci.github import GitHubError

    editor.github.content = AsyncMock(
        side_effect=GitHubError(502, "GET", "repos/o/r/contents/.mergecraft/config.yaml")
    )
    unusable_base_file(editor)


def test_the_load_route_reports_a_branch_tip_failure(editor):
    """A failing tip read is a reported base error, never a 500 (D10, F4).

    ``branch_tip`` runs outside the file-read ``try`` today, so a GitHub failure there
    escapes the route.  D10 governs every other failure, not only ``content``: the answer
    keeps the repository's identity, carries ``error`` and answers no base text, and the
    last-load record says the base was not present.
    """
    from localci.github import GitHubError

    editor.github.branch_tip = AsyncMock(side_effect=GitHubError(502, "GET", "repos/o/r"))
    # No exception escapes: the route answers, and the failure lives in ``base``.
    response = editor.http.get(url("o/r"))
    assert response.status_code == 200
    body = response.json()
    assert body["repo"] == "o/r"
    assert body["baseText"] is None
    assert body["base"]["branch"] == "main"
    assert body["base"]["present"] is False
    assert isinstance(body["base"]["error"], str) and body["base"]["error"]
    assert editor.controller.store.editor_load("o/r")["present"] is False


def test_effective_is_409_not_loaded_before_a_load(editor):
    response = editor.http.post(url("o/r", "/effective"), json={"baseText": BASE_TEXT, **BODY})
    assert response.status_code == 409
    assert response.json()["code"] == "not-loaded"


def test_effective_reads_no_network_and_answers_the_last_load_base(editor):
    editor.http.get(url("o/r"))
    editor.github.branch_tip.reset_mock()
    editor.github.content.reset_mock()
    response = editor.http.post(url("o/r", "/effective"), json={"baseText": BASE_TEXT, **BODY})
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"config", "origins", "fixed", "blockers", "secretNames", "base"}
    assert body["base"] == {"branch": "main", "commit": TIP, "present": True}
    assert body["secretNames"] == [API_KEY]
    assert body["blockers"] == []
    assert body["config"]["push"] == "disabled"
    assert body["config"]["trust"] == {"selfReview": "off", "agentSandbox": "never"}
    assert body["config"]["agents"]["reviewer"]["modelChain"] == ["openai/gpt-5"]
    assert body["origins"]["agents"] == {"verifier": "base", "reviewer": "my-ci"}
    assert body["origins"]["keys"]["push"] == "fixed"
    assert [entry["key"] for entry in body["fixed"]][:5] == [
        "push",
        "shell",
        "prApproveEnabled",
        "autoMergeEnabled",
        "trust",
    ]
    editor.github.branch_tip.assert_not_called()
    editor.github.content.assert_not_called()


def test_effective_previews_base_reviewers_with_an_empty_pipeline(editor):
    """``pipeline: []`` is a draft whose reviewers come from the base config (F1)."""
    base_text = "agents:\n  reviewer: {role: reviewer}\nproviders:\n  - {label: acme, envIndex: 3}\n"
    editor.http.get(url("o/r"))
    response = editor.http.post(
        url("o/r", "/effective"),
        json={"baseText": base_text, "settings": SETTINGS, "pipeline": []},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["blockers"] == []
    assert body["config"]["agents"]["reviewer"] == {"role": "reviewer"}
    assert body["origins"]["agents"] == {"reviewer": "base"}
    assert set(body["origins"]["keys"]).isdisjoint({"models", "modelPin", "allowFallback", "modelFallbacks"})


def test_effective_refuses_a_base_text_over_512_kib(editor, monkeypatch):
    """``baseText`` is at most 512 KiB, measured in bytes and refused before a parse (F8).

    Spec §3 puts the cap on the friend's ``baseText``; the load path already enforces it
    at ``MAX_BASE_BYTES``, but ``EffectiveBody.base_text`` had no bound and ``effective()``
    handed the text straight to ``yaml.safe_load``.  The padded text is character-shorter
    than the cap and byte-longer, so a character count would accept it.  ``safe_load`` is
    replaced with a raiser: reaching the parser at all fails the test.
    """
    from localci import editor_api
    from localci.editor_api import MAX_BASE_BYTES

    assert editor.http.get(url("o/r")).status_code == 200
    oversized = "é" * (MAX_BASE_BYTES // 2) + "a"
    assert len(oversized.encode("utf-8")) == MAX_BASE_BYTES + 1
    assert len(oversized) < MAX_BASE_BYTES

    def refuse(_text):
        raise AssertionError("parsed an oversized base text")

    monkeypatch.setattr(editor_api.yaml, "safe_load", refuse)
    response = editor.http.post(
        url("o/r", "/effective"),
        json={"baseText": oversized, "settings": SETTINGS, "pipeline": PIPELINE},
    )
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "invalid"
    assert body["detail"] == "The base configuration is larger than 512 KiB"


def test_effective_accepts_a_base_text_of_exactly_512_kib(editor, monkeypatch):
    """The cap is a maximum, not a refusal of the boundary: exactly 512 KiB is parsed (F8)."""
    from localci import editor_api
    from localci.editor_api import MAX_BASE_BYTES

    assert editor.http.get(url("o/r")).status_code == 200
    base = "agents:\n  reviewer: {role: reviewer}\nproviders:\n  - {label: acme, envIndex: 3}\n"
    padding = MAX_BASE_BYTES - len(base.encode("utf-8")) - 2
    padded = base + "#" + "x" * padding + "\n"
    assert len(padded.encode("utf-8")) == MAX_BASE_BYTES

    parsed: list[str] = []
    real = editor_api.yaml.safe_load

    def spy(text, *args, **kwargs):
        parsed.append(text)
        return real(text, *args, **kwargs)

    monkeypatch.setattr(editor_api.yaml, "safe_load", spy)
    response = editor.http.post(
        url("o/r", "/effective"),
        json={"baseText": padded, "settings": SETTINGS, "pipeline": []},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["blockers"] == []
    assert body["origins"]["agents"] == {"reviewer": "base"}
    assert body["config"]["agents"]["reviewer"] == {"role": "reviewer"}
    # One parse, of the text the body sent: the route accepted the boundary as it is.
    assert parsed == [padded]


def test_the_done_when_save_stores_the_keys_answers_a_revision_and_audits_it(editor):
    loaded = editor.http.get(url("o/r")).json()
    response = editor.http.put(
        url("o/r", "/review"),
        json={"revision": loaded["revision"], "settings": SETTINGS, "pipeline": PIPELINE},
    )
    assert response.status_code == 200
    answer = response.json()
    assert set(answer) == {"revision"}
    assert answer["revision"] != loaded["revision"]

    stored = json.loads(editor.controller.store.repo("o/r")["config"])
    assert stored["review_pipeline"] == PIPELINE
    assert stored["review"] is True
    assert stored["enabled"] is True
    assert stored["workflows"] == [".github/workflows/ci.yml"]

    rows = editor.controller.store.editor_audit("o/r")
    assert [(row["action"], row["result"]) for row in rows] == [("save-review", "ok")]
    changed = rows[0]["changed"]
    changed = json.loads(changed) if isinstance(changed, str) else changed
    assert sorted(changed) == ["review_pipeline", "reviewer"]
    assert rows[0]["actor"] == f"tailscale:{LOGIN}"
    assert SECRET not in json.dumps(rows)


def test_a_settings_only_save_keeps_the_empty_pipeline_the_load_route_answered(editor):
    """The pipeline the load route answers can be sent back unchanged (F1)."""
    loaded = editor.http.get(url("o/r")).json()
    assert loaded["pipeline"] == []
    assert json.loads(editor.controller.store.repo("o/r")["config"])["review_pipeline"] == []

    response = editor.http.put(
        url("o/r", "/review"),
        json={
            "revision": loaded["revision"],
            "settings": {**SETTINGS, "failureThreshold": "trivial"},
            "pipeline": loaded["pipeline"],
        },
    )
    assert response.status_code == 200
    answer = response.json()
    assert set(answer) == {"revision"}
    assert answer["revision"] != loaded["revision"]

    stored = json.loads(editor.controller.store.repo("o/r")["config"])
    assert stored["review_pipeline"] == []
    assert stored["review_failure_threshold"] == "trivial"
    rows = editor.controller.store.editor_audit("o/r")
    assert [(row["action"], row["result"]) for row in rows] == [("save-review", "ok")]
    changed = rows[0]["changed"]
    changed = json.loads(changed) if isinstance(changed, str) else changed
    assert changed == ["review_failure_threshold"]


def test_an_operator_can_remove_the_last_reviewer(editor):
    """Saving ``[]`` after a pipeline removes the reviewer and audits the pair (F1)."""
    loaded = editor.http.get(url("o/r")).json()
    saved = editor.http.put(
        url("o/r", "/review"),
        json={"revision": loaded["revision"], "settings": SETTINGS, "pipeline": PIPELINE},
    )
    assert saved.status_code == 200
    assert json.loads(editor.controller.store.repo("o/r")["config"])["review_pipeline"] == PIPELINE

    loaded = editor.http.get(url("o/r")).json()
    assert loaded["pipeline"] == PIPELINE_V2
    response = editor.http.put(
        url("o/r", "/review"),
        json={"revision": loaded["revision"], "settings": SETTINGS, "pipeline": []},
    )
    assert response.status_code == 200
    assert json.loads(editor.controller.store.repo("o/r")["config"])["review_pipeline"] == []
    rows = editor.controller.store.editor_audit("o/r")
    assert [(row["action"], row["result"]) for row in rows] == [
        ("save-review", "ok"),
        ("save-review", "ok"),
    ]
    changed = rows[1]["changed"]
    changed = json.loads(changed) if isinstance(changed, str) else changed
    assert sorted(changed) == ["review_pipeline", "reviewer"]


def test_a_repeated_save_with_the_old_revision_is_stale(editor):
    loaded = editor.http.get(url("o/r")).json()
    first = {"revision": loaded["revision"], "settings": SETTINGS, "pipeline": PIPELINE}
    assert editor.http.put(url("o/r", "/review"), json=first).status_code == 200
    response = editor.http.put(url("o/r", "/review"), json=first)
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "stale"
    assert body["revision"] == editor.http.get(url("o/r")).json()["revision"]
    assert body["revision"] != loaded["revision"]


def test_a_review_save_keeps_a_configure_change_that_landed_in_the_window(editor, monkeypatch):
    """A Configure save landing after the read is not reverted by the review save (F9).

    ``save()`` reads the stored config outside the transaction and rebuilds ``RepoConfig``
    from it, while the revision check protects only the eight review keys.  A Configure or
    agent save that lands between that read and ``BEGIN IMMEDIATE`` therefore changes
    non-review values that the review save writes back stale.  This drives the window on
    the real route: the row is seeded with non-default non-review values, the request reads
    them, and the simulated Configure save (a real ``UPDATE repos``) runs immediately before
    ``persist_repo_config`` opens its transaction.
    """
    from localci import editor_api
    from localci.app import RepoConfig

    seeded = {
        **json.loads(editor.controller.store.repo("o/r")["config"]),
        "auto_merge": {"enabled": False, "label": "stale-label", "method": "merge", "delete_branch": True},
        "lanes": [
            {
                "id": "deps",
                "enabled": True,
                "staging_branch": "dep_test",
                "match": [{"authors": ["dependabot[bot]"]}],
            }
        ],
        "github_actions_pause": False,
    }
    RepoConfig(**seeded)
    editor.controller.store.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps(seeded), "o/r"))

    loaded = editor.http.get(url("o/r")).json()
    assert loaded["revision"] == "a4ff1559f95837bf"

    window = {
        **seeded,
        "workflows": [".github/workflows/release.yml"],
        "auto_merge": {"enabled": True, "label": "ship-it", "method": "squash", "delete_branch": False},
        "lanes": [
            {
                "id": "deps",
                "enabled": False,
                "staging_branch": "dep_next",
                "match": [{"labels": ["refactor"]}],
            }
        ],
        "github_actions_pause": True,
    }
    expected = RepoConfig(**window).model_dump()
    real_persist = editor_api.persist_repo_config

    def configure_save_in_the_window(controller, name, config, **kwargs):
        editor.controller.store.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps(window), name))
        real_persist(controller, name, config, **kwargs)

    monkeypatch.setattr(editor_api, "persist_repo_config", configure_save_in_the_window)
    response = editor.http.put(
        url("o/r", "/review"),
        json={
            "revision": loaded["revision"],
            "settings": {**SETTINGS, "failureThreshold": "trivial"},
            "pipeline": PIPELINE,
        },
    )
    assert response.status_code == 200
    answer = response.json()
    assert answer["revision"] != loaded["revision"]

    stored = json.loads(editor.controller.store.repo("o/r")["config"])
    assert stored["review_failure_threshold"] == "trivial"
    assert stored["review_pipeline"] == PIPELINE
    # The window's values, not the ones the route read before it: nothing non-review reverted.
    assert stored["workflows"] == expected["workflows"]
    assert stored["auto_merge"] == expected["auto_merge"]
    assert stored["lanes"] == expected["lanes"]
    assert stored["github_actions_pause"] is True


def test_a_save_on_a_watched_repository_is_read_only(editor):
    loaded = editor.http.get(url("o/watch")).json()
    response = editor.http.put(
        url("o/watch", "/review"),
        json={"revision": loaded["revision"], "settings": SETTINGS, "pipeline": PIPELINE},
    )
    assert response.status_code == 409
    assert response.json()["code"] == "read-only"
    assert json.loads(editor.controller.store.repo("o/watch")["config"])["review_pipeline"] == []


def test_review_key_updates_are_refused_at_the_editor_route(editor):
    loaded = editor.http.get(url("o/r")).json()
    response = editor.http.put(
        url("o/r", "/review"),
        json={
            "revision": loaded["revision"],
            "settings": SETTINGS,
            "pipeline": PIPELINE,
            "review_key_updates": {API_KEY: SECRET},
        },
    )
    assert response.status_code == 422
    assert response.json()["code"] == "invalid"
    assert json.loads(editor.controller.store.repo("o/r")["config"])["review_pipeline"] == []


def test_a_persist_refusal_passes_through_with_its_status_and_text(editor):
    loaded = editor.http.get(url("o/r")).json()
    pipeline = [[{"label": "Team B", "model": "acme/model-1", "credential": "TEAM_B_API_KEY"}]]
    response = editor.http.put(
        url("o/r", "/review"),
        json={"revision": loaded["revision"], "settings": SETTINGS, "pipeline": pipeline},
    )
    assert response.status_code == 400
    body = response.json()
    assert body["code"] == "refused"
    assert body["detail"] == "Enter a private value for TEAM_B_API_KEY"
    assert json.loads(editor.controller.store.repo("o/r")["config"])["review_pipeline"] == []


def test_a_save_for_another_repository_never_touches_the_first(editor):
    before = editor.controller.store.repo("o/r")["config"]
    other = editor.http.get(url("o/other")).json()
    response = editor.http.put(
        url("o/other", "/review"),
        json={"revision": other["revision"], "settings": SETTINGS, "pipeline": PIPELINE},
    )
    assert response.status_code == 200
    assert editor.controller.store.repo("o/r")["config"] == before
    assert json.loads(editor.controller.store.repo("o/other")["config"])["review_pipeline"] == PIPELINE


def test_key_audit_records_a_stored_key_without_its_value(editor):
    response = editor.http.post(url("o/r", "/key-audit"), json={"name": API_KEY})
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert SECRET not in response.text
    rows = editor.controller.store.editor_audit("o/r")
    assert [(row["action"], row["result"]) for row in rows] == [("set-key", "ok")]
    changed = rows[0]["changed"]
    changed = json.loads(changed) if isinstance(changed, str) else changed
    assert changed == [API_KEY]
    assert SECRET not in json.dumps(rows)


def test_key_audit_refuses_a_name_that_is_not_stored(editor):
    response = editor.http.post(url("o/r", "/key-audit"), json={"name": "TEAM_B_API_KEY"})
    assert response.status_code == 422
    assert response.json()["code"] == "invalid"
    rows = editor.controller.store.editor_audit("o/r")
    # The action vocabulary of spec §2 has no separate code for this refusal.
    assert [(row["action"], row["result"]) for row in rows] == [("set-key", "refused:invalid")]


def test_key_audit_refuses_a_name_outside_the_secret_pattern(editor):
    response = editor.http.post(url("o/r", "/key-audit"), json={"name": "openai-key"})
    assert response.status_code == 422
    assert response.json()["code"] == "invalid"


def test_a_bearer_agent_token_is_not_a_dashboard_session(tmp_path, monkeypatch):
    from localci.agent_tokens import token_store_from_controller

    # The Tailscale login is configured, but this client sends no identity header.
    with editor_harness(
        tmp_path, monkeypatch, agent_access=True, login=LOGIN, identity_header=False, secret=False
    ) as harness:
        raw, _meta = token_store_from_controller(harness.controller).create("test", ["read"])
        headers = {"Authorization": f"Bearer {raw}"}
        assert harness.http.get("/api/agent/v1/repos", headers=headers).status_code == 200
        denied = harness.http.get(f"{API}/", headers=headers)
        assert denied.status_code == 403
        assert denied.json() == {"detail": "Open this dashboard through its private Tailscale HTTPS URL"}
        # The same request with the dashboard identity is answered by the editor route.
        allowed = harness.http.get(f"{API}/", headers={**headers, "Tailscale-User-Login": LOGIN})
        assert allowed.status_code == 200
        assert allowed.json()["contract"] == 2


def test_a_write_with_the_wrong_origin_is_403(editor):
    response = editor.http.put(
        url("o/r", "/review"),
        json=WRITE_BODY,
        headers={"Origin": "https://elsewhere.example"},
    )
    assert response.status_code == 403
    assert response.json() == {"detail": "Invalid request origin"}
    assert editor.controller.store.editor_audit("o/r") == []


def test_a_write_without_an_origin_is_refused_like_every_dashboard_route(editor):
    """No login session: every dashboard write must carry the dashboard origin."""
    loaded = editor.http.get(url("o/r")).json()
    body = {"revision": loaded["revision"], "settings": SETTINGS, "pipeline": PIPELINE}

    sync = editor.http.post("/api/sync", headers={"Origin": ""})
    response = editor.http.put(url("o/r", "/review"), json=body, headers={"Origin": ""})
    assert sync.status_code == response.status_code == 403
    assert response.json() == sync.json() == {"detail": "Invalid request origin"}
    assert editor.controller.store.editor_audit("o/r") == []

    accepted = editor.http.put(url("o/r", "/review"), json=body)
    assert accepted.status_code == 200
    assert json.loads(editor.controller.store.repo("o/r")["config"])["review_pipeline"] == PIPELINE
    rows = editor.controller.store.editor_audit("o/r")
    assert [(row["action"], row["result"]) for row in rows] == [("save-review", "ok")]


# ---------------------------------------------------------------- base-pull (plan 0002)


def base_pull(http, repo: str = "o/r", **overrides):
    return http.post(url(repo, "/base-pull"), json=base_pull_body(**overrides))


def sized(byte_count: int) -> str:
    return "k: " + "a" * (byte_count - 3)


def test_a_second_real_base_pull_within_30_seconds_is_429(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("localci.editor_api.monotonic", lambda: now[0])
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        assert base_pull(harness.http).status_code == 200
        blocked = base_pull(harness.http)
        assert blocked.status_code == 429
        assert blocked.json()["code"] == "rate-limited"
        assert int(blocked.headers["Retry-After"]) == 30
        now[0] += 30.0
        assert base_pull(harness.http).status_code == 200


def test_a_dry_run_neither_starts_nor_is_refused_by_the_window(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("localci.editor_api.monotonic", lambda: now[0])
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        assert base_pull(harness.http, dryRun=True).status_code == 200
        assert base_pull(harness.http).status_code == 200
        assert base_pull(harness.http, dryRun=True).status_code == 200


def test_a_shape_or_content_refusal_does_not_start_the_window(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("localci.editor_api.monotonic", lambda: now[0])
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        payload = base_pull_body()
        del payload["dryRun"]
        assert harness.http.post(url("o/r", "/base-pull"), json=payload).status_code == 422
        assert base_pull(harness.http, configText=sized(512 * 1024 + 1)).status_code == 422
        assert base_pull(harness.http).status_code == 200


def test_a_real_base_pull_writes_one_audit_row_and_never_the_text(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("localci.editor_api.monotonic", lambda: now[0])
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        assert base_pull(harness.http).status_code == 200
        now[0] += 31.0
        assert base_pull(harness.http, baseCommit="d" * 40).status_code == 409
        now[0] += 31.0
        assert base_pull(harness.http, configText=BASE_TEXT).status_code == 422
        now[0] += 31.0
        assert base_pull(harness.http, configText=sized(512 * 1024 + 1)).status_code == 422

        rows = harness.controller.store.editor_audit("o/r")
        assert [row["result"] for row in rows] == [
            "ok",
            "refused:stale",
            "refused:no-change",
            "refused:too-large",
        ]
        for row in rows:
            stored = json.dumps(row)
            assert row["action"] == "open-base-pull"
            assert "tokenBudget: 3000000" not in stored
            assert "Raise the review token budget" not in stored
            assert "--- a/.mergecraft/config.yaml" not in stored


def test_a_real_read_only_base_pull_is_audited_and_a_dry_run_is_not(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        assert base_pull(harness.http, repo="o/watch", dryRun=True).status_code == 409
        assert harness.controller.store.editor_audit("o/watch") == []
        assert base_pull(harness.http, repo="o/watch").status_code == 409
        rows = harness.controller.store.editor_audit("o/watch")
        assert [(row["action"], row["result"]) for row in rows] == [("open-base-pull", "refused:read-only")]


def test_a_base_pull_with_the_wrong_origin_never_reaches_github(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        response = harness.http.post(
            url("o/r", "/base-pull"),
            json=base_pull_body(),
            headers={"Origin": "https://elsewhere.example"},
        )
        assert response.status_code == 403
        assert response.json() == {"detail": "Invalid request origin"}
        assert harness.github.requests == []
        assert harness.controller.store.editor_audit("o/r") == []


def test_a_bearer_agent_token_cannot_call_base_pull(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from localci.agent_tokens import token_store_from_controller
    from localci.app import create_app

    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("MYCI_GITHUB_CLIENT_SECRET", secrets.token_urlsafe(18))
    monkeypatch.setenv("MYCI_GITHUB_ALLOWLIST", "fixture-user")
    monkeypatch.delenv("LOCALCI_TAILSCALE_LOGIN", raising=False)
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.save_integrations({"mergecraft": True, "agent_access": True})
    controller.store.discover([repository("o/r")])
    controller.store.execute(
        "UPDATE repos SET enabled=1,config=? WHERE name=?",
        (json.dumps({"enabled": True}), "o/r"),
    )
    github = BasePullGitHub()
    controller.github = github
    raw, _meta = token_store_from_controller(controller).create("test", ["read"])
    with TestClient(app, base_url=controller.base_url) as http:
        response = http.post(
            url("o/r", "/base-pull"),
            json=base_pull_body(),
            headers={"Authorization": f"Bearer {raw}", "Origin": controller.base_url},
        )
        assert response.status_code == 401
        assert github.requests == []


def test_the_base_pull_route_is_not_on_the_agent_api(tmp_path, monkeypatch):
    from localci.agent_tokens import token_store_from_controller

    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.controller.store.save_integrations({"mergecraft": True, "agent_access": True})
        raw, _meta = token_store_from_controller(harness.controller).create("test", ["read", "write-config"])
        response = harness.http.post(
            "/api/agent/v1/repos/o/r/base-pull",
            json=base_pull_body(),
            headers={"Authorization": f"Bearer {raw}"},
        )
        assert response.status_code == 404
        assert harness.github.requests == []


def test_a_stale_real_request_starts_the_window(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("localci.editor_api.monotonic", lambda: now[0])
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        assert base_pull(harness.http, baseCommit="d" * 40).status_code == 409
        assert base_pull(harness.http).status_code == 429


def test_a_no_change_real_request_does_not_start_the_window(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("localci.editor_api.monotonic", lambda: now[0])
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        assert base_pull(harness.http, configText=BASE_TEXT).status_code == 422
        assert base_pull(harness.http).status_code == 200


async def test_two_concurrent_real_requests_are_limited_to_one(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("localci.editor_api.monotonic", lambda: now[0])
    entered = asyncio.Event()
    release = asyncio.Event()
    original = editor_api.open_base_pull

    async def slow(*args, **kwargs):
        if not kwargs.get("dry_run"):
            entered.set()
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr("localci.editor_api.open_base_pull", slow)
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        transport = httpx.ASGITransport(app=harness.http.app)
        headers = {"Origin": harness.base_url, "Tailscale-User-Login": LOGIN}
        async with httpx.AsyncClient(
            transport=transport, base_url=harness.base_url, headers=headers
        ) as client:
            first = asyncio.create_task(client.post(url("o/r", "/base-pull"), json=base_pull_body()))
            await asyncio.wait_for(entered.wait(), 5)
            second = asyncio.create_task(client.post(url("o/r", "/base-pull"), json=base_pull_body()))
            release.set()
            first_response = await first
            second_response = await second
        assert sorted([first_response.status_code, second_response.status_code]) == [200, 429]
        rows = harness.controller.store.editor_audit("o/r")
        assert sorted(row["result"] for row in rows) == ["ok", "refused:rate-limited"]


def test_a_repository_without_a_provider_credential_reports_it_before_a_run(editor):
    """The runner blocks such a review, so the draft and the list must not look clean."""
    editor.controller.store.execute("DELETE FROM secrets WHERE repo=?", ("o/r",))
    editor.http.get(url("o/r"))
    draft = {"baseText": None, "settings": SETTINGS, "pipeline": []}
    body = editor.http.post(url("o/r", "/effective"), json=draft).json()
    assert body["blockers"] == [{"code": "no-review-credential", "message": NO_REVIEW_CREDENTIAL}]
    by_repo = {item["repo"]: item for item in editor.http.get(f"{API}/repos").json()}
    assert by_repo["o/r"]["blockers"] == [NO_REVIEW_CREDENTIAL]

    off = {**draft, "settings": {**SETTINGS, "review": False}}
    assert editor.http.post(url("o/r", "/effective"), json=off).json()["blockers"] == []


def test_list_checks_credentials_before_load_and_after_adding_an_alternate(editor):
    store = editor.controller.store
    store.execute("UPDATE secrets SET name='other' WHERE repo=?", ("o/r",))

    def listed():
        return next(row for row in editor.http.get(f"{API}/repos").json() if row["repo"] == "o/r")

    assert listed()["blockers"] == [NO_REVIEW_CREDENTIAL]
    editor.http.get(url("o/r"))
    store.execute("UPDATE secrets SET name='review:ALTERNATE_API_KEY' WHERE repo=?", ("o/r",))
    assert listed()["blockers"] == []
    draft = {"baseText": None, "settings": SETTINGS, "pipeline": []}
    assert editor.http.post(url("o/r", "/effective"), json=draft).json()["blockers"] == []


def test_timeout_bound_does_not_echo_the_value(editor):
    body = {**WRITE_BODY, "settings": {**SETTINGS, "timeoutSeconds": 3060}}
    response = editor.http.put(url("o/r", "/review"), json=body)
    assert response.status_code == 422
    assert "timeoutSeconds" in response.json()["detail"]
    assert "3000" in response.text
    assert "3060" not in response.text
