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


GO = "opencode-go/deepseek-v4.1-flash"
GO_BASE = "/opencode-go/inference/go/openai/v1"

GO_SLOT = {"LLM_PROVIDER_1": "opencode-go", "LLM_PROVIDER_1_API_KEY": "fixture"}


def go_config(*models, **entry):
    providers = [{"label": "opencode-go", "envIndex": 1, "authKind": "api_key", **entry}]
    return {"models": list(models), "providers": [*providers, {"label": "mistral", "envIndex": 3}]}


async def test_opencode_go_uses_the_registered_key_and_only_its_own_endpoint():
    from localci.runtime_users import ReviewRelay

    calls = []

    def fixture(request):
        calls.append(request)
        return httpx.Response(200, json={"echo": "fixture-go", "usage": {"prompt_tokens": 3}})

    keys = {"LLM_PROVIDER_1_API_KEY": "fixture-go", "LLM_PROVIDER_3_API_KEY": "fixture-mistral"}
    config = go_config(GO, "mistral/fallback")
    config["agents"] = {
        "reviewer": {"modelChain": [GO, "mistral/fallback"]},
        "verifier": {"modelChain": ["mistral/fallback"]},
        "lens": {"modelChain": ["mistral/fallback", GO], "credentialEnv": ["A", "B"]},
    }
    relay = ReviewRelay(config, keys, pipeline=False)
    assert config["models"] == [GO]
    assert [agent["modelChain"] for agent in config["agents"].values()] == [
        [GO],
        ["mistral/fallback"],
        ["mistral/fallback", GO],
    ]
    assert relay.skipped == ["mistral/fallback"] and set(relay.routes) == {GO}
    assert relay.environment == dict.fromkeys(
        ["LLM_PROVIDER_1_API_KEY", "OPENCODE_GO_API_KEY"], "worker-relay"
    )
    assert relay.endpoints() == {"opencode-go": "http://127.0.0.1:18765" + GO_BASE}
    relay.routes[GO].transport = httpx.MockTransport(fixture)
    body = b'{"model":"deepseek-v4.1-flash"}'
    for path in (
        "/opencode-go/v1/chat/completions",
        "/opencode-go/inference/go/anthropic/v1/messages",
        "/opencode-go/inference/openai/v1/chat/completions",
        GO_BASE + "/models",
        GO_BASE + "/../chat/completions",
        "/openai/v1/chat/completions",
    ):
        assert (await relay.post(path, body))[0] == 403
    assert (await relay.post(GO_BASE + "/chat/completions", b'{"model":"other"}'))[0] == 403
    assert calls == []
    status, _, data = await relay.post(GO_BASE + "/chat/completions", body, "ses_fixture1")
    assert status == 200 and b"fixture-go" not in data
    [request] = calls
    assert str(request.url) == "https://opencode.ai/inference/go/openai/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer fixture-go"
    assert request.headers["user-agent"] == "my-ci-review/1.0"
    assert request.headers["x-opencode-session"] == "ses_fixture1"
    assert relay.routes[GO].usage == [{"prompt_tokens": 3}]


@pytest.mark.parametrize("session", ["", "a b", "a\r\nx-evil: 1", "ses_1\n", "x" * 129, "é"])
async def test_opencode_go_replaces_an_unusable_session_with_a_stable_one(session):
    from localci.runtime_users import ReviewRelay

    seen = []

    def fixture(request):
        seen.append(request.headers["x-opencode-session"])
        return httpx.Response(200, json={})

    relay = ReviewRelay({"models": [GO]}, {"OPENCODE_GO_API_KEY": "fixture"}, pipeline=False)
    relay.routes[GO].transport = httpx.MockTransport(fixture)
    for _ in range(2):
        body = b'{"model":"deepseek-v4.1-flash"}'
        assert (await relay.post(GO_BASE + "/chat/completions", body, session))[0] == 200
    assert seen == [relay.routes[GO].session] * 2


