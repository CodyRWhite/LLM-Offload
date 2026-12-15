"""Fake LiteLLM proxy served through httpx MockTransport."""
from __future__ import annotations

import itertools
import json
from typing import Any

from offload_mcp.backend import httpx


class FakeGateway:
    def __init__(self) -> None:
        self.down = False                       # connection errors on every request
        self.alive = True                       # /health/liveliness answer
        self.status_by_model: dict[str, int] = {}   # model -> forced HTTP status on chat
        self.status_chat = 200                  # forced status for any model not in status_by_model
        self.responses: list[Any] = []          # str or callable(payload)->str|dict; popped in order
        self.default_response: Any = "SUMMARY: nothing"
        self.requests: list[Any] = []           # raw requests (chat only)
        self.chat_calls: list[dict] = []        # parsed JSON payloads (chat only)
        self.prompt_tokens: int | None = 500
        self.completion_tokens: int | None = 100
        self.nodes = ["http://dgx1:11434"]      # x-litellm-model-api-base, cycled per call
        self.send_headers = True
        self.duration_ms: int | None = 2000     # -> 50 tps
        self._ids = itertools.count(1)
        self._node_cycle = 0

    def handle(self, request: Any) -> Any:
        if self.down:
            raise httpx.ConnectError("down", request=request)
        path = request.url.path
        if path == "/health/liveliness":
            return httpx.Response(200 if self.alive else 503, text='"I\'m alive!"')
        if path != "/v1/chat/completions":
            return httpx.Response(404)
        payload = json.loads(request.content)
        self.requests.append(request)
        self.chat_calls.append(payload)
        status = self.status_by_model.get(payload["model"], self.status_chat)
        if status != 200:
            return httpx.Response(status, text="gateway says no: " + "x" * 1000)
        r = self.responses.pop(0) if self.responses else self.default_response
        if callable(r):
            r = r(payload)
        body = r if isinstance(r, dict) else {
            "id": "chatcmpl-1", "model": payload["model"],
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": r}}],
        }
        if not isinstance(r, dict) and self.prompt_tokens is not None and self.completion_tokens is not None:
            body["usage"] = {"prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
                             "total_tokens": self.prompt_tokens + self.completion_tokens}
        headers: dict[str, str] = {}
        if self.send_headers:
            n = next(self._ids)
            node = self.nodes[self._node_cycle % len(self.nodes)]
            self._node_cycle += 1
            headers = {"x-litellm-model-api-base": node, "x-litellm-model-id": f"mid-{payload['model']}",
                       "x-litellm-call-id": f"call-{n}"}
            if self.duration_ms is not None:
                headers["x-litellm-response-duration-ms"] = str(self.duration_ms)
        return httpx.Response(200, json=body, headers=headers)


def make_transport(gw: FakeGateway) -> Any:
    return httpx.MockTransport(gw.handle)
