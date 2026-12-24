"""Telemetry record (PLAN section 6), savings math and sinks."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import httpx
except ImportError:  # pragma: no cover
    import httpx2 as httpx  # type: ignore[no-redef]

from .config import Config, CounterfactualCfg, SinkCfg, load_prices

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

log = logging.getLogger("offload.telemetry")
ENV_PROJECT, ENV_SESSION = "OFFLOAD_PROJECT", "OFFLOAD_SESSION"
LABEL_MAX = 100
_DRIVE_RE = re.compile(r"[A-Za-z]:[\\/]")
SCHEMA = 2
PRICE_KEYS = ("input", "output", "cache_read", "cache_write")


@dataclass
class CallStat:
    stage: str                      # "draft" | "critic"
    model: str                      # LiteLLM model group
    tokens_in: int | None           # None: gateway returned no usage
    tokens_out: int | None
    node: str | None = None         # x-litellm-model-api-base host
    model_id: str | None = None     # x-litellm-model-id
    duration_ms: float | None = None  # x-litellm-response-duration-ms
    call_id: str | None = None      # x-litellm-call-id
    wall_s: float = 0.0
    round: int = 1

    @property
    def secs(self) -> float:
        return self.duration_ms / 1000.0 if self.duration_ms and self.duration_ms > 0 else self.wall_s


def _sum(vals: list[int | None]) -> int | None:
    """Sum of known values; None when no call reported any."""
    known = [v for v in vals if v is not None]
    return sum(known) if known else None


def cost_usd(prices: dict[str, dict[str, float | None]], model: str, *, input: float, output: float,
             cache_read: float = 0, cache_write: float = 0) -> float | None:
    """USD from token counts; None if any of the model's four prices is missing."""
    row = prices.get(model) or prices.get(model.lower()) or {}
    if any(row.get(k) is None for k in PRICE_KEYS):
        return None
    return (input * row["input"] + output * row["output"]
            + cache_read * row["cache_read"] + cache_write * row["cache_write"]) / 1e6


def _round_cost(v: float | None) -> float | None:
    return None if v is None else round(v, 6)


def build_record(*, job_id: str, task: str, route: str, fallback_model: str | None, model: str | None,
                 calls: list[CallStat], rounds: int, successful_draft: CallStat | None,
                 cf: CounterfactualCfg, prices: dict[str, dict[str, float | None]],
                 flags: int, files: int, args_chars: int, result_chars: int,
                 critic: str | None = None, budget: str | None = None, ts: datetime | None = None,
                 effort: str | None = None) -> dict[str, Any]:
    """Dollar fields are a convenience estimate. The authoritative cost calculation is the
    orchestrator's nightly job, from these records plus LiteLLM spend logs joined on job_id."""
    by_stage: dict[str, dict[str, int | None]] = {"draft": {"in": 0, "out": 0}, "critic": {"in": 0, "out": 0}}
    for st in sorted({c.stage for c in calls} | {"draft", "critic"}):
        sc = [c for c in calls if c.stage == st]
        by_stage[st] = {"in": _sum([c.tokens_in for c in sc]) if sc else 0,
                        "out": _sum([c.tokens_out for c in sc]) if sc else 0}
    t_in = _sum([c.tokens_in for c in calls]) if calls else 0
    t_out = _sum([c.tokens_out for c in calls]) if calls else 0
    secs = sum(c.secs for c in calls)
    timed = [c for c in calls if c.tokens_out and c.secs > 0]
    tps = round(sum(c.tokens_out for c in timed) / sum(c.secs for c in timed), 2) if timed else 0.0

    nodes = list(dict.fromkeys(c.node for c in calls if c.node))
    first_draft = next((c for c in calls if c.stage == "draft"), None)
    node = first_draft.node if first_draft else None

    # Counterfactual: only the successful draft round (a cloud agent would not repeat the
    # local model's mistakes). No successful draft (busy/failed) -> zero tokens; no usage -> null.
    cf_model = fallback_model
    cf_in: int | None
    cf_out: int | None
    if successful_draft is not None:
        cf_in = (None if successful_draft.tokens_in is None
                 else round(successful_draft.tokens_in * cf.tokenizer_factor * cf.agent_turns))
        cf_out = (None if successful_draft.tokens_out is None
                  else round(successful_draft.tokens_out * cf.tokenizer_factor))
        cf_cr = cf.cached_prefix_tokens * cf.agent_turns
        cf_cw = cf.cache_write_tokens
    else:
        cf_in = cf_out = cf_cr = cf_cw = 0
    if cf_in is None or cf_out is None or cf_model is None:
        cf_cost = None
    else:
        cf_cost = cost_usd(prices, cf_model, input=cf_in, output=cf_out, cache_read=cf_cr, cache_write=cf_cw)

    oh_in, oh_out = round(args_chars / 4), round(result_chars / 4)
    oh_row = prices.get(cf.orchestrator_model) or {}
    oh_cost = None
    if oh_row.get("input") is not None and oh_row.get("output") is not None:
        oh_cost = (oh_in * oh_row["input"] + oh_out * oh_row["output"]) / 1e6

    savings_usd = None if cf_cost is None or oh_cost is None else cf_cost - oh_cost
    savings_tokens = (None if cf_in is None or cf_out is None
                      else (cf_in + cf_out + cf_cr + cf_cw) - (oh_in + oh_out))
    ts = ts or datetime.now(timezone.utc)
    rec = {
        "schema": SCHEMA, "job_id": job_id, "ts": ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "task": task,
        "route": route, "fallback_model": fallback_model, "node": node, "nodes": nodes, "model": model,
        "litellm_call_ids": [c.call_id for c in calls if c.call_id],
        "local": {"in": t_in, "out": t_out, "calls": len(calls), "rounds": rounds,
                  "secs": round(secs, 3), "tps": tps, "by_stage": by_stage},
        "call_log": [{"stage": c.stage, "round": c.round, "model": c.model, "node": c.node,
                      "model_id": c.model_id, "duration_ms": c.duration_ms, "call_id": c.call_id,
                      "in": c.tokens_in, "out": c.tokens_out} for c in calls],
        "local_cache": {"read": None, "write": None},   # not reported by the gateway
        "counterfactual": {"model": cf_model, "in": cf_in, "out": cf_out, "cache_read": cf_cr,
                           "cache_write": cf_cw, "est_cost_usd": _round_cost(cf_cost)},
        "cloud_overhead": {"in_est": oh_in, "out_est": oh_out, "est_cost_usd": _round_cost(oh_cost)},
        "est_savings_usd": _round_cost(savings_usd),
        "est_savings_tokens": savings_tokens,
        "flags": flags, "files": files, "critic": critic, "budget": budget,
    }
    if effort:       # only with router.effort: records of older configs keep their exact keys
        rec["effort"] = effort
    return rec


