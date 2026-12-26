"""Runtime privilege boundaries and isolated provider transport."""

from pathlib import Path

import httpx
import pytest
import yaml


def test_separate_runtime_targets():
    services = yaml.safe_load(Path("compose.yaml").read_text())["services"]
    dockerfile = Path("Dockerfile").read_text()
    assert services["app"]["build"]["target"] == "dashboard"
    assert services["worker"]["build"]["target"] == "executor"
    shared, stages = dockerfile.split("FROM runtime AS executor")
    executor, dashboard = stages.split("FROM runtime AS dashboard")
    assert "smoke.py" in executor and "smoke" not in shared + dashboard
    assert "USER 10002:10001" in dashboard
    assert services["app"]["cap_drop"] == ["ALL"]
    assert services["app"]["depends_on"]["runtime-init"]["condition"] == "service_completed_successfully"


async def test_review_launch_boundary(tmp_path, monkeypatch):
    from test_runner_regressions import ReviewFlow

    flow = ReviewFlow(tmp_path, monkeypatch)
    row = await flow.execute()
    assert row["state"] == "success"
    create = next(args for args in flow.calls if args[:2] == ("docker", "create"))
    assert {
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=mergecraft",
    } <= set(create)
    assert not {"--mount", "-v", "--privileged"}.intersection(create)
    assert Path("Dockerfile.review").read_text().rstrip().endswith("USER mergecraft")


@pytest.mark.parametrize("actual", ["", "bridge false 0 mergecraft", "none true 0 root"])
async def test_missing_isolation_never_starts_review(tmp_path, monkeypatch, actual):
    from test_runner_regressions import ReviewFlow

    flow = ReviewFlow(tmp_path, monkeypatch)

    async def command(*args, **kwargs):
        if args[:2] == ("docker", "inspect"):
            return 0, actual
        return await flow.command(*args, **kwargs)

    flow.runner.command = command
    row = await flow.execute({"review": True})
    assert row["state"] == "error" and "isolation" in row["message"]
    assert not any(args[:2] == ("docker", "start") for args in flow.calls)


async def test_provider_relay_permits_only_selected_model_and_path():
    from localci.runtime_users import ReviewRelay

    calls = []

    def fixture(request):
        calls.append(request)
        return httpx.Response(200, content=b"fixture-result")

    relay = ReviewRelay(
        {"models": ["openai/gpt-5"]},
        {"OPENAI_API_KEY": "fixture-only", "ANTHROPIC_API_KEY": "other-fixture"},
        pipeline=False,
    )
    assert relay.environment == {"OPENAI_API_KEY": "worker-relay"}
    relay.routes["openai/gpt-5"].transport = httpx.MockTransport(fixture)
    body = b'{"model":"gpt-5"}'
    for path in ("/openai/v1/files", "/anthropic/v1/messages", "/openai/https://example.com"):
        assert (await relay.post(path, body))[0] == 403
    assert (await relay.post("/openai/v1/responses", b'{"model":"other"}'))[0] == 403
    assert (await relay.post("/openai/v1/responses", body))[2] == b"fixture-result"
    assert len(calls) == 1
    assert str(calls[0].url) == "https://api.openai.com/v1/responses"
    assert calls[0].headers["authorization"] == "Bearer fixture-only"


def test_repeated_model_must_have_unambiguous_credentials():
    from localci.runtime_users import ReviewRelay

    names = ["LOCALCI_REVIEW_KEY_0_0", "LOCALCI_REVIEW_KEY_1_0"]
    config = {"agents": {name: {"modelChain": ["openai/gpt-5"], "credentialEnv": [name]} for name in names}}
    secrets = dict.fromkeys(names, "fixture-only")
    relay = ReviewRelay(config, secrets, pipeline=True)
    assert set(relay.environment) == {*names, "OPENAI_API_KEY"}
    secrets[names[1]] = "second-fixture"
    with pytest.raises(ValueError, match="one credential"):
        ReviewRelay(config, secrets, pipeline=True)


def test_archive_ownership_preserves_links_without_following_them(tmp_path):
    import tarfile

    from localci.runtime_users import pack_review

    root = tmp_path / "repo"
    root.mkdir()
    (tmp_path / "outside").write_text("private fixture")
    (root / "link").symlink_to(tmp_path / "outside")
    (root / "script").write_text("fixture")
    (root / "script").chmod(0o755)
    archive = tmp_path / "review.tar"
    pack_review(root, archive)
    with tarfile.open(archive) as tar:
        assert tar.getmember("review/link").issym()
        assert tar.getmember("review/script").mode == 0o700
        assert all(m.uid == m.gid == 10001 for m in tar.getmembers())
    assert b"private fixture" not in archive.read_bytes()


