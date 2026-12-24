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
    r.record_result("qwen3-coder-next", 1000, 1000000.0, 1000.0)    # 1 tps, measured
    r.record_result("qwen3-coder:30b", 1000, 1000000.0, 1000.0)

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
    assert asyncio.run(r.status())["local_available"] is True and asyncio.run(admitted()) is True


def test_critic_wait_follows_its_real_reply_length_and_never_grows_past_the_configured_one():
    cfg, r, _ = build()
    assert r.est_wait("qwen3:32b", "critic") == pytest.approx(100.0)     # 800 / 8
    r.record_result("qwen3:32b", 40, 5000.0, 5.0, "critic")
    assert r.est_wait("qwen3:32b", "critic") == pytest.approx(5.0)
    r.record_result("qwen3:32b", 100000, 12500000.0, 1.0, "critic")
    assert r.est_wait("qwen3:32b", "critic") == pytest.approx(100.0)
