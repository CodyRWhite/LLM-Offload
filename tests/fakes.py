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
        self.scale_prompt_tokens = True         # False: report exactly prompt_tokens (to fake a cut prompt)
        self.completion_tokens: int | None = 100
        self.nodes = ["http://node-a:11434"]      # x-litellm-model-api-base, cycled per call
        self.send_headers = True
        self.duration_ms: int | None = 2000     # -> 50 tps
        self.error_body: Any = None             # body for forced error statuses (dict -> JSON, str -> text)
        self.error_headers: dict[str, str] = {}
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
            if isinstance(self.error_body, dict):
                return httpx.Response(status, json=self.error_body, headers=self.error_headers)
            return httpx.Response(status, text=self.error_body or "gateway says no: " + "x" * 1000,
                                  headers=self.error_headers)
        r = self.responses.pop(0) if self.responses else self.default_response
        if callable(r):
            r = r(payload)
        body = r if isinstance(r, dict) else {
            "id": "chatcmpl-1", "model": payload["model"],
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": r}}],
        }
        if not isinstance(r, dict) and self.prompt_tokens is not None and self.completion_tokens is not None:
            pt = self.prompt_tokens
            if self.scale_prompt_tokens:   # a real server counts the whole prompt: never fewer than ~4.5 chars/token
                pt = max(pt, int(sum(len(m["content"]) for m in payload["messages"]) / 4.5))
            body["usage"] = {"prompt_tokens": pt, "completion_tokens": self.completion_tokens,
                             "total_tokens": pt + self.completion_tokens}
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


class FakeLeaseService:
    """Fake of the lease service in docs/LEASE-API.md."""

    def __init__(self, capacity: int = 1) -> None:
        self.capacity = capacity
        self.leases: dict[str, dict] = {}
        self.granted: list[dict] = []          # request bodies of granted leases
        self.requests: list[Any] = []
        self.released: list[str] = []
        self.mode = "ok"                       # ok | down | error | garbage | auth | forbidden
        self.renewed: list[str] = []
        self.ttl_s: float | None = None        # lifetime to grant instead of the one asked for
        self.pin: str | None = None
        self._n = itertools.count(1)

    def handle(self, request: Any) -> Any:
        self.requests.append(request)
        if self.mode == "down":
            raise httpx.ConnectError("down", request=request)
        if self.mode == "error":
            return httpx.Response(503, text="maintenance")
        if self.mode in ("auth", "forbidden"):
            return httpx.Response(401 if self.mode == "auth" else 403, json={"error": "bad token"})
        path, method = request.url.path, request.method
        if method == "POST" and path == "/offload/leases":
            if self.mode == "garbage":
                return httpx.Response(200, text="<html>")
            body = json.loads(request.content)
            if len(self.leases) >= self.capacity:
                return httpx.Response(429, json={"status": "busy", "reason": "pool is full", "retry_after_s": 20})
            lid = f"lease-{next(self._n)}"
            self.leases[lid] = body
            self.granted.append(body)
            out: dict[str, Any] = {"lease_id": lid, "ttl_s": self.ttl_s or body.get("ttl_s", 600)}
            if self.pin:
                out["group"] = self.pin
            return httpx.Response(201, json=out)
        if method == "POST" and path.endswith(":renew"):
            lid = path.rsplit("/", 1)[1].removesuffix(":renew")
            if lid not in self.leases:
                return httpx.Response(404, json={"error": {"code": "not_found"}})
            self.renewed.append(lid)
            return httpx.Response(200, json={"lease_id": lid, "ttl_s": self.ttl_s or json.loads(request.content)["ttl_s"]})
        if method == "DELETE" and path.startswith("/offload/leases/"):
            lid = path.rsplit("/", 1)[1]
            self.released.append(lid)
            return httpx.Response(204 if self.leases.pop(lid, None) else 404)
        return httpx.Response(404)
