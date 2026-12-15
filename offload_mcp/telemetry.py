"""Telemetry record (PLAN section 6), savings math and sinks."""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import httpx
except ImportError:  # pragma: no cover
    import httpx2 as httpx  # type: ignore[no-redef]

from .config import Config, CounterfactualCfg, SinkCfg, load_prices

log = logging.getLogger("offload.telemetry")
SCHEMA = 1
PRICE_KEYS = ("input", "output", "cache_read", "cache_write")


@dataclass
class CallStat:
    stage: str            # "draft" | "critic"
    node: str
    model: str
    tokens_in: int
    tokens_out: int
    eval_duration_ns: int = 0
    total_duration_ns: int = 0
    round: int = 1


def cost_usd(prices: dict[str, dict[str, float | None]], model: str, *, input: float, output: float,
             cache_read: float = 0, cache_write: float = 0) -> float | None:
    """USD from token counts; None if any of the model's four prices is missing."""
    row = prices.get(model) or {}
    if any(row.get(k) is None for k in PRICE_KEYS):
        return None
    return (input * row["input"] + output * row["output"]
            + cache_read * row["cache_read"] + cache_write * row["cache_write"]) / 1e6


def _round_cost(v: float | None) -> float | None:
    return None if v is None else round(v, 6)


def build_record(*, job_id: str, task: str, route: str, node: str | None, model: str | None,
                 calls: list[CallStat], rounds: int, successful_draft: CallStat | None,
                 cf: CounterfactualCfg, prices: dict[str, dict[str, float | None]],
                 flags: int, files: int, args_chars: int, result_chars: int,
                 ts: datetime | None = None) -> dict[str, Any]:
    by_stage: dict[str, dict[str, int]] = {"draft": {"in": 0, "out": 0}, "critic": {"in": 0, "out": 0}}
    for c in calls:
        s = by_stage.setdefault(c.stage, {"in": 0, "out": 0})
        s["in"] += c.tokens_in
        s["out"] += c.tokens_out
    t_in = sum(c.tokens_in for c in calls)
    t_out = sum(c.tokens_out for c in calls)
    secs = sum(c.total_duration_ns for c in calls) / 1e9
    eval_s = sum(c.eval_duration_ns for c in calls) / 1e9
    tps = round(t_out / eval_s, 2) if eval_s > 0 else 0.0

    # Counterfactual: only the successful draft round (a cloud agent would not repeat the
    # local model's mistakes). No successful draft (busy/failed) -> zero tokens.
    if successful_draft is not None:
        cf_in = round(successful_draft.tokens_in * cf.tokenizer_factor * cf.agent_turns)
        cf_out = round(successful_draft.tokens_out * cf.tokenizer_factor)
        cf_cr = cf.cached_prefix_tokens * cf.agent_turns
        cf_cw = cf.cache_write_tokens
    else:
        cf_in = cf_out = cf_cr = cf_cw = 0
    cf_cost = cost_usd(prices, cf.model, input=cf_in, output=cf_out, cache_read=cf_cr, cache_write=cf_cw)

    oh_in, oh_out = round(args_chars / 4), round(result_chars / 4)
    oh_row = prices.get(cf.orchestrator_model) or {}
    oh_cost = None
    if oh_row.get("input") is not None and oh_row.get("output") is not None:
        oh_cost = (oh_in * oh_row["input"] + oh_out * oh_row["output"]) / 1e6

    savings_usd = None if cf_cost is None or oh_cost is None else cf_cost - oh_cost
    savings_tokens = (cf_in + cf_out + cf_cr + cf_cw) - (oh_in + oh_out)
    ts = ts or datetime.now(timezone.utc)
    return {
        "schema": SCHEMA, "job_id": job_id, "ts": ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "task": task,
        "route": route, "node": node, "model": model,
        "local": {"in": t_in, "out": t_out, "calls": len(calls), "rounds": rounds,
                  "secs": round(secs, 3), "tps": tps, "by_stage": by_stage},
        "local_cache": {"read": None, "write": None},   # Ollama does not report KV-cache hits
        "counterfactual": {"model": cf.model, "in": cf_in, "out": cf_out, "cache_read": cf_cr,
                           "cache_write": cf_cw, "est_cost_usd": _round_cost(cf_cost)},
        "cloud_overhead": {"in_est": oh_in, "out_est": oh_out, "est_cost_usd": _round_cost(oh_cost)},
        "est_savings_usd": _round_cost(savings_usd),
        "est_savings_tokens": savings_tokens,
        "flags": flags, "files": files,
    }


class Telemetry:
    def __init__(self, cfg: Config, transport: Any = None) -> None:
        self.cfg = cfg
        self.transport = transport
        self.prices = load_prices(cfg)

    def _jsonl_path(self, sink: SinkCfg) -> Path:
        return self.cfg.resolve_path(sink.path or ".offload/telemetry.jsonl")

    async def emit(self, record: dict[str, Any]) -> None:
        for sink in self.cfg.telemetry.sinks:
            try:
                if sink.type == "jsonl":
                    p = self._jsonl_path(sink)
                    p.parent.mkdir(parents=True, exist_ok=True)
                    with p.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(record, separators=(",", ":")) + "\n")
                elif sink.type == "http" and sink.url:
                    async with httpx.AsyncClient(transport=self.transport,
                                                 timeout=httpx.Timeout(sink.timeout_s)) as c:
                        r = await c.post(sink.url, json=record)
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
