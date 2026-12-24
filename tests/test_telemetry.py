import asyncio
import json

import pytest

from fakes import FakeGateway
from offload_mcp.backend import httpx
from offload_mcp.config import Config, CounterfactualCfg
from offload_mcp.telemetry import CallStat, Telemetry, build_record
from test_pipeline import GOOD, api_key, build, go, records, repo  # noqa: F401

CF = CounterfactualCfg(orchestrator_model="sonnet", tokenizer_factor=1.1,
                       agent_turns=5, cached_prefix_tokens=1000, cache_write_tokens=2000)
CALLS = [
    CallStat("draft", "m", 1000, 400, node="node-a", model_id="id1", duration_ms=4000, call_id="c1", wall_s=5.0, round=1),
    CallStat("draft", "m", 1200, 500, node="node-a", model_id="id1", duration_ms=5000, call_id="c2", wall_s=6.0, round=2),
    CallStat("critic", "c", 800, 100, node="node-b", model_id="id2", duration_ms=1000, call_id="c3", wall_s=2.0),
]


def rec(prices, calls=CALLS, draft=1, fallback="sonnet"):
    return build_record(job_id="j", task="docs", route="local", fallback_model=fallback, model="m", calls=calls,
                        rounds=2, successful_draft=calls[draft], cf=CF, prices=prices, flags=3, files=1,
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
    assert r["local"]["secs"] == 10.0 and r["local"]["tps"] == 100.0   # gateway durations preferred over wall time
    assert r["counterfactual"]["model"] == "sonnet" and r["fallback_model"] == "sonnet"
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
    assert list(r) == ["schema", "job_id", "ts", "task", "route", "fallback_model", "node", "nodes", "model",
                       "litellm_call_ids", "local", "call_log", "local_cache", "counterfactual",
                       "cloud_overhead", "est_savings_usd", "est_savings_tokens", "flags", "files", "critic", "budget"]
    assert r["schema"] == 2


def test_nodes_call_ids_and_first_draft_node():
    r = rec({})
    assert r["node"] == "node-a" and r["nodes"] == ["node-a", "node-b"]
    assert r["litellm_call_ids"] == ["c1", "c2", "c3"]
    assert [c["call_id"] for c in r["call_log"]] == ["c1", "c2", "c3"]
    assert r["call_log"][2]["model_id"] == "id2" and r["call_log"][2]["stage"] == "critic"


def test_counterfactual_priced_by_fallback_model():
    prices = {"sonnet": {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write": 3.75},
              "haiku": {"input": 1.0, "output": 5.0, "cache_read": 0.1, "cache_write": 1.25}}
    assert rec(prices, fallback="haiku")["counterfactual"]["est_cost_usd"] == pytest.approx(
        (6600 * 1.0 + 550 * 5.0 + 5000 * 0.1 + 2000 * 1.25) / 1e6, abs=1e-6)
    assert rec(prices, fallback="unpriced")["counterfactual"]["est_cost_usd"] is None


def test_missing_usage_and_headers_give_nulls():
    calls = [CallStat("draft", "m", None, None, wall_s=3.0)]
    r = rec({}, calls=calls, draft=0)
    assert r["node"] is None and r["nodes"] == [] and r["litellm_call_ids"] == []
    assert r["local"]["in"] is None and r["local"]["out"] is None and r["local"]["secs"] == 3.0
    assert r["counterfactual"]["in"] is None and r["counterfactual"]["out"] is None
    assert r["est_savings_tokens"] is None and r["est_savings_usd"] is None


def test_busy_record_has_zero_counterfactual():
    r = build_record(job_id="j", task="docs", route="busy", fallback_model="sonnet", model=None, calls=[], rounds=0,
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


def test_a_job_whose_result_could_not_be_written_records_no_savings(repo, tmp_path, monkeypatch):  # noqa: F811
    from offload_mcp import gitops

    def full(*_a, **_k):
        raise gitops.GitOpsError("disk full")

    monkeypatch.setattr(gitops, "apply_write", full)
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, gw)
    assert go(p, repo)["status"] == "failed"
    (rec,) = records(tmp_path)
    assert rec["route"] == "failed" and rec["local"]["calls"] == 2
    assert rec["counterfactual"]["in"] == 0 and rec["counterfactual"]["cache_read"] == 0 and rec["est_savings_tokens"] < 0
