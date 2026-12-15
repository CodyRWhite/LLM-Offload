"""Capacity-aware node/model selection (PLAN section 4).

All state mutation happens in synchronous sections (no awaits between choosing a
slot and reserving it), so concurrent tool calls on one event loop are safe.
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import AsyncIterator, Iterable

from .backend import BackendError, OllamaBackend
from .config import Config

log = logging.getLogger("offload.router")


class NoCapacityError(Exception):
    """No (node, model) pair is available within max_wait_s."""

    def __init__(self, reason: str, best_est_wait_s: float | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.best_est_wait_s = best_est_wait_s


@dataclass
class Slot:
    node: str
    url: str
    model: str
    est_wait_s: float


@dataclass
class _PsEntry:
    ts: float
    up: bool
    loaded: set[str] = field(default_factory=set)


def _norm(name: str) -> str:
    return name if ":" in name else name + ":latest"


class Router:
    def __init__(self, cfg: Config, backend: OllamaBackend, clock=time.monotonic) -> None:
        self.cfg = cfg
        self.backend = backend
        self.clock = clock
        self.inflight: dict[str, int] = {n: 0 for n in cfg.nodes}
        self.tps: dict[tuple[str, str], float] = {}
        self.cooldown_until: dict[str, float] = {}
        self._ps: dict[str, _PsEntry] = {}

    # ---- /api/ps cache ------------------------------------------------
    async def _refresh_node(self, node: str) -> None:
        ent = self._ps.get(node)
        if ent and self.clock() - ent.ts < self.cfg.router.ps_cache_s:
            return
        try:
            names = await self.backend.ps(self.cfg.nodes[node].url)
            self._ps[node] = _PsEntry(self.clock(), True, {_norm(n) for n in names})
        except BackendError as e:
            log.warning("node %s unreachable via /api/ps: %s", node, e)
            self._ps[node] = _PsEntry(self.clock(), False)

    async def refresh(self) -> None:
        await asyncio.gather(*(self._refresh_node(n) for n in self.cfg.nodes))

    # ---- state helpers ------------------------------------------------
    def in_cooldown(self, node: str) -> bool:
        return self.clock() < self.cooldown_until.get(node, 0.0)

    def cooldown(self, node: str) -> None:
        self.cooldown_until[node] = self.clock() + self.cfg.router.cooldown_s
        log.warning("node %s in cooldown for %.0fs", node, self.cfg.router.cooldown_s)

    def get_tps(self, node: str, model: str) -> float:
        v = self.tps.get((node, model))
        if v:
            return v
        m = self.cfg.models
        return m.default_tps.get(model, m.default_tps_fallback)

    def record_result(self, node: str, model: str, eval_count: int, eval_duration_ns: int) -> None:
        if eval_count <= 0 or eval_duration_ns <= 0:
            return
        obs = eval_count / (eval_duration_ns / 1e9)
        a = self.cfg.router.ewma_alpha
        prev = self.tps.get((node, model))
        self.tps[(node, model)] = obs if prev is None else a * obs + (1 - a) * prev

    def est_wait(self, node: str, model: str, kind: str) -> float:
        exp = self.cfg.router.expected_tokens.get(kind, 3000.0)
        return (self.inflight.get(node, 0) + 1) * exp / max(self.get_tps(node, model), 1e-6)

    def _candidates(self, models: list[str], exclude: Iterable[str]) -> list[tuple[str, str, int]]:
        """(node, model, pref_idx) for up, non-cooled, non-excluded nodes with the model loaded."""
        excl = set(exclude)
        out = []
        for node in self.cfg.nodes:
            ent = self._ps.get(node)
            if node in excl or self.in_cooldown(node) or not ent or not ent.up:
                continue
            for idx, m in enumerate(models):
                if _norm(m) in ent.loaded:
                    out.append((node, m, idx))
        return out

    def _try_reserve(self, kind: str, models: list[str], max_wait_s: float,
                     exclude: Iterable[str]) -> tuple[Slot | None, str, float | None]:
        cands = self._candidates(models, exclude)
        if not cands:
            return None, "no node available (down, cooling down, or model not loaded)", None
        node_order = {n: i for i, n in enumerate(self.cfg.nodes)}
        scored = sorted(
            ((self.est_wait(n, m, kind), idx, node_order[n], n, m) for n, m, idx in cands)
        )
        best_any = scored[0][0]
        free = [s for s in scored if self.inflight[s[3]] < self.cfg.nodes[s[3]].max_agent_slots]
        if not free:
            return None, "all nodes at max_agent_slots", best_any
        est, _, _, node, model = free[0]
        if est > max_wait_s:
            return None, f"estimated wait {est:.0f}s exceeds max_wait_s={max_wait_s:.0f}", est
        self.inflight[node] += 1
        return Slot(node, self.cfg.nodes[node].url, model, est), "", est

    @asynccontextmanager
    async def acquire(self, kind: str, models: list[str], max_wait_s: float | None = None,
                      queue_wait_s: float | None = None,
                      exclude: Iterable[str] = ()) -> AsyncIterator[Slot]:
        """Reserve a slot on the best (node, model); raise NoCapacityError if none in time.

        `kind` is the expected_tokens key (docs/code/critic).
        """
        rc = self.cfg.router
        max_wait = rc.max_wait_s if max_wait_s is None else max_wait_s
        queue_wait = rc.queue_wait_s if queue_wait_s is None else queue_wait_s
        deadline = self.clock() + queue_wait
        excl = list(exclude)
        while True:
            await self.refresh()
            slot, reason, best = self._try_reserve(kind, models, max_wait, excl)
            if slot:
                break
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise NoCapacityError(reason, best)
            await asyncio.sleep(min(rc.poll_interval_s, remaining))
        try:
            yield slot
        finally:
            self.inflight[slot.node] = max(0, self.inflight[slot.node] - 1)

    # ---- status -------------------------------------------------------
    async def status(self) -> dict:
        await self.refresh()
        nodes = {}
        available = False
        docs_models = self.cfg.models.draft.get("docs", [])
        for node, ncfg in self.cfg.nodes.items():
            ent = self._ps.get(node)
            up = bool(ent and ent.up)
            cooling = self.in_cooldown(node)
            loaded = []
            if ent:
                known = list(dict.fromkeys(docs_models + [m for ms in self.cfg.models.draft.values() for m in ms]
                                           + self.cfg.models.critic))
                loaded = [m for m in known if _norm(m) in ent.loaded]
            ests = [self.est_wait(node, m, "docs") for m in docs_models if m in loaded]
            est = round(min(ests), 1) if ests else None
            nodes[node] = {
                "up": up,
                "cooldown_s": round(self.cooldown_until[node] - self.clock(), 1) if cooling else 0,
                "loaded_models": loaded,
                "inflight": self.inflight[node],
                "est_wait_s": est,
            }
            if (up and not cooling and est is not None and self.inflight[node] < ncfg.max_agent_slots
                    and est <= self.cfg.router.max_wait_s):
                available = True
        return {"local_available": available, "nodes": nodes}
