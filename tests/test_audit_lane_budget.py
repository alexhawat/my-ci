"""Synthetic budget checks through the lane engine and its worker transport."""

import asyncio
import json
import time

import httpx
import pytest

from localci import lane_agent
from localci.lane_engine import Diagnosis
from localci.lane_fix import Outcome
from tests.lane_fakes import REPO, FixGitHub, make_engine, make_store
from tests.lane_fix_support import REVIEW, seed_attempt
from tests.test_lane_fix import Case


def start(engine, amount):
    lane = {"id": "deps", "fix": {"max_usd_per_attempt": amount, "daily_usd": 10}}
    return engine.attempt_started(REPO, 1, lane, "fix", "head", Diagnosis("own", (), "fix"))


async def test_exact_reservations_and_recovery(tmp_path):
    store = make_store(tmp_path)
    engines = [make_engine(store, FixGitHub([])) for _ in range(8)]
    seed_attempt(store, number=2, cost=9.99)
    assert not await start(engines[0], 0.02)
    ids = await asyncio.gather(*(start(e, 0.01) for e in engines))
    [attempt] = filter(bool, ids)
    restarted = make_engine(store, FixGitHub([]))
    await restarted.expire_fixes(REPO)
    assert not await restarted.attempt_finished(attempt, Outcome("error", "late", started=False))
    assert store.lane_attempt(attempt)["cost_usd"] == 0.01
    assert not await start(restarted, 0.01)


async def test_rollover_and_duplicate_completion(tmp_path):
    store = make_store(tmp_path)
    engine = make_engine(store, FixGitHub([]))
    seed_attempt(store, number=2, cost=10, started=time.time() - 86400)
    attempt = await start(engine, 2)
    assert attempt
    results = await asyncio.gather(
        *(engine.attempt_finished(attempt, Outcome("error", "done", charge_usd=0.31)) for _ in range(8))
    )
    assert results.count(True) == 1
    assert store.lane_attempt(attempt)["cost_usd"] == 0.31


def test_unpriced_fallback_does_not_launch(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALCI_FIX_MODELS", "openai/new")
    case = Case(tmp_path)
    case.run()
    assert not case.stub.calls


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        {"input_tokens": 10},
        {"input_tokens": True, "output_tokens": 2},
        "timeout",
        {"input_tokens": 100, "output_tokens": 5},
    ],
)
async def test_worker_charge_and_limits(usage):
    seen = []

    def provider(request):
        seen.append(json.loads(request.content))
        if usage == "timeout":
            raise httpx.ReadTimeout("fixture")
        return httpx.Response(200, json={"usage": usage})

    relay = lane_agent.BudgetRelay("openai/gpt-5", REVIEW, 0.02, transport=httpx.MockTransport(provider))

    async def send(**extra):
        return await relay.post(
            "/v1/responses", json.dumps({"model": "gpt-5", "input": "hello", **extra}).encode()
        )

    for bad in [
        {"tools": [{"type": "web_search"}]},
        {"previous_response_id": "hidden"},
        {"input": [{"type": "item_reference", "id": "fixture"}]},
        {"input": [{"type": "reasoning", "id": "fixture"}]},
        {"n": 2},
        {"service_tier": "priority"},
    ]:
        assert (await send(**bad))[0] >= 400
    assert not seen
    await send(max_output_tokens=999999)
    assert 0 < seen[0]["max_output_tokens"] < 2000
    if usage == {"input_tokens": 100, "output_tokens": 5}:
        assert relay.charge_usd == 0.000175
    else:
        await send()
        assert len(seen) == 1
        assert relay.charge_usd is None


def test_forged_cli_zero_and_repeated_requests(tmp_path):
    case = Case(tmp_path)
    seen = []

    def provider(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"usage": {"input_tokens": 100, "output_tokens": 5}})

    async def command(*args, **kwargs):
        if args[1] == "inspect":
            return 0, "none false 0"
        if args[1] == "start":
            relay = kwargs["relay"]
            relay.transport = httpx.MockTransport(provider)
            for _ in range(2):
                await relay.post("/v1/responses", b'{"model":"gpt-5","input":"hello"}')
            return 1, '{"type":"step_finish","part":{"cost":0}}'
        return 0, ""

    case.fixer.engine = lane_agent.OpenCodeEngine(command, image="fixture", cpus=1, memory_gb=1)
    case.run()
    assert len(seen) == 2
    assert case.attempt()["cost_usd"] == 0.00035


