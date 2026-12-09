"""``myci doctor`` reports the editor state (plan 0003, W1.7; spec §5.3, D12)."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from localci.setup import doctor


def _run(tmp_path, monkeypatch, capsys, payload, *, code=0):
    seen = []

    def fake_run(args, **kwargs):
        seen.append(list(args))
        if "localci.editor_proxy" in args:
            text = (json.dumps(payload) + "\n") if payload is not None else ""
            return subprocess.CompletedProcess(args, code, text, "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr("localci.setup.runner.subprocess.run", fake_run)
    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        doctor.preflight,
        "run_preflight",
        lambda plan, target=None: SimpleNamespace(ok=True, missing=[], hints={}),
    )
    monkeypatch.setattr(doctor.gh_auth, "gh_auth_status", lambda plan: True)
    ok = doctor.run_doctor(tmp_path)
    return ok, capsys.readouterr().out, seen


@pytest.mark.parametrize(
    ("payload", "needle"),
    [
        ({"addon": True, "state": "ready", "detail": ""}, "ready"),
        (
            {"addon": True, "state": "not-running", "detail": "x"},
            "docker compose --profile mergecraft up -d editor",
        ),
        (
            {"addon": True, "state": "image-too-old", "detail": "x"},
            "scripts/build_review.sh",
        ),
        (
            {"addon": True, "state": "contract-mismatch", "detail": "x"},
            "Update my-ci",
        ),
        ({"addon": False, "state": "off", "detail": "x"}, "off"),
    ],
)
def test_the_doctor_row_names_each_state(tmp_path, monkeypatch, capsys, payload, needle):
    ok, out, _ = _run(tmp_path, monkeypatch, capsys, payload)
    assert ok is True
    assert "mergeCraft editor:" in out
    assert payload["state"] in out
    assert needle in out


def test_the_doctor_asks_the_state_command_through_compose(tmp_path, monkeypatch, capsys):
    _, _, seen = _run(tmp_path, monkeypatch, capsys, {"addon": True, "state": "ready", "detail": ""})
    [command] = [entry for entry in seen if "localci.editor_proxy" in entry]
    assert command[:6] == ["docker", "compose", "exec", "-T", "app", "python"]
    assert command[-3:] == ["-m", "localci.editor_proxy", "--state"]


def test_a_missing_answer_is_reported_without_failing_the_doctor(tmp_path, monkeypatch, capsys):
    ok, out, _ = _run(tmp_path, monkeypatch, capsys, None, code=1)
    assert ok is True
    assert "mergeCraft editor: unknown" in out


def test_the_image_too_old_row_names_the_rebuild_command(tmp_path, monkeypatch, capsys):
    """D7/spec §7.4: a stale review image is fixed by rebuilding it, and the row says so."""
    ok, out, _ = _run(tmp_path, monkeypatch, capsys, {"addon": True, "state": "image-too-old", "detail": "x"})
    assert ok is True
    assert (
        "mergeCraft editor: image-too-old. Rebuild it with scripts/build_review.sh, "
        "then start the editor service"
    ) in out