async def test_session_is_sent_only_to_opencode_go():
    from localci.runtime_users import ReviewRelay

    def fixture(request):
        assert "x-opencode-session" not in request.headers
        return httpx.Response(200, json={})

    relay = ReviewRelay({"models": ["openai/gpt-5"]}, {"OPENAI_API_KEY": "fixture"}, pipeline=False)
    relay.routes["openai/gpt-5"].transport = httpx.MockTransport(fixture)
    assert (await relay.post("/openai/v1/responses", b'{"model":"gpt-5"}', "ses_1"))[0] == 200


@pytest.mark.parametrize(
    ("config", "keys"),
    [
        (go_config("mistral/only"), {"LLM_PROVIDER_3_API_KEY": "fixture"}),
        (go_config(GO), {}),
        # A key registered for another host must not reach OpenCode's.
        (go_config(GO, url="https://example.com/v1"), {"LLM_PROVIDER_1_API_KEY": "fixture"}),
        (go_config(GO, authKind="oauth"), {"LLM_PROVIDER_1_API_KEY": "fixture"}),
        # A stored slot label does not override what the base configuration says.
        (go_config(GO, url="https://example.com/v1"), GO_SLOT),
        (go_config(GO, authKind="oauth"), GO_SLOT),
        ({"models": [GO], "providers": [{"label": "mistral", "envIndex": 1}]}, GO_SLOT),
    ],
)
def test_review_without_a_reachable_model_is_refused(config, keys):
    from localci.runtime_users import ReviewRelay

    with pytest.raises(ValueError, match="OpenAI, Anthropic, Google, OpenCode Go or Mistral"):
        ReviewRelay(config, keys, pipeline=False)


@pytest.mark.parametrize(
    ("config", "keys", "name"),
    [
        ({"models": [GO]}, GO_SLOT, "LLM_PROVIDER_1_API_KEY"),
        # The registered slot has no stored key, so a labelled one still serves the provider.
        (go_config(GO, envIndex=9), GO_SLOT, "LLM_PROVIDER_1_API_KEY"),
        (
            go_config(GO, envIndex=9),
            {**GO_SLOT, "LLM_PROVIDER_9_API_KEY": "fixture-nine", "OPENCODE_GO_API_KEY": "fixture-named"},
            "LLM_PROVIDER_9_API_KEY",
        ),
        (go_config(GO), {"OPENCODE_GO_API_KEY": "fixture-named"}, "OPENCODE_GO_API_KEY"),
    ],
)
def test_opencode_go_key_lookup_order(config, keys, name):
    from localci.runtime_users import ReviewRelay

    assert ReviewRelay(config, keys, pipeline=False).names == {GO: name}


def test_pipeline_accepts_opencode_go_and_still_refuses_other_providers():
    from localci.runtime_users import ReviewRelay

    name = "LOCALCI_REVIEW_KEY_0_0"

    def config(model):
        return {"agents": {"reviewer": {"modelChain": [model], "credentialEnv": [name]}}}

    relay = ReviewRelay(config(GO), {name: "fixture"}, pipeline=True)
    assert set(relay.environment) == {name, "OPENCODE_GO_API_KEY"}
    with pytest.raises(ValueError, match="Unsupported isolated review provider"):
        ReviewRelay(config("acme/x"), {name: "fixture"}, pipeline=True)


MISTRAL = "mistral/fixture-model"
MISTRAL_BASE = "/mistral/v1"
MISTRAL_URL = "https://api.mistral.ai/v1"


def mistral_config(*models, **entry):
    registered = {
        "label": "mistral",
        "harness": "opencode",
        "envIndex": 3,
        "authKind": "api_key",
        "url": MISTRAL_URL,
        **entry,
    }
    return {
        "models": list(models),
        "providers": [{"label": "opencode-go", "envIndex": 1}, registered],
        "agents": {"reviewer": {"modelChain": list(models)}},
    }


