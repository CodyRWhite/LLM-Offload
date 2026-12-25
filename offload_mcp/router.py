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
MAX_RETRY_AFTER_S = 300.0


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
        self.inflight_by_group: dict[str, int] = {}
        self.tps: dict[str, float] = {}             # learned speed per group
        self.tps_at: dict[str, float] = {}          # when its last sample came in
        self.samples: dict[str, int] = {}           # how many replies the learned speed rests on
        self.critic_tokens: float | None = None     # learned length of a critic reply
        self.cooldown_until = 0.0

    # ---- state helpers ------------------------------------------------
    @property
    def slots(self) -> int:
        return self.cfg.router.max_agent_slots

    def cooldown_remaining(self) -> float:
        return max(0.0, self.cooldown_until - self.clock())

    def in_cooldown(self) -> bool:
        return self.cooldown_remaining() > 0

    def cooldown(self, retry_after_s: float | None = None) -> None:
        """Start the cooldown: cooldown_s, or the gateway's Retry-After if that is longer (capped)."""
        secs = self.cfg.router.cooldown_s
        if retry_after_s:
            secs = max(secs, min(retry_after_s, MAX_RETRY_AFTER_S))
        self.cooldown_until = max(self.cooldown_until, self.clock() + secs)
        log.warning("gateway busy or unreachable; new jobs return busy for %.0fs", secs)

    def get_tps(self, model: str) -> float | None:
        """Learned tokens/sec, else the configured seed, else None (speed not known yet)."""
        v = self.tps.get(model)
        if v:
            return v
        return self.seed_tps(model)

    def seed_tps(self, model: str) -> float | None:
        g = self.cfg.group(model)
        if g and g.tps:
            return g.tps
        rc = self.cfg.router
        return rc.default_tps.get(model, rc.default_tps_fallback)

    # ---- per-group limits and size routing ---------------------------
    def group_inflight(self, model: str) -> int:
        return self.inflight_by_group.get(model, 0)

    def group_full(self, model: str) -> bool:
        g = self.cfg.group(model)
        return bool(g and g.concurrency and self.group_inflight(model) >= g.concurrency)

    def begin_call(self, model: str) -> bool:
        """Reserve one call on a group; False if the group is at its concurrency limit.
        Synchronous on purpose: no await between the check and the reservation."""
        if self.group_full(model):
            return False
        self.inflight_by_group[model] = self.group_inflight(model) + 1
        return True

    def end_call(self, model: str) -> None:
        self.inflight_by_group[model] = max(0, self.group_inflight(model) - 1)

    def fit(self, models: list[str], need_tokens: float, max_file_bytes: int = 0,
            keep_order: bool = False) -> list[str]:
        """The groups whose context window and file-size limit can take this job, in routing order.
        `keep_order`: an effort list's own order wins over route: smallest_fit."""
        out = []
        for m in models:
            g = self.cfg.group(m)
            if g and g.context_tokens and need_tokens > g.context_tokens:
                continue
            if max_file_bytes and max_file_bytes > self.cfg.group_max_file_bytes(m):
                continue
            out.append(m)
        if self.cfg.router.route == "smallest_fit" and not keep_order:
            out.sort(key=lambda m: (self.cfg.group(m).context_tokens if self.cfg.group(m) and
                                    self.cfg.group(m).context_tokens else float("inf")))
        return out

    def ready(self, kind: str, models: list[str], max_wait_s: float | None = None,
              out_tokens: float | None = None) -> list[str]:
        """Those of `models` that would be admitted right now."""
        limit = self.cfg.router.max_wait_s if max_wait_s is None else max_wait_s
        self.forget_stale_exclusions(kind, models)
        return [m for m in models if not self.group_full(m) and self.est_wait(m, kind, out_tokens) <= limit]

    def record_result(self, model: str, completion_tokens: int | None, duration_ms: float | None,
                      wall_s: float, kind: str | None = None) -> None:
        """Fold one completed call into the model's tokens/sec EWMA.

        Uses the gateway's response-duration header; falls back to wall time. Short replies are left
        out: "[]" after four seconds is not a speed of half a token per second.
        """
        if not completion_tokens or completion_tokens <= 0:
            return
        if kind == "critic":
            a = self.cfg.router.ewma_alpha
            self.critic_tokens = (float(completion_tokens) if self.critic_tokens is None
                                  else a * completion_tokens + (1 - a) * self.critic_tokens)
        if completion_tokens < self.cfg.router.min_sample_tokens:
            return
        secs = duration_ms / 1000.0 if duration_ms and duration_ms > 0 else wall_s
        if secs <= 0:
            return
        obs = completion_tokens / secs
        a = self.cfg.router.ewma_alpha
        prev = self.tps.get(model)
        self.tps[model] = obs if prev is None else a * obs + (1 - a) * prev
        self.tps_at[model] = self.clock()
        self.samples[model] = self.samples.get(model, 0) + 1

    def forget_stale_exclusions(self, kind: str, models: list[str]) -> None:
        """Drop a learned speed that keeps a group out of the configured router.max_wait_s even with an
        empty queue, once it is older than relearn_after_s. An excluded group is never called, so
        without this it could never show that it has recovered. A caller's own smaller wait limit or a
        long queue is no reason to forget a speed, and neither is a status request (it only reads)."""
        for m in models:
            if m in self.tps and self.est_wait(m, kind, queued=False) > self.cfg.router.max_wait_s:
                if self.clock() - self.tps_at.setdefault(m, self.clock()) >= self.cfg.router.relearn_after_s:
                    del self.tps[m], self.tps_at[m]
                    self.samples.pop(m, None)
                    log.info("forgot the measured speed of %s; it gets another try", m)

    def wait_tps(self, model: str) -> float | None:
        """The speed a wait is estimated with. One reply says little (prompt reading or a model load
        can be most of its time), so a single sample may make a group look faster than its seed but never
        slower: it takes two to lock a group out."""
        learned = self.tps.get(model)
        if learned and self.samples.get(model) == 1:
            seed = self.seed_tps(model)
            return max(learned, seed) if seed else None
        return learned or self.seed_tps(model)

    def est_wait(self, model: str, kind: str, out_tokens: float | None = None, queued: bool = True) -> float:
        """Estimated seconds for one more call. An unknown speed gives 0: the model starts usable
        and its speed is learned from the first real response. `out_tokens`: what this job's own reply
        is expected to hold (a draft is about the size of its files); without it the configured
        expected_tokens for the kind. `queued=False`: as if nothing else were in flight."""
        tps = self.wait_tps(model)
        if tps is None:
            return 0.0
        rc = self.cfg.router
        exp = rc.expected_tokens.get(kind, 3000.0)
        if kind == "critic":
            if self.critic_tokens is not None:
                exp = min(exp, self.critic_tokens)      # only ever shortens the wait
        elif out_tokens:
            exp = max(out_tokens, float(rc.min_sample_tokens))
        # a configured group is a separate set of servers: its own queue counts, not the whole process
        g = self.cfg.group(model)
        queue = 0 if not queued else self.group_inflight(model) if g else self.inflight
        waves = queue // g.concurrency + 1 if g and g.concurrency else queue + 1
        return waves * exp / max(tps, 1e-6)

    def _try_reserve(self, kind: str, models: list[str], max_wait_s: float,
                     out_tokens: float | None = None) -> tuple[Slot | None, str, float | None]:
        if self.in_cooldown():
            return None, f"gateway cooling down for {self.cooldown_remaining():.0f}s", None
        if not models:
            return None, "no models configured", None
        if self.inflight >= self.slots:
            best = min((self.est_wait(m, kind, out_tokens) for m in models), default=None)
            return None, f"all {self.slots} agent slots in use", best
        free = [m for m in models if not self.group_full(m)]
        if not free:
            return None, "every model group that fits is at its concurrency limit", None
        models = free
        self.forget_stale_exclusions(kind, models)
        ests = [(m, self.est_wait(m, kind, out_tokens)) for m in models]
        best = min(e for _m, e in ests)
        ok = [m for m, e in ests if e <= max_wait_s]
        if not ok:
            return None, f"estimated wait {best:.0f}s exceeds max_wait_s={max_wait_s:.0f}", best
        self.inflight += 1
        return Slot(ok, dict(ests)[ok[0]]), "", best

    @asynccontextmanager
    async def acquire(self, kind: str, models: list[str], max_wait_s: float | None = None,
                      queue_wait_s: float | None = None, out_tokens: float | None = None) -> AsyncIterator[Slot]:
        """Reserve a global slot; raise NoCapacityError if none is available in time.

        `kind` is the expected_tokens key (docs/code/critic). A cooldown never queues: it
        raises immediately.
        """
        rc = self.cfg.router
        max_wait = rc.max_wait_s if max_wait_s is None else max_wait_s
        queue_wait = rc.queue_wait_s if queue_wait_s is None else queue_wait_s
        deadline = self.clock() + queue_wait
        while True:
            slot, reason, best = self._try_reserve(kind, models, max_wait, out_tokens)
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
        def entry(n: str, k: str) -> dict:
            t = self.get_tps(n)
            e: dict = {"tps": None if t is None else round(t, 1), "est_wait_s": round(self.est_wait(n, k), 1)}
            g = self.cfg.group(n)
            if g:
                e.update(inflight=self.group_inflight(n), concurrency=g.concurrency,
                         context_tokens=g.context_tokens, max_file_bytes=self.cfg.group_max_file_bytes(n))
            return e

        models = {n: entry(n, k) for n, k in kinds.items()}
        draft_models = m.draft.get("docs") or next(iter(m.draft.values()), [])
        draft_ok = any(self.est_wait(n, "docs") <= self.cfg.router.max_wait_s and not self.group_full(n)
                       for n in draft_models)
        available = (reachable and not self.in_cooldown() and self.inflight < self.slots and draft_ok)
        return {
            "local_available": available,
            "gateway_reachable": reachable,
            "inflight": self.inflight,
            "slots": self.slots,
            "cooldown_s": round(self.cooldown_remaining(), 1),
            "models": models,
            # compact: only present when some group in use has no context_tokens (too-long prompts unchecked)
            **({"no_context_limit": no_ctx} if (no_ctx := self.cfg.groups_without_context()) else {}),
            **({"effort": self.cfg.router.effort} if self.cfg.router.effort is not None else {}),
        }
