"""Synthetic lane sandbox checks. Never contact an external API."""

import subprocess

import httpx
import pytest

from localci import lane_agent, lane_fix

KEYS = {"OPENAI_API_KEY": "fixture-a", "ANTHROPIC_API_KEY": "fixture-b"}


def test_default_and_rotated_models(monkeypatch):
    monkeypatch.delenv("LOCALCI_FIX_MODELS", raising=False)
    assert lane_agent.fix_model({}, KEYS) == "anthropic/claude-sonnet-4-5"
    monkeypatch.setenv("LOCALCI_FIX_MODELS", "openai/new,anthropic/second")
    assert lane_agent.fix_model({}, KEYS) == "openai/new"
    assert lane_agent.fix_model({}, {"ANTHROPIC_API_KEY": "fixture"}) == "anthropic/second"


@pytest.mark.parametrize(
    "setting", ["", "openai/a,", "openai/../bad", "unsupported/foo", "openai/a,openai/a"]
)
def test_invalid_setting_refused_before_selection(setting, monkeypatch):
    monkeypatch.setenv("LOCALCI_FIX_MODELS", setting)
    with pytest.raises(ValueError, match="LOCALCI_FIX_MODELS"):
        lane_agent.fix_model({}, KEYS)


def test_git_links_are_omitted_but_still_guarded(tmp_path):
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    sha = (
        subprocess.check_output(["git", "-C", str(work), "hash-object", "-w", "--stdin"], input=b"outside")
        .decode()
        .strip()
    )
    (work / "existing").symlink_to(tmp_path)
    tree = {
        "file": ("100644", sha),
        "link": ("120000", sha),
        "link/child": ("100644", sha),
        "existing/child": ("100644", sha),
    }
    manifest = lane_fix.materialise(work, tree)
    assert (work / "file").read_bytes() == b"outside"
    assert not (work / "link").is_symlink()
    assert not (tmp_path / "child").exists()
    (work / "existing").unlink()
    assert lane_fix.collect_changes(work, manifest) == []
    assert lane_fix.unsafe_path("link/child", manifest)


async def test_worker_relay_only_forwards_selected_inference():
    from localci.agent_sandbox import ProviderRelay

    seen = []

    def endpoint(request):
        seen.append(request)
        return httpx.Response(200, json={"usage": {"input_tokens": 3}})

    relay = ProviderRelay("openai/new", KEYS, transport=httpx.MockTransport(endpoint))
    for path in [
        "https://example.com/v1/responses",
        "//example.com",
        "/v1/files",
        "/v1/responses?url=example.com",
    ]:
        assert (await relay.post(path, b'{"model":"new"}'))[0] == 403
    assert (await relay.post("/v1/responses", b'{"model":"other"}'))[0] == 403
    assert (await relay.post("/v1/responses", b'{"model":"new"}'))[0] == 200
    [request] = seen
    assert str(request.url) == "https://api.openai.com/v1/responses"
    assert request.headers["authorization"] == "Bearer " + KEYS["OPENAI_API_KEY"]
    assert KEYS["ANTHROPIC_API_KEY"] not in repr(vars(relay))
    assert relay.usage == [{"input_tokens": 3}]


@pytest.mark.parametrize("actual", ["", "bridge false 0", "none true 0", "none false 1"])
async def test_missing_isolation_prevents_launch(tmp_path, actual):
    calls = []

    async def command(*args, **kwargs):
        calls.append(args[1])
        return 0, actual

    dirs = [tmp_path / p for p in ("work", "control", "out")]
    for path in dirs:
        path.mkdir()
    engine = lane_agent.OpenCodeEngine(command, image="fixture", cpus=1, memory_gb=1)
    with pytest.raises(RuntimeError, match="isolation"):
        await engine.run(*dirs, lane_agent.Limits(30, 1, "openai/gpt-5", "fixture"), env=KEYS)
    assert calls == ["create", "inspect", "rm"]


