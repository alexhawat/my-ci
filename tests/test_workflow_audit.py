import json
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from localci.app import create_app
from localci.workflow_audit import (
    build_report,
    run_deterministic_audit,
    run_zizmor,
)

GOOD_SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"
GOOD_WORKFLOW = f"""
name: Good
on:
  pull_request:
    paths:
      - '**'
permissions:
  contents: read
concurrency:
  group: ci-${{{{ github.ref }}}}
  cancel-in-progress: true
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    strategy:
      matrix:
        shard: [1, 2]
    steps:
      - uses: actions/checkout@{GOOD_SHA}
      - uses: astral-sh/setup-uv@{GOOD_SHA}
        with:
          enable-cache: true
      - run: uv sync
      - run: pytest -n auto
  lint:
    needs: test
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@{GOOD_SHA}
        with:
          fetch-depth: 1
      - run: echo lint
""".strip()

BAD_WORKFLOW = """
name: Bad
on: pull_request
permissions: write-all
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - run: pip install -r requirements.txt
      - run: pytest
  deploy:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: echo deploy
""".strip()


def test_well_configured_workflow_scores_high():
    report = run_deterministic_audit({".github/workflows/ci.yml": GOOD_WORKFLOW})
    assert report["score"]["percent"] >= 80
    failed = [check for check in report["checks"] if check["status"] == "fail"]
    assert not failed, failed


def test_poor_workflow_fails_specific_checks():
    report = run_deterministic_audit({".github/workflows/ci.yml": BAD_WORKFLOW})
    by_id = {check["id"]: check for check in report["checks"]}
    assert by_id["least_privilege_permissions"]["status"] == "fail"
    assert by_id["job_timeouts"]["status"] == "fail"
    assert by_id["pinned_actions"]["status"] == "fail"
    assert by_id["concurrency_group"]["status"] == "fail"
    timeout_findings = by_id["job_timeouts"]["findings"]
    assert any(f["job"] == "test" for f in timeout_findings)
    pin_findings = by_id["pinned_actions"]["findings"]
    assert any("checkout@v4" in f["detail"] for f in pin_findings)


def test_zizmor_unavailable_without_binary():
    available, findings = run_zizmor({".github/workflows/ci.yml": GOOD_WORKFLOW}, None)
    assert available is False
    assert findings == []


def test_zizmor_merges_mocked_json(monkeypatch):
    payload = [{"id": "test", "severity": "medium", "title": "example"}]

    def fake_run(command, cwd, capture_output, text, timeout, check):
        class Result:
            returncode = 1
            stdout = json.dumps(payload)

        return Result()

    monkeypatch.setattr("localci.workflow_audit.shutil.which", lambda _: "/usr/bin/zizmor")
    monkeypatch.setattr("localci.workflow_audit.subprocess.run", fake_run)
    available, findings = run_zizmor({".github/workflows/ci.yml": GOOD_WORKFLOW}, None)
    assert available is True
    assert findings == payload


def test_build_report_records_zizmor_flag():
    report = build_report({".github/workflows/ci.yml": GOOD_WORKFLOW}, ref="main")
    assert report["ref"] == "main"
    assert report["zizmor_available"] is False
    assert "audited_at" in report


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", "owner@example.com")
    app = create_app(tmp_path, background=False)
    controller = app.state.controller
    controller.store.discover(
        [
            {
                "full_name": "o/r",
                "private": True,
                "html_url": "https://github.com/o/r",
                "default_branch": "main",
            }
        ]
    )
    with TestClient(
        app, headers={"Tailscale-User-Login": "owner@example.com", "Origin": controller.base_url}
    ) as http:
        yield http, controller


def test_workflow_audit_api_shape(client):
    http, controller = client
    github = controller.github
    github.request = AsyncMock(
        return_value=[
            {"type": "file", "name": "ci.yml", "path": ".github/workflows/ci.yml"},
        ]
    )
    github.content = AsyncMock(
        side_effect=lambda _repo, path, _ref: GOOD_WORKFLOW if path.endswith("ci.yml") else ""
    )

    response = http.post("/api/repos/o/r/workflow-audit")
    assert response.status_code == 200
    body = response.json()
    assert body["ref"] == "main"
    assert "score" in body and "checks" in body
    assert isinstance(body["checks"], list)
    assert body["checks"][0]["id"]
    assert "zizmor_available" in body

    cached = http.get("/api/repos/o/r/workflow-audit").json()
    assert cached["score"] == body["score"]

    assert http.get("/api/repos/o/nope/workflow-audit").status_code == 404


def test_workflow_audit_unknown_repo_validation(client):
    http, _ = client
    assert http.post("/api/repos/bad/name/workflow-audit").status_code == 404
