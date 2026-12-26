"""The editor service is spec §5.1 verbatim (plan 0003, W1.2; D1-D2)."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def compose() -> dict:
    return yaml.safe_load((ROOT / "compose.yaml").read_text())


def editor() -> dict:
    return compose()["services"]["editor"]


def test_the_editor_service_is_the_spec_lines_verbatim():
    service = editor()
    assert service["image"] == "localci-review:1"
    assert service["profiles"] == ["mergecraft"]
    assert service["entrypoint"] == [
        "mergecraft",
        "friend",
        "--hosted",
        "--socket",
        "/run/editor/friend.sock",
        "--token-file",
        "/run/editor/token",
        "--frame-ancestor",
        "${LOCALCI_URL:-http://localhost:8787}",
    ]
    assert service["user"] == "mergecraft"
    assert service["network_mode"] == "none"
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert service["tmpfs"] == ["/tmp:size=64m,mode=1777"]
    assert service["volumes"] == ["editor-run:/run/editor"]
    assert str(service["mem_limit"]) == "512m"
    assert float(service["cpus"]) == 1
    assert service["pids_limit"] == 128
    assert service["restart"] == "unless-stopped"


def test_the_editor_gets_nothing_but_its_own_volume():
    service = editor()
    for forbidden in ("environment", "env_file", "secrets", "ports", "privileged", "build"):
        assert forbidden not in service, f"editor must not define {forbidden}"
    assert all("docker.sock" not in volume for volume in service["volumes"])
    assert all("localci-data" not in volume for volume in service["volumes"])
    assert all("github-token" not in volume for volume in service["volumes"])


def test_only_the_app_mounts_the_editor_run_volume_read_only():
    services = compose()["services"]
    mounters = []
    for name, service in services.items():
        for volume in service.get("volumes", []):
            if isinstance(volume, str):
                source, target, *options = volume.split(":")
                read_only = "ro" in options
            else:
                source, target = volume["source"], volume["target"]
                read_only = volume.get("read_only", False)
            if source == "editor-run":
                mounters.append((name, target, read_only))
    assert sorted(mounters) == [("app", "/run/editor", True), ("editor", "/run/editor", False)]
    assert "editor-run" in compose()["volumes"]


def test_the_review_image_creates_the_directory_with_the_editor_owner():
    dockerfile = (ROOT / "Dockerfile.review").read_text()
    assert "RUN install -d -o mergecraft -g mergecraft -m 0750 /run/editor" in dockerfile


def test_the_app_image_does_not_seed_the_editor_volume():
    # The app mounts editor-run first. Its image must leave /run/editor absent so the
    # volume stays empty and Docker copies the editor image's mergecraft owner into it.
    assert "/run/editor" not in (ROOT / "Dockerfile").read_text()