def test_migration_preserves_key_and_rejects_linked_private_files(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet

    from localci import runtime_users_init as migration

    monkeypatch.setattr(migration.os, "fchown", lambda *a: None)
    root = tmp_path / "data"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"fixture-token")
    target = tmp_path / "token"
    key = Fernet.generate_key()
    (root / "encryption.key").write_bytes(key)
    (root / "localci.db").write_bytes(b"existing fixture")
    migration.initialize(root, source, target)
    migration.initialize(root, source, target)
    assert target.read_bytes() == source.read_bytes()
    assert target.stat().st_mode & 0o777 == 0o600
    assert (root / "encryption.key").read_bytes() == key
    (root / "encryption.key").unlink()
    with pytest.raises(RuntimeError, match="missing"):
        migration.initialize(root, source, target)
    (root / "encryption.key").symlink_to(source)
    with pytest.raises(RuntimeError, match="private"):
        migration.initialize(root, source, target)


def test_opencode_wrapper_routes_config_and_requires_it(monkeypatch):
    import json
    import os
    import runpy
    import sys

    wrapper = "localci/runtime_users_opencode.py"
    monkeypatch.setattr(sys, "argv", ["opencode", "run", "fixture"])
    monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)
    with pytest.raises(SystemExit, match="requires.*OPENCODE_CONFIG_CONTENT"):
        runpy.run_path(wrapper)
    endpoint = "http://127.0.0.1:18765/openai/v1"
    monkeypatch.setenv(
        "OPENCODE_CONFIG_CONTENT", json.dumps({"provider": {"openai": {"options": {"timeout": 3000}}}})
    )

    def endpoints(path):
        assert str(path) == "/control/endpoints.json"
        return json.dumps({"openai": endpoint})

    monkeypatch.setattr(Path, "read_text", endpoints)
    calls = []

    def exec_stub(path, args):
        calls.append((path, args, json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])))

    monkeypatch.setattr(os, "execv", exec_stub)
    runpy.run_path(wrapper)
    [(binary, args, config)] = calls
    assert binary == "/usr/local/bin/opencode" and args == ["opencode", "run", "fixture"]
    assert config["provider"]["openai"]["options"] == {
        "timeout": 3000,
        "baseURL": endpoint,
        "apiKey": "worker-relay",
    }


def test_repeat_init_recovers_interrupted_artifacts_without_following_links(tmp_path, monkeypatch):
    import os

    from localci import runtime_users_init as migration

    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(migration, "DASHBOARD", root.stat().st_uid)
    changed = set()
    monkeypatch.setattr(os, "fchown", lambda fd, *args: changed.add(os.fstat(fd).st_ino))

    def record(name, uid, gid, *, dir_fd, follow_symlinks):
        assert not follow_symlinks
        changed.add(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_ino)

    monkeypatch.setattr(os, "chown", record)
    source = tmp_path / "source"
    source.write_bytes(b"fixture")
    migration.initialize(root, source, tmp_path / "token")
    nested = root / "artifacts" / "interrupted" / "ci"
    nested.mkdir(parents=True)
    (nested / "report").write_text("test")
    outside = tmp_path / "outside"
    outside.write_text("unchanged")
    (nested / "hard").hardlink_to(outside)
    (nested / "sym").symlink_to(outside)
    (nested / "dir").symlink_to(tmp_path, target_is_directory=True)
    changed.clear()
    migration.initialize(root, source, tmp_path / "token")
    assert {nested.stat().st_ino, (nested / "report").stat().st_ino} <= changed
    assert outside.stat().st_ino not in changed and tmp_path.stat().st_ino not in changed


@pytest.mark.parametrize("frame", [b"bad json", b'["/path","%%%"]', b"{}", b"x" * 129, None])
async def test_relay_closes_bridge_on_eof_or_invalid_input(frame):
    import asyncio
    import base64
    import json
    from unittest.mock import AsyncMock, Mock

    from localci.runtime_users import ReviewRelay

    relay = ReviewRelay({"models": ["openai/gpt-5"]}, {"OPENAI_API_KEY": "fixture"}, pipeline=False)
    relay.post = AsyncMock(return_value=(200, "application/json", b"ok"))
    reader = asyncio.StreamReader(limit=128)
    writer = Mock()
    writer.drain = AsyncMock()
    if frame is None:
        reader.feed_data(b'["/openai/v1/responses","e30="]\n')
        reader.feed_eof()
        await asyncio.wait_for(relay.serve(reader, writer), 1)
        relay.post.assert_awaited_once_with("/openai/v1/responses", b"{}")
        assert json.loads(writer.write.call_args.args[0]) == [
            200,
            "application/json",
            base64.b64encode(b"ok").decode(),
        ]
    else:
        reader.feed_data(frame + b"\n")
        with pytest.raises(RuntimeError, match="Invalid isolated review relay frame"):
            await asyncio.wait_for(relay.serve(reader, writer), 1)
        relay.post.assert_not_awaited()
    writer.close.assert_called_once()
