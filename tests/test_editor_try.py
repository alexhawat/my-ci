"""Try a pipeline on a stored pull request: an ordinary retry of its latest run (plan 0007 D6-D7).

Every request goes through the real dashboard app. ``TryGitHub`` records the pull-request
read and resolves the base branch tip from fixture data, so no test reaches github.com.
Each refusal is compared with the dashboard's own ``POST /api/runs/{rid}/retry`` for the
same state; every retry ends at the store's real enqueue.
"""

from __future__ import annotations

import copy
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from editor_base_pull_support import body as base_pull_body
from editor_support import API, LOGIN, SETTINGS, editor_harness, repository, url

from localci.agent_tokens import token_store_from_controller
from localci.policy import BOT_HOLD

TRY_BODY = {"pull": 7}
MESSAGE_MAX_RETRIES = (
    "Retry limit reached: 3 attempts per PR head/base revision. "
    "Change Maximum retries in Execution settings to allow more."
)
MESSAGE_REVISION_CHANGED = (
    "This bot-authored PR changed after this run; review the new revision and retry its own run"
)


class TryGitHub:
    """The two GitHub reads ``retry_pull_request_run`` uses, recorded, plus no other call."""

    def __init__(self) -> None:
        self.prs: dict[int, dict] = {}
        self.requests: list[tuple[str, str, object]] = []
        self.resolve_requests: list[tuple[str, list[int]]] = []

    async def request(self, method, path, **kwargs):
        self.requests.append((method, path, kwargs.get("json")))
        if method == "GET" and path.startswith("repos/o/r/pulls/"):
            number = int(path.rsplit("/", 1)[1])
            if number in self.prs:
                return copy.deepcopy(self.prs[number])
        raise AssertionError(f"unexpected GitHub request {method} {path}")

    async def resolve_bases(self, repo, prs):
        self.resolve_requests.append((repo, [pr["number"] for pr in prs]))
        resolved = []
        for pr in prs:
            branch = (pr.get("base") or {}).get("ref")
            tip = self.prs.get(pr["number"], {}).get("base", {}).get("sha")
            if branch and tip:
                resolved.append({**pr, "base": {**pr["base"], "sha": tip}})
            else:
                resolved.append(pr)
        return resolved


def pr(
    number: int = 7,
    *,
    head: str = "a" * 40,
    base: str = "b" * 40,
    author: str = "octocat",
    kind: str = "User",
    title: str = "Add the reviewer panel",
) -> dict:
    return {
        "number": number,
        "title": title,
        "state": "open",
        "draft": False,
        "user": {"login": author, "type": kind},
        "labels": [{"name": "review"}],
        "head": {"sha": head, "ref": "feature", "repo": {"full_name": "o/r"}},
        "base": {"sha": base, "ref": "main", "repo": {"full_name": "o/r"}},
        "created_at": "2026-12-01T10:00:00Z",
        "updated_at": "2026-12-02T10:00:00Z",
    }


@contextmanager
def try_harness(tmp_path, monkeypatch, *, mergecraft: bool = True):
    with editor_harness(tmp_path, monkeypatch, mergecraft=mergecraft) as base:
        base.controller.store.execute("UPDATE repos SET enabled=1 WHERE name='o/r'")
        github = TryGitHub()
        base.controller.github = github
        yield SimpleNamespace(
            http=base.http,
            controller=base.controller,
            github=github,
            base_url=base.base_url,
        )


