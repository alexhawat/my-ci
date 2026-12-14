"""The read and save routes of the agent editor API (spec §8, plan 0008 D2–D9).

Every request goes through the real dashboard app: the agent routes, the dashboard
routes they mirror, the add-on gates and both audit tables.  GitHub is faked by the
editor harness and Docker is never started.  Each test drives an operator-visible
answer, not a helper: the same JSON the tab loads, the 403/404/409 refusals, and the
rows a save leaves behind.
"""

import json

import pytest
from agent_editor_support import (
    AGENT,
    EDITOR,
    agent_audit_count,
    agent_editor_harness,
    agent_url,
    auth,
    editor_audit_rows,
    materialize,
    run_count,
    secret_rows,
    stored_config,
)
from editor_support import API_KEY, BASE_TEXT, PIPELINE, SETTINGS, TIP, url

from localci.editor_model import REVIEW_KEYS, review_revision

READ_BODY = {"baseText": BASE_TEXT, "settings": SETTINGS, "pipeline": PIPELINE}
SAVE_BODY = {"settings": SETTINGS, "pipeline": PIPELINE}
MIB = 1024 * 1024


@pytest.fixture
def harness(tmp_path, monkeypatch):
    with agent_editor_harness(tmp_path, monkeypatch) as env:
        yield env


def read_token(env):
    raw, meta = env.token(["read"], "reader")
    return raw, meta


def config_token(env):
    raw, meta = env.token(["write-config"], "writer")
    return raw, meta


def load(env, token: str, repo: str = "o/r"):
    return env.http.get(agent_url(repo), headers=auth(token))


def audit_rows(controller, token_id: str):
    return [
        (row["action"], row["path"], row["detail"])
        for row in controller.store.rows(
            "SELECT action,path,detail FROM agent_token_audit WHERE token_id=? ORDER BY id",
            (token_id,),
        )
    ]


# --------------------------------------------------------------------------- reads


def test_the_agent_index_is_the_dashboards(harness):
    raw, _ = read_token(harness)
    answer = harness.http.get(f"{AGENT}/editor", headers=auth(raw))
    assert answer.status_code == 200
    assert answer.json() == harness.http.get(f"{EDITOR}/").json()
    assert answer.json()["contract"] == 2


def test_the_agent_repository_list_is_the_dashboards(harness):
    raw, _ = read_token(harness)
    answer = harness.http.get(agent_url() + "/repos", headers=auth(raw))
    assert answer.status_code == 200
    assert answer.json() == harness.http.get(f"{EDITOR}/repos").json()


def test_the_agent_load_is_the_dashboards_load(harness):
    raw, _ = read_token(harness)
    answer = load(harness, raw)
    assert answer.status_code == 200
    assert answer.json() == harness.http.get(url("o/r")).json()
    body = answer.json()
    assert body["repo"] == "o/r"
    assert body["secretNames"] == [API_KEY]
    assert body["baseText"] == BASE_TEXT
    assert body["base"] == {"branch": "main", "commit": TIP, "present": True, "error": None}
    assert body["revision"] == review_revision(stored_config(harness.controller, "o/r"))


def test_the_agent_effective_is_the_dashboards_effective(harness):
    raw, _ = read_token(harness)
    loaded = load(harness, raw).json()
    agent = harness.http.post(
        agent_url("o/r", "/effective"),
        json={"baseText": BASE_TEXT, "settings": SETTINGS, "pipeline": PIPELINE},
        headers=auth(raw),
    )
    assert agent.status_code == 200
    dashboard = harness.http.post(
        url("o/r", "/effective"),
        json={"baseText": BASE_TEXT, "settings": SETTINGS, "pipeline": PIPELINE},
    )
    assert agent.json() == dashboard.json()
    body = agent.json()
    assert body["base"] == {
        "branch": loaded["base"]["branch"],
        "commit": loaded["base"]["commit"],
        "present": loaded["base"]["present"],
    }
    assert body["secretNames"] == [API_KEY]


