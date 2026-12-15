import asyncio

import pytest

from fakes import FakeNode, make_transport
from offload_mcp.backend import BusyError, NodeDownError, OllamaBackend
from offload_mcp.config import OllamaCfg


def run(coro):
    return asyncio.run(coro)


def test_chat_returns_text_and_counts():
    node = FakeNode()
    node.responses = ["hello"]

    async def go():
        b = OllamaBackend(OllamaCfg(num_ctx=4096), make_transport({"dgx1": node}))
        r = await b.chat("http://dgx1:11434", "m", [{"role": "user", "content": "x"}])
        await b.aclose()
        return r

    r = run(go())
    assert (r.text, r.prompt_eval_count, r.eval_count) == ("hello", 500, 100)
    assert r.eval_duration == 2_000_000_000 and r.total_duration == 3_000_000_000
    payload = node.chat_calls[0]
    assert payload["stream"] is False and payload["options"]["num_ctx"] == 4096


def test_503_busy_and_down():
    node = FakeNode()
    node.status_chat = 503

    async def go(n):
        b = OllamaBackend(OllamaCfg(), make_transport({"dgx1": n}))
        try:
            await b.chat("http://dgx1:11434", "m", [])
        finally:
            await b.aclose()

    with pytest.raises(BusyError):
        run(go(node))
    node2 = FakeNode()
    node2.down = True
    with pytest.raises(NodeDownError):
        run(go(node2))


def test_ps_lists_models():
    node = FakeNode(["a", "b:7b"])

    async def go():
        b = OllamaBackend(OllamaCfg(), make_transport({"dgx1": node}))
        r = await b.ps("http://dgx1:11434")
        await b.aclose()
        return r

    assert run(go()) == ["a:latest", "b:7b"]
