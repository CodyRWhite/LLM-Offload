import asyncio
import json
import socket

import pytest

from fakes import FakeGateway, make_transport
from offload_mcp.backend import (BackendError, BusyError, CallMeta, GatewayBackend, GatewayDownError,
                                 JobFailedError)
from offload_mcp.config import GatewayCfg

META = CallMeta(job_id="job-1", task="docs", stage="draft", round=2, fallback_model="sonnet")
MSGS = [{"role": "user", "content": "x"}]


@pytest.fixture(autouse=True)
def api_key(monkeypatch):
    monkeypatch.setenv("LITELLM_API_KEY", "sk-test-secret")


def chat(gw, cfg=None, meta=META, model="qwen3-coder-next"):
    async def go():
        b = GatewayBackend(cfg or GatewayCfg(), make_transport(gw))
        try:
            return await b.chat(model, MSGS, meta)
        finally:
            await b.aclose()

    return asyncio.run(go())


def test_usage_and_headers_parsed():
    gw = FakeGateway()
    gw.responses = ["hello"]
    r = chat(gw)
    assert (r.text, r.prompt_tokens, r.completion_tokens) == ("hello", 500, 100)
    assert (r.node, r.model_id, r.duration_ms, r.call_id) == ("node-a", "mid-qwen3-coder-next", 2000.0, "call-1")
    payload = gw.chat_calls[0]
    assert payload["model"] == "qwen3-coder-next" and payload["stream"] is False
    assert payload["messages"] == MSGS
    req = gw.requests[0]
    assert req.method == "POST" and req.url.path == "/v1/chat/completions"


def test_request_headers_sent():
    gw = FakeGateway()
    chat(gw)
    h = gw.requests[0].headers
    assert h["authorization"] == "Bearer sk-test-secret"
    assert h["x-litellm-end-user-id"] == f"offload@{socket.gethostname()}"
    raw = h["x-litellm-spend-logs-metadata"]
    assert " " not in raw                                   # compact JSON
    assert json.loads(raw) == {"job_id": "job-1", "task": "docs", "stage": "draft", "round": 2,
                               "fallback_model": "sonnet"}
    assert h["x-litellm-tags"] == "offload,docs,draft"


def test_configured_end_user_and_key_env(monkeypatch):
    monkeypatch.setenv("MY_KEY", "sk-other")
    gw = FakeGateway()
    chat(gw, GatewayCfg(end_user_id="offload@lab", api_key_env="MY_KEY", extra_body={"max_tokens": 77}))
    h = gw.requests[0].headers
    assert h["x-litellm-end-user-id"] == "offload@lab" and h["authorization"] == "Bearer sk-other"
    assert gw.chat_calls[0]["max_tokens"] == 77


def test_missing_headers_are_none_and_node_is_host_only():
    gw = FakeGateway()
    gw.send_headers = False
    r = chat(gw)
    assert (r.node, r.model_id, r.duration_ms, r.call_id) == (None, None, None, None)
    gw2 = FakeGateway()
    gw2.nodes = ["node-z.example:11434"]          # no scheme
    assert chat(gw2).node == "node-z.example"


def test_missing_usage_gives_nulls_and_warns(caplog):
    gw = FakeGateway()
    gw.prompt_tokens = None
    with caplog.at_level("WARNING", logger="offload.backend"):
        r = chat(gw)
    assert r.prompt_tokens is None and r.completion_tokens is None and r.text
    assert any("usage" in m for m in caplog.messages)


def test_429_and_503_are_busy():
    for code in (429, 503):
        gw = FakeGateway()
        gw.status_chat = code
        with pytest.raises(BusyError):
            chat(gw)


def test_connect_error_is_gateway_down():
    gw = FakeGateway()
    gw.down = True
    with pytest.raises(GatewayDownError):
        chat(gw)


def test_4xx_is_failed_with_truncated_body_and_no_key_leak(caplog):
    gw = FakeGateway()
    gw.status_chat = 400
    with pytest.raises(JobFailedError) as ei:
        chat(gw)
    assert "HTTP 400" in ei.value.reason and len(ei.value.reason) < 500
    assert "sk-test-secret" not in ei.value.reason


def test_500_is_retryable_backend_error_not_busy():
    gw = FakeGateway()
    gw.status_chat = 500
    with pytest.raises(BackendError) as ei:
        chat(gw)
    assert not isinstance(ei.value, (BusyError, JobFailedError))


def test_missing_api_key_env_fails_without_calling(monkeypatch):
    monkeypatch.delenv("LITELLM_API_KEY")
    gw = FakeGateway()
    with pytest.raises(JobFailedError) as ei:
        chat(gw)
    assert "LITELLM_API_KEY" in ei.value.reason and gw.chat_calls == []


def test_liveliness():
    async def go(gw):
        b = GatewayBackend(GatewayCfg(), make_transport(gw))
        try:
            return await b.liveliness()
        finally:
            await b.aclose()

    gw = FakeGateway()
    assert asyncio.run(go(gw)) is True
    gw.alive = False
    assert asyncio.run(go(gw)) is False
    gw.down = True
    assert asyncio.run(go(gw)) is False
