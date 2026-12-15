"""Fake Ollama nodes served through httpx MockTransport."""
from __future__ import annotations

import json
from typing import Any, Callable

from offload_mcp.backend import httpx


class FakeNode:
    def __init__(self, models: list[str] | None = None) -> None:
        self.models = models if models is not None else ["qwen3-coder-next", "qwen3:32b"]
        self.down = False
        self.status_chat = 200
        self.responses: list[Any] = []   # str or callable(payload)->str|dict; popped in order
        self.default_response: Any = "SUMMARY: nothing"
        self.chat_calls: list[dict] = []
        self.eval_count = 100
        self.eval_duration = 2_000_000_000   # -> 50 tps
        self.prompt_eval_count = 500
        self.total_duration = 3_000_000_000

    def handle(self, request: Any) -> Any:
        if self.down:
            raise httpx.ConnectError("down", request=request)
        path = request.url.path
        if path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": m + ("" if ":" in m else ":latest")} for m in self.models]})
        if path == "/api/chat":
            payload = json.loads(request.content)
            self.chat_calls.append(payload)
            if self.status_chat != 200:
                return httpx.Response(self.status_chat, text="busy")
            r = self.responses.pop(0) if self.responses else self.default_response
            if callable(r):
                r = r(payload)
            if isinstance(r, dict):
                return httpx.Response(200, json=r)
            return httpx.Response(200, json={
                "model": payload["model"], "done": True,
                "message": {"role": "assistant", "content": r},
                "prompt_eval_count": self.prompt_eval_count, "eval_count": self.eval_count,
                "eval_duration": self.eval_duration, "total_duration": self.total_duration,
            })
        return httpx.Response(404)


def make_transport(nodes: dict[str, FakeNode]) -> Any:
    def handler(request: Any) -> Any:
        return nodes[request.url.host].handle(request)
    return httpx.MockTransport(handler)