@pytest.mark.parametrize(
    "scope",
    ["write-config", "write-runs"],
)
def test_every_read_route_needs_read(harness, scope):
    raw, meta = harness.token([scope], f"only-{scope}")
    cases = [
        ("GET", f"{AGENT}/editor", None),
        ("GET", agent_url() + "/repos", None),
        ("GET", agent_url("o/r"), None),
        ("POST", agent_url("o/r", "/effective"), READ_BODY),
    ]
    for method, path, body in cases:
        response = harness.http.request(method, path, json=body, headers=auth(raw))
        assert response.status_code == 403, (scope, method, path)
        assert response.json() == {"detail": "Scope 'read' required"}
    # The scope refusal is audited as the route's own action (D6).
    assert [(row[0], row[1]) for row in audit_rows(harness.controller, meta["id"])] == [
        ("read", f"{AGENT}/editor"),
        ("read", agent_url() + "/repos"),
        ("read", agent_url("o/r")),
        ("read", agent_url("o/r", "/effective")),
    ]


def test_an_unknown_repository_is_404_unknown_repo(harness):
    raw, _ = read_token(harness)
    for method, path, body in [
        ("GET", agent_url("o/missing"), None),
        ("POST", agent_url("o/missing", "/effective"), READ_BODY),
    ]:
        response = harness.http.request(method, path, json=body, headers=auth(raw))
        assert response.status_code == 404, path
        assert response.json() == {"detail": "Unknown repository", "code": "unknown-repo"}
    raw, _ = config_token(harness)
    save = harness.http.put(
        agent_url("o/missing", "/review"),
        json={"revision": "0" * 16, **SAVE_BODY},
        headers=auth(raw),
    )
    assert save.status_code == 404
    assert save.json()["code"] == "unknown-repo"
    assert editor_audit_rows(harness.controller) == []


def test_the_mergecraft_add_on_gates_every_editor_route(tmp_path, monkeypatch):
    with agent_editor_harness(tmp_path, monkeypatch, mergecraft=False) as env:
        raw, _ = env.token(["read", "write-config", "write-runs"], "all")
        seed = env.http.get(f"{EDITOR}/does-not-exist")
        assert seed.status_code == 404
        cases = [
            ("GET", f"{AGENT}/editor", None),
            ("GET", agent_url() + "/repos", None),
            ("GET", agent_url("o/r"), None),
            ("POST", agent_url("o/r", "/effective"), READ_BODY),
            ("PUT", agent_url("o/r", "/review"), {"revision": "0" * 16, **SAVE_BODY}),
        ]
        for method, path, body in cases:
            response = env.http.request(method, path, json=body, headers=auth(raw))
            assert response.status_code == 404, path
            assert response.json() == seed.json() == {"detail": "Not Found"}


def test_the_agent_access_add_on_gates_every_editor_route(tmp_path, monkeypatch):
    with agent_editor_harness(tmp_path, monkeypatch, agent_access=False) as env:
        raw, _ = env.token(["read", "write-config", "write-runs"], "all")
        cases = [
            ("GET", f"{AGENT}/editor", None),
            ("GET", agent_url() + "/repos", None),
            ("GET", agent_url("o/r"), None),
            ("POST", agent_url("o/r", "/effective"), READ_BODY),
            ("PUT", agent_url("o/r", "/review"), {"revision": "0" * 16, **SAVE_BODY}),
        ]
        for method, path, body in cases:
            response = env.http.request(method, path, json=body, headers=auth(raw))
            assert response.status_code == 404, path
            assert response.json() == {"detail": "Agent access is disabled"}


def test_effective_before_a_load_is_409_not_loaded(harness):
    raw, _ = read_token(harness)
    response = harness.http.post(
        agent_url("o/r", "/effective"),
        json={"baseText": None, "settings": SETTINGS, "pipeline": PIPELINE},
        headers=auth(raw),
    )
    assert response.status_code == 409
    assert response.json() == {
        "detail": "Load the repository before previewing a review",
        "code": "not-loaded",
    }


def test_effective_after_a_load_writes_nothing_and_names_a_missing_credential(harness):
    raw, _ = read_token(harness)
    load(harness, raw)
    controller = harness.controller
    before = {
        "secrets": secret_rows(controller),
        "runs": run_count(controller),
        "editor_audit": editor_audit_rows(controller),
        "config": stored_config(controller, "o/r"),
        "load": controller.store.editor_load("o/r"),
    }
    github = (harness.github.branch_tip.await_count, harness.github.content.await_count)
    pipeline = [[{"label": "Draft", "model": "openai/gpt-5", "credential": "TEAM_B_API_KEY"}]]
    response = harness.http.post(
        agent_url("o/r", "/effective"),
        json={"baseText": BASE_TEXT, "settings": SETTINGS, "pipeline": pipeline},
        headers=auth(raw),
    )
    assert response.status_code == 200
    blockers = response.json()["blockers"]
    assert [blocker["code"] for blocker in blockers] == ["missing-credential"]
    assert "TEAM_B_API_KEY" in blockers[0]["message"]
    assert before == {
        "secrets": secret_rows(controller),
        "runs": run_count(controller),
        "editor_audit": editor_audit_rows(controller),
        "config": stored_config(controller, "o/r"),
        "load": controller.store.editor_load("o/r"),
    }
    assert github == (harness.github.branch_tip.await_count, harness.github.content.await_count)


