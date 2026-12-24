import asyncio

import pytest

from fakes import FakeGateway, make_transport
from offload_mcp.backend import GatewayBackend
from offload_mcp.config import Config
from offload_mcp.router import NoCapacityError, Router

MODELS = ["qwen3-coder-next", "qwen3-coder:30b"]


def build(slots=2, gw=None, **router):
    cfg = Config.model_validate({
        "models": {"critic": ["qwen3:32b"]},
        "router": {"max_agent_slots": slots, "max_wait_s": 1000, "poll_interval_s": 0.01,
                   "default_tps": {"qwen3-coder-next": 30, "qwen3-coder:30b": 30, "qwen3:32b": 8}, **router},
    })
    gw = gw or FakeGateway()
    return cfg, Router(cfg, GatewayBackend(cfg.gateway, make_transport(gw))), gw


def test_slots_respected_and_released():
    cfg, r, _ = build(slots=2)

    async def go():
        async with r.acquire("docs", MODELS):
            async with r.acquire("docs", MODELS):
                assert r.inflight == 2
                with pytest.raises(NoCapacityError) as ei:
                    async with r.acquire("docs", MODELS):
                        pass
                assert "slots" in ei.value.reason
        assert r.inflight == 0

    asyncio.run(go())


def test_est_wait_scales_with_inflight_and_busy_over_max_wait():
    cfg, r, _ = build()

    async def go():
        async with r.acquire("docs", MODELS) as s:
            assert s.est_wait_s == pytest.approx(100.0)        # (0+1) * 3000 / 30
            assert r.est_wait("qwen3-coder-next", "docs") == pytest.approx(200.0)   # one in flight
        with pytest.raises(NoCapacityError) as ei:
            async with r.acquire("docs", MODELS, max_wait_s=5):
                pass
        return ei.value

    e = asyncio.run(go())
    assert e.best_est_wait_s == pytest.approx(100.0) and "max_wait_s" in e.reason


def test_slow_first_model_is_skipped_when_second_is_fast_enough():
    cfg, r, _ = build()
    r.tps["qwen3-coder-next"] = 1.0       # 3000 s estimated
    r.tps["qwen3-coder:30b"] = 100.0      # 30 s

    async def go():
        async with r.acquire("docs", MODELS, max_wait_s=60) as s:
            return s.models

    assert asyncio.run(go()) == ["qwen3-coder:30b"]


def test_cooldown_returns_busy_immediately_even_with_queue_wait():
    t = [0.0]
    cfg, r, _ = build(cooldown_s=30, queue_wait_s=5.0)
    r.clock = lambda: t[0]
    r.cooldown()

    async def go():
        with pytest.raises(NoCapacityError) as ei:
            async with r.acquire("docs", MODELS):
                pass
        return ei.value.reason

    assert "cooling down" in asyncio.run(go())     # returned without sleeping through queue_wait_s
    t[0] = 31
    assert not r.in_cooldown()

    async def ok():
        async with r.acquire("docs", MODELS) as s:
            return s.models

    assert asyncio.run(ok()) == MODELS


def test_queue_wait_polls_until_slot_frees():
    cfg, r, _ = build(slots=1, queue_wait_s=2.0)

    async def go():
        async def holder():
            async with r.acquire("docs", MODELS):
                await asyncio.sleep(0.1)
        t = asyncio.create_task(holder())
        await asyncio.sleep(0.02)
        async with r.acquire("docs", MODELS) as s:
            await t
            return s.models

    assert asyncio.run(go()) == MODELS


def test_ewma_prefers_gateway_duration_over_wall_time():
    cfg, r, _ = build()
    assert r.get_tps("qwen3-coder-next") == 30                       # seeded default
    r.record_result("qwen3-coder-next", 1000, 20000.0, wall_s=50.0)    # header: 50 tps
    assert r.get_tps("qwen3-coder-next") == 50
    r.record_result("qwen3-coder-next", 1000, 100000.0, wall_s=1.0)    # 10 tps -> 0.3*10 + 0.7*50
    assert r.get_tps("qwen3-coder-next") == pytest.approx(38.0)
    r.record_result("qwen3:32b", 800, None, wall_s=40.0)               # no header: wall time, 20 tps
    assert r.get_tps("qwen3:32b") == pytest.approx(20.0)
    r.record_result("qwen3:32b", None, 1000.0, wall_s=1.0)           # no usage: ignored
    assert r.get_tps("qwen3:32b") == pytest.approx(20.0)


