"""The two halves of the editor contract, kept in step (spec §3, D15).

``contract.json`` is the number my-ci's ``EDITOR_CONTRACT`` must equal and
``my-ci/<route>.json`` is the recorded answer of every route of this plan for one
synthetic repository.  The test rebuilds those answers through the real API, so a
field that changes without the fixture changing is a failure.
"""

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agent_editor_support import AGENT, agent_editor_harness, agent_url, auth
from editor_base_pull_support import base_pull_harness
from editor_base_pull_support import body as base_pull_body
from editor_support import (
    API,
    API_KEY,
    BASE_TEXT,
    PIPELINE,
    SETTINGS,
    editor_harness,
    url,
)

CONTRACT = Path(__file__).parent / "fixtures" / "editor-contract"
ROUTES = (
    "base-pull",
    "base-pull-dry-run",
    "effective",
    "index",
    "key-audit",
    "preview",
    "repo",
    "repos",
    "review",
    "try",
)
BASE_ROUTES = tuple(name for name in ROUTES if name not in {"preview", "try"})
PREVIEW_PR = {
    "number": 7,
    "title": "Add the reviewer panel",
    "state": "open",
    "draft": False,
    "user": {"login": "octocat", "type": "User"},
    "labels": [{"name": "review"}],
    "head": {"sha": "a" * 40, "ref": "feature", "repo": {"full_name": "o/r"}},
    "base": {"sha": "b" * 40, "ref": "main", "repo": {"full_name": "o/r"}},
    "created_at": "2026-12-01T10:00:00Z",
    "updated_at": "2026-12-02T10:00:00Z",
}
PREVIEW_BODY = {"pull": 7, "baseText": BASE_TEXT, "settings": SETTINGS, "pipeline": PIPELINE}
TRY_RUN_ID = "0123456789abcdef0123456789abcdef"
AGENT_DIR = CONTRACT / "agent"
AGENT_ROUTES = ("decisions", "editor", "effective", "repo", "repos", "review")
# The dashboard recording each agent success body must equal (D11).
AGENT_SUCCESS = {
    "editor": "index",
    "effective": "effective",
    "repo": "repo",
    "repos": "repos",
    "review": "review",
}
AGENT_SCENARIOS = {
    "decisions": ("success", "forbidden", "addon-off"),
    "editor": ("success", "forbidden", "addon-off"),
    "repos": ("success", "forbidden", "addon-off"),
    "repo": ("success", "forbidden", "unknown", "addon-off"),
    "effective": ("success", "forbidden", "not-loaded", "unknown", "addon-off"),
    "review": ("success", "forbidden", "stale", "read-only", "unknown", "addon-off"),
}
EFFECTIVE_BODY = {"baseText": BASE_TEXT, "settings": SETTINGS, "pipeline": PIPELINE}
SAVE_BODY = {"settings": SETTINGS, "pipeline": PIPELINE}
CREDENTIAL_SHAPES = (
    r"gh[pousr]_[A-Za-z0-9_]{20,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"sk-[A-Za-z0-9_-]{20,}",
    r"AKIA[0-9A-Z]{16}",
    r"AIza[0-9A-Za-z_-]{30,}",
    r"xox[baprs]-[A-Za-z0-9-]{10,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"synthetic-review-key",
)


def recorded(name: str) -> dict:
    return json.loads((CONTRACT / "my-ci" / f"{name}.json").read_text())


def test_the_contract_number_is_the_recorded_one():
    from localci.editor_api import EDITOR_CONTRACT

    assert EDITOR_CONTRACT == 2
    assert json.loads((CONTRACT / "contract.json").read_text()) == {"contract": EDITOR_CONTRACT}


def test_every_route_of_this_plan_has_a_recorded_answer():
    assert sorted(path.stem for path in (CONTRACT / "my-ci").glob("*.json")) == list(ROUTES)


def test_the_mergecraft_answers_name_contract_two():
    directory = CONTRACT / "mergecraft"
    assert json.loads((directory / "contract.json").read_text()) == {"contract": 2}
    meta = json.loads((directory / "compute" / "meta.answer.json").read_text())
    assert meta["status"] == 200
    assert meta["body"]["contract"] == 2
    # mergeCraft records canonical JSON: indent=2, sorted keys, one trailing newline.
    for path in sorted((directory / "compute").glob("*.json")):
        assert path.read_text().endswith("\n"), path.name
        assert json.loads(path.read_text()) is not None


def test_no_fixture_holds_a_value_that_looks_like_a_credential():
    failures = [
        f"{path.name}: {pattern}"
        for path in sorted(CONTRACT.rglob("*"))
        if path.is_file()
        for pattern in CREDENTIAL_SHAPES
        if re.search(pattern, path.read_text())
    ]
    assert not failures, "Credential-shaped fixture values:\n" + "\n".join(failures)


