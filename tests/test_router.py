import asyncio

import pytest

from fakes import FakeNode, make_transport
from offload_mcp.backend import OllamaBackend
from offload_mcp.config import Config
from offload_mcp.router import NoCapacityError, Router

MODELS = ["qwen3-coder-next", "qwen3-coder:30b"]


def build(nodes: dict[str, FakeNode], slots=2, **router):
    cfg = Config.model_validate({
        "nodes": {n: {"url": f"http://{n}:11434", "max_agent_slots": slots} for n in nodes},
        "models": {"default_tps": {"qwen3-coder-next": 30, "qwen3-coder:30b": 30}},
        "router": {"max_wait_s": 1000, "poll_interval_s": 0.01, **router},
    })
    be = OllamaBackend(cfg.ollama, make_transport(nodes))
    return cfg, Router(cfg, be)


def fakes(**kw):
    return {n: FakeNode(["qwen3-coder-next", "qwen3-coder:30b"]) for n in ("dgx1", "dgx2", "dgx3")}


def test_picks_node_with_lower_est_wait():
    nodes = fakes()
    cfg, r = build(nodes)

    async def go():
        r.tps[("dgx1", "qwen3-coder-next")] = 10.0   # humans loading dgx1
        r.tps[("dgx2", "qwen3-coder-next")] = 60.0
        r.tps[("dgx3", "qwen3-coder-next")] = 30.0
        async with r.acquire("docs", MODELS) as s:
            return s.node, s.model

    assert asyncio.run(go()) == ("dgx2", "qwen3-coder-next")


def test_inflight_raises_est_wait_and_slots_respected():
    nodes = {"dgx1": FakeNode(["qwen3-coder-next"]), "dgx2": FakeNode(["qwen3-coder-next"])}
    cfg, r = build(nodes, slots=1)

    async def go():
        async with r.acquire("docs", MODELS) as a:
            async with r.acquire("docs", MODELS) as b:
                assert {a.node, b.node} == {"dgx1", "dgx2"}
                with pytest.raises(NoCapacityError) as ei:
                    async with r.acquire("docs", MODELS):
                        pass
                assert "max_agent_slots" in ei.value.reason
        assert r.inflight == {"dgx1": 0, "dgx2": 0}

    asyncio.run(go())


def test_busy_when_over_max_wait():
    nodes = {"dgx1": FakeNode(["qwen3-coder-next"])}
    cfg, r = build(nodes)

    async def go():
        with pytest.raises(NoCapacityError) as ei:
            async with r.acquire("docs", MODELS, max_wait_s=5):
                pass
        return ei.value

    e = asyncio.run(go())
    assert e.best_est_wait_s == pytest.approx(100.0)   # 3000 tokens / 30 tps
    assert "max_wait_s" in e.reason


def test_queue_wait_polls_until_slot_frees():
    nodes = {"dgx1": FakeNode(["qwen3-coder-next"])}
    cfg, r = build(nodes, slots=1, queue_wait_s=2.0)

    async def go():
        async def holder():
            async with r.acquire("docs", MODELS):
                await asyncio.sleep(0.1)
        t = asyncio.create_task(holder())
        await asyncio.sleep(0.02)
        async with r.acquire("docs", MODELS) as s:
            await t
            return s.node

    assert asyncio.run(go()) == "dgx1"


def test_cooldown_after_503_and_down_node_skipped():
    nodes = fakes()
    nodes["dgx3"].down = True
    cfg, r = build(nodes)

    async def go():
        r.cooldown("dgx1")
        r.tps[("dgx2", "qwen3-coder-next")] = 1.0   # dgx2 slow, but only choice left
        async with r.acquire("docs", MODELS, max_wait_s=1e6) as s:
            return s.node

    assert asyncio.run(go()) == "dgx2"
    assert r.in_cooldown("dgx1")
    st = asyncio.run(r.status())
    assert st["nodes"]["dgx3"]["up"] is False and st["nodes"]["dgx1"]["cooldown_s"] > 0


def test_cooldown_expires():
    nodes = {"dgx1": FakeNode()}
    t = [0.0]
    cfg, r = build(nodes, cooldown_s=60)
    r.clock = lambda: t[0]
    r.cooldown("dgx1")
    assert r.in_cooldown("dgx1")
    t[0] = 61
    assert not r.in_cooldown("dgx1")


def test_model_not_loaded_is_filtered():
    nodes = {"dgx1": FakeNode(["qwen3:32b"])}
    cfg, r = build(nodes)

    async def go():
        with pytest.raises(NoCapacityError):
            async with r.acquire("docs", MODELS):
                pass
        async with r.acquire("critic", ["qwen3:32b"]) as s:
            return s.model

    assert asyncio.run(go()) == "qwen3:32b"


def test_ewma_and_tie_goes_to_earlier_model():
    nodes = {"dgx1": FakeNode(["qwen3-coder-next", "qwen3-coder:30b"])}
    cfg, r = build(nodes)
    r.record_result("dgx1", "qwen3-coder-next", 100, 2_000_000_000)   # 50 tps first sample
    assert r.get_tps("dgx1", "qwen3-coder-next") == 50
    r.record_result("dgx1", "qwen3-coder-next", 100, 10_000_000_000)  # 10 tps -> 0.3*10+0.7*50
    assert r.get_tps("dgx1", "qwen3-coder-next") == pytest.approx(38.0)
    r.tps.clear()

    async def go():
        async with r.acquire("docs", MODELS) as s:   # equal tps -> earlier model
            return s.model

    assert asyncio.run(go()) == "qwen3-coder-next"


def test_concurrent_acquires_respect_slots():
    nodes = {"dgx1": FakeNode(["qwen3-coder-next"]), "dgx2": FakeNode(["qwen3-coder-next"])}
    cfg, r = build(nodes, slots=1)

    async def one():
        try:
            async with r.acquire("docs", MODELS) as s:
                await asyncio.sleep(0.05)
                return s.node
        except NoCapacityError:
            return None

    async def go():
        return await asyncio.gather(*(one() for _ in range(6)))

    res = asyncio.run(go())
    assert sorted(x for x in res if x) == ["dgx1", "dgx2"]
