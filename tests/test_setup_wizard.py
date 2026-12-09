"""Unit tests for the my-ci first-run setup wizard (no live network)."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from localci.setup import auth_gate, fly_experimental, gh_auth, preflight, webhooks
from localci.setup.auth_gate import append_env_lines
from localci.setup.config import (
    SetupConfig,
    ensure_webhook_secret,
    load_setup_config,
    save_setup_config,
    validate_setup_config,
    write_env_file,
)
from localci.setup.env_file import write_private_env_file
from localci.setup.redact import redact
from localci.setup.runner import CommandPlan
from localci.setup.targets.fly import FlyTarget
from localci.setup.targets.local import LocalTarget
from localci.setup.targets.tailscale import TailscaleTarget
from localci.setup.wizard import collect_config, run_setup


class RecordingPlan(CommandPlan):
    """CommandPlan that fakes subprocess results for gh/docker."""

    def __init__(self, *, dry_run: bool = False, responses: dict[tuple[str, ...], str] | None = None):
        super().__init__(dry_run=dry_run)
        self.responses = responses or {}

    def run(self, args, *, cwd=None, env=None, input_text=None, check=True, **kwargs):
        import subprocess

        self.commands.append(args)
        if self.dry_run:
            return subprocess.CompletedProcess(args, 0, "", "")
        key = tuple(args)
        if key in self.responses:
            return subprocess.CompletedProcess(args, 0, self.responses[key], "")
        if args[:2] == ["gh", "auth"] and args[2] == "status":
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:3] == ["gh", "auth", "token"]:
            return subprocess.CompletedProcess(args, 0, "fixture-gh-token-value\n", "")
        if args[:2] == ["gh", "api"]:
            if args[2].endswith("/hooks") and args[1] == "api":
                return subprocess.CompletedProcess(args, 0, "[]", "")
            if args[3:5] == ["-X", "POST"]:
                return subprocess.CompletedProcess(args, 0, '{"id":42}', "")
            return subprocess.CompletedProcess(args, 0, "{}", "")
        if args[:2] == ["docker", "compose"] and args[-1] == "version":
            return subprocess.CompletedProcess(args, 0, "compose version\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")


def test_preflight_missing_tools(tmp_path):
    plan = RecordingPlan()
    with patch("localci.setup.preflight.shutil.which", return_value=None):
        result = preflight.run_preflight(plan, target="tailscale")
    assert not result.ok
    assert "docker" in result.missing
    assert "gh" in result.hints


def test_preflight_compose_required():
    plan = RecordingPlan()
    with patch("localci.setup.preflight._has_compose", return_value=False):
        with patch("localci.setup.preflight.shutil.which", return_value="/usr/bin/docker"):
            result = preflight.run_preflight(plan)
    assert "compose" in result.missing


def test_gh_auth_login_dry_run_records_scopes():
    plan = CommandPlan(dry_run=True)
    gh_auth.gh_auth_login_interactive(plan)
    login_cmd = next(c for c in plan.commands if "login" in c)
    assert "repo,read:org,workflow" in login_cmd


def test_write_github_token_permissions(tmp_path):
    plan = RecordingPlan()
    path = gh_auth.write_github_token(plan, tmp_path)
    assert path.is_file()
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o600
    assert path.read_text().strip() == "fixture-gh-token-value"


def test_token_redaction():
    secret = "fixture-gh-token-value"
    shaped = "ghp_" + "fixturetokensecretvalue"
    text = f"failed: Authorization Bearer {shaped} and {secret}"
    assert secret not in redact(text, (secret,))
    assert shaped not in redact(text, ())


def test_config_file_permissions(tmp_path):
    config = SetupConfig(public_url="https://ci.example.com", tailscale_login="user@example.com")
    path = save_setup_config(tmp_path, config)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    loaded = load_setup_config(tmp_path)
    assert loaded is not None and loaded.public_url == config.public_url


def test_webhook_secret_permissions(tmp_path):
    config = SetupConfig()
    path = ensure_webhook_secret(tmp_path, config)
    assert path.stat().st_mode & 0o777 == 0o600


def test_webhook_upsert_idempotent(tmp_path):
    plan = RecordingPlan(
        responses={
            ("gh", "api", "repos/acme/widget/hooks"): json.dumps(
                [{"id": 9, "config": {"url": "https://ci.example.com/api/github/webhook"}}]
            )
        }
    )
    config = SetupConfig(public_url="https://ci.example.com", watch_repos=["acme/widget"])
    ensure_webhook_secret(tmp_path, config)
    webhooks.configure_webhooks(plan, config, tmp_path, dry_run_secret="sec")
    patch_cmds = [c for c in plan.commands if "PATCH" in c]
    assert patch_cmds
    assert not any("POST" in c for c in plan.commands if c[3:5] == ["-X", "POST"])


def test_local_target_dry_run_plan(tmp_path):
    plan = CommandPlan(dry_run=True)
    config = SetupConfig(build_review_image=False)
    lines = LocalTarget().deploy(plan, tmp_path, config)
    assert any("compose" in " ".join(c) for c in plan.commands)
    assert "up" in plan.commands[-1]
    assert lines


def test_tailscale_target_funnel_vs_serve():
    plan = CommandPlan(dry_run=True)
    config = SetupConfig(tailscale_exposure="funnel", build_review_image=False)
    TailscaleTarget().deploy(plan, Path("."), config)
    funnel_cmd = next(c for c in plan.commands if "funnel" in c)
    assert "--https=443" in funnel_cmd
    plan2 = CommandPlan(dry_run=True)
    config.tailscale_exposure = "serve"
    TailscaleTarget().deploy(plan2, Path("."), config)
    serve_cmd = next(c for c in plan2.commands if "serve" in c and "funnel" not in c)
    assert "--https=9443" in serve_cmd


def test_fly_target_dry_run_plan(tmp_path):
    plan = CommandPlan(dry_run=True)
    config = SetupConfig(public_url="https://myci.fly.dev", tailscale_login="a@example.com")
    FlyTarget().deploy(plan, tmp_path, config)
    assert (tmp_path / "fly.toml").is_file()
    assert any(cmd[:2] == ["flyctl", "deploy"] for cmd in plan.commands)


def test_non_interactive_collect(tmp_path, monkeypatch):
    monkeypatch.setenv("MYCI_SETUP_TARGET", "local")
    monkeypatch.setenv("MYCI_SETUP_URL", "https://ci.example.com")
    monkeypatch.setenv("MYCI_TAILSCALE_LOGIN", "operator@example.com")
    monkeypatch.setenv("MYCI_WATCH_REPOS", "acme/app,acme/other")
    config = collect_config(tmp_path, yes=True)
    assert config.target == "local"
    assert config.watch_repos == ["acme/app", "acme/other"]


def test_run_setup_non_interactive_dry_run(tmp_path, monkeypatch):
    (tmp_path / ".env.example").write_text(
        "LOCALCI_URL=x\nLOCALCI_HOST_LABEL=y\nLOCALCI_TAILSCALE_LOGIN=z\n", encoding="utf-8"
    )
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setenv("MYCI_SETUP_TARGET", "local")
    monkeypatch.setenv("MYCI_SETUP_URL", "https://ci.example.com")
    monkeypatch.setenv("MYCI_TAILSCALE_LOGIN", "operator@example.com")
    monkeypatch.setenv("MYCI_BUILD_REVIEW", "0")
    monkeypatch.chdir(tmp_path)

    tools = {"git", "gh", "docker", "docker-compose"}

    def which(name):
        return f"/bin/{name}" if name in tools else None

    with patch("localci.setup.preflight.shutil.which", side_effect=which):
        with patch("localci.setup.wizard.gh_auth.gh_auth_status", return_value=True):
            with patch("localci.setup.wizard.gh_auth.write_github_token") as write_token:
                write_token.return_value = tmp_path / "runtime" / "github-token"
                with patch("localci.setup.wizard.target_for_name") as target:
                    target.return_value.deploy = lambda *a, **k: ["ok"]
                    plan = run_setup(
                        tmp_path,
                        yes=True,
                        dry_run=True,
                        skip_deploy=False,
                        target="local",
                    )
    assert plan.dry_run
    assert load_setup_config(tmp_path) is None


def test_gh_auth_missing_triggers_login_command():
    plan = CommandPlan(dry_run=True)

    def fake_status(command_plan, *, hostname="github.com"):
        return False

    with patch.object(gh_auth, "gh_auth_status", fake_status):
        assert not gh_auth.gh_auth_status(plan)
    gh_auth.gh_auth_login_interactive(plan)
    assert plan.commands[-1][2] == "login"


def test_write_env_preserves_example_keys(tmp_path):
    (tmp_path / ".env.example").write_text(
        "LOCALCI_URL=old\nLOCALCI_HOST_LABEL=old\nLOCALCI_TAILSCALE_LOGIN=old\nLOCALCI_NESTED_DNS=\n",
        encoding="utf-8",
    )
    config = SetupConfig(
        public_url="https://new.example.com", tailscale_login="n@example.com", host_label="w"
    )
    write_env_file(tmp_path, config)
    text = (tmp_path / ".env").read_text()
    assert "LOCALCI_URL=https://new.example.com" in text
    assert "LOCALCI_NESTED_DNS=" in text


def test_write_env_merge_keeps_auth_keys(tmp_path):
    (tmp_path / ".env").write_text(
        "LOCALCI_URL=https://old.example.com\n"
        "MYCI_AUTH_ENABLED=true\n"
        "MYCI_SESSION_SECRET=fixture-session-secret\n"
        "MYCI_GITHUB_CLIENT_ID=fixture-client\n",
        encoding="utf-8",
    )
    config = SetupConfig(public_url="https://new.example.com", tailscale_login="u@example.com")
    write_env_file(tmp_path, config)
    text = (tmp_path / ".env").read_text()
    assert "LOCALCI_URL=https://new.example.com" in text
    assert "MYCI_SESSION_SECRET=fixture-session-secret" in text
    assert "MYCI_GITHUB_CLIENT_ID=fixture-client" in text


def test_dry_run_skips_env_and_runtime_writes(tmp_path, monkeypatch):
    (tmp_path / ".env.example").write_text(
        "LOCALCI_URL=x\nLOCALCI_HOST_LABEL=y\nLOCALCI_TAILSCALE_LOGIN=z\n",
        encoding="utf-8",
    )
    (tmp_path / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setenv("MYCI_SETUP_TARGET", "local")
    monkeypatch.setenv("MYCI_SETUP_URL", "https://ci.example.com")
    monkeypatch.setenv("MYCI_TAILSCALE_LOGIN", "operator@example.com")
    monkeypatch.setenv("MYCI_BUILD_REVIEW", "0")
    monkeypatch.chdir(tmp_path)

    def which(name):
        return f"/bin/{name}" if name in {"git", "gh", "docker"} else None

    with patch("localci.setup.preflight.shutil.which", side_effect=which):
        with patch("localci.setup.wizard.gh_auth.gh_auth_status", return_value=True):
            with patch("localci.setup.wizard.gh_auth.write_github_token") as write_token:
                write_token.return_value = tmp_path / "runtime" / "github-token"
                with patch("localci.setup.wizard.target_for_name") as target_factory:
                    target_factory.return_value.deploy = lambda *a, **k: ["ok"]
                    run_setup(tmp_path, yes=True, dry_run=True, target="local")
    assert not (tmp_path / ".env").exists()
    assert not (tmp_path / "runtime" / "myci-setup.json").exists()


def test_validate_config_rejects_unknown_target():
    with pytest.raises(SystemExit):
        validate_setup_config(SetupConfig(target="kubernetes"))


def test_validate_config_rejects_bad_tailscale_exposure():
    with pytest.raises(SystemExit):
        validate_setup_config(SetupConfig(target="tailscale", tailscale_exposure="public"))


def test_env_file_written_mode_0600(tmp_path):
    path = tmp_path / ".env"
    write_private_env_file(path, "MYCI_SESSION_SECRET=fixture-secret\n")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_env_file_tightens_existing_permissions(tmp_path):
    path = tmp_path / ".env"
    path.write_text("LOCALCI_URL=http://localhost\n", encoding="utf-8")
    path.chmod(0o644)
    write_env_file(
        tmp_path,
        SetupConfig(public_url="https://ci.example.com", tailscale_login="u@example.com"),
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_append_env_lines_sets_mode_0600(tmp_path):
    append_env_lines(tmp_path, {"MYCI_ADMIN_PASSWORD": "fixture-only-password"})
    assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600


def test_funnel_auth_gate_dry_run_does_not_raise(tmp_path, monkeypatch):
    config = SetupConfig(target="tailscale", tailscale_exposure="funnel")
    monkeypatch.setenv("MYCI_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("MYCI_ADMIN_PASSWORD", "fixture-only-password")
    with patch.object(auth_gate, "dashboard_auth_supported", return_value=True):
        auth_gate.gate_tailscale_exposure(
            tmp_path, config, yes=True, accept_public_funnel=False, dry_run=True
        )


def test_write_github_token_dry_run_skips_runtime_dir(tmp_path):
    plan = CommandPlan(dry_run=True)
    gh_auth.write_github_token(plan, tmp_path)
    assert not (tmp_path / "runtime").exists()


def test_fly_requires_accept_experimental_with_yes():
    with pytest.raises(SystemExit):
        fly_experimental.gate_fly_deploy(yes=True, accept_experimental=False)


def test_funnel_public_without_auth_requires_flag(tmp_path):
    config = SetupConfig(target="tailscale", tailscale_exposure="funnel")
    with patch.object(auth_gate, "dashboard_auth_supported", return_value=False):
        with pytest.raises(SystemExit):
            auth_gate.gate_tailscale_exposure(tmp_path, config, yes=True, accept_public_funnel=False)
        auth_gate.gate_tailscale_exposure(tmp_path, config, yes=True, accept_public_funnel=True)


def test_funnel_requires_login_when_auth_supported(tmp_path, monkeypatch):
    config = SetupConfig(target="tailscale", tailscale_exposure="funnel")
    monkeypatch.setenv("MYCI_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("MYCI_ADMIN_PASSWORD", "fixture-only-password")
    with patch.object(auth_gate, "dashboard_auth_supported", return_value=True):
        auth_gate.gate_tailscale_exposure(
            tmp_path,
            config,
            yes=True,
            accept_public_funnel=False,
        )
    assert auth_gate.dashboard_auth_ready(tmp_path)


def test_serve_offers_login_when_auth_supported(tmp_path):
    config = SetupConfig(target="tailscale", tailscale_exposure="serve")
    with patch.object(auth_gate, "dashboard_auth_supported", return_value=True):
        with patch.object(auth_gate, "offer_dashboard_login", return_value=False) as offer:
            auth_gate.gate_tailscale_exposure(tmp_path, config, yes=True, accept_public_funnel=False)
            offer.assert_called_once()


class EditorPlan(CommandPlan):
    """A non-dry plan whose editor state command and editor start have chosen exits."""

    def __init__(self, *, addon_exit: int = 0, editor_exit: int = 0):
        super().__init__(dry_run=False)
        self.addon_exit = addon_exit
        self.editor_exit = editor_exit

    def run(self, args, *, cwd=None, env=None, input_text=None, check=True, **kwargs):
        import subprocess

        self.commands.append(args)
        if "localci.editor_proxy" in args:
            return subprocess.CompletedProcess(args, self.addon_exit, "", "")
        if args[-1] == "editor":
            return subprocess.CompletedProcess(args, self.editor_exit, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")


def _editor_commands(plan):
    return [
        command for command in plan.commands if "localci.editor_proxy" in command or command[-1] == "editor"
    ]


def test_local_target_starts_the_editor_only_when_the_add_on_is_on(tmp_path):
    config = SetupConfig(build_review_image=False)
    on = EditorPlan(addon_exit=0)
    LocalTarget().deploy(on, tmp_path, config)
    assert ["docker", "compose", "--profile", "mergecraft", "up", "-d", "editor"] in on.commands
    assert [
        "docker",
        "compose",
        "exec",
        "-T",
        "app",
        "python",
        "-m",
        "localci.editor_proxy",
        "--state",
        "--require-addon",
    ] in on.commands

    off = EditorPlan(addon_exit=3)
    lines = LocalTarget().deploy(off, tmp_path, config)
    assert lines
    assert ["docker", "compose", "--profile", "mergecraft", "up", "-d", "editor"] not in off.commands
    assert not [command for command in off.commands if command[-1] == "editor"]


def test_local_target_survives_an_editor_that_will_not_start(tmp_path):
    config = SetupConfig(build_review_image=False)
    plan = EditorPlan(addon_exit=0, editor_exit=1)
    lines = LocalTarget().deploy(plan, tmp_path, config)
    assert lines
    assert ["docker", "compose", "--profile", "mergecraft", "up", "-d", "editor"] in plan.commands


def test_a_dry_run_records_neither_editor_command(tmp_path):
    plan = CommandPlan(dry_run=True)
    config = SetupConfig(build_review_image=False)
    LocalTarget().deploy(plan, tmp_path, config)
    assert _editor_commands(plan) == []


def test_local_target_reports_a_failed_editor_state_question(tmp_path, capsys):
    config = SetupConfig(build_review_image=False)
    plan = EditorPlan(addon_exit=1)
    lines = LocalTarget().deploy(plan, tmp_path, config)
    assert lines
    assert not [command for command in plan.commands if command[-1] == "editor"]
    assert "docker compose --profile mergecraft up -d editor" in capsys.readouterr().err


def test_local_target_is_silent_when_the_add_on_is_off(tmp_path, capsys):
    config = SetupConfig(build_review_image=False)
    LocalTarget().deploy(EditorPlan(addon_exit=3), tmp_path, config)
    assert capsys.readouterr().err == ""
