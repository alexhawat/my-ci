"""Preview a pipeline on a stored pull request without a model or GitHub call (plan 0007 D3-D5).

The pure decision ``localci.editor_preview.skip_decision`` is driven directly; the route
is driven through the real dashboard app with ``BasePullGitHub`` recording every call so
a request reaching the fake transport fails the test. Everything is synthetic.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

import pytest
from editor_base_pull_support import base_pull_harness
from editor_support import API, BASE_TEXT, PIPELINE, SETTINGS, url

from localci.editor_model import MyCiSettings
from localci.policy import BOT_HOLD

PREVIEW_BODY = {"pull": 7, "baseText": BASE_TEXT, "settings": SETTINGS, "pipeline": PIPELINE}
DEPENDABOT_MESSAGE = "Dependabot PR: mergeCraft review is disabled"
REVIEW_OFF_MESSAGE = "mergeCraft review is off for this repository"
SKIP_PATHS_SENTENCE = "my-ci decides this when the run fetches the diff"
SKIP_GLOBS_TEXT = "review:\n  skipWhenOnly:\n    - docs/**\n    - execution_files/**\n"


def settings(**overrides) -> MyCiSettings:
    return MyCiSettings.model_validate({**SETTINGS, **overrides})


def pull(
    number: int = 7,
    *,
    author: str = "octocat",
    kind: str = "User",
    labels: tuple[str, ...] = ("review",),
    title: str | None = None,
    state: str = "open",
    created: str = "2026-12-01T10:00:00Z",
    updated: str = "2026-12-02T10:00:00Z",
    repo: str = "o/r",
) -> dict:
    return {
        "number": number,
        "title": title or f"Pull request {number}",
        "state": state,
        "draft": False,
        "user": {"login": author, "type": kind},
        "labels": [{"name": name} for name in labels],
        "head": {"sha": "a" * 40, "ref": "feature", "repo": {"full_name": repo}},
        "base": {"sha": "b" * 40, "ref": "main", "repo": {"full_name": repo}},
        "created_at": created,
        "updated_at": updated,
    }


def stamp(number: int) -> str:
    moment = datetime(2026, 12, 1, tzinfo=UTC) + timedelta(hours=number)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def post(harness, repo: str = "o/r", **overrides):
    body = {**PREVIEW_BODY, **overrides}
    return harness.http.post(url(repo, "/preview"), json=body)


# ---------------------------------------------------------------- pure decision (W1.1)


@pytest.mark.xfail(reason="green after W2: localci.editor_preview.skip_decision", strict=False)
def test_review_off_is_the_first_reason_and_uses_its_own_sentence():
    from localci.editor_preview import skip_decision

    human = pull(author="octocat")
    assert skip_decision(settings=settings(review=False), base_text=BASE_TEXT, pull=human) == {
        "code": "review-off",
        "message": REVIEW_OFF_MESSAGE,
    }


@pytest.mark.xfail(reason="green after W2: localci.editor_preview.skip_decision", strict=False)
def test_dependabot_uses_the_runner_literal():
    from localci.editor_preview import skip_decision

    dependabot = pull(author="dependabot[bot]", kind="Bot")
    assert skip_decision(settings=settings(), base_text=BASE_TEXT, pull=dependabot) == {
        "code": "dependabot",
        "message": DEPENDABOT_MESSAGE,
    }


@pytest.mark.xfail(reason="green after W2: localci.editor_preview.skip_decision", strict=False)
def test_bot_hold_uses_the_policy_literal():
    from localci.editor_preview import skip_decision

    bot = pull(author="renovate[bot]", kind="Bot")
    assert skip_decision(settings=settings(runBotPrs=False), base_text=BASE_TEXT, pull=bot) == {
        "code": "bot-hold",
        "message": BOT_HOLD,
    }


@pytest.mark.xfail(reason="green after W2: localci.editor_preview.skip_decision", strict=False)
def test_review_off_wins_over_dependabot_and_bot_hold():
    from localci.editor_preview import skip_decision

    for person in (
        pull(author="dependabot[bot]", kind="Bot"),
        pull(author="renovate[bot]", kind="Bot"),
        pull(author="custom-updater", kind="Bot"),
    ):
        answer = skip_decision(settings=settings(review=False), base_text=BASE_TEXT, pull=person)
        assert answer == {"code": "review-off", "message": REVIEW_OFF_MESSAGE}


@pytest.mark.xfail(reason="green after W2: localci.editor_preview.skip_decision", strict=False)
def test_dependabot_wins_over_bot_hold_and_run_bot_prs_does_not_lift_it():
    from localci.editor_preview import skip_decision

    dependabot = pull(author="dependabot[bot]", kind="Bot")
    for run_bot_prs in (False, True):
        answer = skip_decision(settings=settings(runBotPrs=run_bot_prs), base_text=BASE_TEXT, pull=dependabot)
        assert answer == {"code": "dependabot", "message": DEPENDABOT_MESSAGE}


@pytest.mark.xfail(reason="green after W2: localci.editor_preview.skip_decision", strict=False)
def test_run_bot_prs_true_lifts_bot_hold_but_not_dependabot():
    from localci.editor_preview import skip_decision

    bot = pull(author="renovate[bot]", kind="Bot")
    assert skip_decision(settings=settings(runBotPrs=True), base_text=BASE_TEXT, pull=bot) is None
    human_with_bot_type = pull(author="custom-updater", kind="Bot")
    assert (
        skip_decision(settings=settings(runBotPrs=True), base_text=BASE_TEXT, pull=human_with_bot_type)
        is None
    )
    assert skip_decision(settings=settings(runBotPrs=False), base_text=BASE_TEXT, pull=bot) == {
        "code": "bot-hold",
        "message": BOT_HOLD,
    }


@pytest.mark.xfail(reason="green after W2: localci.editor_preview.skip_decision", strict=False)
def test_skip_globs_answer_skip_paths_undetermined_with_the_globs_and_sentence():
    from localci.editor_preview import skip_decision

    answer = skip_decision(settings=settings(), base_text=SKIP_GLOBS_TEXT, pull=pull(author="octocat"))
    assert answer["code"] == "skip-paths-undetermined"
    assert SKIP_PATHS_SENTENCE in answer["message"]
    assert "docs/**" in answer["message"]
    assert "execution_files/**" in answer["message"]
    assert set(answer) == {"code", "message"}


@pytest.mark.xfail(reason="green after W2: localci.editor_preview.skip_decision", strict=False)
def test_skip_paths_is_never_answered_in_this_plan():
    from localci.editor_preview import skip_decision

    cases = [
        (settings(), BASE_TEXT, pull(author="octocat")),
        (settings(), SKIP_GLOBS_TEXT, pull(author="octocat")),
        (settings(review=False), SKIP_GLOBS_TEXT, pull(author="octocat")),
        (settings(runBotPrs=False), SKIP_GLOBS_TEXT, pull(author="renovate[bot]", kind="Bot")),
        (settings(), SKIP_GLOBS_TEXT, pull(author="dependabot[bot]", kind="Bot")),
    ]
    for current_settings, base_text, stored in cases:
        answer = skip_decision(settings=current_settings, base_text=base_text, pull=stored)
        assert answer is None or answer["code"] != "skip-paths"


@pytest.mark.xfail(reason="green after W2: localci.editor_preview.skip_decision", strict=False)
def test_no_globs_and_no_other_reason_answers_none():
    from localci.editor_preview import skip_decision

    assert skip_decision(settings=settings(), base_text=BASE_TEXT, pull=pull()) is None
    assert skip_decision(settings=settings(), base_text=None, pull=pull()) is None


@pytest.mark.xfail(reason="green after W2: localci.editor_preview.skip_decision", strict=False)
def test_a_malformed_draft_base_text_uses_the_invalid_base_config_blocker_sentence():
    from localci.editor_preview import skip_decision

    from localci.review_config import effective_review_config

    malformed = "review: [\n"
    blocker = effective_review_config(
        malformed, pipeline=[], secret_names=set(), token_ceiling=None
    ).blockers[0]
    assert blocker.code == "invalid-base-config"
    assert skip_decision(settings=settings(), base_text=malformed, pull=pull()) == {
        "code": "invalid-base-config",
        "message": blocker.message,
    }


# ---------------------------------------------------------------- route (W1.1)


@pytest.mark.xfail(reason="green after W2: POST .../preview", strict=False)
def test_pulls_are_capped_at_100_newest_first_with_exactly_four_keys(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        stored = [
            pull(
                number,
                title=f"Stored pull {number}",
                author=f"author{number}",
                labels=(f"label-{number}", "common"),
                created=stamp(number),
                updated=stamp(number + 200),
            )
            for number in range(1, 106)
        ]
        stored.append(pull(999, state="closed"))
        harness.controller.store.replace_prs("o/r", stored)
        harness.controller.store.replace_prs("o/other", [pull(777, repo="o/other")])

        response = post(harness, pull=None)
        assert response.status_code == 200
        answer = response.json()
        assert answer["skip"] is None
        assert answer["pull"] is None
        assert len(answer["pulls"]) == 100
        numbers = [item["number"] for item in answer["pulls"]]
        assert numbers == sorted(numbers, reverse=True)
        assert 999 not in numbers and 777 not in numbers
        for item in answer["pulls"]:
            assert set(item) == {"number", "title", "author", "labels"}
        newest = answer["pulls"][0]
        assert newest["number"] == 105
        assert newest["title"] == "Stored pull 105"
        assert newest["author"] == "author105"
        assert newest["labels"] == ["label-105", "common"]
        assert harness.github.requests == []
        assert harness.controller.store.editor_audit("o/r") == []


@pytest.mark.xfail(reason="green after W2: POST .../preview", strict=False)
def test_pull_is_the_stored_author_labels_and_bot_flag_without_paths(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.controller.store.replace_prs(
            "o/r",
            [pull(7, author="octocat", labels=("review", "bug"), title="Add the reviewer panel")],
        )
        response = post(harness, pull=7)
        assert response.status_code == 200
        answer = response.json()
        assert set(answer) == {"skip", "pulls", "pull"}
        assert answer["skip"] is None
        assert answer["pulls"] == [
            {
                "number": 7,
                "title": "Add the reviewer panel",
                "author": "octocat",
                "labels": ["review", "bug"],
            }
        ]
        assert answer["pull"] == {"author": "octocat", "labels": ["review", "bug"], "bot": False}
        assert set(answer["pull"]) == {"author", "labels", "bot"}
        assert "paths" not in answer["pull"]
        assert harness.github.requests == []
        assert harness.controller.store.editor_audit("o/r") == []


@pytest.mark.xfail(reason="green after W2: POST .../preview", strict=False)
def test_a_bot_pull_answers_the_bot_flag_and_the_skip_reason(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.controller.store.replace_prs(
            "o/r", [pull(7, author="dependabot[bot]", kind="Bot", title="Bump a dependency")]
        )
        response = post(harness, pull=7)
        assert response.status_code == 200
        answer = response.json()
        assert answer["pull"] == {
            "author": "dependabot[bot]",
            "labels": ["review"],
            "bot": True,
        }
        assert answer["skip"] == {"code": "dependabot", "message": DEPENDABOT_MESSAGE}
        assert harness.github.requests == []
        assert harness.controller.store.editor_audit("o/r") == []


@pytest.mark.xfail(reason="green after W2: POST .../preview", strict=False)
def test_the_route_previews_the_draft_settings_and_base_text(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.controller.store.replace_prs("o/r", [pull(7)])
        off = post(
            harness,
            pull=7,
            settings={**SETTINGS, "review": False},
            baseText=SKIP_GLOBS_TEXT,
        )
        assert off.status_code == 200
        assert off.json()["skip"] == {"code": "review-off", "message": REVIEW_OFF_MESSAGE}

        globs = post(harness, pull=7, baseText=SKIP_GLOBS_TEXT)
        assert globs.status_code == 200
        skip = globs.json()["skip"]
        assert skip["code"] == "skip-paths-undetermined"
        assert SKIP_PATHS_SENTENCE in skip["message"]
        assert "docs/**" in skip["message"]

        bot_settings = {**SETTINGS, "runBotPrs": True}
        harness.controller.store.replace_prs("o/r", [pull(8, author="renovate[bot]", kind="Bot")])
        lifted = post(harness, pull=8, settings=bot_settings)
        assert lifted.status_code == 200
        assert lifted.json()["skip"] is None
        assert harness.github.requests == []
        assert harness.controller.store.editor_audit("o/r") == []


@pytest.mark.xfail(reason="green after W2: POST .../preview", strict=False)
def test_an_unknown_pull_number_is_404_unseen_pull(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.controller.store.replace_prs("o/r", [pull(7)])
        response = post(harness, pull=404)
        assert response.status_code == 404
        assert response.json()["code"] == "unseen-pull"
        assert response.json()["detail"]
        assert harness.github.requests == []
        assert harness.controller.store.editor_audit("o/r") == []


@pytest.mark.xfail(reason="green after W2: POST .../preview", strict=False)
def test_another_repositorys_pull_number_is_404_for_this_repository(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.controller.store.replace_prs("o/r", [])
        harness.controller.store.replace_prs("o/other", [pull(7, repo="o/other")])
        response = post(harness, repo="o/r", pull=7)
        assert response.status_code == 404
        assert response.json()["code"] == "unseen-pull"
        accepted = post(harness, repo="o/other", pull=7)
        assert accepted.status_code == 200
        assert accepted.json()["pull"]["author"] == "octocat"
        assert harness.github.requests == []


@pytest.mark.xfail(reason="green after W2: POST .../preview body validation", strict=False)
@pytest.mark.parametrize(
    "payload",
    [
        {"pull": 7, "baseText": None, "settings": SETTINGS},
        {**PREVIEW_BODY, "repo": "o/r"},
        {**PREVIEW_BODY, "pull": "7"},
        {"pull": 7, "baseText": None, "settings": SETTINGS, "pipeline": PIPELINE, "extra": 1},
    ],
)
def test_a_body_outside_the_shape_is_422_invalid(tmp_path, monkeypatch, payload):
    with base_pull_harness(tmp_path, monkeypatch) as harness:
        harness.controller.store.replace_prs("o/r", [pull(7)])
        response = harness.http.post(url("o/r", "/preview"), json=payload)
        assert response.status_code == 422
        assert response.json()["code"] == "invalid"
        assert harness.github.requests == []
        assert harness.controller.store.editor_audit("o/r") == []


def test_with_the_add_on_off_the_preview_route_is_absent(tmp_path, monkeypatch):
    with base_pull_harness(tmp_path, monkeypatch, mergecraft=False) as harness:
        response = post(harness)
        assert response.status_code == 404
        assert response.json() == harness.http.get(f"{API}/does-not-exist").json()
        assert harness.github.requests == []


def test_an_agent_bearer_token_does_not_reach_preview(tmp_path, monkeypatch):
    from editor_base_pull_support import BasePullGitHub
    from editor_support import repository
    from fastapi.testclient import TestClient

    from localci.agent_tokens import token_store_from_controller
    from localci.app import create_app

    monkeypatch.setenv("MYCI_AUTH_ENABLED", "1")
    monkeypatch.setenv("MYCI_SESSION_SECRET", secrets.token_urlsafe(24))
    monkeypatch.setenv("MYCI_LOCAL_AUTH_ENABLED", "1")
    monkeypatch.delenv("LOCALCI_TAILSCALE_LOGIN", raising=False)
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.save_integrations({"mergecraft": True, "agent_access": True})
    controller.store.discover([repository("o/r")])
    controller.store.replace_prs("o/r", [pull(7)])
    github = BasePullGitHub()
    controller.github = github
    raw, _meta = token_store_from_controller(controller).create("test", ["read"])
    with TestClient(app, base_url=controller.base_url) as http:
        response = http.post(
            url("o/r", "/preview"),
            json=PREVIEW_BODY,
            headers={"Authorization": f"Bearer {raw}", "Origin": controller.base_url},
        )
        assert response.status_code == 401
        assert github.requests == []
        assert controller.store.editor_audit("o/r") == []