def test_an_effective_body_over_one_mib_is_refused(harness):
    raw, _ = read_token(harness)
    load(harness, raw)
    before = stored_config(harness.controller, "o/r")
    response = harness.http.post(
        agent_url("o/r", "/effective"),
        json={"baseText": "x" * (MIB + 1), "settings": SETTINGS, "pipeline": PIPELINE},
        headers=auth(raw),
    )
    assert response.status_code == 413
    assert response.json()["code"] == "too-large"
    assert stored_config(harness.controller, "o/r") == before
    assert editor_audit_rows(harness.controller) == []


def test_a_review_body_over_one_mib_is_refused(harness):
    raw, meta = config_token(harness)
    before = stored_config(harness.controller, "o/r")
    response = harness.http.put(
        agent_url("o/r", "/review"),
        json={"revision": review_revision(before), **SAVE_BODY, "padding": "x" * (MIB + 1)},
        headers=auth(raw),
    )
    assert response.status_code == 413
    assert response.json()["code"] == "too-large"
    assert stored_config(harness.controller, "o/r") == before
    assert editor_audit_rows(harness.controller) == []
    # The ordinary agent audit row was written before the refusal (D6).
    assert audit_rows(harness.controller, meta["id"]) == [
        ("write", agent_url("o/r", "/review"), "review pipeline")
    ]


def test_each_read_call_writes_one_agent_audit_row(harness):
    raw, meta = read_token(harness)
    assert load(harness, raw).status_code == 200
    assert (
        harness.http.post(
            agent_url("o/r", "/effective"),
            json={"baseText": None, "settings": SETTINGS, "pipeline": []},
            headers=auth(raw),
        ).status_code
        == 200
    )
    assert harness.http.get(agent_url() + "/repos", headers=auth(raw)).status_code == 200
    assert harness.http.get(f"{AGENT}/editor", headers=auth(raw)).status_code == 200
    assert audit_rows(harness.controller, meta["id"]) == [
        ("read", agent_url("o/r"), ""),
        ("read", agent_url("o/r", "/effective"), ""),
        ("read", agent_url() + "/repos", ""),
        ("read", f"{AGENT}/editor", ""),
    ]


# ----------------------------------------------------------------------------- save


def test_the_save_done_when_stores_the_review_keys_answers_a_revision_and_audits(harness):
    controller = harness.controller
    before = materialize(controller, "o/r")
    raw, meta = config_token(harness)
    revision = review_revision(before)
    response = harness.http.put(
        agent_url("o/r", "/review"),
        json={"revision": revision, **SAVE_BODY},
        headers=auth(raw),
    )
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"revision"}
    assert response.json()["revision"] != revision
    assert response.json()["revision"] == review_revision(stored_config(controller, "o/r"))

    after = stored_config(controller, "o/r")
    assert after["review_pipeline"] == PIPELINE
    assert {key: after[key] for key in REVIEW_KEYS} == {
        "review": SETTINGS["review"],
        "review_failure_threshold": SETTINGS["failureThreshold"],
        "ci_requires_review": SETTINGS["ciRequiresReview"],
        "review_timeout": SETTINGS["timeoutSeconds"],
        "review_token_ceiling": SETTINGS["tokenCeiling"],
        "publish_workflow_review": SETTINGS["publishWorkflowReview"],
        "run_bot_prs": SETTINGS["runBotPrs"],
        "review_pipeline": PIPELINE,
    }
    outside = {key: value for key, value in after.items() if key not in REVIEW_KEYS}
    assert outside == {key: value for key, value in before.items() if key not in REVIEW_KEYS}

    rows = editor_audit_rows(controller)
    assert [(row[2], row[4]) for row in rows] == [("save-review", "ok")]
    assert rows[0][0] == f"agent:{meta['id']}"
    changed = json.loads(rows[0][3])
    assert changed == ["review_pipeline", "reviewer"]
    assert audit_rows(controller, meta["id"]) == [("write", agent_url("o/r", "/review"), "review pipeline")]


