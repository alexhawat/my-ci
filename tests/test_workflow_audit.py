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


@pytest.fixture
def missing_zizmor(monkeypatch, tmp_path):
    scanner = tmp_path / "zizmor"
    scanner.write_text("#!/bin/sh\nexit 1\n")
    scanner.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr("localci.workflow_audit.shutil.which", lambda _: None)
    monkeypatch.setattr(
        "localci.workflow_audit.subprocess.run",
        lambda *args, **kwargs: pytest.fail("unexpected scanner invocation"),
    )


def test_zizmor_unavailable_without_binary(missing_zizmor):
    assert run_zizmor({".github/workflows/ci.yml": GOOD_WORKFLOW}, None) == (False, [], "")


@pytest.mark.parametrize("code,error", [(0, ""), (11, ""), (14, ""), (1, "zizmor exited 1")])
def test_zizmor_merges_mocked_json(monkeypatch, code, error):
    payload = [{"id": "test", "severity": "medium", "title": "example"}]

    def fake_run(command, cwd, capture_output, text, timeout, check):
        class Result:
            returncode = code
            stdout = json.dumps(payload)

        return Result()

    monkeypatch.setattr("localci.workflow_audit.shutil.which", lambda _: "/usr/bin/zizmor")
    monkeypatch.setattr("localci.workflow_audit.subprocess.run", fake_run)
    files = {".github/workflows/ci.yml": GOOD_WORKFLOW}
    assert run_zizmor(files, None) == (True, [] if error else payload, error)


def checks(*jobs, head="on: pull_request"):
    text = head + "\njobs:\n" + "\n".join(jobs)
    report = run_deterministic_audit({".github/workflows/ci.yml": text})
    return {check["id"]: check for check in report["checks"]}


@pytest.mark.parametrize(
    "step,status",
    [
        ("{uses: actions/setup-node@v4, with: {cache: npm}}", "pass"),
        ("{uses: actions/setup-python@v5, with: {cache: pip}}", "pass"),
        ("{uses: actions/setup-go@v5}", "pass"),
        ("{uses: actions/setup-go@v5, with: {cache: false}}", "fail"),
        ("{uses: actions/setup-node@v4}", "fail"),
        ("{run: echo hello}", "n_a"),
    ],
)
def test_dependency_caching_reads_the_setup_actions_cache_option(step, status):
    assert checks(f"  a: {{steps: [{step}]}}")["dependency_caching"]["status"] == status


def test_a_job_is_not_blamed_for_the_steps_of_a_later_job():
    result = checks("  lint: {steps: [{run: echo ok}]}", "  build: {steps: [{run: pip install x}]}")
    assert [f["job"] for f in result["dependency_caching"]["findings"]] == ["build"]


@pytest.mark.parametrize(
    "permissions,status",
    [
        ("read-all", "pass"),
        ("write-all", "fail"),
        ("{contents: write}", "fail"),
        ("{}", "pass"),
        (None, "fail"),
    ],
)
def test_permissions(permissions, status):
    head = "on: push" + (f"\npermissions: {permissions}" if permissions else "")
    result = checks("  a: {steps: [{run: echo ok}]}", head=head)
    assert result["least_privilege_permissions"]["status"] == status


def test_only_a_chain_of_jobs_gets_the_parallel_hint():
    job = "{steps: [{run: echo ok}]}"
    parallel = checks(*(f"  {name}: {job}" for name in "abc"))
    assert parallel["performance_hints"]["status"] == "pass"
    chain = checks(f"  a: {job}", "  b: {needs: a}", "  c: {needs: [b]}")
    assert chain["performance_hints"]["status"] == "fail"


def test_concurrency_shorthand_and_unreadable_files():
    assert checks("  a: {}", head="on: push\nconcurrency: ci")["concurrency_group"]["status"] == "pass"
    report = run_deterministic_audit({".github/workflows/bad.yml": "jobs: ["})
    assert report["checks"][0]["status"] == "fail" and report["score"]["percent"] == 0


def test_an_unpinned_reusable_workflow_is_reported():
    result = checks("  a: {uses: o/r/.github/workflows/x.yml@main}")
    assert result["pinned_actions"]["status"] == "fail"


def test_build_report_records_zizmor_flag(missing_zizmor):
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


def test_each_full_checkout_needs_its_own_comment():
    step = "    steps:\n      - uses: actions/checkout@v4\n        with:\n"
    result = checks(
        "  a:\n" + step + "          fetch-depth: 0  # full history for git log",
        "  b:\n    runs-on: x\n    env:\n      A: 1\n      B: 1\n      C: 1\n"
        + step
        + "          fetch-depth: 0",
    )
    assert [f["job"] for f in result["shallow_checkout"]["findings"]] == ["b"]


@pytest.mark.parametrize("config", [{"content": "/w=="}, [], {}])
def test_unreadable_zizmor_config_returns_validation_error(client, config):
    http, controller = client
    controller.github.request = AsyncMock(
        side_effect=[
            [{"type": "file", "name": "ci.yml", "path": ".github/workflows/ci.yml"}],
            {"content": "bmFtZTogQ0kK"},
            config,
        ]
    )
    response = http.post("/api/repos/o/r/workflow-audit")
    assert response.status_code == 422
    assert response.json()["detail"] == ".github/zizmor.yml must be a UTF-8 file"
