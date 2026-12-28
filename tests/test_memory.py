"""Two PCs behind two groups: a job goes to the first one that has room and answers, else to the other, else back."""
import asyncio
import json
import time

import pytest

from offload_mcp import memory
from offload_mcp.backend import GatewayBackend, httpx
from offload_mcp.config import load_config
from offload_mcp.pipeline import Pipeline
from offload_mcp.router import Router
from offload_mcp.telemetry import Telemetry
from fakes import FakeGateway, make_transport
from test_pipeline import BAD, GOOD, api_key, git, go, records, repo  # noqa: F401

NEED = {"min_available_mb": 16500, "min_available_loaded_mb": 3500}
YAML = """
models: {draft: {docs: [medium, small], code: [medium, small]}, critic: [medium, small]}
groups:
  medium: {context_tokens: 16384, concurrency: 1}
  small: {context_tokens: 16384, concurrency: 1}
router: {max_agent_slots: 1, max_wait_s: 1000}
"""


class Pcs:
    """The memory servers of both PCs."""

    def __init__(self, **free):
        self.free, self.loaded, self.asked = free, set(), []

    async def handle(self, request):
        name = request.url.host.split(".")[0]
        self.asked.append(name)
        mb = self.free[name]
        if mb == "off":
            raise httpx.ConnectTimeout("no route", request=request)
        if mb == "hangs":
            await asyncio.sleep(60)
        if not isinstance(mb, int):
            return mb
        return httpx.Response(200, json={"mem_available_mb": mb, "swap_free_mb": 0, "swap_total_mb": 0, "model_loaded": int(name in self.loaded)})


@pytest.fixture
def two(tmp_path, monkeypatch):
    def make(pcs, checks=None, extra=""):
        f = tmp_path / "offload.yaml"
        f.write_text(YAML + extra + f"telemetry: {{sinks: [{{type: jsonl, path: '{tmp_path}/tel.jsonl'}}]}}\n")
        checks = {n: {"url": f"http://{n}.example.test:8765/", **NEED} for n in ("medium", "small")} if checks is None else checks
        monkeypatch.setenv("OFFLOAD_GROUP_MEMORY", json.dumps(checks))
        cfg, gw = load_config(f), FakeGateway()
        gw.responses = [GOOD, "[]"]
        be = GatewayBackend(cfg.gateway, make_transport(gw))
        return gw, Pipeline(cfg, be, Router(cfg, be), Telemetry(cfg), memory_transport=httpx.MockTransport(pcs.handle))
    return make


def used(gw):
    return [c["model"] for c in gw.chat_calls]


def test_medium_first_when_it_has_room(repo, two):
    gw, p = two(Pcs(medium=22000, small=26000))
    res = go(p, repo)
    assert res["status"] == "done" and res["model"] == "medium" and used(gw) == ["medium", "medium"]


@pytest.mark.parametrize("medium,why", [(12000, "12000 MB memory free"), ("off", "does not answer"),
                                        (httpx.Response(302, headers={"location": "http://x/"}), "does not answer"),
                                        (httpx.Response(200, text="{" + "x" * 5000), "does not answer"),
                                        (httpx.Response(200, json={"mem_available_mb": True}), "does not answer")])
def test_small_when_medium_has_no_room_or_is_off(repo, two, medium, why):
    pcs = Pcs(medium=medium, small=26000)
    gw, p = two(pcs)
    res = go(p, repo)
    assert res["status"] == "done" and res["model"] == "small" and used(gw) == ["small", "small"]
    assert pcs.asked.count("medium") == 1           # asked once per job, not once per call
    git(repo, "commit", "-qam", "x")
    pcs.free["small"] = 100
    res = go(p, repo)
    assert res["status"] == "busy" and "no model PC is free: medium:" in res["reason"] and why in res["reason"] and "small:" in res["reason"]


def test_a_pc_that_hangs_costs_seconds(repo, two):
    gw, p = two(Pcs(medium="hangs", small=26000))
    t0 = time.monotonic()
    assert go(p, repo)["model"] == "small"
    assert time.monotonic() - t0 < 2 * memory.TIMEOUT_S


def test_a_loaded_model_needs_less(repo, two):
    pcs = Pcs(medium=5000, small=26000)
    gw, p = two(pcs)
    assert go(p, repo)["model"] == "small"
    git(repo, "commit", "-qam", "x")
    git(repo, "checkout", "-q", "HEAD~1", "--", "docs/a.md")
    git(repo, "commit", "-qam", "y")
    pcs.loaded.add("medium")
    gw.responses = [GOOD, "[]"]
    assert go(p, repo)["model"] == "medium"


@pytest.mark.parametrize("code", [429, 500, 502, 503])
def test_gateway_error_for_one_pc_goes_to_the_other(repo, two, code):
    gw, p = two(Pcs(medium=22000, small=26000))
    gw.status_by_model = {"medium": code}
    res = go(p, repo)
    assert res["status"] == "done" and res["model"] == "small"
    assert used(gw) == ["medium", "small", "small"]      # the review does not try the busy one again


@pytest.mark.parametrize("codes", [(429, 429), (500, 502), (502, 429)])
def test_no_pc_free_is_said_plainly_and_goes_back(repo, two, codes, tmp_path):
    gw, p = two(Pcs(medium=22000, small=26000))
    gw.status_by_model = dict(zip(("medium", "small"), codes))
    res = go(p, repo)
    assert res["status"] == "busy" and res["reason"].startswith("no model PC is free: medium: ") and "; small: " in res["reason"]
    assert git(repo, "status", "--porcelain") == "" and records(tmp_path)[0]["route"] == "busy"


def test_a_game_starts_in_the_middle(repo, two):
    gw, p = two(Pcs(medium=22000, small=26000))

    def bad_then_gone(_payload):
        gw.status_by_model = {"medium": 502}
        return BAD
    gw.responses = [bad_then_gone, GOOD, "[]"]
    res = go(p, repo)
    assert res["status"] == "done" and used(gw) == ["medium", "medium", "small", "small"]


def test_work_lost_when_no_pc_is_left_names_the_last_one(repo, two):
    gw, p = two(Pcs(medium=22000, small=1000))

    def bad_then_gone(_payload):
        gw.status_by_model = {"medium": 500}
        return BAD
    gw.responses = [bad_then_gone]
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] and "no model PC is free" in res["reason"] and res["model"] == "medium"


def test_not_required_means_that_silence_is_no_reason(repo, two):
    checks = {"medium": {"url": "http://medium.example.test/", **NEED, "required": False}}
    gw, p = two(Pcs(medium="off"), checks)
    assert go(p, repo)["model"] == "medium"


def test_settings_that_do_not_fit(two, caplog):
    with pytest.raises(ValueError):
        two(Pcs(), {"medium": {"url": "ftp://x/", **NEED}})
    with pytest.raises(ValueError):
        two(Pcs(), {"medium": {"url": "http://x/", **NEED, "min_ram": 1}})
    two(Pcs(), {"huge": {"url": "http://x/", **NEED}})
    assert "not in groups: huge" in caplog.text
