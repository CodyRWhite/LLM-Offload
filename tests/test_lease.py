"""Shared capacity lease: contract in docs/LEASE-API.md, tested against a fake service."""
import asyncio

import anyio
import pytest

from fakes import FakeGateway, FakeLeaseService, make_transport
from offload_mcp.backend import httpx
from offload_mcp.config import LeaseCfg
from offload_mcp.lease import LeaseBusy, LeaseClient, LeaseRejected
from offload_mcp.pipeline import Pipeline
from offload_mcp.router import Router
from offload_mcp.telemetry import Telemetry
from test_pipeline import GOOD, ORIG, api_key, build, git, go, records, repo  # noqa: F401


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


@pytest.mark.parametrize("mode", ["down", "error", "garbage"])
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


def test_the_service_chooses_the_group(repo, tmp_path):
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


# ---- a rejected token stops the job; an unreachable service does not, unless a lease is required ----
@pytest.mark.parametrize("mode,code", [("auth", "401"), ("forbidden", "403")])
def test_a_rejected_token_fails_the_job_before_any_model_call(repo, tmp_path, monkeypatch, mode, code):
    monkeypatch.setenv("LEASE_TOKEN", "revoked-token")
    svc = FakeLeaseService()
    svc.mode = mode
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw, lease={"url": "http://lease.invalid"})
    p.leases = client(svc, token_env="LEASE_TOKEN")
    for _ in range(2):                                     # and it does not turn into the fallback afterwards
        res = go(p, repo)
        assert res["status"] == "failed" and res["retryable"] is False
        assert code in res["reason"] and "LEASE_TOKEN" in res["reason"] and "revoked-token" not in res["reason"]
    assert gw.chat_calls == []


@pytest.mark.parametrize("mode", ["down", "error", "garbage"])
def test_required_lease_turns_an_unusable_service_into_busy(repo, tmp_path, mode):
    svc = FakeLeaseService()
    svc.mode = mode
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw, lease={"url": "http://lease.invalid"})
    p.leases = client(svc, required=True)
    for _ in range(2):                                     # the second one is inside the back-off
        res = go(p, repo)
        assert res["status"] == "busy" and "lease.required" in res["reason"]
    assert gw.chat_calls == []


# ---- renewal ----
def slow_job(tmp_path, repo, svc, seconds, during=None, **lease):  # noqa: F811
    """One job whose draft takes `seconds`, with leases that live a fraction of that."""
    gw = FakeGateway()

    async def handle(request):
        if request.url.path.endswith("/chat/completions") and not gw.chat_calls:
            await asyncio.sleep(seconds / 2)
            if during:
                during()
            await asyncio.sleep(seconds / 2)
        return gw.handle(request)

    gw.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, gw, lease={"url": "http://lease.invalid"})
    p.backend._transport = httpx.MockTransport(handle)
    p.leases = client(svc, **lease)
    p.leases.min_renew_s = 0.01
    return go(p, repo), gw


def test_a_long_job_renews_every_third_of_the_granted_lifetime(repo, tmp_path):
    svc = FakeLeaseService()
    svc.ttl_s = 0.3                                        # less than was asked for
    res, _ = slow_job(tmp_path, repo, svc, 0.55)
    assert res["status"] == "done" and "lease_lost" not in res
    assert 3 <= len(svc.renewed) <= 6 and svc.released == ["lease-1"]
    n = len(svc.requests)
    assert svc.requests[-1].method == "DELETE" and n == len(svc.requests)      # nothing after the release


def test_a_lost_lease_is_visible_in_the_result_and_the_record(repo, tmp_path):
    svc = FakeLeaseService()
    svc.ttl_s = 0.15
    res, _ = slow_job(tmp_path, repo, svc, 0.4, during=svc.leases.clear)
    assert res["status"] == "done" and res["lease_lost"] is True and res["unbudgeted"] is True
    assert records(tmp_path)[0]["budget"] == "lost"


def test_a_short_outage_does_not_lose_the_lease_but_a_long_one_does(repo, tmp_path):
    svc = FakeLeaseService()
    svc.ttl_s = 0.3
    fails = [0]

    def handle(request):
        if request.url.path.endswith(":renew"):
            fails[0] += 1
            if fails[0] == 1:
                raise httpx.ConnectError("down", request=request)
        return svc.handle(request)

    async def hold_for(c, seconds):
        async with hold(c) as h:
            await asyncio.sleep(seconds)
            return h.lost

    c = LeaseClient(LeaseCfg(url="http://lease.invalid"), transport=httpx.MockTransport(handle))
    c.min_renew_s = 0.01
    assert asyncio.run(hold_for(c, 0.5)) is False and svc.renewed

    def all_down(request):
        if request.url.path.endswith(":renew"):
            raise httpx.ConnectError("down", request=request)
        return svc.handle(request)

    c = LeaseClient(LeaseCfg(url="http://lease.invalid"), transport=httpx.MockTransport(all_down))
    c.min_renew_s = 0.01
    assert asyncio.run(hold_for(c, 0.5)) is True