@pytest.mark.parametrize("url", [MISTRAL_URL, MISTRAL_URL + "/"])
async def test_mistral_uses_the_registered_key_and_only_its_own_endpoint(url):
    from localci.runtime_users import ReviewRelay

    calls = []

    def fixture(request):
        calls.append(request)
        return httpx.Response(200, json={"echo": "fixture-mistral", "usage": {"prompt_tokens": 3}})

    keys = {"LLM_PROVIDER_1_API_KEY": "fixture-go", "LLM_PROVIDER_3_API_KEY": "fixture-mistral"}
    config = mistral_config(MISTRAL, GO, url=url)
    relay = ReviewRelay(config, keys, pipeline=False)
    assert relay.skipped == [] and list(relay.routes) == [MISTRAL, GO]
    assert config["models"] == config["agents"]["reviewer"]["modelChain"] == [MISTRAL, GO]
    assert relay.names == {MISTRAL: "LLM_PROVIDER_3_API_KEY", GO: "LLM_PROVIDER_1_API_KEY"}
    assert set(relay.environment.values()) == {"worker-relay"}
    assert relay.endpoints()["mistral"] == "http://127.0.0.1:18765" + MISTRAL_BASE
    relay.routes[MISTRAL].transport = httpx.MockTransport(fixture)
    body = b'{"model":"fixture-model"}'
    for path in (
        MISTRAL_BASE + "/responses",
        MISTRAL_BASE + "/models",
        MISTRAL_BASE + "/files",
        MISTRAL_BASE + "/../v1/chat/completions",
        "/mistral/openai/v1/chat/completions",
    ):
        assert (await relay.post(path, body))[0] == 403
    assert (await relay.post(MISTRAL_BASE + "/chat/completions", b'{"model":"other"}'))[0] == 403
    assert calls == []
    status, _, data = await relay.post(MISTRAL_BASE + "/chat/completions", body, "ses_fixture1")
    assert status == 200 and b"fixture-mistral" not in data
    [request] = calls
    assert str(request.url) == MISTRAL_URL + "/chat/completions"
    assert request.headers["authorization"] == "Bearer fixture-mistral"
    assert "x-opencode-session" not in request.headers
    assert relay.routes[MISTRAL].usage == [{"prompt_tokens": 3}]


@pytest.mark.parametrize(
    "entry",
    [
        {"url": None},
        {"url": "https://example.com/v1"},
        {"url": "http://api.mistral.ai/v1"},
        {"url": "https://api.mistral.ai/openai/v1"},
        {"url": "https://api.mistral.ai/v1?x=1"},
        {"url": 3},
        {"authKind": "oauth"},
        {"harness": "codex"},
        {"harness": None},
        {"label": "Mistral"},
        {"envIndex": 9},  # No key is stored for this slot.
        {"envIndex": 8},  # The stored key is blank.
    ],
)
def test_mistral_is_dropped_unless_mergecraft_can_run_it(entry):
    from localci.runtime_users import ReviewRelay

    # Neither a labelled slot nor a named key reaches mergeCraft's registered slot.
    keys = {
        "LLM_PROVIDER_1_API_KEY": "fixture-go",
        "LLM_PROVIDER_3": "mistral",
        "LLM_PROVIDER_3_API_KEY": "fixture-mistral",
        "LLM_PROVIDER_8_API_KEY": " ",
        "MISTRAL_API_KEY": "fixture-named",
    }
    config = mistral_config(MISTRAL, GO, **entry)
    relay = ReviewRelay(config, keys, pipeline=False)
    assert relay.skipped == [MISTRAL] and set(relay.routes) == {GO}
    assert config["models"] == config["agents"]["reviewer"]["modelChain"] == [GO]
    with pytest.raises(ValueError, match="OpenCode Go or Mistral"):
        ReviewRelay(mistral_config(MISTRAL, **entry), keys, pipeline=False)


def test_mistral_is_dropped_when_one_harness_is_set_for_every_model():
    from localci.runtime_users import ReviewRelay

    config = {**mistral_config(MISTRAL, GO), "harness": "opencode"}
    keys = {"LLM_PROVIDER_1_API_KEY": "fixture-go", "LLM_PROVIDER_3_API_KEY": "fixture-mistral"}
    assert ReviewRelay(config, keys, pipeline=False).skipped == [MISTRAL]


