"""Gateway admission control (PLAN section 4).

LiteLLM picks the node. This router only decides whether to start a job now: a global
slot limit per process, a per-model throughput EWMA for wait estimates, and a cooldown
after the gateway signals overload.

All state mutation happens in synchronous sections (no awaits between checking and
reserving a slot), so concurrent tool calls on one event loop are safe.
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator

from .backend import GatewayBackend
from .config import Config

log = logging.getLogger("offload.router")


class NoCapacityError(Exception):
    """No slot, in cooldown, or estimated wait is over max_wait_s."""

    def __init__(self, reason: str, best_est_wait_s: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.best_est_wait_s = best_est_wait_s


@dataclass
class Slot:
    models: list[str]       # admissible model groups, in preference order
    est_wait_s: float       # estimate for the first of them


class Router:
    def __init__(self, cfg: Config, backend: GatewayBackend, clock=time.monotonic) -> None:
        self.cfg = cfg
        self.backend = backend
        self.clock = clock
        self.inflight = 0
        self.tps: dict[str, float] = {}
        self.cooldown_until = 0.0

    # ---- state helpers ------------------------------------------------
    @property
    def slots(self) -> int:
        return self.cfg.router.max_agent_slots

    def cooldown_remaining(self) -> float:
        return max(0.0, self.cooldown_until - self.clock())

    def in_cooldown(self) -> bool:
        return self.cooldown_remaining() > 0

    def cooldown(self) -> None:
        self.cooldown_until = self.clock() + self.cfg.router.cooldown_s
        log.warning("gateway busy or unreachable; new jobs return busy for %.0fs", self.cfg.router.cooldown_s)

    def get_tps(self, model: str) -> float | None:
        """Learned tokens/sec, else the configured seed, else None (speed not known yet)."""
        v = self.tps.get(model)
        if v:
            return v
        rc = self.cfg.router
        return rc.default_tps.get(model, rc.default_tps_fallback)

    def record_result(self, model: str, completion_tokens: int | None, duration_ms: float | None,
                      wall_s: float) -> None:
        """Fold one completed call into the model's tokens/sec EWMA.

        Uses the gateway's response-duration header; falls back to wall time.
        """
        if not completion_tokens or completion_tokens <= 0:
            return
        secs = duration_ms / 1000.0 if duration_ms and duration_ms > 0 else wall_s
        if secs <= 0:
            return
        obs = completion_tokens / secs
        a = self.cfg.router.ewma_alpha
        prev = self.tps.get(model)
        self.tps[model] = obs if prev is None else a * obs + (1 - a) * prev

    def est_wait(self, model: str, kind: str) -> float:
        """Estimated seconds for one more call. An unknown speed gives 0: the model starts usable
        and its speed is learned from the first real response."""
        tps = self.get_tps(model)
        if tps is None:
            return 0.0
        exp = self.cfg.router.expected_tokens.get(kind, 3000.0)
        return (self.inflight + 1) * exp / max(tps, 1e-6)

    def _try_reserve(self, kind: str, models: list[str], max_wait_s: float) -> tuple[Slot | None, str, float | None]:
        if self.in_cooldown():
            return None, f"gateway cooling down for {self.cooldown_remaining():.0f}s", None
        if not models:
            return None, "no models configured", None
        ests = [(m, self.est_wait(m, kind)) for m in models]
        best = min(e for _m, e in ests)
        if self.inflight >= self.slots:
            return None, f"all {self.slots} agent slots in use", best
        ok = [m for m, e in ests if e <= max_wait_s]
        if not ok:
            return None, f"estimated wait {best:.0f}s exceeds max_wait_s={max_wait_s:.0f}", best
        self.inflight += 1
        return Slot(ok, dict(ests)[ok[0]]), "", best

    @asynccontextmanager
    async def acquire(self, kind: str, models: list[str], max_wait_s: float | None = None,
                      queue_wait_s: float | None = None) -> AsyncIterator[Slot]:
        """Reserve a global slot; raise NoCapacityError if none is available in time.

        `kind` is the expected_tokens key (docs/code/critic). A cooldown never queues: it
        raises immediately.
        """
        rc = self.cfg.router
        max_wait = rc.max_wait_s if max_wait_s is None else max_wait_s
        queue_wait = rc.queue_wait_s if queue_wait_s is None else queue_wait_s
        deadline = self.clock() + queue_wait
        while True:
            slot, reason, best = self._try_reserve(kind, models, max_wait)
            if slot:
                break
            remaining = deadline - self.clock()
            if remaining <= 0 or self.in_cooldown():
                raise NoCapacityError(reason, best)
            await asyncio.sleep(min(rc.poll_interval_s, remaining))
        try:
            yield slot
        finally:
            self.inflight = max(0, self.inflight - 1)

    # ---- status -------------------------------------------------------
    async def status(self) -> dict:
        reachable = await self.backend.liveliness()
        m = self.cfg.models
        kinds: dict[str, str] = {}
        for task, names in m.draft.items():
            for n in names:
                kinds.setdefault(n, task)
        for n in m.critic:
            kinds.setdefault(n, "critic")
        models = {n: {"tps": None if (t := self.get_tps(n)) is None else round(t, 1),
                      "tps_known": self.get_tps(n) is not None,
                      "est_wait_s": round(self.est_wait(n, k), 1)}
                  for n, k in kinds.items()}
        draft_models = m.draft.get("docs") or next(iter(m.draft.values()), [])
        draft_ok = any(self.est_wait(n, "docs") <= self.cfg.router.max_wait_s for n in draft_models)
        available = (reachable and not self.in_cooldown() and self.inflight < self.slots and draft_ok)
        return {
            "local_available": available,
            "gateway_reachable": reachable,
            "inflight": self.inflight,
            "slots": self.slots,
            "cooldown_s": round(self.cooldown_remaining(), 1),
            "models": models,
        }