@pytest.mark.parametrize(
    ("model", "path", "key"),
    [
        ("anthropic/abc", "/v1/messages", "x-api-key"),
        ("google/abc", "/v1beta/models/abc:streamGenerateContent?alt=sse", "x-goog-api-key"),
    ],
)
async def test_provider_rejects_redirects(model, path, key):
    from localci.agent_sandbox import ProviderRelay

    def endpoint(request):
        assert request.headers[key] == "fixture-key"
        return httpx.Response(307, headers={"Location": "https://example.com"}, content=b"fixture-key")

    relay = ProviderRelay(
        model,
        {"ANTHROPIC_API_KEY": "fixture-key", "GEMINI_API_KEY": "fixture-key"},
        transport=httpx.MockTransport(endpoint),
    )
    status, _, data = await relay.post(path, b'{"model":"abc"}')
    assert status == 502 and b"fixture-key" not in data
    assert relay.usage == [None]


async def test_stdio_events_are_separate_from_provider_usage():
    import sys

    from localci.agent_sandbox import ProviderRelay

    def endpoint(request):
        return httpx.Response(
            200, content=b'data: {"response":{"usage":{"input_tokens":4}}}\n\ndata: [DONE]\n'
        )

    relay = ProviderRelay("openai/new", KEYS, transport=httpx.MockTransport(endpoint))
    # Stand in for docker attach, sending one untrusted CLI event and one request.
    script = """
import sys, json, base64
print('{"usage":{"input_tokens":0}}', file=sys.stderr)
print(json.dumps(['/v1/responses',base64.b64encode(b'{"model":"new"}').decode()]),flush=True)
code,_,data=json.loads(input())
assert code==200 and b'[DONE]' in base64.b64decode(data)
"""
    _, logs = await lane_agent.run_command(sys.executable, "-c", script, relay=relay, max_seconds=10)
    assert relay.usage == [{"input_tokens": 4}]
    assert logs.strip() == '{"usage":{"input_tokens":0}}'


async def test_launch_contains_no_secrets_and_redacts_output(tmp_path):
    from pathlib import Path

    async def command(*args, **kwargs):
        if args[1] == "create":
            assert "--network=none" in args
            assert not any(arg.split("=")[0] in {"--mount", "--volume", "-v"} for arg in args)
            env = Path(args[args.index("--env-file") + 1]).read_text()
            assert "OPENAI_API_KEY=worker-relay" in env and "ANTHROPIC_API_KEY" not in env
            assert all(value not in repr(args) + env for value in KEYS.values())
        if args[1] == "inspect":
            return 0, "none false 0"
        if args[1] == "start":
            assert kwargs["relay"].key == "OPENAI_API_KEY"
            return 1, " ".join(KEYS.values())
        return 0, ""

    dirs = [tmp_path / p for p in ("work", "control", "out")]
    for path in dirs:
        path.mkdir()
    engine = lane_agent.OpenCodeEngine(command, image="fixture", cpus=1, memory_gb=1)
    result = await engine.run(*dirs, lane_agent.Limits(30, 1, "openai/gpt-5", "fixture"), env=KEYS)
    assert all(value not in result.log for value in KEYS.values())
    assert result.provider_usage == ()


async def test_worker_relay_survives_provider_errors():
    from localci.agent_sandbox import ProviderRelay

    replies = iter([httpx.ReadTimeout("fixture-a"), httpx.ConnectError("fixture-a"), 429, 400, 401, 200])

    def endpoint(request):
        result = next(replies)
        if isinstance(result, Exception):
            raise result
        return httpx.Response(result, json={"error": "fixture-a", "usage": {"input_tokens": 2}})

    relay = ProviderRelay("openai/new", KEYS, transport=httpx.MockTransport(endpoint))
    for expected in [504, 502, 429, 400, 401, 200]:
        status, _, data = await relay.post("/v1/responses", b'{"model":"new"}')
        assert status == expected
        assert b"fixture-a" not in data
    assert relay.usage == [None] * 5 + [{"input_tokens": 2}]