@pytest.mark.parametrize(
    ("model", "key", "path", "body", "events", "expected"),
    [
        (
            "anthropic/claude-sonnet-4-5",
            "ANTHROPIC_API_KEY",
            "/v1/messages?beta=true",
            {
                "model": "claude-sonnet-4-5",
                "messages": [],
                "system": [{"type": "text", "text": "fixture", "cache_control": {"type": "ephemeral"}}],
            },
            [
                {
                    "type": "message_start",
                    "message": {
                        "usage": {"input_tokens": 5, "cache_creation_input_tokens": 3, "output_tokens": 1}
                    },
                },
                {"type": "message_delta", "usage": {"output_tokens": 10}},
                {"type": "message_stop"},
            ],
            0.000198,
        ),
        (
            "google/gemini-2.5-pro",
            "GEMINI_API_KEY",
            "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
            {
                "contents": [
                    {"role": "user", "parts": [{"text": "hello"}]},
                    {
                        "role": "model",
                        "parts": [
                            {
                                "functionCall": {"name": "read", "args": {"path": "fixture"}},
                                "thoughtSignature": "fixture",
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "parts": [{"functionResponse": {"name": "read", "response": {"result": "ok"}}}],
                    },
                ],
                "tools": [{"functionDeclarations": []}],
            },
            [
                {"usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 1, "totalTokenCount": 11}},
                {
                    "candidates": [{"finishReason": "STOP"}],
                    "usageMetadata": {
                        "promptTokenCount": 10,
                        "candidatesTokenCount": 2,
                        "thoughtsTokenCount": 4,
                        "totalTokenCount": 16,
                    },
                },
            ],
            0.00012,
        ),
        (
            "openai/gpt-5",
            "OPENAI_API_KEY",
            "/v1/responses",
            {
                "model": "gpt-5",
                "input": [
                    {
                        "type": "reasoning",
                        "encrypted_content": "fixture",
                        "summary": [{"type": "summary_text", "text": "fixture"}],
                    },
                    {
                        "type": "function_call",
                        "status": "completed",
                        "call_id": "fixture",
                        "name": "read",
                        "arguments": "{}",
                    },
                    {"type": "function_call_output", "call_id": "fixture", "output": "ok"},
                ],
                "prompt_cache_key": "fixture",
                "include": ["reasoning.encrypted_content"],
                "reasoning": {"effort": "medium", "summary": "auto"},
                "store": False,
                "text": {"verbosity": "low"},
            },
            [
                {
                    "type": "response.in_progress",
                    "response": {"usage": {"input_tokens": 100, "output_tokens": 1}},
                },
                {
                    "type": "response.completed",
                    "response": {"usage": {"input_tokens": 100, "output_tokens": 5}},
                },
            ],
            0.000175,
        ),
    ],
)
async def test_terminal_usage_required(model, key, path, body, events, expected):
    def provider(request):
        if path == "/v1/messages?beta=true":
            assert request.url.raw_path == path.encode()
            assert "thinking-binding-controls-2026-08-01" in request.headers["anthropic-beta"]
        payload = json.loads(request.content)
        assert any(
            k in payload.get("generationConfig", payload)
            for k in ("maxOutputTokens", "max_tokens", "max_output_tokens")
        )
        return httpx.Response(200, content=stream)

    for count in range(1, len(events) + 1):
        stream = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events[:count])
        relay = lane_agent.BudgetRelay(model, {key: "fixture"}, 2, transport=httpx.MockTransport(provider))
        await relay.post(path, json.dumps(body).encode())
        assert relay.charge_usd == (expected if count == len(events) else None)


async def test_excessive_prompt_cannot_reach_provider():
    def unexpected(request):
        pytest.fail("oversized request reached provider")

    relay = lane_agent.BudgetRelay("openai/gpt-5", REVIEW, 2, transport=httpx.MockTransport(unexpected))
    assert (
        await relay.post("/v1/responses", json.dumps({"model": "gpt-5", "input": "x" * 150000}).encode())
    )[0] == 429


async def test_unpriced_adapter_never_creates_container(tmp_path):
    async def command(*args, **kwargs):
        pytest.fail("unpriced model reached Docker")

    engine = lane_agent.OpenCodeEngine(command, image="fixture", cpus=1, memory_gb=1)
    with pytest.raises(ValueError, match="unpriced"):
        await engine.run(
            tmp_path, tmp_path, tmp_path, lane_agent.Limits(30, 2, "openai/new", "fixture"), env=REVIEW
        )


async def test_chat_limit_and_multiple_calls_share_balance():
    limits = []

    def provider(request):
        body = json.loads(request.content)
        limit = body["max_completion_tokens"]
        limits.append(limit)
        assert body["stream_options"] == {"include_usage": True}
        response = {"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": limit}}
        return httpx.Response(200, content=b"data: " + json.dumps(response).encode() + b"\n\ndata: [DONE]\n")

    relay = lane_agent.BudgetRelay("openai/gpt-5", REVIEW, 0.02, transport=httpx.MockTransport(provider))

    async def chat():
        return await relay.post("/v1/chat/completions", b'{"model":"gpt-5","messages":[],"stream":true}')

    await asyncio.gather(chat(), chat(), chat())
    assert len(limits) == 1
    assert relay.exhausted and relay.charge_usd <= 0.02
