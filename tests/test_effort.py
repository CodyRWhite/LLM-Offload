"""Effort routing: the fallback_model label picks the draft groups (router.effort)."""
import json

import pytest
from pydantic import ValidationError

from fakes import FakeGateway, FakeLeaseService
from offload_mcp.config import Config
from test_lease import client
from test_pipeline import GOOD, ORIG, api_key, build, git, go, records, repo  # noqa: F401
from test_pool import GROUPS, first_models, pool

EFFORT = {"haiku": ["small", "medium"], "sonnet": ["medium", "large"], "opus": ["large"]}


def make(tmp_path, gw, effort=EFFORT, order=("small", "medium", "large"), **router):
    return pool(tmp_path, gw, order=order, effort=effort, **router)


def cfg_with(effort, **kw):
    return Config.model_validate({"router": {"effort": effort}, **kw})


def commit_big(repo, text):
    (repo / "docs" / "a.md").write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "big")


# ---- label matching ----
@pytest.mark.parametrize("value,label", [
    ("haiku", "haiku"), ("Sonnet", "sonnet"), (" opus ", "opus"),
    ("claude-haiku-4-5", "haiku"), ("claude-opus-4.1", "opus"), ("us.anthropic.claude-sonnet-x-y:0", "sonnet"),
    ("haikuu", None), ("claude-3", None), ("gpt-5", None), ("", None), (None, None),
    ("haiku-or-sonnet", None),        # two labels: ambiguous, so the normal list
])
def test_label_matching_by_whole_word_part(value, label):
    assert cfg_with(EFFORT).effort_label(value) == label


def test_no_setting_means_no_label():
    assert Config().effort_label("haiku") is None and Config().router.effort is None


def test_config_normalises_and_validates():
    c = cfg_with({"Haiku": ["small", "small", "medium"]})
    assert c.router.effort == {"haiku": ["small", "medium"]}
    with pytest.raises(ValidationError):
        cfg_with({"haiku": [""]})
    with pytest.raises(ValidationError):
        cfg_with({"haiku": ["a"], "HAIKU": ["b"]})
    with pytest.raises(ValidationError, match="not in groups: smal"):
        cfg_with({"haiku": ["smal"]}, groups=GROUPS)
    assert cfg_with({"haiku": ["anything"]}).router.effort == {"haiku": ["anything"]}   # no groups block: accepted


# ---- routing ----
def test_without_the_setting_nothing_changes(repo, tmp_path):
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo, fallback_model="opus")
    assert res["model"] == "small" and first_models(gw) == ["small", "medium"]
    rec = records(tmp_path)[0]
    assert "effort" not in rec
    meta = json.loads(gw.requests[0].headers["x-litellm-spend-logs-metadata"])
    assert "effort" not in meta


@pytest.mark.parametrize("fb,label,first", [("haiku", "haiku", "small"), ("claude-sonnet-4-5", "sonnet", "medium"),
                                            ("opus", "opus", "large")])
def test_label_picks_the_tier(repo, tmp_path, fb, label, first):
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = make(tmp_path, gw)
    res = go(p, repo, fallback_model=fb)
    assert res["status"] == "done" and res["model"] == first
    assert first_models(gw)[0] == first and first_models(gw)[1] == "medium"     # critic list unchanged
    assert records(tmp_path)[0]["effort"] == label


def test_effort_list_replaces_the_task_list_in_order_and_choice(repo, tmp_path):
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = make(tmp_path, gw, effort={"sonnet": ["large", "medium"]}, order=("small",))
    res = go(p, repo, fallback_model="sonnet")
    assert res["model"] == "large"           # "small" from models.draft is not used for this job


def test_label_without_an_entry_uses_the_normal_list(repo, tmp_path):
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = make(tmp_path, gw, effort={"opus": ["large"]})
    res = go(p, repo, fallback_model="haiku")
    assert res["model"] == "small"
    assert "effort" not in records(tmp_path)[0]


def test_effort_order_wins_over_smallest_fit(repo, tmp_path):
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = make(tmp_path, gw, effort={"opus": ["large", "medium"]}, route="smallest_fit")
    assert go(p, repo, fallback_model="opus")["model"] == "large"
    git(repo, "checkout", "--", "docs/a.md")
    gw.responses = [GOOD, "[]"]
    assert go(p, repo, fallback_model="unknown-model", job_id="j2")["model"] == "small"   # plain jobs: smallest fit


