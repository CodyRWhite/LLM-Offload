"""Async client for the native Ollama API (/api/chat, /api/ps)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

try:  # real httpx on target hosts
    import httpx
except ImportError:  # pragma: no cover - sandbox without httpx
    import httpx2 as httpx  # type: ignore[no-redef]

from .config import OllamaCfg


class BackendError(Exception):
    """Unexpected response from a node (non-503 HTTP error, bad JSON)."""


class BusyError(BackendError):
    """Node answered 503 (queue full)."""


class NodeDownError(BackendError):
    """Connect error / timeout / network failure."""


@dataclass
class ChatResult:
    text: str
    prompt_eval_count: int = 0
    eval_count: int = 0
    eval_duration: int = 0     # ns
    total_duration: int = 0    # ns


class OllamaBackend:
    def __init__(self, cfg: OllamaCfg, transport: Any = None) -> None:
        self.cfg = cfg
        self._transport = transport
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                timeout=httpx.Timeout(self.cfg.request_timeout_s, connect=self.cfg.connect_timeout_s),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _request(self, method: str, url: str, **kw: Any) -> Any:
        try:
            resp = await self._get_client().request(method, url, **kw)
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as e:
            raise NodeDownError(f"{url}: {type(e).__name__}: {e}") from e
        except httpx.HTTPError as e:
            raise BackendError(f"{url}: {type(e).__name__}: {e}") from e
        if resp.status_code == 503:
            raise BusyError(f"{url}: 503 busy")
        if resp.status_code >= 400:
            raise BackendError(f"{url}: HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            return resp.json()
        except ValueError as e:
            raise BackendError(f"{url}: invalid JSON") from e

    async def chat(self, base_url: str, model: str, messages: list[dict[str, str]]) -> ChatResult:
        options: dict[str, Any] = {
            "num_ctx": self.cfg.num_ctx,
            "temperature": self.cfg.temperature,
            **self.cfg.extra_options,
        }
        payload = {"model": model, "messages": messages, "stream": False, "options": options}
        data = await self._request("POST", base_url.rstrip("/") + "/api/chat", json=payload)
        msg = data.get("message") or {}
        if "content" not in msg:
            raise BackendError(f"{base_url}: response has no message.content")
        return ChatResult(
            text=msg["content"] or "",
            prompt_eval_count=int(data.get("prompt_eval_count") or 0),
            eval_count=int(data.get("eval_count") or 0),
            eval_duration=int(data.get("eval_duration") or 0),
            total_duration=int(data.get("total_duration") or 0),
        )

    async def ps(self, base_url: str) -> list[str]:
        """Names of models currently loaded on the node."""
        data = await self._request("GET", base_url.rstrip("/") + "/api/ps")
        names: list[str] = []
        for m in data.get("models") or []:
            n = m.get("name") or m.get("model")
            if n:
                names.append(n)
        return names
