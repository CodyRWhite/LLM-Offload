"""Shared capacity lease: contract in docs/LEASE-API.md, tested against a fake service."""
import asyncio

import pytest

from fakes import FakeGateway, FakeLeaseService, make_transport
from offload_mcp.backend import httpx
from offload_mcp.config import LeaseCfg
from offload_mcp.lease import LeaseBusy, LeaseClient
from offload_mcp.pipeline import Pipeline
from offload_mcp.router import Router
from offload_mcp.telemetry import Telemetry
from test_pipeline import GOOD, api_key, build, git, go, records, repo  # noqa: F401


def client(svc, **cfg):
    return LeaseClient(LeaseCfg(url="http://lease.invalid", **cfg), transport=httpx.MockTransport(svc.handle))


def hold(c, **kw):
    args = dict(job_id="j1", task="docs", groups=["small", "large"], est_tokens=4000)
    args.update(kw)
    return c.hold(**args)


def test_lease_is_requested_with_the_contract_body_and_released(monkeypatch):
    monkeypatch.setenv("LEASE_TOKEN", "tok-9")
    svc = FakeLeaseService()
    c = client(svc, token_env="LEASE_TOKEN")

    async def go_():
        async with hold(c, project="homelab", session="s1") as h:
            assert h.mode == "leased" and h.lease_id == "lease-1" and len(svc.leases) == 1
        assert svc.leases == {} and svc.released == ["lease-1"]

    asyncio.run(go_())
    body = svc.granted[0]
    assert body["job_id"] == "j1" and body["groups"] == ["small", "large"] and body["est_tokens"] == 4000
    assert body["project"] == "homelab" and body["session"] == "s1" and body["ttl_s"] == 600
    assert body["client"].startswith("offload-mcp/")
    assert svc.requests[0].headers["authorization"] == "Bearer tok-9"
    assert svc.requests[0].url.path == "/offload/leases"


def test_released_even_when_the_job_raises():
    svc = FakeLeaseService()
    c = client(svc)

    async def go_():
        with pytest.raises(RuntimeError):
            async with hold(c):
                raise RuntimeError("boom")

    asyncio.run(go_())
    assert svc.leases == {}


def test_busy_from_the_service_raises_busy_with_retry_hint():
    svc = FakeLeaseService(capacity=0)
    c = client(svc)

    async def go_():
        async with hold(c):
            pass

    with pytest.raises(LeaseBusy) as e:
        asyncio.run(go_())
    assert "pool is full" in e.value.reason and e.value.retry_after_s == 20


@pytest.mark.parametrize("mode", ["down", "error", "garbage", "auth"])
def test_unreachable_service_falls_back_to_one_local_slot(mode):
    svc = FakeLeaseService()
    svc.mode = mode
    c = client(svc)

    async def go_():
        async with hold(c) as h1:
            assert h1.mode == "unbudgeted"
            with pytest.raises(LeaseBusy) as e:          # the single local slot is taken
                async with hold(c, job_id="j2"):
                    pass
            assert "fallback" in e.value.reason
        async with hold(c, job_id="j3") as h3:             # released after the first job
            assert h3.mode == "unbudgeted"

    asyncio.run(go_())


def test_after_a_failure_the_service_is_skipped_for_a_while_then_retried():
    svc = FakeLeaseService()
    svc.mode = "down"
    now = [0.0]
    c = LeaseClient(LeaseCfg(url="http://lease.invalid", unreachable_backoff_s=30),
                    transport=httpx.MockTransport(svc.handle), clock=lambda: now[0])

    async def one():
        async with hold(c) as h:
            return h.mode

    assert asyncio.run(one()) == "unbudgeted" and len(svc.requests) == 1
    assert asyncio.run(one()) == "unbudgeted" and len(svc.requests) == 1       # no new call inside the window
    now[0] = 31.0
    svc.mode = "ok"
    assert asyncio.run(one()) == "leased" and len(svc.requests) == 3           # POST + DELETE


def test_no_url_means_no_lease_and_no_traffic():
    c = LeaseClient(LeaseCfg())

    async def go_():
        async with hold(c) as h:
            return h.mode

    assert asyncio.run(go_()) == "off"


def test_two_jobs_share_one_lease_capacity(repo, tmp_path):
    svc = FakeLeaseService(capacity=1)
    svc.leases["other-session"] = {}                       # someone else holds the only lease
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw, lease={"url": "http://lease.invalid"})
    p.leases = client(svc)
    res = go(p, repo)
    assert res["status"] == "busy" and "pool is full" in res["reason"] and res["best_est_wait_s"] == 20
    assert gw.chat_calls == []                              # nothing reached a model
    assert records(tmp_path)[0]["route"] == "busy"


def test_pipeline_job_holds_the_lease_for_its_whole_run_and_releases(repo, tmp_path):
    svc = FakeLeaseService(capacity=1)
    gw = FakeGateway()
    held = []
    gw.responses = [lambda payload: (held.append(dict(svc.leases)) or GOOD), lambda payload: (held.append(dict(svc.leases)) or "[]")]
    cfg, p = build(tmp_path, gw, lease={"url": "http://lease.invalid"})
    p.leases = client(svc)
    res = go(p, repo)
    assert res["status"] == "done" and "unbudgeted" not in res
    assert len(held) == 2 and all(len(h) == 1 for h in held)       # held during draft and critic
    assert svc.leases == {} and svc.released == ["lease-1"]
    assert records(tmp_path)[0]["budget"] == "leased"


def test_pipeline_runs_unbudgeted_when_the_service_is_down(repo, tmp_path):
    svc = FakeLeaseService()
    svc.mode = "down"
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, gw, lease={"url": "http://lease.invalid"})
    p.leases = client(svc)
    res = go(p, repo)
    assert res["status"] == "done" and res["unbudgeted"] is True
    assert records(tmp_path)[0]["budget"] == "unbudgeted"


def test_service_can_pin_the_group_to_try_first(repo, tmp_path):
    svc = FakeLeaseService()
    svc.pin = "qwen3-coder:30b"
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, gw, lease={"url": "http://lease.invalid"})
    p.leases = client(svc)
    res = go(p, repo)
    assert res["model"] == "qwen3-coder:30b" and gw.chat_calls[0]["model"] == "qwen3-coder:30b"
    assert svc.granted[0]["groups"] == ["qwen3-coder-next", "qwen3-coder:30b"]


def test_without_lease_config_results_carry_no_budget_fields(repo, tmp_path):
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert "unbudgeted" not in res and records(tmp_path)[0]["budget"] is None