def test_too_big_job_is_not_sent_to_a_tier_outside_its_list(repo, tmp_path):
    mid = ORIG + ("A line of filler text that makes this document much longer.\n" * 50)   # 3 KB: over small's context
    commit_big(repo, mid)
    gw = FakeGateway()
    cfg, p = make(tmp_path, gw, effort={"haiku": ["small"], "sonnet": ["medium"]})
    res = go(p, repo, fallback_model="haiku")
    assert res["status"] == "failed" and res["retryable"] is False
    assert "too large" in res["reason"] and "effort 'haiku' allows only small" in res["reason"]
    assert gw.chat_calls == []                      # medium and large were never tried
    assert records(tmp_path)[0]["route"] == "failed" and records(tmp_path)[0]["effort"] == "haiku"
    big = ORIG + ("A line of filler text that makes this document much longer.\n" * 120)    # 7 KB: over small's file limit
    commit_big(repo, big)
    assert "too large" in go(p, repo, fallback_model="haiku", job_id="j3")["reason"] and gw.chat_calls == []
    gw.responses = ["<<<FILE docs/a.md>>>\n" + big + "More.\n<<<END>>>\nSUMMARY: x\n", "[]"]
    assert go(p, repo, fallback_model="sonnet", job_id="j2")["model"] == "medium"


def test_group_that_is_too_slow_gives_busy_not_a_weaker_tier(repo, tmp_path):
    gw = FakeGateway()
    cfg, p = make(tmp_path, gw, effort={"opus": ["large"]})
    p.router.tps["large"] = 0.5
    p.router.samples["large"] = 2
    res = go(p, repo, fallback_model="opus", max_wait_s=10)
    assert res["status"] == "busy" and gw.chat_calls == []
    assert not p.router.in_cooldown()


def test_empty_list_means_never_local_without_cooldown_call_or_lease(repo, tmp_path):
    gw = FakeGateway()
    svc = FakeLeaseService()
    cfg, p = make(tmp_path, gw, effort={"opus": []}, lease={"url": "http://lease.invalid"})
    p.leases = client(svc)
    res = go(p, repo, fallback_model="claude-opus-4-1")
    assert res["status"] == "busy" and "do this job yourself" in res["reason"] and "opus" in res["reason"]
    assert gw.chat_calls == [] and svc.requests == [] and not p.router.in_cooldown()
    rec = records(tmp_path)[0]
    assert rec["route"] == "busy" and rec["effort"] == "opus"


def test_a_disabled_task_stays_disabled(repo, tmp_path):
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw, models={"draft": {"docs": ["small"], "code": []}},
                   router={"effort": {"haiku": ["small"]}}, groups=GROUPS)
    res = go(p, repo, task="code", fallback_model="haiku")
    assert res["status"] == "failed" and "no draft models" in res["reason"]


def test_effort_in_telemetry_and_spend_log_metadata(repo, tmp_path):
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = make(tmp_path, gw)
    go(p, repo, fallback_model="haiku")
    assert records(tmp_path)[0]["effort"] == "haiku" and records(tmp_path)[0]["schema"] == 2
    metas = [json.loads(r.headers["x-litellm-spend-logs-metadata"]) for r in gw.requests]
    assert metas[0]["effort"] == "haiku" and "effort" not in metas[1]      # draft only; the critic has its own list
    assert gw.requests[0].headers["x-litellm-tags"] == "offload,docs,draft"


def test_lease_request_lists_only_groups_that_fit_and_are_allowed(repo, tmp_path):
    big = ORIG + ("A line of filler text that makes this document much longer.\n" * 120)   # small is too small
    commit_big(repo, big)
    gw = FakeGateway()
    gw.responses = ["<<<FILE docs/a.md>>>\n" + big + "More.\n<<<END>>>\nSUMMARY: x\n", "[]"]
    svc = FakeLeaseService(capacity=1)
    cfg, p = make(tmp_path, gw, effort={"haiku": ["small", "medium"]}, lease={"url": "http://lease.invalid"})
    p.leases = client(svc)
    res = go(p, repo, fallback_model="haiku")
    assert res["status"] == "done"
    assert svc.granted[0]["groups"] == ["medium"]          # large fits but is not allowed; small is allowed but too small


def test_status_shows_the_mapping_only_when_set():
    import asyncio
    from offload_mcp.backend import GatewayBackend
    from offload_mcp.router import Router
    from fakes import make_transport
    for effort, expect in ((EFFORT, EFFORT), (None, None)):
        c = Config.model_validate({"router": {"effort": effort}})
        r = Router(c, GatewayBackend(c.gateway, make_transport(FakeGateway())))
        st = asyncio.run(r.status())
        assert st.get("effort") == expect and (expect is not None or "effort" not in st)
