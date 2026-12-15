import asyncio
import json

import pytest

from fakes import FakeNode
from offload_mcp.backend import httpx
from offload_mcp.config import Config, CounterfactualCfg
from offload_mcp.telemetry import CallStat, Telemetry, build_record

CF = CounterfactualCfg(model="sonnet", orchestrator_model="sonnet", tokenizer_factor=1.1,
                       agent_turns=5, cached_prefix_tokens=1000, cache_write_tokens=2000)
CALLS = [
    CallStat("draft", "dgx1", "m", 1000, 400, 4_000_000_000, 5_000_000_000, round=1),
    CallStat("draft", "dgx1", "m", 1200, 500, 5_000_000_000, 6_000_000_000, round=2),
    CallStat("critic", "dgx2", "c", 800, 100, 1_000_000_000, 2_000_000_000),
]


def rec(prices):
    return build_record(job_id="j", task="docs", route="local", node="dgx1", model="m", calls=CALLS,
                        rounds=2, successful_draft=CALLS[1], cf=CF, prices=prices, flags=3, files=1,
                        args_chars=400, result_chars=800)


def test_null_prices_give_null_dollars_but_tokens():
    prices = {"sonnet": {"input": None, "output": None, "cache_read": None, "cache_write": None}}
    r = rec(prices)
    assert r["counterfactual"]["est_cost_usd"] is None
    assert r["cloud_overhead"]["est_cost_usd"] is None
    assert r["est_savings_usd"] is None
    assert r["counterfactual"]["in"] == round(1200 * 1.1 * 5) == 6600
    assert r["counterfactual"]["out"] == round(500 * 1.1) == 550
    assert r["counterfactual"]["cache_read"] == 5000 and r["counterfactual"]["cache_write"] == 2000
    assert r["cloud_overhead"] == {"in_est": 100, "out_est": 200, "est_cost_usd": None}
    assert r["est_savings_tokens"] == 6600 + 550 + 5000 + 2000 - 300
    assert r["local"]["in"] == 3000 and r["local"]["out"] == 1000 and r["local"]["calls"] == 3
    assert r["local"]["by_stage"] == {"draft": {"in": 2200, "out": 900}, "critic": {"in": 800, "out": 100}}
    assert r["local"]["secs"] == 13.0 and r["local"]["tps"] == 100.0
    assert r["local_cache"] == {"read": None, "write": None}


def test_missing_model_prices_null():
    assert rec({})["est_savings_usd"] is None


def test_prices_arithmetic():
    prices = {"sonnet": {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write": 3.75}}
    r = rec(prices)
    cf = (6600 * 3.0 + 550 * 15.0 + 5000 * 0.3 + 2000 * 3.75) / 1e6
    oh = (100 * 3.0 + 200 * 15.0) / 1e6
    assert r["counterfactual"]["est_cost_usd"] == pytest.approx(cf, abs=1e-6)
    assert r["cloud_overhead"]["est_cost_usd"] == pytest.approx(oh, abs=1e-6)
    assert r["est_savings_usd"] == pytest.approx(cf - oh, abs=1e-6)


def test_schema_keys_exact():
    r = rec({})
    assert list(r) == ["schema", "job_id", "ts", "task", "route", "node", "model", "local", "local_cache",
                       "counterfactual", "cloud_overhead", "est_savings_usd", "est_savings_tokens",
                       "flags", "files"]
    assert r["schema"] == 1


def test_busy_record_has_zero_counterfactual():
    r = build_record(job_id="j", task="docs", route="busy", node=None, model=None, calls=[], rounds=0,
                     successful_draft=None, cf=CF, prices={}, flags=0, files=0, args_chars=40, result_chars=40)
    assert r["counterfactual"]["in"] == 0 and r["counterfactual"]["cache_read"] == 0
    assert r["est_savings_tokens"] == -20


def test_sinks_jsonl_and_http_failure_is_swallowed(tmp_path):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(500)

    cfg = Config.model_validate({"telemetry": {"sinks": [
        {"type": "jsonl", "path": str(tmp_path / "sub" / "t.jsonl")},
        {"type": "http", "url": "http://hook.invalid/x"},
        {"type": "http", "url": "http://boom.invalid/x"}]}})
    t = Telemetry(cfg, transport=httpx.MockTransport(
        lambda r: (_ for _ in ()).throw(httpx.ConnectError("x", request=r)) if "boom" in r.url.host else handler(r)))
    asyncio.run(t.emit({"job_id": "a", "n": 1}))
    asyncio.run(t.emit({"job_id": "b", "n": 2}))
    lines = (tmp_path / "sub" / "t.jsonl").read_text().splitlines()
    assert [json.loads(x)["job_id"] for x in lines] == ["a", "b"]
    assert len(seen) == 2
    assert t.find("b")["n"] == 2 and t.find("zzz") is None
