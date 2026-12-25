"""Async client for a LiteLLM proxy (OpenAI-compatible /v1/chat/completions).

offload-mcp talks only to the gateway; LiteLLM picks the node.
"""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

try:  # real httpx on target hosts
    import httpx
except ImportError:  # pragma: no cover - sandbox without httpx
    import httpx2 as httpx  # type: ignore[no-redef]

from .config import GatewayCfg
from .tokens import cached_extra

log = logging.getLogger("offload.backend")

H_NODE = "x-litellm-model-api-base"
H_MODEL_ID = "x-litellm-model-id"
H_DURATION = "x-litellm-response-duration-ms"
H_CALL_ID = "x-litellm-call-id"
BODY_LIMIT = 300
_CONTEXT_RE = re.compile(r"context[ _-]?(length|window|size)|maximum context|too many tokens|input is too long|"
                         r"prompt is too long|exceeds? the (maximum|max) ", re.IGNORECASE)


class BackendError(Exception):
    """Unexpected gateway response (5xx other than 503, bad JSON). Retryable."""


class BusyError(BackendError):
    """Gateway answered 429 or 503 (no capacity)."""

    def __init__(self, msg: str, retry_after_s: float | None = None) -> None:
        super().__init__(msg)
        self.retry_after_s = retry_after_s


class ContextTooLargeError(BackendError):
    """400/413: the prompt does not fit this group's context window. Another (larger) group may take it."""


class GatewayDownError(BackendError):
    """Connect error / timeout / network failure."""