def test_a_settings_only_save_changes_only_that_key(harness):
    controller = harness.controller
    materialize(controller, "o/r")
    raw, _ = config_token(harness)
    revision = review_revision(stored_config(controller, "o/r"))
    response = harness.http.put(
        agent_url("o/r", "/review"),
        json={
            "revision": revision,
            "settings": {**SETTINGS, "failureThreshold": "trivial"},
            "pipeline": [],
        },
        headers=auth(raw),
    )
    assert response.status_code == 200
    assert json.loads(editor_audit_rows(controller)[0][3]) == ["review_failure_threshold"]
    assert stored_config(controller, "o/r")["review_pipeline"] == []


def test_a_stale_agent_save_is_409_and_audited(harness):
    controller = harness.controller
    materialize(controller, "o/r")
    raw, meta = config_token(harness)
    revision = review_revision(stored_config(controller, "o/r"))
    body = {"revision": revision, **SAVE_BODY}
    assert harness.http.put(agent_url("o/r", "/review"), json=body, headers=auth(raw)).status_code == 200
    current = review_revision(stored_config(controller, "o/r"))
    stored = stored_config(controller, "o/r")
    response = harness.http.put(agent_url("o/r", "/review"), json=body, headers=auth(raw))
    assert response.status_code == 409
    assert response.json() == {
        "detail": "The review settings changed since they were loaded",
        "code": "stale",
        "revision": current,
    }
    assert stored_config(controller, "o/r") == stored
    assert [(row[2], row[4]) for row in editor_audit_rows(controller)] == [
        ("save-review", "ok"),
        ("save-review", "refused:stale"),
    ]
    assert audit_rows(controller, meta["id"]) == [
        ("write", agent_url("o/r", "/review"), "review pipeline"),
        ("write", agent_url("o/r", "/review"), "review pipeline"),
    ]


def test_a_validation_refusal_is_422_invalid_and_audited_without_a_label(harness):
    controller = harness.controller
    materialize(controller, "o/r")
    raw, _ = config_token(harness)
    revision = review_revision(stored_config(controller, "o/r"))
    # A stored value RepoConfig refuses, which the review save must not paper over.
    config = stored_config(controller, "o/r")
    config["timeout"] = 1
    controller.store.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps(config), "o/r"))
    label = "Top secret reviewer label"
    response = harness.http.put(
        agent_url("o/r", "/review"),
        json={
            "revision": revision,
            "settings": SETTINGS,
            "pipeline": [[{"label": label, "model": "openai/gpt-5", "credential": API_KEY}]],
        },
        headers=auth(raw),
    )
    assert response.status_code == 422
    assert response.json()["code"] == "invalid"
    rows = editor_audit_rows(controller)
    assert [(row[2], row[4]) for row in rows] == [("save-review", "refused:invalid")]
    assert json.loads(rows[0][3]) == ["review_pipeline", "reviewer"]
    assert label not in json.dumps(rows)
    assert stored_config(controller, "o/r") == config


def test_a_pipeline_the_contract_refuses_stores_nothing(harness):
    controller = harness.controller
    before = materialize(controller, "o/r")
    raw, meta = config_token(harness)
    duplicate = [
        [
            {"label": "One", "model": "openai/gpt-5", "credential": API_KEY},
            {"label": "Two", "model": "openai/gpt-5", "credential": API_KEY},
        ]
    ]
    response = harness.http.put(
        agent_url("o/r", "/review"),
        json={"revision": review_revision(before), "settings": SETTINGS, "pipeline": duplicate},
        headers=auth(raw),
    )
    assert response.status_code == 422
    assert response.json()["code"] == "invalid"
    assert "Choose a different model or API key" in response.json()["detail"]
    assert stored_config(controller, "o/r") == before
    assert editor_audit_rows(controller) == []
    assert audit_rows(controller, meta["id"]) == [("write", agent_url("o/r", "/review"), "review pipeline")]


