"""Replacement coverage for the retired dialog editor (plan 0007 D9, D11a).

Every edit the old dialog's graph offered is now expressed as a pipeline the mergeCraft
page sends to ``PUT .../review``. These tests prove my-ci accepts each resulting pipeline
and refuses the invalid ones with today's messages and bounds.
"""

from __future__ import annotations

import json

from editor_support import SETTINGS, editor_harness, url

SLOT_OPENAI = {"label": "Primary", "model": "openai/gpt-5", "credential": "OPENAI_API_KEY"}
SLOT_ANTHROPIC = {
    "label": "Backup",
    "model": "anthropic/claude-sonnet",
    "credential": "ANTHROPIC_API_KEY",
}
SLOT_GEMINI = {"label": "Backup 2", "model": "google/gemini-2", "credential": "GEMINI_API_KEY"}
SLOT_XAI = {"label": "Backup 3", "model": "xai/grok", "credential": "XAI_API_KEY"}


def add_secrets(harness, *names: str) -> None:
    for name in names:
        ciphertext = harness.controller.cipher.encrypt(b"fixture-only-value").decode()
        harness.controller.store.execute(
            "INSERT INTO secrets VALUES(?,?,?) ON CONFLICT(repo,name) DO UPDATE SET ciphertext=excluded.ciphertext",
            ("o/r", f"review:{name}", ciphertext),
        )


def reviewer(name: str, chain: list[dict], **overrides) -> dict:
    entry = {
        "name": name,
        "label": chain[0]["label"],
        "after": None,
        "lens": None,
        "required": True,
        "timeoutSeconds": None,
        "chain": chain,
    }
    entry.update(overrides)
    return entry


def put_pipeline(harness, pipeline: list):
    loaded = harness.http.get(url("o/r")).json()
    return harness.http.put(
        url("o/r", "/review"),
        json={"revision": loaded["revision"], "settings": SETTINGS, "pipeline": pipeline},
    )


def stored_pipeline(harness) -> list:
    return json.loads(harness.controller.store.repo("o/r")["config"])["review_pipeline"]


def test_put_review_accepts_an_added_reviewer(tmp_path, monkeypatch):
    with editor_harness(tmp_path, monkeypatch) as harness:
        add_secrets(harness, "ANTHROPIC_API_KEY")
        pipeline = [
            reviewer("reviewer", [SLOT_OPENAI]),
            reviewer("reviewer-2", [SLOT_ANTHROPIC]),
        ]
        response = put_pipeline(harness, pipeline)
        assert response.status_code == 200, response.text
        assert set(response.json()) == {"revision"}
        assert stored_pipeline(harness) == pipeline