class JobFailedError(BackendError):
    """4xx other than 429 (bad request, auth, unknown model) or missing key. Not retryable."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class CallMeta:
    """Per-call tags sent to LiteLLM so spend logs can be joined back to a job."""

    job_id: str
    task: str
    stage: str                 # "draft" | "critic"
    round: int
    fallback_model: str | None
    effort: str | None = None  # router.effort label that picked the groups, if any


@dataclass
class ChatResult:
    text: str
    model: str                         # LiteLLM model group requested
    prompt_tokens: int | None = None   # None: gateway returned no usage
    completion_tokens: int | None = None
    node: str | None = None            # host part of x-litellm-model-api-base
    model_id: str | None = None
    duration_ms: float | None = None   # x-litellm-response-duration-ms
    call_id: str | None = None
    wall_s: float = 0.0
    finish_reason: str | None = None   # "stop", "length" (cut off by the token limit), ...
    cached_tokens: int = 0             # prompt tokens the gateway reports apart from prompt_tokens (see tokens.cached_extra)
    reasoning_chars: int = 0           # size of message.reasoning_content (never used as an answer; only to explain an empty reply)


def default_end_user_id() -> str:
    return f"offload@{socket.gethostname()}"


def _node_host(api_base: str | None) -> str | None:
    if not api_base:
        return None
    u = urlparse(api_base if "//" in api_base else "//" + api_base)
    return u.hostname or None


def _retry_after(value: str | None) -> float | None:
    """Seconds from a Retry-After header; HTTP-dates and garbage give None."""
    try:
        v = float(value) if value is not None else None
    except ValueError:
        return None
    return v if v is not None and v >= 0 else None


def _opt_int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


class GatewayBackend:
    def __init__(self, cfg: GatewayCfg, transport: Any = None) -> None:
        self.cfg = cfg
        self._transport = transport
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                timeout=httpx.Timeout(self.cfg.timeout_s, connect=self.cfg.connect_timeout_s),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def base_url(self) -> str:
        return self.cfg.url.rstrip("/")

    def _api_key(self) -> str:
        key = os.environ.get(self.cfg.api_key_env, "").strip()
        if not key:
            raise JobFailedError(f"gateway API key env var {self.cfg.api_key_env} is not set")
        return key

    def _headers(self, meta: CallMeta) -> dict[str, str]:
        metadata = {"job_id": meta.job_id, "task": meta.task, "stage": meta.stage,
                    "round": meta.round, "fallback_model": meta.fallback_model}
        if meta.effort:
            metadata["effort"] = meta.effort
        return {
            "Authorization": f"Bearer {self._api_key()}",
            "x-litellm-end-user-id": self.cfg.end_user_id or default_end_user_id(),
            "x-litellm-spend-logs-metadata": json.dumps(metadata, separators=(",", ":")),
            "x-litellm-tags": f"offload,{meta.task},{meta.stage}",
        }

    async def liveliness(self, timeout_s: float = 2.0) -> bool:
        """Cheap reachability check: GET {url}/health/liveliness."""
        try:
            r = await self._get_client().get(self.base_url + "/health/liveliness", timeout=timeout_s)
        except Exception as e:
            log.debug("gateway liveliness failed: %s", e)
            return False
        return r.status_code == 200

    async def chat(self, model: str, messages: list[dict[str, str]], meta: CallMeta,
                   extra_body: dict[str, Any] | None = None) -> ChatResult:
        """`extra_body`: the request fields for this call (gateway.extra_body merged with the group's);
        default gateway.extra_body."""
        url = self.base_url + "/v1/chat/completions"
        payload: dict[str, Any] = {"model": model, "messages": messages, "stream": False,
                                   "temperature": self.cfg.temperature,
                                   **(self.cfg.extra_body if extra_body is None else extra_body)}
        headers = self._headers(meta)
        t0 = time.monotonic()
        try:
            resp = await self._get_client().post(url, json=payload, headers=headers)
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as e:
            raise GatewayDownError(f"{url}: {type(e).__name__}: {e}") from e
        except httpx.HTTPError as e:
            raise BackendError(f"{url}: {type(e).__name__}: {e}") from e
        wall = time.monotonic() - t0
        code = resp.status_code
        if code in (429, 503):
            raise BusyError(f"{model}: HTTP {code}", _retry_after(resp.headers.get("retry-after")))
        if code in (400, 413) and _CONTEXT_RE.search(resp.text[:2000]):
            raise ContextTooLargeError(f"{model}: prompt does not fit the context window "
                                       f"(HTTP {code}: {resp.text[:BODY_LIMIT]})")
        if code == 408:      # the server was too slow for this request: say so, and let the next group try (not a bad request)
            raise BackendError(f"{model}: HTTP 408, the server was too slow (request timeout)")
        if 400 <= code < 500:
            raise JobFailedError(f"gateway rejected the request: HTTP {code} for model {model}: "
                                 f"{resp.text[:BODY_LIMIT]}")
        if code >= 400:
            raise BackendError(f"{url}: HTTP {code}: {resp.text[:BODY_LIMIT]}")
        try:
            data = resp.json()
            text = data["choices"][0]["message"]["content"]
            finish = data["choices"][0].get("finish_reason")
            msg = data["choices"][0]["message"]
            reasoning = msg.get("reasoning_content") or msg.get("reasoning") if isinstance(msg, dict) else None
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise BackendError(f"{url}: malformed completion response ({type(e).__name__})") from e

        usage = data.get("usage") if isinstance(data, dict) else None
        usage = usage if isinstance(usage, dict) else {}
        pt, ct = _opt_int(usage.get("prompt_tokens")), _opt_int(usage.get("completion_tokens"))
        if pt is None or ct is None:
            log.warning("gateway response for %s has no usable usage block; tokens recorded as null", model)
        h = resp.headers
        dur = h.get(H_DURATION)
        try:
            duration_ms = float(dur) if dur is not None else None
        except ValueError:
            duration_ms = None
        return ChatResult(
            text=text or "", model=model, prompt_tokens=pt, completion_tokens=ct,
            node=_node_host(h.get(H_NODE)), model_id=h.get(H_MODEL_ID), duration_ms=duration_ms,
            call_id=h.get(H_CALL_ID), wall_s=wall,
            finish_reason=finish if isinstance(finish, str) else None,
            cached_tokens=cached_extra(usage),
            reasoning_chars=len(reasoning) if isinstance(reasoning, str) else 0,
        )