def test_concurrent_acquires_respect_slots():
    cfg, r, _ = build(slots=2)

    async def one():
        try:
            async with r.acquire("docs", MODELS):
                await asyncio.sleep(0.05)
                return 1
        except NoCapacityError:
            return 0

    async def go():
        return await asyncio.gather(*(one() for _ in range(6)))

    assert sum(asyncio.run(go())) == 2


def test_status_shape_and_availability():
    cfg, r, gw = build(slots=3, cooldown_s=30)

    async def go():
        async with r.acquire("docs", MODELS):
            return await r.status()

    st = asyncio.run(go())
    assert st["gateway_reachable"] is True and st["local_available"] is True
    assert (st["inflight"], st["slots"], st["cooldown_s"]) == (1, 3, 0)
    assert st["models"]["qwen3-coder-next"] == {"tps": 30.0, "est_wait_s": 200.0}
    assert set(st["models"]) == {"qwen3-coder-next", "qwen3-coder:30b", "qwen3:32b"}
    gw.alive = False
    assert asyncio.run(r.status())["local_available"] is False
    gw.alive = True
    r.cooldown()
    st = asyncio.run(r.status())
    assert st["cooldown_s"] > 0 and st["local_available"] is False


# ---- finding: an unlisted model must start usable, then be learned ----
def test_unlisted_model_is_admitted_with_default_config_and_speed_is_learned():
    cfg = Config.model_validate({})          # shipped defaults: no default_tps at all
    gw = FakeGateway()
    r = Router(cfg, GatewayBackend(cfg.gateway, make_transport(gw)))

    async def go():
        async with r.acquire("docs", ["unlisted-model"]) as s:
            assert s.models == ["unlisted-model"]
        r.record_result("unlisted-model", 1000, 20000.0, 20.0)     # 50 tps observed
        assert r.get_tps("unlisted-model") == pytest.approx(50.0)
        return await r.status()

    st = asyncio.run(go())
    assert st["models"]["qwen3-coder-next"]["tps"] is None         # unknown, not a made-up number
    assert st["local_available"] is True


def test_learned_slow_speed_still_triggers_busy():
    cfg = Config.model_validate({})
    r = Router(cfg, GatewayBackend(cfg.gateway, make_transport(FakeGateway())))
    r.record_result("slow", 1000, 1000000.0, 1000.0)                   # 1 tps -> 3000 s
    r.record_result("slow", 1000, 1000000.0, 1000.0)                   # two samples lock a group out
    with pytest.raises(NoCapacityError):
        asyncio.run(r.acquire("docs", ["slow"]).__aenter__())


# ---- short replies teach nothing, and a learned speed cannot lock a group out for good ----
def test_a_short_reply_is_not_a_speed_measurement():
    cfg = Config.model_validate({})
    r = Router(cfg, GatewayBackend(cfg.gateway, make_transport(FakeGateway())))
    r.record_result("m", 2, 4000.0, 4.0, "critic")
    r.record_result("m", 120, 8000.0, 8.0, "docs")
    assert r.get_tps("m") is None


def test_a_group_excluded_by_its_learned_speed_gets_another_try():
    t = [1000.0]
    cfg = Config.model_validate({})
    r = Router(cfg, GatewayBackend(cfg.gateway, make_transport(FakeGateway())), clock=lambda: t[0])
    for m in MODELS:
        r.record_result(m, 1000, 1000000.0, 1000.0)                 # 1 tps, measured twice
        r.record_result(m, 1000, 1000000.0, 1000.0)

    async def admitted():
        try:
            async with r.acquire("docs", MODELS):
                return True
        except NoCapacityError:
            return False

    assert asyncio.run(admitted()) is False
    t[0] += 299
    assert asyncio.run(admitted()) is False and asyncio.run(r.status())["local_available"] is False
    t[0] += 2
    assert asyncio.run(r.status())["local_available"] is False       # a status request only reads
    assert asyncio.run(admitted()) is True                           # a job forgets the speed, and is the try
    assert asyncio.run(r.status())["local_available"] is True


def test_critic_wait_follows_its_real_reply_length_and_never_grows_past_the_configured_one():
    cfg, r, _ = build()
    assert r.est_wait("qwen3:32b", "critic") == pytest.approx(100.0)     # 800 / 8
    r.record_result("qwen3:32b", 40, 5000.0, 5.0, "critic")
    assert r.est_wait("qwen3:32b", "critic") == pytest.approx(5.0)
    r.record_result("qwen3:32b", 100000, 12500000.0, 1.0, "critic")
    assert r.est_wait("qwen3:32b", "critic") == pytest.approx(100.0)