@pytest.mark.parametrize("repo", ["o/watch", "o/off"])
def test_a_repository_that_is_not_run_is_read_only(harness, repo):
    controller = harness.controller
    before = stored_config(controller, repo)
    raw, meta = config_token(harness)
    response = harness.http.put(
        agent_url(repo, "/review"),
        json={"revision": "0" * 16, **SAVE_BODY},
        headers=auth(raw),
    )
    assert response.status_code == 409
    assert response.json() == {
        "detail": "Only a repository my-ci runs can change its review settings",
        "code": "read-only",
    }
    assert stored_config(controller, repo) == before
    assert [(row[2], row[4]) for row in editor_audit_rows(controller)] == [
        ("save-review", "refused:read-only")
    ]
    assert audit_rows(controller, meta["id"]) == [("write", agent_url(repo, "/review"), "review pipeline")]


def test_a_persist_refusal_passes_through_with_its_status_and_text(harness):
    controller = harness.controller
    before = materialize(controller, "o/r")
    raw, _ = config_token(harness)
    pipeline = [[{"label": "New", "model": "openai/gpt-5", "credential": "TEAM_B_API_KEY"}]]
    response = harness.http.put(
        agent_url("o/r", "/review"),
        json={"revision": review_revision(before), "settings": SETTINGS, "pipeline": pipeline},
        headers=auth(raw),
    )
    assert response.status_code == 400
    assert response.json() == {
        "detail": "Enter a private value for TEAM_B_API_KEY",
        "code": "refused",
    }
    assert stored_config(controller, "o/r") == before
    assert [(row[2], row[4]) for row in editor_audit_rows(controller)] == [("save-review", "refused:refused")]


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param({"review_key_updates": {"OPENAI_API_KEY": "value"}}, id="review-key-updates"),
        pytest.param({"enabled": True}, id="enabled"),
        pytest.param({"workflows": []}, id="workflows"),
        pytest.param({"auto_merge": {"enabled": True}}, id="auto-merge"),
    ],
)
def test_extra_body_keys_are_refused_and_store_nothing(harness, extra):
    controller = harness.controller
    before = materialize(controller, "o/r")
    raw, _ = config_token(harness)
    response = harness.http.put(
        agent_url("o/r", "/review"),
        json={"revision": review_revision(before), **SAVE_BODY, **extra},
        headers=auth(raw),
    )
    assert response.status_code == 422
    assert response.json()["code"] == "invalid"
    assert stored_config(controller, "o/r") == before
    assert editor_audit_rows(controller) == []


def test_keys_outside_the_review_set_are_byte_equal_after_a_save(harness):
    controller = harness.controller
    materialize(controller, "o/r")
    config = stored_config(controller, "o/r")
    config["auto_merge"] = {
        "enabled": True,
        "label": "automerge",
        "path_prefix": "execution_files/",
        "method": "squash",
        "delete_branch": False,
    }
    config["lanes"] = [
        {
            "id": "deps",
            "enabled": True,
            "staging_branch": "dep_test",
            "match": [{"authors": ["dependabot[bot]"]}],
        }
    ]
    from localci.app import RepoConfig

    config = RepoConfig(**config).model_dump()
    controller.store.execute("UPDATE repos SET config=? WHERE name=?", (json.dumps(config), "o/r"))
    raw, _ = config_token(harness)
    response = harness.http.put(
        agent_url("o/r", "/review"),
        json={"revision": review_revision(config), **SAVE_BODY},
        headers=auth(raw),
    )
    assert response.status_code == 200
    after = stored_config(controller, "o/r")
    for key in ("enabled", "workflows", "lanes", "auto_merge"):
        assert json.dumps(after[key], sort_keys=True) == json.dumps(config[key], sort_keys=True), key


@pytest.mark.parametrize("scope", ["read", "write-runs"])
def test_a_scope_denial_writes_only_the_agent_audit(harness, scope):
    controller = harness.controller
    materialize(controller, "o/r")
    raw, meta = harness.token([scope], f"only-{scope}")
    response = harness.http.put(
        agent_url("o/r", "/review"),
        json={"revision": review_revision(stored_config(controller, "o/r")), **SAVE_BODY},
        headers=auth(raw),
    )
    assert response.status_code == 403
    assert response.json() == {"detail": "Scope 'write-config' required"}
    assert editor_audit_rows(controller) == []
    assert audit_rows(controller, meta["id"]) == [("write", agent_url("o/r", "/review"), "review pipeline")]


