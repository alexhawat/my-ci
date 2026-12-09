"""The routes and values an agent token must never reach (spec §8, plan 0008 D7/D8).

Each forbidden address is called with every scope set the token vocabulary has, and
the test proves the refusal changed nothing: no secret row, no run, no editor audit,
no stored review setting, no GitHub request.  A bearer token on the dashboard's own
routes gets exactly the answer that request gets without it, and a planted secret in
both secret scopes and the GitHub App key never appears in an editor answer or in
either audit table.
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
from editor_support import API_KEY, BASE_TEXT, PIPELINE, SETTINGS, url

SCOPES = [
    pytest.param(["read"], id="read"),
    pytest.param(["write-config"], id="write-config"),
    pytest.param(["write-runs"], id="write-runs"),
    pytest.param(["read", "write-config", "write-runs"], id="all"),
]

# Every address of spec §8's forbidden list, in both shapes an implementation might
# accidentally mount: the agent prefix itself and the agent mirror of the editor API.
FORBIDDEN = [
    pytest.param("PUT", f"{AGENT}/repos/o/r/secrets", {"name": API_KEY, "value": "x"}, id="secrets-put"),
    pytest.param("DELETE", f"{AGENT}/repos/o/r/secrets/review/{API_KEY}", None, id="secrets-delete"),
    pytest.param(
        "PUT", agent_url("o/r", "/secrets"), {"name": API_KEY, "value": "x"}, id="editor-secrets-put"
    ),
    pytest.param(
        "DELETE",
        agent_url("o/r", f"/secrets/review/{API_KEY}"),
        None,
        id="editor-secrets-delete",
    ),
    pytest.param("POST", agent_url("o/r", "/key-audit"), {"name": API_KEY}, id="key-audit"),
    pytest.param(
        "POST",
        agent_url("o/r", "/base-pull"),
        {"baseCommit": "c" * 40, "configText": "", "summary": [], "dryRun": True},
        id="base-pull",
    ),
    pytest.param("POST", agent_url("o/r", "/try"), {"pull": 1}, id="try"),
    pytest.param("POST", agent_url("o/r", "/preview"), {"pull": 1}, id="preview"),
    pytest.param("POST", agent_url("o/r", "/compute/plan"), {}, id="compute-repo"),
    pytest.param("POST", f"{AGENT}/editor/compute/plan", {}, id="compute-editor"),
    pytest.param("POST", f"{AGENT}/compute/plan", {}, id="compute-agent"),
    pytest.param("GET", f"{AGENT}/static/app.js", None, id="static-agent"),
    pytest.param("GET", agent_url() + "/static/editor-shell.mjs", None, id="static-editor"),
]

PR = {
    "number": 1,
    "title": "Fixture",
    "state": "open",
    "draft": False,
    "head": {"sha": "a" * 40, "ref": "feature", "repo": {"full_name": "o/r"}},
    "base": {"sha": "b" * 40, "repo": {"full_name": "o/r"}},
    "user": {"login": "o"},
}


@pytest.fixture
def harness(tmp_path, monkeypatch):
    with agent_editor_harness(tmp_path, monkeypatch) as env:
        env.controller.store.enqueue("o/r", PR, {"workflows": []})
        yield env


def snapshot(env) -> dict:
    controller = env.controller
    return {
        "secrets": secret_rows(controller),
        "runs": run_count(controller),
        "editor_audit": editor_audit_rows(controller),
        "agent_audit": agent_audit_count(controller),
        "config": stored_config(controller, "o/r"),
        "github": (env.github.branch_tip.await_count, env.github.content.await_count),
    }


@pytest.mark.parametrize("scopes", SCOPES)
@pytest.mark.parametrize("method,path,body", FORBIDDEN)
def test_a_forbidden_route_is_absent_and_changes_nothing(harness, scopes, method, path, body):
    raw, _ = harness.token(scopes, "probe")
    before = snapshot(harness)
    response = harness.http.request(method, path, json=body, headers=auth(raw))
    assert response.status_code in (404, 405), (method, path, response.text)
    assert snapshot(harness) == before, (method, path)


def test_a_bearer_token_changes_nothing_on_dashboard_routes(harness):
    raw, _ = harness.token(["read", "write-config", "write-runs"], "all")
    cases = [
        ("GET", f"{EDITOR}/", None),
        ("GET", f"{EDITOR}/repos", None),
        ("GET", url("o/r"), None),
        (
            "PUT",
            "/api/repos/o/r/secrets",
            {"name": "CI_TOKEN", "value": "synthetic-ci-value", "scope": "ci"},
        ),
        ("DELETE", "/api/repos/o/r/secrets/ci/NOT_THERE", None),
        ("GET", "/mergecraft/static/editor-shell.mjs", None),
    ]
    for method, path, body in cases:
        without = harness.http.request(method, path, json=body)
        with_bearer = harness.http.request(method, path, json=body, headers=auth(raw))
        assert (with_bearer.status_code, with_bearer.text) == (
            without.status_code,
            without.text,
        ), (method, path)


def test_no_stored_secret_value_reaches_an_answer_or_an_audit(harness):
    controller = harness.controller
    materialize(controller, "o/r")
    values = {
        "review": "planted-review-secret-value",
        "ci": "planted-ci-secret-value",
        "app": "planted-github-app-key-value",
    }
    for scope, value in (
        ("review:TEAM_B_API_KEY", values["review"]),
        ("ci:CI_TOKEN", values["ci"]),
        ("app:private_key", values["app"]),
    ):
        repo = "__github_app__" if scope.startswith("app:") else "o/r"
        controller.store.execute(
            "INSERT INTO secrets VALUES(?,?,?)",
            (repo, scope, controller.cipher.encrypt(value.encode()).decode()),
        )
    planted = list(values.values()) + [row[2] for row in secret_rows(controller)]

    raw, _ = harness.token(["read", "write-config", "write-runs"], "all")
    answers = [
        harness.http.get(f"{AGENT}/editor", headers=auth(raw)),
        harness.http.get(agent_url() + "/repos", headers=auth(raw)),
        harness.http.get(agent_url("o/r"), headers=auth(raw)),
    ]
    loaded = json.loads(answers[-1].text)
    answers.append(
        harness.http.post(
            agent_url("o/r", "/effective"),
            json={"baseText": BASE_TEXT, "settings": SETTINGS, "pipeline": PIPELINE},
            headers=auth(raw),
        )
    )
    answers.append(
        harness.http.put(
            agent_url("o/r", "/review"),
            json={"revision": loaded["revision"], "settings": SETTINGS, "pipeline": PIPELINE},
            headers=auth(raw),
        )
    )
    assert [answer.status_code for answer in answers] == [200, 200, 200, 200, 200]

    audits = [
        row
        for row in controller.store.rows(
            "SELECT actor,repo,action,changed,result FROM editor_audit ORDER BY id"
        )
    ] + [
        row
        for row in controller.store.rows(
            "SELECT token_id,action,path,detail FROM agent_token_audit ORDER BY id"
        )
    ]
    blob = "\n".join(answer.text for answer in answers) + json.dumps(audits)
    for value in planted:
        assert value not in blob
    assert "ciphertext" not in blob.casefold()
    assert "private_key" not in blob