@contextmanager
def auth_try_harness(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from localci.app import create_app
    from localci.auth_session import CSRF_COOKIE, SESSION_COOKIE, sign_session_cookie

    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", "session-secret-" + "x" * 20)
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.delenv("LOCALCI_TAILSCALE_LOGIN", raising=False)
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.save_integrations({"mergecraft": True, "agent_access": False})
    controller.store.discover([repository("o/r")])
    controller.store.execute(
        "UPDATE repos SET enabled=1,config=? WHERE name='o/r'",
        (json.dumps({"enabled": True, "review": True}),),
    )
    stored_pr = pr()
    controller.store.replace_prs("o/r", [stored_pr])
    github = TryGitHub()
    github.prs[7] = copy.deepcopy(stored_pr)
    controller.github = github
    run_id = seed_run(controller, stored_pr)
    auth = app.state.auth
    session = auth.store.create_session("user-1", ttl=3600)
    cookies = {
        SESSION_COOKIE: sign_session_cookie(auth.config.session_secret, session.id),
        CSRF_COOKIE: session.csrf_token,
    }
    with TestClient(app, base_url=controller.base_url) as http:
        yield SimpleNamespace(
            http=http,
            controller=controller,
            github=github,
            cookies=cookies,
            csrf=session.csrf_token,
            base_url=controller.base_url,
            rid=run_id,
        )


def seed_prs(harness, prs: list[dict]) -> None:
    harness.controller.store.replace_prs("o/r", prs)
    harness.github.prs = {item["number"]: copy.deepcopy(item) for item in prs}


def seed_run(controller, stored_pr: dict, *, hold: str | None = None) -> str:
    config = json.loads(controller.store.repo("o/r")["config"])
    rid = controller.store.enqueue("o/r", stored_pr, config, hold=hold)
    assert rid
    if hold is None:
        controller.store.finish(rid, "failure", "fixture")
    return rid


def post_try(harness, pull: int = 7, **extra):
    body = {"pull": pull, **extra}
    return harness.http.post(url("o/r", "/try"), json=body)


def run_rows(controller) -> list[dict]:
    return controller.store.rows("SELECT * FROM runs ORDER BY created,rowid")


def audit_rows(controller) -> list[dict]:
    return controller.store.editor_audit("o/r")


# ---------------------------------------------------------------- done-when (W1.2)


@pytest.mark.xfail(reason="green after W3: POST .../try", strict=False)
def test_try_retries_the_latest_run_and_audits_ok(tmp_path, monkeypatch):
    with try_harness(tmp_path, monkeypatch) as harness:
        stored_pr = pr()
        seed_prs(harness, [stored_pr])
        old_id = seed_run(harness.controller, stored_pr)
        response = post_try(harness)
        assert response.status_code == 200
        answer = response.json()
        assert set(answer) == {"run"}
        new_id = answer["run"]
        assert new_id != old_id
        rows = run_rows(harness.controller)
        assert [row["id"] for row in rows] == [old_id, new_id]
        new_row = rows[-1]
        assert new_row["repo"] == "o/r"
        assert new_row["pr"] == 7
        assert new_row["head"] == "a" * 40
        assert new_row["base"] == "b" * 40
        assert new_row["state"] == "queued"
        assert new_row["attempt"] == 2
        assert harness.github.requests == [("GET", "repos/o/r/pulls/7", None)]
        audit = audit_rows(harness.controller)
        assert len(audit) == 1
        assert audit[0]["action"] == "try"
        assert json.loads(audit[0]["changed"]) == ["pull:7"]
        assert audit[0]["result"] == "ok"
        assert audit[0]["actor"] == f"tailscale:{LOGIN}"


@pytest.mark.xfail(reason="green after W3: POST .../try picks latest run", strict=False)
def test_try_uses_the_latest_run_when_two_exist(tmp_path, monkeypatch):
    with try_harness(tmp_path, monkeypatch) as harness:
        old_pr = pr(head="1" * 40, author="dependabot[bot]", kind="Bot")
        latest_pr = pr(head="2" * 40, author="dependabot[bot]", kind="Bot")
        harness.controller.store.replace_prs("o/r", [latest_pr])
        harness.github.prs[7] = copy.deepcopy(latest_pr)
        old_id = seed_run(harness.controller, old_pr)
        harness.controller.store.execute("UPDATE runs SET created=created-10 WHERE id=?", (old_id,))
        latest_id = seed_run(harness.controller, latest_pr)
        response = post_try(harness)
        assert response.status_code == 200
        new_id = response.json()["run"]
        rows = {row["id"]: row for row in run_rows(harness.controller)}
        assert rows[new_id]["head"] == "2" * 40
        assert rows[latest_id]["head"] == "2" * 40
        assert rows[new_id]["attempt"] == 2
        assert rows[old_id]["head"] == "1" * 40


@pytest.mark.xfail(reason="green after W3: unseen-pull refusal", strict=False)
def test_a_pull_request_with_no_run_is_404_unseen_pull_and_creates_nothing(tmp_path, monkeypatch):
    with try_harness(tmp_path, monkeypatch) as harness:
        seed_prs(harness, [pr(7)])
        response = post_try(harness)
        assert response.status_code == 404
        assert response.json()["code"] == "unseen-pull"
        assert response.json()["detail"]
        assert run_rows(harness.controller) == []
        assert harness.github.requests == []
        audit = audit_rows(harness.controller)
        assert [(row["action"], json.loads(row["changed"]), row["result"]) for row in audit] == [
            ("try", ["pull:7"], "refused:unseen-pull")
        ]


@pytest.mark.xfail(reason="green after W3: unseen-pull refusal for absent prs row", strict=False)
def test_a_pull_request_absent_from_prs_is_404_unseen_pull_and_creates_nothing(tmp_path, monkeypatch):
    with try_harness(tmp_path, monkeypatch) as harness:
        stored_pr = pr(7)
        seed_prs(harness, [stored_pr])
        rid = seed_run(harness.controller, stored_pr)
        harness.controller.store.replace_prs("o/r", [])
        response = post_try(harness)
        assert response.status_code == 404
        assert response.json()["code"] == "unseen-pull"
        assert [row["id"] for row in run_rows(harness.controller)] == [rid]
        assert harness.github.requests == []
        audit = audit_rows(harness.controller)
        assert [(row["action"], json.loads(row["changed"]), row["result"]) for row in audit] == [
            ("try", ["pull:7"], "refused:unseen-pull")
        ]


# ---------------------------------------------------------------- refusals match retry (W1.2)


def compare_refusal(tmp_path, monkeypatch, prepare, expected_status: int, expected_detail: str):
    outcomes = {}
    for label in ("try", "retry"):
        with try_harness(tmp_path / label, monkeypatch) as harness:
            rid = prepare(harness)
            if label == "try":
                response = post_try(harness)
            else:
                response = harness.http.post(f"/api/runs/{rid}/retry")
            outcomes[label] = (response.status_code, response.json())
    assert outcomes["try"][0] == outcomes["retry"][0] == expected_status
    assert outcomes["try"][1]["detail"] == outcomes["retry"][1]["detail"] == expected_detail
    assert outcomes["try"][1]["code"] == "refused"


@pytest.mark.xfail(reason="green after W3: try refusal equals retry", strict=False)
def test_disabled_repository_refusal_matches_the_retry_route(tmp_path, monkeypatch):
    def prepare(harness):
        stored_pr = pr()
        seed_prs(harness, [stored_pr])
        rid = seed_run(harness.controller, stored_pr)
        harness.controller.store.execute("UPDATE repos SET enabled=0 WHERE name='o/r'")
        return rid

    compare_refusal(tmp_path, monkeypatch, prepare, 400, "Enable the repository before retrying")
    with try_harness(tmp_path / "audit", monkeypatch) as harness:
        rid = prepare(harness)
        assert rid
        response = post_try(harness)
        assert response.status_code == 400
        audit = audit_rows(harness.controller)
        assert len(audit) == 1
        assert audit[0]["action"] == "try"
        assert json.loads(audit[0]["changed"]) == ["pull:7"]
        assert audit[0]["result"] == "refused:refused"


@pytest.mark.xfail(reason="green after W3: try refusal equals retry", strict=False)
def test_paused_pull_request_refusal_matches_the_retry_route(tmp_path, monkeypatch):
    def prepare(harness):
        stored_pr = pr()
        seed_prs(harness, [stored_pr])
        rid = seed_run(harness.controller, stored_pr)
        harness.controller.store.set_pr_paused("o/r", 7, paused=True)
        return rid

    compare_refusal(tmp_path, monkeypatch, prepare, 409, "Resume the pull request before retrying")


@pytest.mark.xfail(reason="green after W3: try refusal equals retry", strict=False)
def test_retry_limit_refusal_matches_the_retry_route(tmp_path, monkeypatch):
    def prepare(harness):
        stored_pr = pr()
        seed_prs(harness, [stored_pr])
        rid = seed_run(harness.controller, stored_pr)
        harness.controller.store.execute("UPDATE revision_attempts SET attempts=3 WHERE repo='o/r' AND pr=7")
        return rid

    compare_refusal(tmp_path, monkeypatch, prepare, 409, MESSAGE_MAX_RETRIES)


@pytest.mark.xfail(reason="green after W3: try refusal equals retry", strict=False)
def test_revision_changed_refusal_matches_the_retry_route(tmp_path, monkeypatch):
    def prepare(harness):
        stored_pr = pr(author="dependabot[bot]", kind="Bot", head="a" * 40)
        seed_prs(harness, [stored_pr])
        rid = seed_run(harness.controller, stored_pr)
        harness.github.prs[7] = pr(author="dependabot[bot]", kind="Bot", head="c" * 40)
        return rid

    compare_refusal(tmp_path, monkeypatch, prepare, 409, MESSAGE_REVISION_CHANGED)


@pytest.mark.xfail(reason="green after W3: bot-held run approval", strict=False)
def test_a_bot_held_run_is_approved_by_try_and_queued_like_retry(tmp_path, monkeypatch):
    outcomes = {}
    for label in ("try", "retry"):
        with try_harness(tmp_path / label, monkeypatch) as harness:
            stored_pr = pr(author="dependabot[bot]", kind="Bot")
            seed_prs(harness, [stored_pr])
            held_id = seed_run(harness.controller, stored_pr, hold=BOT_HOLD)
            held_row = harness.controller.store.rows(
                "SELECT state,message,end_reason FROM runs WHERE id=?", (held_id,)
            )[0]
            assert (held_row["state"], held_row["message"], held_row["end_reason"]) == (
                "blocked",
                BOT_HOLD,
                "awaiting_approval",
            )
            if label == "try":
                response = post_try(harness)
                assert response.status_code == 200
                new_id = response.json()["run"]
            else:
                response = harness.http.post(f"/api/runs/{held_id}/retry")
                assert response.status_code == 200
                new_id = response.json()["id"]
            row = harness.controller.store.rows(
                "SELECT state,message,head,end_reason FROM runs WHERE id=?", (new_id,)
            )[0]
            assert (row["state"], row["message"], row["head"], row["end_reason"]) == (
                "queued",
                "",
                "a" * 40,
                "",
            )
            outcomes[label] = row
    assert outcomes["try"] == outcomes["retry"]


# ---------------------------------------------------------------- body, audit, limiter (W1.2)


@pytest.mark.xfail(reason="green after W3: POST .../try body validation", strict=False)
@pytest.mark.parametrize(
    "payload",
    [
        {"pull": 7, "extra": True},
        {},
        {"pull": "7"},
        {"pull": True},
        {"pull": 7, "settings": SETTINGS},
    ],
)
def test_an_extra_or_invalid_body_key_is_422_invalid(tmp_path, monkeypatch, payload):
    with try_harness(tmp_path, monkeypatch) as harness:
        seed_prs(harness, [pr(7)])
        response = harness.http.post(url("o/r", "/try"), json=payload)
        assert response.status_code == 422
        assert response.json()["code"] == "invalid"
        assert run_rows(harness.controller) == []
        assert harness.github.requests == []
        assert audit_rows(harness.controller) == []


@pytest.mark.xfail(reason="green after W3: try rate limiter", strict=False)
def test_the_try_limiter_answers_429_with_retry_after_and_counts_only_valid_bodies(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("localci.editor_api.monotonic", lambda: now[0])
    with try_harness(tmp_path, monkeypatch) as harness:
        stored_pr = pr()
        seed_prs(harness, [stored_pr])
        seed_run(harness.controller, stored_pr)
        assert post_try(harness).status_code == 200
        first_new = run_rows(harness.controller)[-1]["id"]
        harness.controller.store.finish(first_new, "failure", "fixture")

        # A body outside the shape is refused before the limiter and leaves no row.
        assert post_try(harness, extra=True).status_code == 422
        blocked = post_try(harness)
        assert blocked.status_code == 429
        assert blocked.json()["code"] == "rate-limited"
        assert blocked.json()["detail"]
        assert blocked.headers["Retry-After"] == "30"

        now[0] += 10.0
        later = post_try(harness)
        assert later.status_code == 429
        assert later.headers["Retry-After"] == "20"

        now[0] += 20.0
        accepted = post_try(harness)
        assert accepted.status_code == 200
        rows = audit_rows(harness.controller)
        assert [row["result"] for row in rows] == [
            "ok",
            "refused:rate-limited",
            "refused:rate-limited",
            "ok",
        ]
        assert all(json.loads(row["changed"]) == ["pull:7"] for row in rows)
        assert all(row["action"] == "try" for row in rows)


@pytest.mark.xfail(reason="green after W3: try has its own window separate from base-pull", strict=False)
def test_the_try_window_is_separate_from_base_pulls_window(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("localci.editor_api.monotonic", lambda: now[0])
    from localci import editor_api

    opened = AsyncMock(return_value={"url": "https://github.com/o/r/pull/100", "number": 100})
    monkeypatch.setattr(editor_api, "open_base_pull", opened)
    with try_harness(tmp_path, monkeypatch) as harness:
        stored_pr = pr()
        seed_prs(harness, [stored_pr])
        seed_run(harness.controller, stored_pr)
        assert harness.http.post(url("o/r", "/base-pull"), json=base_pull_body()).status_code == 200
        assert post_try(harness).status_code == 200
        assert harness.http.post(url("o/r", "/base-pull"), json=base_pull_body()).status_code == 429
        assert post_try(harness).status_code == 429


# ---------------------------------------------------------------- guards (pass on baseline)


def test_with_the_add_on_off_the_try_route_is_absent(tmp_path, monkeypatch):
    with try_harness(tmp_path, monkeypatch, mergecraft=False) as harness:
        response = post_try(harness)
        assert response.status_code == 404
        assert response.json() == harness.http.get(f"{API}/does-not-exist").json()
        assert run_rows(harness.controller) == []
        assert harness.github.requests == []


def test_a_try_with_the_wrong_origin_is_403_and_touches_nothing(tmp_path, monkeypatch):
    with try_harness(tmp_path, monkeypatch) as harness:
        stored_pr = pr()
        seed_prs(harness, [stored_pr])
        rid = seed_run(harness.controller, stored_pr)
        response = harness.http.post(
            url("o/r", "/try"),
            json=TRY_BODY,
            headers={"Origin": "https://elsewhere.example"},
        )
        assert response.status_code == 403
        assert response.json() == {"detail": "Invalid request origin"}
        assert [row["id"] for row in run_rows(harness.controller)] == [rid]
        assert harness.github.requests == []
        assert audit_rows(harness.controller) == []


def test_a_try_without_an_origin_is_refused_like_every_dashboard_route(tmp_path, monkeypatch):
    with try_harness(tmp_path, monkeypatch) as harness:
        stored_pr = pr()
        seed_prs(harness, [stored_pr])
        rid = seed_run(harness.controller, stored_pr)
        response = harness.http.post(url("o/r", "/try"), json=TRY_BODY, headers={"Origin": ""})
        assert response.status_code == 403
        assert response.json() == {"detail": "Invalid request origin"}
        assert [row["id"] for row in run_rows(harness.controller)] == [rid]
        assert harness.github.requests == []


def test_a_try_without_the_csrf_token_is_refused_before_the_route(tmp_path, monkeypatch):
    with auth_try_harness(tmp_path, monkeypatch) as harness:
        response = harness.http.post(
            url("o/r", "/try"),
            json=TRY_BODY,
            cookies=harness.cookies,
            headers={"Origin": harness.base_url},
        )
        assert response.status_code == 403
        assert response.json() == {"detail": "Invalid CSRF token"}
        assert [row["id"] for row in run_rows(harness.controller)] == [harness.rid]
        assert harness.github.requests == []
        assert audit_rows(harness.controller) == []


@pytest.mark.xfail(reason="green after W3: POST .../try with a dashboard session", strict=False)
def test_a_try_with_a_valid_session_csrf_and_origin_succeeds(tmp_path, monkeypatch):
    with auth_try_harness(tmp_path, monkeypatch) as harness:
        response = harness.http.post(
            url("o/r", "/try"),
            json=TRY_BODY,
            cookies=harness.cookies,
            headers={"Origin": harness.base_url, "X-CSRF-Token": harness.csrf},
        )
        assert response.status_code == 200
        assert response.json()["run"] != harness.rid
        assert len(run_rows(harness.controller)) == 2


def test_try_is_not_mounted_on_the_agent_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from localci.app import create_app

    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", LOGIN)
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.save_integrations({"mergecraft": True, "agent_access": True})
    controller.store.discover([repository("o/r")])
    raw, _meta = token_store_from_controller(controller).create("test", ["read", "write-config"])
    with TestClient(app, base_url=controller.base_url) as http:
        response = http.post(
            "/api/agent/v1/repos/o/r/try",
            json=TRY_BODY,
            headers={"Authorization": f"Bearer {raw}"},
        )
        assert response.status_code == 404
