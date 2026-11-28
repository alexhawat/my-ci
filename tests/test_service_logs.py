import logging
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from localci import service_logs, updater
from localci.app import create_app

OWNER = {"Tailscale-User-Login": "owner@example.com"}


def test_logs_are_private_with_bounded_preview_and_full_download(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", OWNER["Tailscale-User-Login"])
    monkeypatch.setattr(service_logs, "PREVIEW_BYTES", 12)
    app = create_app(tmp_path)
    directory = tmp_path / "service-logs"
    directory.mkdir()
    (directory / "dashboard.log.1").write_text("old event\n")
    (directory / "dashboard.log").write_text("latest line\n")
    (directory / "worker.log").write_text("worker line\n")
    updater.save(app.state.controller.store, {"log": "fetch https://owner:private@example.com/repo\n"})

    with TestClient(app) as client:
        assert client.get("/api/logs").status_code == 403
        assert client.get("/api/logs?download=true").status_code == 403
        assert client.get("/api/logs/runs").status_code == 403

        response = client.get("/api/logs", params={"source": "dashboard"}, headers=OWNER)
        assert response.json() == {"text": "latest line\n", "truncated": True}
        assert response.headers["Cache-Control"] == "no-store"

        response = client.get("/api/logs?download=true", headers=OWNER)
        assert response.headers["Content-Disposition"] == 'attachment; filename="my-ci-all-logs.log"'
        assert "old event\nlatest line\n" in response.text
        assert "worker line" in response.text
        assert "https://[redacted]@example.com/repo" in response.text
        assert "owner:private" not in response.text


def test_retained_log_formatter_omits_exception_values_and_scrubs_tokens():
    logger = logging.getLogger("localci.test")
    formatter = service_logs.ServiceFormatter("%(message)s")
    try:
        raise ValueError("private-request-value")
    except ValueError:
        record = logger.makeRecord(
            logger.name,
            logging.ERROR,
            __file__,
            1,
            f"GitHub request failed with ghp_{'x' * 25}",
            (),
            sys.exc_info(),
        )
        record.exc_text = "unfiltered private-request-value"

    text = formatter.format(record)
    assert "GitHub request failed with [redacted]" in text
    assert f"ValueError: {Path(__file__).name}" in text
    assert "private-request-value" not in text


def test_export_includes_workflow_logs_without_following_symlinks(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_TAILSCALE_LOGIN", OWNER["Tailscale-User-Login"])
    app = create_app(tmp_path)
    store = app.state.controller.store
    run_ids = [f"{i:032x}" for i in range(51)]
    for attempt, rid in enumerate(run_ids, 1):
        store.execute(
            "INSERT INTO runs (id,repo,pr,head,base,attempt,state,created,started,snapshot,config) "
            "VALUES (?, 'o/r', 1, 'head', 'base', ?, 'success', ?, 1, '{}', '{}')",
            (rid, attempt, attempt),
        )
    directory = tmp_path / "logs"
    directory.mkdir()
    (directory / f"{run_ids[0]}.log").write_text(
        "old workflow output\n" + "x" * service_logs.PREVIEW_BYTES + "recent workflow output\n"
    )
    (directory / f"{run_ids[-1]}.log").write_text("latest workflow output\n")
    private = tmp_path / "private.txt"
    private.write_text("private-file-contents")
    (directory / f"{run_ids[1]}.log").symlink_to(private)

    with TestClient(app) as client:
        assert client.get("/api/logs/export").status_code == 403
        page = client.get("/api/logs/runs", headers=OWNER).json()
        assert page["more"] and len(page["runs"]) == 50
        older = client.get("/api/logs/runs?offset=50", headers=OWNER).json()
        assert not older["more"] and [run["id"] for run in older["runs"]] == [run_ids[0]]
        response = client.get("/api/logs/export", headers=OWNER)
        assert response.headers["Content-Disposition"] == 'attachment; filename="my-ci-retained-logs.log"'
        assert "old workflow output" in response.text
        assert "latest workflow output" in response.text
        assert "Unable to read retained log" in response.text
        assert "private-file-contents" not in response.text

        preview = client.get(f"/api/runs/{run_ids[0]}/log", headers=OWNER)
        assert len(preview.content) == service_logs.PREVIEW_BYTES
        assert "old workflow output" not in preview.text
        assert "recent workflow output" in preview.text
        individual = client.get(f"/api/runs/{run_ids[0]}/download-log", headers=OWNER)
        assert "old workflow output" in individual.text
        assert "recent workflow output" in individual.text
        blocked_preview = client.get(f"/api/runs/{run_ids[1]}/log", headers=OWNER)
        assert blocked_preview.status_code == 404
        blocked_download = client.get(f"/api/runs/{run_ids[1]}/download-log", headers=OWNER)
        assert blocked_download.text == "Retained run log is unavailable"
