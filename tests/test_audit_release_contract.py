"""Release producer checks use synthetic identities and never publish."""

import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

VERSION = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
REF = f"refs/tags/v{VERSION}"
SHA = "a" * 40


def test_runtime_targets_exist():
    base = yaml.safe_load(Path("compose.yaml").read_text())["services"]
    assert base["app"]["build"]["target"] == "dashboard"
    assert base["worker"]["build"]["target"] == "executor"
    assert base["runtime-init"]["image"] == base["worker"]["image"]


@pytest.mark.parametrize(
    "ref,protected,source,tested",
    [
        ("refs/heads/main", "true", SHA, SHA),
        ("refs/tags/v9.9.9", "true", SHA, SHA),
        (REF, "false", SHA, SHA),
        (REF, "true", SHA, "b" * 40),
        (REF, "true", SHA[:7], SHA[:7]),
    ],
)
def test_refusals(ref, protected, source, tested):
    from scripts.release_contract import validate

    with pytest.raises(ValueError):
        validate(ref, protected, source, tested)


@pytest.mark.parametrize(
    "version,locked,valid",
    [
        ("0.0.1a", "0.0.1a0", True),
        ("1.2.3rc2", "1.2.3rc2", True),
        ("1.2.3", "1.2.3", True),
        ("0.0.1a", "0.0.1a", False),
        ("1.2.3-alpha", "1.2.3a0", False),
    ],
)
def test_pre_release_versions(tmp_path, monkeypatch, version, locked, valid):
    from scripts.release_contract import validate

    monkeypatch.chdir(tmp_path)
    Path("pyproject.toml").write_text(f'[project]\nversion = "{version}"\n')
    Path("uv.lock").write_text(f'[[package]]\nname = "localci"\nversion = "{locked}"\n')
    notes = "".join(f"### {t}\n\nText.\n" for t in ("Upgrade", "Data compatibility", "Rollback"))
    Path("CHANGELOG.md").write_text(f"## v{version}\n\n{notes}")
    if valid:
        assert validate(f"refs/tags/v{version}", "true", SHA, SHA).startswith(f"## v{version}")
    else:
        with pytest.raises(ValueError):
            validate(f"refs/tags/v{version}", "true", SHA, SHA)


def test_release_workflow():
    workflow = yaml.load(Path(".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader)
    assert workflow["on"] == {"push": {"tags": ["v*"]}}
    assert workflow["permissions"] == {"contents": "read"}
    verify, release = workflow["jobs"]["verify"], workflow["jobs"]["release"]
    assert "permissions" not in verify
    assert release["needs"] == "verify" and release["environment"] == "release"
    assert release["permissions"] == {"contents": "write", "packages": "write"}
    assert "github.ref_protected" in verify["if"] and "github.event.created" in verify["if"]
    for job in (verify, release):
        commands = "\n".join(step.get("run", "") for step in job["steps"])
        assert "origin/main" in commands and "release_contract.py" in commands
        assert "$GITHUB_REF^{commit}" in commands
    assert (
        commands.index("release_contract.py") < commands.index("docker run") < commands.index("docker login")
    )
    assert commands.index("docker run") < commands.index("docker push") < commands.index("gh release create")


def test_notes_and_lock_must_match(tmp_path, monkeypatch):
    from scripts.release_contract import validate

    assert validate(REF, "true", SHA, SHA).startswith(f"## v{VERSION}\n")
    for filename in ("pyproject.toml", "uv.lock", "CHANGELOG.md"):
        (tmp_path / filename).write_bytes(Path(filename).read_bytes())
    monkeypatch.chdir(tmp_path)
    changelog = Path("CHANGELOG.md")
    original = changelog.read_text()
    for broken in (
        original * 2,
        original.replace("### Rollback", "### Other"),
        original.replace(VERSION, "9.9.9"),
    ):
        changelog.write_text(broken)
        with pytest.raises(ValueError, match="changelog|notes"):
            validate(REF, "true", SHA, SHA)
    changelog.write_text(original)
    Path("uv.lock").write_text("package = []")
    with pytest.raises(ValueError, match="lock"):
        validate(REF, "true", SHA, SHA)


def test_candidate_and_rollback(tmp_path):
    """Serve synthetic manifests by digest only. No daemon, credentials or uploads."""
    import hashlib
    import shutil
    import sqlite3
    import threading
    from contextlib import closing
    from http.client import HTTPConnection
    from http.server import BaseHTTPRequestHandler, HTTPServer

    manifests = {}

    class Registry(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in manifests:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.oci.image.manifest.v1+json")
            self.end_headers()
            self.wfile.write(manifests[self.path])

    with HTTPServer(("127.0.0.1", 0), Registry) as server:
        registry = f"127.0.0.1:{server.server_port}"

        def pair(revision):
            result = {"RELEASE_REGISTRY": registry}
            for target in ("dashboard", "executor"):
                body = json.dumps(
                    {
                        "schemaVersion": 2,
                        "annotations": {"org.opencontainers.image.revision": revision},
                        "target": target,
                    }
                ).encode()
                digest = hashlib.sha256(body).hexdigest()
                manifests[f"/v2/{target}/manifests/sha256:{digest}"] = body
                result[f"{target.upper()}_DIGEST"] = digest
            return result

        def deploy(images, revision):
            env = {"PATH": os.environ["PATH"], "LOCALCI_TAILSCALE_LOGIN": "fixture", **images}
            command = [
                "docker",
                "compose",
                "--env-file",
                os.devnull,
                "-f",
                "compose.yaml",
                "-f",
                "compose.release.yaml",
                "config",
                "--format",
                "json",
            ]
            services = json.loads(subprocess.check_output(command, env=env))["services"]
            for name, target in (("app", "dashboard"), ("worker", "executor"), ("runtime-init", "executor")):
                service = services[name]
                assert "build" not in service and service["pull_policy"] == "missing"
                digest = images[f"{target.upper()}_DIGEST"]
                assert service["image"] == f"{registry}/{target}@sha256:{digest}"
                with closing(HTTPConnection(registry, timeout=3)) as client:
                    client.request("GET", f"/v2/{target}/manifests/sha256:{digest}")
                    body = client.getresponse().read()
                assert hashlib.sha256(body).hexdigest() == digest
                assert json.loads(body)["annotations"]["org.opencontainers.image.revision"] == revision

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            old = "b" * 40
            previous, candidate = pair(old), pair(SHA)
            volume = tmp_path / "volume"
            volume.mkdir()
            database = volume / "state.db"
            deploy(previous, old)
            with closing(sqlite3.connect(database)) as db:
                db.execute("CREATE TABLE state (value TEXT)")
                db.execute("INSERT INTO state VALUES ('preserved')")
                db.commit()
            shutil.copytree(volume, tmp_path / "backup")
            deploy(candidate, SHA)
            with closing(sqlite3.connect(database)) as db:
                db.execute("DROP TABLE state")
            with pytest.raises(subprocess.CalledProcessError):
                deploy({**candidate, "EXECUTOR_DIGEST": ""}, SHA)
            volume.rename(tmp_path / "quarantine")
            shutil.copytree(tmp_path / "backup", volume)
            deploy(previous, old)
            with closing(sqlite3.connect(database)) as db:
                assert db.execute("SELECT value FROM state").fetchall() == [("preserved",)]
        finally:
            server.shutdown()
            thread.join()