def test_put_review_accepts_up_to_three_slots_and_refuses_four(tmp_path, monkeypatch):
    with editor_harness(tmp_path, monkeypatch) as harness:
        add_secrets(harness, "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "XAI_API_KEY")
        accepted = [[SLOT_OPENAI, SLOT_ANTHROPIC, SLOT_GEMINI]]
        assert put_pipeline(harness, accepted).status_code == 200
        assert stored_pipeline(harness) == accepted

        refused = [[SLOT_OPENAI, SLOT_ANTHROPIC, SLOT_GEMINI, SLOT_XAI]]
        response = put_pipeline(harness, refused)
        assert response.status_code == 422
        body = response.json()
        assert body["code"] == "invalid"
        assert "List should have at most 3 items after validation, not 4" in body["detail"]
        assert stored_pipeline(harness) == accepted


def test_put_review_accepts_an_edited_label_model_and_credential(tmp_path, monkeypatch):
    with editor_harness(tmp_path, monkeypatch) as harness:
        add_secrets(harness, "ANTHROPIC_API_KEY")
        original = [reviewer("reviewer", [SLOT_OPENAI])]
        assert put_pipeline(harness, original).status_code == 200
        edited_slot = {
            "label": "Renamed",
            "model": "anthropic/claude-sonnet",
            "credential": "ANTHROPIC_API_KEY",
        }
        edited = [reviewer("reviewer", [edited_slot], label="Renamed")]
        response = put_pipeline(harness, edited)
        assert response.status_code == 200, response.text
        assert stored_pipeline(harness) == edited


def test_put_review_accepts_reordered_reviewers(tmp_path, monkeypatch):
    with editor_harness(tmp_path, monkeypatch) as harness:
        add_secrets(harness, "ANTHROPIC_API_KEY")
        first = reviewer("reviewer", [SLOT_OPENAI])
        second = reviewer("reviewer-2", [SLOT_ANTHROPIC])
        assert put_pipeline(harness, [first, second]).status_code == 200
        reordered = [second, first]
        response = put_pipeline(harness, reordered)
        assert response.status_code == 200, response.text
        assert stored_pipeline(harness) == reordered


def test_put_review_accepts_a_reviewer_with_two_slots_and_a_slot_moved_between_reviewers(
    tmp_path, monkeypatch
):
    with editor_harness(tmp_path, monkeypatch) as harness:
        add_secrets(harness, "ANTHROPIC_API_KEY", "GEMINI_API_KEY")
        first = reviewer("reviewer", [SLOT_OPENAI, SLOT_ANTHROPIC])
        second = reviewer("reviewer-2", [SLOT_GEMINI])
        assert put_pipeline(harness, [first, second]).status_code == 200
        moved = [
            reviewer("reviewer", [SLOT_OPENAI]),
            reviewer("reviewer-2", [SLOT_GEMINI, SLOT_ANTHROPIC]),
        ]
        response = put_pipeline(harness, moved)
        assert response.status_code == 200, response.text
        assert stored_pipeline(harness) == moved


def test_put_review_accepts_a_removed_slot(tmp_path, monkeypatch):
    with editor_harness(tmp_path, monkeypatch) as harness:
        add_secrets(harness, "ANTHROPIC_API_KEY")
        original = [[SLOT_OPENAI, SLOT_ANTHROPIC]]
        assert put_pipeline(harness, original).status_code == 200
        reduced = [[SLOT_OPENAI]]
        response = put_pipeline(harness, reduced)
        assert response.status_code == 200, response.text
        assert stored_pipeline(harness) == reduced


def test_put_review_accepts_sixteen_reviewers_and_refuses_seventeen(tmp_path, monkeypatch):
    with editor_harness(tmp_path, monkeypatch) as harness:
        sixteen = [[SLOT_OPENAI] for _ in range(16)]
        assert put_pipeline(harness, sixteen).status_code == 200
        assert stored_pipeline(harness) == sixteen

        response = put_pipeline(harness, [[SLOT_OPENAI] for _ in range(17)])
        assert response.status_code == 422
        body = response.json()
        assert body["code"] == "invalid"
        assert "List should have at most 16 items after validation, not 17" in body["detail"]
        assert stored_pipeline(harness) == sixteen


def test_put_review_refuses_duplicate_model_and_credential_in_one_chain(tmp_path, monkeypatch):
    with editor_harness(tmp_path, monkeypatch) as harness:
        add_secrets(harness, "ANTHROPIC_API_KEY")
        response = put_pipeline(harness, [[SLOT_OPENAI, SLOT_OPENAI]])
        assert response.status_code == 422
        body = response.json()
        assert body["code"] == "invalid"
        assert "Choose a different model or API key for each position in a reviewer chain" in body["detail"]
        assert stored_pipeline(harness) == []

        # The same model with a different credential is a distinct position.
        allowed = [
            [
                SLOT_OPENAI,
                {
                    "label": "Backup",
                    "model": "openai/gpt-5",
                    "credential": "ANTHROPIC_API_KEY",
                },
            ]
        ]
        accepted = put_pipeline(harness, allowed)
        assert accepted.status_code == 200, accepted.text
        assert stored_pipeline(harness) == allowed
