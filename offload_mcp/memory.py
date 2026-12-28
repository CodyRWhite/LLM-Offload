"""Free memory of the PCs behind the model groups, asked right before a call.

A gateway knows that a server exists, not that a game or a video job took its memory. A group with `memory`
settings is only used when its PC says that it has room; a PC that is off costs `TIMEOUT_S`, once per job.
The answer is {"mem_available_mb": N, "swap_free_mb": N, "swap_total_mb": N, "model_loaded": 0 or 1 (optional)}.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
from typing import Any

try:
    import httpx
except ImportError:  # pragma: no cover
    import httpx2 as httpx  # type: ignore[no-redef]

from .config import MemoryCfg

log = logging.getLogger("offload.memory")
TIMEOUT_S = 2.0            # for the whole answer of a PC
MAX_REPLY = 2048
_KEYS = ("mem_available_mb", "swap_free_mb", "swap_total_mb")


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0


async def _fetch(client: Any, url: str) -> dict[str, Any] | None:
    async with client.stream("GET", url, headers={"Accept": "application/json"}) as r:
        if r.status_code != 200:             # redirects are not followed
            return None
        body = b""
        async for chunk in r.aiter_bytes():
            body += chunk
            if len(body) > MAX_REPLY:
                return None
    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, dict) or not all(_number(data.get(k)) for k in _KEYS):
        return None
    loaded = data.get("model_loaded", 0)
    return None if isinstance(loaded, bool) or loaded not in (0, 1) else {**data, "model_loaded": loaded == 1}


def judge(m: MemoryCfg, answer: dict[str, Any] | None) -> str | None:
    """None when the PC has room, else the reason."""
    if answer is None:
        return "its PC does not answer (off, or its memory check is not running)" if m.required else None
    need, when = m.min_available_mb, ""
    if answer["model_loaded"] and m.min_available_loaded_mb is not None:
        need, when = m.min_available_loaded_mb, " while the model is loaded"
    if answer["mem_available_mb"] < need:
        return f"its PC has {answer['mem_available_mb']:.0f} MB memory free, less than the {need:.0f} MB needed{when}"
    if answer["swap_total_mb"] > 0 and answer["swap_free_mb"] < m.min_swap_free_mb:
        return f"its PC has {answer['swap_free_mb']:.0f} MB swap free, less than the {m.min_swap_free_mb:.0f} MB needed"
    return None


async def no_room(checks: dict[str, MemoryCfg], transport: Any = None) -> dict[str, str]:
    """The groups whose PC has no room now, with the reason. All PCs are asked at the same time."""
    if not checks:
        return {}

    async def ask(m: MemoryCfg) -> str | None:
        answer = None
        try:
            answer = await asyncio.wait_for(_fetch(client, m.url), TIMEOUT_S)
        except (httpx.HTTPError, asyncio.TimeoutError, ValueError) as e:
            log.info("no usable answer to a memory check: %s", type(e).__name__)
        return judge(m, answer)

    # trust_env off: a proxy must not answer for the PC
    async with httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(TIMEOUT_S), trust_env=False) as client:
        said = await asyncio.gather(*(ask(m) for m in checks.values()))
    return {g: why for g, why in zip(checks, said) if why}