def clean_label(value: object, what: str) -> str | None:
    """A label is a name, nothing else: an ordinary folder or project name such as "Home Garden" or
    "group/app". Paths, control characters and very long text are dropped."""
    if value is None or value == "":
        return None
    if (isinstance(value, str) and len(value) <= LABEL_MAX and value.isprintable() and value == value.strip()
            and value[0].isalnum() and "\\" not in value and ".." not in value and not _DRIVE_RE.match(value)):
        return value
    log.warning("telemetry %s label ignored: use a plain name of at most %d characters, not a path", what, LABEL_MAX)
    return None


def append_line(path: Path, line: str) -> None:
    """Append one line so that concurrent processes cannot interleave: O_APPEND, one write() call
    for the whole record, and an advisory lock around it (covers filesystems and platforms where
    append is not atomic for large writes)."""
    data = (line + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        elif msvcrt is not None:  # pragma: no cover - Windows
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)   # closing releases the lock


class Telemetry:
    def __init__(self, cfg: Config, transport: Any = None) -> None:
        self.cfg = cfg
        self.transport = transport
        self.prices = load_prices(cfg)

    def _jsonl_path(self, sink: SinkCfg) -> Path:
        return self.cfg.resolve_path(sink.path or ".offload/telemetry.jsonl")

    def labels(self) -> dict[str, str | None]:
        t = self.cfg.telemetry
        return {"project": clean_label(t.project or os.environ.get(ENV_PROJECT), "project"),
                "session": clean_label(t.session or os.environ.get(ENV_SESSION), "session")}

    async def emit(self, record: dict[str, Any]) -> None:
        record = {**record, **self.labels()}
        for sink in self.cfg.telemetry.sinks:
            try:
                if sink.type == "jsonl":
                    p = self._jsonl_path(sink)
                    p.parent.mkdir(parents=True, exist_ok=True)
                    await asyncio.to_thread(append_line, p, json.dumps(record, separators=(",", ":")))
                elif sink.type == "http" and sink.url:
                    headers: dict[str, str] = {}
                    if sink.token_env:
                        token = os.environ.get(sink.token_env, "").strip()
                        if not token:
                            log.warning("telemetry http sink %s skipped: env var %s is not set",
                                        sink.url, sink.token_env)
                            continue
                        headers["Authorization"] = f"Bearer {token}"
                    async with httpx.AsyncClient(transport=self.transport,
                                                 timeout=httpx.Timeout(sink.timeout_s)) as c:
                        r = await c.post(sink.url, json=record, headers=headers)
                        if r.status_code >= 400:
                            log.warning("telemetry http sink %s -> HTTP %s", sink.url, r.status_code)
                else:
                    log.warning("unknown telemetry sink type: %s", sink.type)
            except Exception as e:  # sinks must never break a job
                log.warning("telemetry sink %s failed: %s", sink.type, e)

    def find(self, job_id: str) -> dict[str, Any] | None:
        """Latest record for job_id in the first jsonl sink."""
        for sink in self.cfg.telemetry.sinks:
            if sink.type != "jsonl":
                continue
            p = self._jsonl_path(sink)
            if not p.is_file():
                return None
            found = None
            with p.open(encoding="utf-8") as fh:
                for line in fh:
                    if job_id in line:
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            continue
                        if rec.get("job_id") == job_id:
                            found = rec
            return found
        return None