def test_a_malformed_body_does_not_reveal_an_absent_editor_route(tmp_path, monkeypatch):
    """Off means absent before FastAPI parses a body (WV finding, D3)."""
    with agent_editor_harness(tmp_path, monkeypatch, mergecraft=False) as env:
        raw, _ = env.token(["read", "write-config"], "all")
        headers = {**auth(raw), "Content-Type": "application/json"}
        for method, path, content in (
            ("PUT", agent_url("o/r", "/review"), b'{"revision":'),
            ("POST", agent_url("o/r", "/effective"), b"not json"),
        ):
            response = env.http.request(method, path, content=content, headers=headers)
            assert response.status_code == 404, path
            assert response.json() == {"detail": "Not Found"}, path
        wrong_method = env.http.post(f"{AGENT}/editor", headers=auth(raw))
        assert wrong_method.status_code == 404
        assert wrong_method.json() == {"detail": "Not Found"}


def test_an_unknown_repository_is_404_before_the_body_is_parsed(harness):
    """The dashboard resolves the address first; the agent routes match that order."""
    read, _ = read_token(harness)
    response = harness.http.post(
        agent_url("o/missing", "/effective"),
        json={"settings": "not-a-settings-object"},
        headers=auth(read),
    )
    assert response.status_code == 404
    assert response.json()["code"] == "unknown-repo"
    write, _ = config_token(harness)
    response = harness.http.put(
        agent_url("o/missing", "/review"),
        json={"revision": "0" * 16, "settings": SETTINGS, "pipeline": "not-a-pipeline"},
        headers=auth(write),
    )
    assert response.status_code == 404
    assert response.json()["code"] == "unknown-repo"


def test_the_shared_gate_hides_the_dashboard_editor_too(tmp_path, monkeypatch):
    """The same middleware gates the dashboard prefix: off means absent there as well."""
    with agent_editor_harness(tmp_path, monkeypatch, mergecraft=False) as env:
        headers = {"Content-Type": "application/json"}
        malformed = env.http.put(f"{EDITOR}/repos/o/r/review", content=b'{"revision":', headers=headers)
        assert malformed.status_code == 404
        assert malformed.json() == {"detail": "Not Found"}
        wrong_method = env.http.patch(f"{EDITOR}/repos/o/r")
        assert wrong_method.status_code == 404
        assert wrong_method.json() == {"detail": "Not Found"}


def test_mergecraft_off_leaves_the_other_agent_routes_alone(tmp_path, monkeypatch):
    with agent_editor_harness(tmp_path, monkeypatch, mergecraft=False) as env:
        raw, _ = env.token(["read"], "reader")
        response = env.http.get(f"{AGENT}/repos", headers=auth(raw))
        assert response.status_code == 200
        assert {repo["name"] for repo in response.json()} == {"o/off", "o/other", "o/r", "o/watch"}


def test_an_absent_editor_surface_writes_no_audit(tmp_path, monkeypatch):
    with agent_editor_harness(tmp_path, monkeypatch, mergecraft=False) as env:
        raw, _ = env.token(["read", "write-config"], "all")
        before = agent_audit_count(env.controller)
        assert env.http.get(f"{AGENT}/editor", headers=auth(raw)).status_code == 404
        assert agent_audit_count(env.controller) == before


def test_agent_access_off_wins_when_both_addons_are_off(tmp_path, monkeypatch):
    with agent_editor_harness(tmp_path, monkeypatch, mergecraft=False, agent_access=False) as env:
        raw, _ = env.token(["read"], "reader")
        response = env.http.get(f"{AGENT}/editor", headers=auth(raw))
        assert response.status_code == 404
        assert response.json() == {"detail": "Agent access is disabled"}


def test_the_dashboard_gate_keeps_the_access_answers_when_signed_out(tmp_path, monkeypatch):
    """Off is answered by the access guard, so headers and refusals match an unknown path."""
    with agent_editor_harness(tmp_path, monkeypatch, mergecraft=False, identity_header=False) as env:
        editor = env.http.get(f"{EDITOR}/repos/o/r")
        unknown = env.http.get(f"{EDITOR}/does-not-exist")
        assert editor.status_code == unknown.status_code == 403
        assert editor.json() == unknown.json()
        for header in (
            "cache-control",
            "content-security-policy",
            "x-content-type-options",
            "referrer-policy",
        ):
            assert editor.headers.get(header) == unknown.headers.get(header)