def test_the_recorded_index_answer_equals_the_live_answer(tmp_path, monkeypatch):
    with editor_harness(tmp_path, monkeypatch) as harness:
        answer = harness.http.get(f"{API}/").json()
    assert answer == recorded("index")


def test_the_recorded_answers_equal_the_live_answers(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        http = harness.http
        answers = {}
        answers["repos"] = http.get(f"{API}/repos").json()
        loaded = http.get(url("o/r")).json()
        answers["repo"] = loaded
        answers["effective"] = http.post(
            url("o/r", "/effective"), json={"baseText": BASE_TEXT, "settings": SETTINGS, "pipeline": PIPELINE}
        ).json()
        answers["review"] = http.put(
            url("o/r", "/review"),
            json={"revision": loaded["revision"], "settings": SETTINGS, "pipeline": PIPELINE},
        ).json()
        answers["key-audit"] = http.post(url("o/r", "/key-audit"), json={"name": API_KEY}).json()
        answers["base-pull-dry-run"] = http.post(
            url("o/r", "/base-pull"), json=base_pull_body(dryRun=True)
        ).json()
        answers["base-pull"] = http.post(url("o/r", "/base-pull"), json=base_pull_body()).json()

    for name in BASE_ROUTES:
        if name == "index":
            continue
        assert answers[name] == recorded(name), f"my-ci/{name}.json no longer matches the API"


def test_the_preview_recording_equals_the_live_answer(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.controller.store.replace_prs("o/r", [PREVIEW_PR])
        response = harness.http.post(url("o/r", "/preview"), json=PREVIEW_BODY)
        assert response.status_code == 200, response.text
        answer = response.json()
        assert harness.github.requests == []
    assert answer == recorded("preview")


def test_the_try_recording_equals_the_live_answer(tmp_path, monkeypatch):
    from localci import store as store_module

    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.controller.store.execute("UPDATE repos SET enabled=1 WHERE name='o/r'")
        harness.controller.store.replace_prs("o/r", [PREVIEW_PR])
        config = json.loads(harness.controller.store.repo("o/r")["config"])
        old_id = harness.controller.store.enqueue("o/r", PREVIEW_PR, config)
        assert old_id
        harness.controller.store.finish(old_id, "failure", "fixture")
        harness.github.request = AsyncMock(return_value=PREVIEW_PR)
        harness.github.resolve_bases = AsyncMock(side_effect=lambda repo, prs: prs)
        monkeypatch.setattr(store_module.uuid, "uuid4", lambda: SimpleNamespace(hex=TRY_RUN_ID))
        response = harness.http.post(url("o/r", "/try"), json={"pull": 7})
        assert response.status_code == 200, response.text
        answer = response.json()
    assert answer == recorded("try")


def test_the_recorded_save_answers_a_new_revision(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        loaded = harness.http.get(url("o/r")).json()
        saved = harness.http.put(
            url("o/r", "/review"),
            json={"revision": loaded["revision"], "settings": SETTINGS, "pipeline": PIPELINE},
        ).json()
    assert saved["revision"] != recorded("repo")["revision"]
    assert saved == recorded("review")


# --------------------------------------------------------------------- agent recordings


def _request(method: str, path: str, body=None) -> dict:
    request = {"method": method, "path": path}
    if body is not None:
        request["body"] = body
    return request


def _case(response, request: dict) -> dict:
    return {"request": request, "status": response.status_code, "body": response.json()}


def _call(http, request: dict, token: str):
    kwargs = {"headers": auth(token)}
    if "body" in request:
        kwargs["json"] = request["body"]
    return http.request(request["method"], request["path"], **kwargs)


def _all_scope_token(env):
    raw, _meta = env.token(["read", "write-config", "write-runs"], "recording")
    return raw


def agent_recordings(route: str, root, monkeypatch) -> dict:
    """One route's recorded agent answers, from the synthetic installation (D11)."""
    cases: dict = {}
    with agent_editor_harness(root / "main", monkeypatch) as env:
        read, _ = env.token(["read"], "reader")
        write, _ = env.token(["write-config"], "writer")
        runner, _ = env.token(["write-runs"], "runner")
        if route == "decisions":
            request = _request("GET", f"{AGENT}/editor/decisions")
            cases["success"] = _case(_call(env.http, request, read), request)
            cases["forbidden"] = _case(_call(env.http, request, runner), request)
        elif route == "editor":
            request = _request("GET", f"{AGENT}/editor")
            cases["success"] = _case(_call(env.http, request, read), request)
            cases["forbidden"] = _case(_call(env.http, request, runner), request)
        elif route == "repos":
            request = _request("GET", agent_url() + "/repos")
            cases["success"] = _case(_call(env.http, request, read), request)
            cases["forbidden"] = _case(_call(env.http, request, runner), request)
        elif route == "repo":
            request = _request("GET", agent_url("o/r"))
            cases["success"] = _case(_call(env.http, request, read), request)
            cases["forbidden"] = _case(_call(env.http, request, runner), request)
            unknown = _request("GET", agent_url("o/missing"))
            cases["unknown"] = _case(_call(env.http, unknown, read), unknown)
        elif route == "effective":
            loaded = env.http.get(agent_url("o/r"), headers=auth(read))
            assert loaded.status_code == 200
            request = _request("POST", agent_url("o/r", "/effective"), EFFECTIVE_BODY)
            cases["success"] = _case(_call(env.http, request, read), request)
            cases["forbidden"] = _case(_call(env.http, request, runner), request)
            unknown = _request("POST", agent_url("o/missing", "/effective"), EFFECTIVE_BODY)
            cases["unknown"] = _case(_call(env.http, unknown, read), unknown)
        elif route == "review":
            loaded = env.http.get(agent_url("o/r"), headers=auth(read))
            assert loaded.status_code == 200
            body = {"revision": loaded.json()["revision"], **SAVE_BODY}
            request = _request("PUT", agent_url("o/r", "/review"), body)
            cases["success"] = _case(_call(env.http, request, write), request)
            cases["stale"] = _case(_call(env.http, request, write), request)
            cases["forbidden"] = _case(_call(env.http, request, read), request)
            watched = _request("PUT", agent_url("o/watch", "/review"), {"revision": "0" * 16, **SAVE_BODY})
            cases["read-only"] = _case(_call(env.http, watched, write), watched)
            unknown = _request("PUT", agent_url("o/missing", "/review"), {"revision": "0" * 16, **SAVE_BODY})
            cases["unknown"] = _case(_call(env.http, unknown, write), unknown)
        else:  # pragma: no cover - guarded by the route table
            raise AssertionError(route)

    if route == "effective":
        with agent_editor_harness(root / "not-loaded", monkeypatch) as env:
            read, _ = env.token(["read"], "reader")
            request = _request("POST", agent_url("o/r", "/effective"), {"baseText": None, **SAVE_BODY})
            cases["not-loaded"] = _case(_call(env.http, request, read), request)

    with agent_editor_harness(root / "off", monkeypatch, mergecraft=False) as env:
        raw = _all_scope_token(env)
        request = {
            "decisions": _request("GET", f"{AGENT}/editor/decisions"),
            "editor": _request("GET", f"{AGENT}/editor"),
            "repos": _request("GET", agent_url() + "/repos"),
            "repo": _request("GET", agent_url("o/r")),
            "effective": _request("POST", agent_url("o/r", "/effective"), EFFECTIVE_BODY),
            "review": _request("PUT", agent_url("o/r", "/review"), {"revision": "0" * 16, **SAVE_BODY}),
        }[route]
        cases["addon-off"] = _case(_call(env.http, request, raw), request)
    return {name: cases[name] for name in AGENT_SCENARIOS[route]}


def write_agent_recordings(root, monkeypatch) -> None:
    """Regenerate ``agent/`` from the live agent API (run by W3.2)."""
    AGENT_DIR.mkdir(parents=True, exist_ok=True)
    for route in AGENT_ROUTES:
        data = agent_recordings(route, root / f"write-{route}", monkeypatch)
        (AGENT_DIR / f"{route}.json").write_text(json.dumps(data, indent=2) + "\n")


def test_the_agent_recordings_equal_the_live_answers(tmp_path, monkeypatch):
    if os.environ.get("WRITE_EDITOR_CONTRACT") == "1":
        write_agent_recordings(tmp_path, monkeypatch)
        return
    assert sorted(path.stem for path in AGENT_DIR.glob("*.json")) == list(AGENT_ROUTES)
    for route in AGENT_ROUTES:
        live = agent_recordings(route, tmp_path / f"live-{route}", monkeypatch)
        recorded_agent = json.loads((AGENT_DIR / f"{route}.json").read_text())
        assert recorded_agent == live, f"agent/{route}.json no longer matches the agent API"


def test_every_agent_success_answer_is_the_dashboards():
    """D11: an agent success body is exactly the matching ``my-ci/`` recording."""
    for name in AGENT_SUCCESS.values():
        assert name in ROUTES
    for route in (r for r in AGENT_ROUTES if r in AGENT_SUCCESS):
        data = json.loads((AGENT_DIR / f"{route}.json").read_text())
        assert data["success"]["body"] == recorded(AGENT_SUCCESS[route]), route


def test_every_agent_recording_has_the_required_cases():
    for route in AGENT_ROUTES:
        data = json.loads((AGENT_DIR / f"{route}.json").read_text())
        assert set(data) == set(AGENT_SCENARIOS[route]), route
        for name, case in data.items():
            assert set(case) == {"request", "status", "body"}, (route, name)
            assert case["status"] in {200, 403, 404, 409}, (route, name)
            assert {"method", "path"} <= set(case["request"]), (route, name)
