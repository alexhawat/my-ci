"""Contract for ``GET /api/agent/v1/editor/decisions`` (mergeCraft friend UI, PR #1729)."""

import json

from agent_editor_support import agent_editor_harness, auth
from pydantic import TypeAdapter

from localci.decisions import AgentDecisionItem, AgentDecisionsResponse, agent_decisions_response

AGENT_DECISIONS_PATH = "/api/agent/v1/editor/decisions"
ITEM_KEYS = frozenset(AgentDecisionItem.model_fields)
RESPONSE_KEYS = frozenset(AgentDecisionsResponse.model_fields)


def test_agent_decisions_response_has_only_items_top_level():
    payload = agent_decisions_response(
        [
            {
                "kind": "mergecraft_blocking",
                "repo": "o/r",
                "pr": 9,
                "title": "Fix billing",
                "reason": "mergeCraft review has blocking findings",
                "merge_blocked": True,
                "severity_rank": 2,
                "age_seconds": 120.7,
            }
        ]
    )
    assert set(payload) == {"items"}
    assert set(payload["items"][0]) == ITEM_KEYS
    TypeAdapter(AgentDecisionsResponse).validate_python(payload)


def test_agent_decisions_endpoint_matches_contract(tmp_path, monkeypatch):
    with agent_editor_harness(tmp_path, monkeypatch) as env:
        read, _ = env.token(["read"], "reader")
        runner, _ = env.token(["write-runs"], "runner")
        ok = env.http.get(AGENT_DECISIONS_PATH, headers=auth(read))
        assert ok.status_code == 200
        body = ok.json()
        assert set(body) == RESPONSE_KEYS
        TypeAdapter(AgentDecisionsResponse).validate_python(body)
        forbidden = env.http.get(AGENT_DECISIONS_PATH, headers=auth(runner))
        assert forbidden.status_code == 403

    with agent_editor_harness(tmp_path / "off", monkeypatch, mergecraft=False) as env:
        raw, _ = env.token(["read", "write-config", "write-runs"], "all")
        missing = env.http.get(AGENT_DECISIONS_PATH, headers=auth(raw))
        assert missing.status_code == 404
        assert missing.json() == {"detail": "Not Found"}


def test_agent_decisions_fixture_recording(tmp_path, monkeypatch):
    fixture = tmp_path / "decisions.contract.json"
    with agent_editor_harness(tmp_path / "rec", monkeypatch) as env:
        read, _ = env.token(["read"], "reader")
        response = env.http.get(AGENT_DECISIONS_PATH, headers=auth(read))
        fixture.write_text(
            json.dumps(
                {
                    "path": AGENT_DECISIONS_PATH,
                    "status": response.status_code,
                    "topLevelKeys": sorted(response.json()),
                    "body": response.json(),
                },
                indent=2,
            )
            + "\n"
        )
    recorded = json.loads(fixture.read_text())
    assert recorded["topLevelKeys"] == ["items"]
    TypeAdapter(AgentDecisionsResponse).validate_python(recorded["body"])