# ---- what a speed sample may do (made-up clock throughout) ----
def default_router(t, **router):
    cfg = Config.model_validate({"models": {"draft": {"docs": ["g1", "g2"]}}, "router": router})
    return cfg, Router(cfg, GatewayBackend(cfg.gateway, make_transport(FakeGateway())), clock=lambda: t[0])


def test_one_slow_start_does_not_take_a_group_out():
    """300 tokens after 22 s (prompt reading and a model load took most of it) is 13.6 tok/s; with the
    default 3000 expected tokens that is 220 s > 120 s. One sample may speed a group up, never lock it out."""
    t = [0.0]
    cfg, r = default_router(t)
    r.record_result("g1", 300, 22000.0, 22.0)
    assert r.get_tps("g1") == pytest.approx(300 / 22)                  # shown as measured
    assert r.est_wait("g1", "docs") == 0.0                             # no seed: still unknown for admission
    assert r.ready("docs", ["g1", "g2"]) == ["g1", "g2"]
    r.record_result("g1", 300, 22000.0, 22.0)                          # a second one says the same: now it counts
    assert r.est_wait("g1", "docs") == pytest.approx(220.0)
    assert r.ready("docs", ["g1", "g2"]) == ["g2"]


def test_one_sample_can_speed_a_seeded_group_up_but_not_slow_it_down():
    t = [0.0]
    cfg, r = default_router(t, default_tps={"g1": 50.0})
    r.record_result("g1", 300, 22000.0, 22.0)                          # 13.6: slower than the seed, not believed
    assert r.est_wait("g1", "docs") == pytest.approx(3000 / 50)
    r.tps.pop("g1"), r.samples.pop("g1")
    r.record_result("g1", 1000, 10000.0, 10.0)                         # 100 tok/s: faster, believed at once
    assert r.est_wait("g1", "docs") == pytest.approx(30.0)


def test_a_small_job_is_waited_for_by_its_own_size():
    t = [0.0]
    cfg, r = default_router(t)
    for _ in range(2):
        r.record_result("g1", 300, 22000.0, 22.0)                      # 13.6 tok/s, measured twice
    assert r.est_wait("g1", "docs") == pytest.approx(220.0)            # the configured 3000 tokens
    assert r.est_wait("g1", "docs", out_tokens=300) == pytest.approx(300 / (300 / 22))    # a 300-token job: 22 s
    assert r.est_wait("g1", "docs", out_tokens=10) == pytest.approx(200 / (300 / 22))     # never below min_sample_tokens
    assert r.ready("docs", ["g1"], out_tokens=300) == ["g1"]
    assert r.ready("docs", ["g1"]) == []


def test_a_callers_small_wait_limit_does_not_delete_a_correct_speed():
    t = [1000.0]
    cfg, r = default_router(t)
    for _ in range(2):
        r.record_result("g1", 3000, 60000.0, 60.0)                     # 50 tok/s: a 3000-token job takes 60 s
    t[0] += 400                                                        # older than relearn_after_s (300)
    for _ in range(2):
        assert r.ready("docs", ["g1"], max_wait_s=5) == []             # busy for this caller...
        assert r.get_tps("g1") == pytest.approx(50.0)                  # ...and the speed is still known
    assert r.ready("docs", ["g1"]) == ["g1"]                           # 60 s fits the configured 120 s


def test_a_long_queue_does_not_delete_a_correct_speed():
    t = [1000.0]
    cfg, r = default_router(t)
    for _ in range(2):
        r.record_result("g1", 3000, 60000.0, 60.0)
    t[0] += 400
    r.inflight = 2                                                     # three waves of 60 s: over 120 s
    assert r.ready("docs", ["g1"]) == []
    assert r.get_tps("g1") == pytest.approx(50.0)


def test_a_speed_that_excludes_under_the_configured_limit_with_an_empty_queue_is_forgotten_after_a_while():
    t = [1000.0]
    cfg, r = default_router(t)
    for _ in range(2):
        r.record_result("g1", 1000, 100000.0, 100.0)                   # 10 tok/s: 300 s for 3000 tokens
    t[0] += 299
    assert r.ready("docs", ["g1"]) == [] and r.get_tps("g1") == pytest.approx(10.0)
    t[0] += 2
    assert r.ready("docs", ["g1"]) == ["g1"] and r.get_tps("g1") is None