def test_real_loopback_bridge_handles_framing_and_eof():
    import base64
    import json
    import sys

    from localci import agent_sandbox_bridge

    # Exercise the actual isolated entry point, with a tiny local CLI stand-in.
    cli = """
from http.client import HTTPConnection
for length, expected in [(None,413), ("invalid",413), ("10485761",413), ("2",200), ("2",502)]:
    conn = HTTPConnection("127.0.0.1", 18765, timeout=5)
    conn.putrequest("POST", "/v1/responses")
    if length is not None:
        conn.putheader("Content-Length", length)
    conn.endheaders(b"{}" if length == "2" else None)
    response = conn.getresponse()
    assert response.status == expected, response.status
    if expected == 200:
        assert response.read() == b"ok"
    conn.close()
print("cli done")
"""
    reply = json.dumps([200, "application/json", base64.b64encode(b"ok").decode()])
    result = subprocess.run(
        [sys.executable, "-I", agent_sandbox_bridge.__file__, sys.executable, "-I", "-c", cli],
        input=reply + "\n",
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr.strip() == "cli done"
    assert [json.loads(line) for line in result.stdout.splitlines()] == [
        ["/v1/responses", base64.b64encode(b"{}").decode()]
    ] * 2


@pytest.mark.parametrize(("code", "limit", "expected"), [(429, 65536, 429), (200, 1024, 502)])
async def test_worker_relay_limits_provider_bodies(monkeypatch, code, limit, expected):
    from localci.agent_sandbox import ProviderRelay

    monkeypatch.setattr("localci.agent_sandbox.MAX_FRAME", 1024)
    transport = httpx.MockTransport(lambda request: httpx.Response(code, content=b"x" * (limit + 1)))
    relay = ProviderRelay("openai/new", KEYS, transport=transport)
    status, _, data = await relay.post("/v1/responses", b'{"model":"new"}')
    assert status == expected
    assert data == b"Provider response exceeds limit"
    assert relay.usage == [None]


def test_fixes_never_use_a_review_only_provider(monkeypatch):
    from localci.agent_sandbox import ProviderRelay

    model, key = "opencode-go/deepseek-v4.1-flash", "OPENCODE_GO_API_KEY"
    slot = {"label": "Go", "model": model, "credential": key}
    keys = {**KEYS, key: "fixture-go"}
    monkeypatch.delenv("LOCALCI_FIX_MODELS", raising=False)
    assert lane_agent.fix_model({"review_pipeline": [[slot]]}, keys) == "anthropic/claude-sonnet-4-5"
    with pytest.raises(ValueError, match="unsupported provider"):
        ProviderRelay(model, keys)
    monkeypatch.setenv("LOCALCI_FIX_MODELS", model)
    with pytest.raises(ValueError, match="LOCALCI_FIX_MODELS"):
        lane_agent.fix_model({}, keys)


def test_bridge_passes_on_only_the_opencode_go_session():
    import json
    import sys

    from localci import agent_sandbox_bridge

    cli = """
from http.client import HTTPConnection
for path in ("/opencode-go/x", "/openai/x"):
    conn = HTTPConnection("127.0.0.1", 18765, timeout=5)
    conn.request("POST", path, b"{}", {"x-opencode-session": "ses_1", "authorization": "not-forwarded"})
    assert conn.getresponse().read() == b""
"""
    result = subprocess.run(
        [sys.executable, "-I", agent_sandbox_bridge.__file__, sys.executable, "-I", "-c", cli],
        input='[200, "application/json", ""]\n' * 2,
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert [json.loads(line) for line in result.stdout.splitlines()] == [
        ["/opencode-go/x", "e30=", "ses_1"],
        ["/openai/x", "e30="],
    ]