@pytest.mark.parametrize("label", ["mistral", " Mistral "])
def test_mistral_registered_twice_is_dropped(label):
    from localci.runtime_users import ReviewRelay

    config = mistral_config(MISTRAL, GO)
    config["providers"].append({"label": label, "envIndex": 4, "url": "https://example.com/v1"})
    keys = {"LLM_PROVIDER_1_API_KEY": "fixture-go", "LLM_PROVIDER_3_API_KEY": "fixture-mistral"}
    assert ReviewRelay(config, keys, pipeline=False).skipped == [MISTRAL]


def test_pipeline_serves_mistral_only_when_the_base_registers_its_endpoint():
    from localci.runtime_users import ReviewRelay

    name = "LOCALCI_REVIEW_KEY_0_0"

    def config(**entry):
        agents = {"reviewer": {"modelChain": [MISTRAL], "credentialEnv": [name]}}
        return {**mistral_config(MISTRAL, **entry), "agents": agents}

    assert ReviewRelay(config(), {name: "fixture"}, pipeline=True).names == {MISTRAL: name}
    for entry in ({"url": None}, {"url": "https://example.com/v1"}, {"authKind": "oauth"}):
        with pytest.raises(ValueError, match="Register mistral in the trusted base"):
            ReviewRelay(config(**entry), {name: "fixture"}, pipeline=True)


def test_a_registered_url_keeps_a_key_only_when_it_is_the_providers_own():
    from localci.runtime_users import registered_keys

    def keys(label, url):
        return registered_keys({"providers": [{"label": label, "envIndex": 2, "url": url}]})

    assert keys("openai", "https://api.openai.com/v1/") == {"openai": "LLM_PROVIDER_2_API_KEY"}
    assert keys("openai", "https://example.com/v1") == keys("acme", "https://example.com/v1") == {}


def test_lane_fixes_do_not_use_mistral():
    from localci.agent_sandbox import ProviderRelay

    with pytest.raises(ValueError, match="unsupported provider"):
        ProviderRelay(MISTRAL, {"MISTRAL_API_KEY": "fixture"})


async def test_relay_reads_the_optional_session_from_a_frame():
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from localci.runtime_users import ReviewRelay

    relay = ReviewRelay({"models": [GO]}, {"OPENCODE_GO_API_KEY": "fixture"}, pipeline=False)
    relay.post = AsyncMock(return_value=(200, "application/json", b"ok"))
    writer = Mock()
    writer.drain = AsyncMock()
    reader = asyncio.StreamReader()
    reader.feed_data(b'["/p","e30=","ses_1"]\n["/p","e30=","ses_1","extra"]\n')
    reader.feed_eof()
    with pytest.raises(RuntimeError, match="Invalid isolated review relay frame"):
        await relay.serve(reader, writer)
    relay.post.assert_awaited_once_with("/p", b"{}", "ses_1")


async def test_anthropic_review_accepts_opencode_messages_with_exact_beta_flag():
    from localci.runtime_users import ReviewRelay

    calls = []

    def fixture(request):
        if request.url.query:
            assert request.headers["anthropic-beta"] == (
                "interleaved-thinking-2025-05-14,thinking-binding-controls-2026-08-01"
            )
        else:
            assert "anthropic-beta" not in request.headers
        calls.append(str(request.url))
        assert request.headers["x-api-key"] == "fixture"
        return httpx.Response(200, json={"ok": True})

    model = "anthropic/claude-sonnet-5-5"
    relay = ReviewRelay({"models": [model]}, {"ANTHROPIC_API_KEY": "fixture"}, pipeline=False)
    relay.routes[model].transport = httpx.MockTransport(fixture)
    body = b'{"model":"claude-sonnet-5-5"}'
    path = "/anthropic/v1/messages"
    for extra in ("?beta=false", "?beta=true&other=1", "/batch?beta=true"):
        assert (await relay.post(path + extra, body))[0] == 403
    assert (await relay.post(path + "?beta=true", b'{"model":"other"}'))[0] == 403
    for extra in ("", "?beta=true"):
        assert (await relay.post(path + extra, body))[0] == 200
    assert calls == [
        "https://api.anthropic.com/v1/messages",
        "https://api.anthropic.com/v1/messages?beta=true",
    ]