def test_a_token_revoked_during_the_job_stops_it_before_the_next_model_call(repo, tmp_path):
    svc = FakeLeaseService()
    svc.ttl_s = 0.15

    def revoke():
        svc.mode = "auth"

    res, gw = slow_job(tmp_path, repo, svc, 0.4, during=revoke)
    assert res["status"] == "failed" and "401" in res["reason"] and len(gw.chat_calls) == 1
    assert git(repo, "status", "--porcelain") == ""


# ---- cancellation, the way the MCP SDK does it: an anyio cancel scope ----
def cancelled_job(p, repo, when):  # noqa: F811
    async def main():
        async with anyio.create_task_group() as tg:
            scope = anyio.CancelScope()

            async def request():
                with scope:
                    await p.run(task="docs", brief="b", paths=["docs/a.md"], repo=str(repo), fallback_model="haiku",
                                job_id="gone")

            tg.start_soon(request)
            await when.wait()
            scope.cancel()

    return main()


@pytest.mark.parametrize("stage", ["model", "grant"])
def test_a_cancelled_job_gives_its_lease_back_and_writes_a_record(repo, tmp_path, stage):
    svc = FakeLeaseService()
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw, lease={"url": "http://lease.invalid"})

    async def main():
        when = anyio.Event()

        async def gateway(request):
            when.set()
            await anyio.sleep(30)

        async def lease(request):
            await anyio.sleep(0.01)                        # like any real socket
            answer = svc.handle(request)
            if stage == "grant" and request.method == "POST":
                when.set()                                 # granted, but the answer is still on its way
            await anyio.sleep(0.01)
            return answer

        p.backend._transport = httpx.MockTransport(gateway)
        p.leases = LeaseClient(LeaseCfg(url="http://lease.invalid"), transport=httpx.MockTransport(lease))
        with anyio.fail_after(10):
            await cancelled_job(p, repo, when)

    asyncio.run(main())
    assert svc.leases == {} and svc.released == ["lease-1"]
    (rec,) = records(tmp_path)
    assert rec["job_id"] == "gone" and rec["route"] == "cancelled" and rec["est_savings_tokens"] <= 0
    assert p.router.inflight == 0 and p._targets == set()


# ---- only groups that fit are asked for, and the granted one is binding ----
def two_sizes(tmp_path, gw, svc, **over):
    cfg, p = build(tmp_path, gw, models={"draft": {"docs": ["small", "large"]}, "critic": ["critic"]},
                   groups={"small": {"context_tokens": 4000, "concurrency": 1}, "large": {"context_tokens": 200000}},
                   lease={"url": "http://lease.invalid"}, **over)
    p.leases = client(svc)
    return p


def test_groups_that_are_too_small_are_not_asked_for(repo, tmp_path):
    (repo / "docs" / "a.md").write_text(ORIG + "filler line of text\n" * 2000)
    git(repo, "commit", "-qam", "big")
    svc = FakeLeaseService()
    gw = FakeGateway()
    p = two_sizes(tmp_path, gw, svc)
    go(p, repo)
    assert svc.granted[0]["groups"] == ["large"]


def test_a_job_that_fits_nowhere_asks_for_no_lease(repo, tmp_path):
    (repo / "docs" / "a.md").write_text(ORIG * 100)
    git(repo, "commit", "-qam", "big")
    svc = FakeLeaseService()
    cfg, p = build(tmp_path, FakeGateway(), models={"draft": {"docs": ["small"]}}, groups={"small": {"context_tokens": 100}})
    p.leases = client(svc)
    assert "too large" in go(p, repo)["reason"] and svc.requests == []


@pytest.mark.parametrize("code,status", [(429, "busy"), (500, "failed")])
def test_a_job_never_leaves_the_group_it_holds_a_slot_for(repo, tmp_path, code, status):
    svc = FakeLeaseService()
    svc.pin = "small"
    gw = FakeGateway()
    gw.status_by_model = {"small": code}
    gw.responses = [GOOD, "[]"]
    p = two_sizes(tmp_path, gw, svc)
    res = go(p, repo)
    assert res["status"] == status and [c["model"] for c in gw.chat_calls] == ["small"]
    assert svc.leases == {} and not p.router.in_cooldown()          # the other group may still be free


def test_a_group_that_is_full_in_this_process_is_not_asked_for(repo, tmp_path):
    svc = FakeLeaseService()
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    p = two_sizes(tmp_path, gw, svc)
    p.router.begin_call("small")
    assert go(p, repo)["model"] == "large" and svc.granted[0]["groups"] == ["large"]


def test_a_grant_for_a_group_that_was_not_asked_for_is_given_back(repo, tmp_path):
    svc = FakeLeaseService()
    svc.pin = "elsewhere"
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    p = two_sizes(tmp_path, gw, svc)
    res = go(p, repo)
    assert res["status"] == "done" and res["unbudgeted"] is True and svc.leases == {}
