"""A pool of differently sized servers: named groups routed by size, with per-group limits."""
import asyncio

import pytest

from fakes import FakeGateway, make_transport
from offload_mcp.backend import GatewayBackend
from offload_mcp.config import Config, load_config
from offload_mcp.router import NoCapacityError, Router
from test_pipeline import GOOD, ORIG, api_key, build, git, go, records, repo  # noqa: F401

GROUPS = {
    "small": {"context_tokens": 2500, "max_file_bytes": 4000, "concurrency": 1, "tps": 25},
    "medium": {"context_tokens": 8000, "max_file_bytes": 40000, "concurrency": 2, "tps": 40},
    "large": {"context_tokens": 60000, "max_file_bytes": 200000, "concurrency": 2, "tps": 60},
}


def pool(tmp_path, gw, order=("small", "medium", "large"), **router):
    return build(tmp_path, gw,
                 models={"draft": {"docs": list(order), "code": list(order)}, "critic": ["medium"]},
                 router=router, groups=GROUPS)


def first_models(gw):
    return [c["model"] for c in gw.chat_calls]


def test_small_job_goes_to_the_first_group_in_the_list(repo, tmp_path):
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "done" and res["model"] == "small"
    assert first_models(gw) == ["small", "medium"]            # draft on small, critic on medium


def test_bigger_job_skips_groups_that_are_too_small_without_calling_them(repo, tmp_path):
    big = ORIG + ("A line of filler text that makes this document much longer.\n" * 120)    # ~7.5 KB
    (repo / "docs" / "a.md").write_text(big)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "big")
    gw = FakeGateway()
    gw.responses = ["<<<FILE docs/a.md>>>\n" + big + "More.\n<<<END>>>\nSUMMARY: x\n", "[]"]
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "done" and res["model"] == "medium", res.get("reason")
    assert "small" not in first_models(gw)


def test_job_too_large_for_every_group_fails_without_a_call(repo, tmp_path):
    big = "word " * 40000                                          # ~195 KB, ~57k tokens in + out
    (repo / "docs" / "a.md").write_text(big)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "big")
    gw = FakeGateway()
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is False
    assert "too large" in res["reason"] and "60000" in res["reason"]
    assert gw.chat_calls == []


def test_large_context_file_counts_toward_the_size(repo, tmp_path):
    (repo / "docs" / "ctx.md").write_text("context sentence. " * 1000)        # ~18 KB, ~5k tokens
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "ctx")
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo, context_paths=["docs/ctx.md"])
    assert res["status"] == "done" and res["model"] == "medium"


def test_smallest_fit_routing_overrides_list_order(repo, tmp_path):
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = pool(tmp_path, gw, order=("large", "medium", "small"), route="smallest_fit")
    res = go(p, repo)
    assert res["model"] == "small"


def test_group_concurrency_is_per_group_and_released():
    cfg = Config.model_validate({"groups": GROUPS, "router": {"max_agent_slots": 8}})
    r = Router(cfg, GatewayBackend(cfg.gateway, make_transport(FakeGateway())))

    async def go_():
        async with r.acquire("docs", ["small", "medium"]) as s1:
            assert r.begin_call("small") and not r.begin_call("small")      # concurrency 1
            async with r.acquire("docs", ["small", "medium"]) as s2:
                assert s2.models == ["medium"]                              # full group is not offered
                assert r.begin_call("medium") and r.begin_call("medium") and not r.begin_call("medium")
                with pytest.raises(NoCapacityError) as e:
                    async with r.acquire("docs", ["small", "medium"]):
                        pass
                assert "concurrency" in e.value.reason
            r.end_call("small")
            assert r.begin_call("small")

    asyncio.run(go_())


def test_each_group_learns_its_own_speed_and_wait_uses_its_own_queue():
    cfg = Config.model_validate({"groups": GROUPS, "router": {"max_agent_slots": 8}})
    r = Router(cfg, GatewayBackend(cfg.gateway, make_transport(FakeGateway())))
    assert r.get_tps("small") == 25 and r.get_tps("large") == 60            # seeds from the group
    r.record_result("small", 1000, 100000.0, 100.0)                            # measured 10 tps
    assert r.get_tps("small") == pytest.approx(10.0) and r.get_tps("large") == 60    # measured replaces the seed
    r.inflight = 3                                                          # busy elsewhere
    assert r.est_wait("large", "docs") == pytest.approx(3000 / 60)          # not scaled by other groups' load
    r.begin_call("medium")
    assert r.est_wait("medium", "docs") == pytest.approx(3000 / 40)         # 1 of 2: still one wave


def test_status_reports_group_details(repo, tmp_path):
    gw = FakeGateway()
    cfg, p = pool(tmp_path, gw)
    st = asyncio.run(p.router.status())
    assert st["models"]["small"] == {"tps": 25.0, "est_wait_s": 120.0, "inflight": 0, "concurrency": 1,
                                     "context_tokens": 2500, "max_file_bytes": 4000}
    assert st["local_available"] is True


def test_old_config_without_groups_behaves_as_before(tmp_path):
    f = tmp_path / "old.yaml"
    f.write_text("models: {draft: {docs: [a, b]}, critic: [c]}\nrouter: {max_agent_slots: 2, default_tps: {a: 30}}\n"
                 "pipeline: {max_file_bytes: 1000}\n")
    cfg = load_config(f)
    assert cfg.groups == {} and cfg.group_max_file_bytes("a") == 1000
    r = Router(cfg, GatewayBackend(cfg.gateway, make_transport(FakeGateway())))
    assert r.get_tps("a") == 30 and r.get_tps("b") is None
    assert r.fit(["a", "b"], 10**9, 1000) == ["a", "b"]          # no group limits: nothing is filtered


def test_group_without_limits_fits_anything():
    cfg = Config.model_validate({"groups": {"x": {}}})
    r = Router(cfg, GatewayBackend(cfg.gateway, make_transport(FakeGateway())))
    assert r.fit(["x", "y"], 10**9, 0) == ["x", "y"]
