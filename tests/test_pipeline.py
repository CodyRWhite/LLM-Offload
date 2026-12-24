import asyncio
import json
import subprocess

import pytest

from fakes import FakeGateway, make_transport
from offload_mcp.backend import GatewayBackend
from offload_mcp.config import Config
from offload_mcp.pipeline import Pipeline
from offload_mcp.router import Router
from offload_mcp.telemetry import Telemetry

ORIG = "# Title\n\nSome intro text that is long enough to matter for the shrink check.\n\nMore text here.\n"
BAD = "<<<FILE docs/a.md>>>\n# Title\n\n```bash\nls\n<<<END>>>\nSUMMARY: broken\n"
GOOD = ("<<<FILE docs/a.md>>>\n# Title\n\nSome intro text that is long enough to matter for the shrink check.\n\n"
        "More text here, now with a new sentence.\n<<<END>>>\nSUMMARY: added a sentence\n")


def git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    (r / "docs").mkdir(parents=True)
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@t")
    git(r, "config", "user.name", "t")
    (r / "docs" / "a.md").write_text(ORIG)
    git(r, "add", "-A")
    git(r, "commit", "-qm", "init")
    git(r, "checkout", "-q", "-b", "feature/docs")
    return r


@pytest.fixture(autouse=True)
def api_key(monkeypatch):
    monkeypatch.setenv("LITELLM_API_KEY", "sk-test-secret")


def build(tmp_path, gw, **over):
    raw = {
        "gateway": {"end_user_id": "offload@test"},
        "router": {"max_wait_s": 1000, "max_agent_slots": 2, "cooldown_s": 30},
        "telemetry": {"sinks": [{"type": "jsonl", "path": str(tmp_path / "tel.jsonl")}],
                      "counterfactual": {"agent_turns": 4, "tokenizer_factor": 1.0,
                                         "cached_prefix_tokens": 100, "cache_write_tokens": 50}},
    }
    for k, v in over.items():
        raw.setdefault(k, {}).update(v)
    cfg = Config.model_validate(raw)
    cfg.base_dir = tmp_path
    be = GatewayBackend(cfg.gateway, make_transport(gw))
    return cfg, Pipeline(cfg, be, Router(cfg, be), Telemetry(cfg))


def records(tmp_path):
    return [json.loads(x) for x in (tmp_path / "tel.jsonl").read_text().splitlines()]


def go(p, repo, **kw):
    args = dict(task="docs", brief="Add a sentence.", paths=["docs/a.md"], repo=str(repo),
                fallback_model="sonnet")
    args.update(kw)
    return asyncio.run(p.run(**args))


def test_retry_then_done_end_to_end(repo, tmp_path):
    node = FakeGateway()
    node.responses = [BAD, GOOD, "[]"]
    cfg, p = build(tmp_path, node)
    res = go(p, repo, job_id="docs-test-1")
    assert res["status"] == "done" and res["route"] == "local" and res["rounds"] == 2
    assert res["node"] == "node-a" and res["model"] == "qwen3-coder-next" and res["fallback_model"] == "sonnet"
    assert res["summary"] == "added a sentence" and res["patch_path"] is None
    assert "1 file changed, 1 insertion(+), 1 deletion(-)" in res["diffstat"]
    assert res["flagged"] == []
    assert "content" not in json.dumps(res) and len(json.dumps(res)) < 600
    # written, uncommitted
    assert "new sentence" in (repo / "docs" / "a.md").read_text()
    assert git(repo, "status", "--porcelain").strip() == "M docs/a.md"
    assert git(repo, "log", "--oneline").count("\n") == 1
    # 3 calls; the retry prompt carried the error list
    assert len(node.chat_calls) == 3
    assert "REJECTED" in node.chat_calls[1]["messages"][1]["content"]
    assert "unbalanced" in node.chat_calls[1]["messages"][1]["content"]
    # telemetry
    (rec,) = records(tmp_path)
    assert rec["job_id"] == "docs-test-1" and rec["route"] == "local" and rec["files"] == 1 and rec["flags"] == 0
    assert rec["fallback_model"] == "sonnet" and rec["node"] == "node-a" and rec["nodes"] == ["node-a"]
    assert rec["litellm_call_ids"] == ["call-1", "call-2", "call-3"]
    assert rec["counterfactual"]["model"] == "sonnet"
    # every gateway call carried the tags the nightly job joins on
    metas = [json.loads(r.headers["x-litellm-spend-logs-metadata"]) for r in node.requests]
    assert [(m["job_id"], m["stage"], m["round"], m["fallback_model"]) for m in metas] == [
        ("docs-test-1", "draft", 1, "sonnet"), ("docs-test-1", "draft", 2, "sonnet"),
        ("docs-test-1", "critic", 2, "sonnet")]
    assert node.requests[0].headers["x-litellm-end-user-id"] == "offload@test"
    assert node.requests[2].headers["x-litellm-tags"] == "offload,docs,critic"
    assert "sk-test-secret" not in json.dumps(rec)
    assert rec["local"]["calls"] == 3 and rec["local"]["rounds"] == 2
    assert rec["local"]["in"] == 1500 and rec["local"]["out"] == 300
    assert rec["local"]["by_stage"] == {"draft": {"in": 1000, "out": 200}, "critic": {"in": 500, "out": 100}}
    # counterfactual: successful draft round only (500 in, 100 out), 4 turns
    cf = rec["counterfactual"]
    assert (cf["in"], cf["out"], cf["cache_read"], cf["cache_write"]) == (2000, 100, 400, 50)
    assert cf["est_cost_usd"] is None and rec["est_savings_usd"] is None
    assert rec["est_savings_tokens"] > 0


def test_patch_mode_leaves_tree_untouched(repo, tmp_path):
    node = FakeGateway()
    node.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, node)
    res = go(p, repo, mode="patch", job_id="pj")
    assert res["status"] == "done" and res["patch_path"] == ".offload/patches/pj.patch"
    assert (repo / "docs" / "a.md").read_text() == ORIG
    assert git(repo, "status", "--porcelain") == ""
    git(repo, "apply", "--check", res["patch_path"])


def test_flags_from_critic_and_rules_capped(repo, tmp_path):
    new = GOOD.replace("a new sentence", "a new sentence about the fan curve")
    issue = json.dumps([{"file": "docs/a.md", "quote": "fan curve", "issue": "unsupported", "severity": "medium"}])
    node = FakeGateway()
    node.responses = [new, issue]
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["status"] == "done"
    reasons = " | ".join(f["reason"] for f in res["flagged"])
    assert "fan" in reasons and "critic[medium]: unsupported" in reasons
    assert all(set(f) == {"file", "hunk", "reason"} for f in res["flagged"])


def test_high_severity_critic_retries_then_fails_when_out_of_rounds(repo, tmp_path):
    high = json.dumps([{"file": "docs/a.md", "quote": "x", "issue": "contradicts source", "severity": "high"}])
    node = FakeGateway()
    node.responses = [GOOD, high, GOOD, high]
    cfg, p = build(tmp_path, node, pipeline={"max_rounds": 2})
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is False and "high-severity" in res["reason"]
    assert (repo / "docs" / "a.md").read_text() == ORIG          # nothing written
    assert records(tmp_path)[0]["route"] == "failed"


def test_busy_when_over_max_wait_emits_telemetry(repo, tmp_path):
    node = FakeGateway()
    cfg, p = build(tmp_path, node, router={"default_tps": {"qwen3-coder-next": 20, "qwen3-coder:30b": 20}})
    res = go(p, repo, max_wait_s=1)
    assert res["status"] == "busy" and res["route"] == "busy" and res["best_est_wait_s"] > 1
    assert res["fallback_model"] == "sonnet"
    assert node.chat_calls == []
    (rec,) = records(tmp_path)
    assert rec["route"] == "busy" and rec["local"]["calls"] == 0 and rec["counterfactual"]["in"] == 0
    assert rec["fallback_model"] == "sonnet" and rec["litellm_call_ids"] == []


def test_429_is_busy_with_cooldown_then_instant_busy(repo, tmp_path):
    node = FakeGateway()
    node.status_chat = 429
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["status"] == "busy" and "429" in res["reason"]
    assert [c["model"] for c in node.chat_calls] == ["qwen3-coder-next", "qwen3-coder:30b"]   # tried both groups
    assert p.router.in_cooldown() and p.router.inflight == 0
    node.status_chat = 200
    node.responses = [GOOD, "[]"]
    again = go(p, repo)
    assert again["status"] == "busy" and "cooling down" in again["reason"]
    assert len(node.chat_calls) == 2                          # no new gateway call during the cooldown
    assert [r["route"] for r in records(tmp_path)] == ["busy", "busy"]


def test_503_tries_next_model_then_busy(repo, tmp_path):
    node = FakeGateway()
    node.status_by_model = {"qwen3-coder-next": 503}
    node.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["status"] == "done" and res["model"] == "qwen3-coder:30b"
    assert [c["model"] for c in node.chat_calls[:2]] == ["qwen3-coder-next", "qwen3-coder:30b"]
    assert not p.router.in_cooldown()                         # a model fell through, so no cooldown

    git(repo, "checkout", "--", "docs/a.md")                   # discard the first job's uncommitted edit
    node2 = FakeGateway()
    node2.status_chat = 503
    cfg, p2 = build(tmp_path, node2)
    res2 = go(p2, repo, job_id="busy-2")
    assert res2["status"] == "busy" and p2.router.in_cooldown()
    assert len(node2.chat_calls) == 2


def test_gateway_unreachable_before_any_call_is_busy(repo, tmp_path):
    node = FakeGateway()
    node.down = True
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["status"] == "busy" and "unreachable" in res["reason"] and p.router.in_cooldown()


def test_gateway_dies_after_a_call_is_failed_retryable(repo, tmp_path):
    node = FakeGateway()

    def die(_payload):
        node.down = True
        return BAD                                            # round 1 rejected -> round 2 needs the gateway

    node.responses = [die]
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is True and res["route"] == "failed"
    rec = records(tmp_path)[0]
    assert rec["route"] == "failed" and rec["local"]["calls"] == 1


def test_4xx_is_failed_not_retryable_with_truncated_body(repo, tmp_path):
    node = FakeGateway()
    node.status_chat = 401
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is False and "401" in res["reason"]
    assert len(node.chat_calls) == 1 and not p.router.in_cooldown()


def test_missing_usage_still_done_with_null_tokens(repo, tmp_path):
    node = FakeGateway()
    node.prompt_tokens = None
    node.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["status"] == "done"
    (rec,) = records(tmp_path)
    assert rec["local"]["in"] is None and rec["local"]["out"] is None
    assert rec["counterfactual"]["in"] is None and rec["est_savings_tokens"] is None


def test_slots_respected_across_concurrent_jobs(repo, tmp_path):
    node = FakeGateway()
    cfg, p = build(tmp_path, node, router={"max_agent_slots": 1})

    async def two():
        async def slow():
            async with p.router.acquire("docs", ["qwen3-coder-next"]):
                await asyncio.sleep(0.2)
        t = asyncio.create_task(slow())
        await asyncio.sleep(0.02)
        res = await p.run(task="docs", brief="b", paths=["docs/a.md"], repo=str(repo), fallback_model="haiku")
        await t
        return res

    res = asyncio.run(two())
    assert res["status"] == "busy" and "slots" in res["reason"] and node.chat_calls == []


@pytest.mark.parametrize("bad", ["", "x" * 65, "so nnet", "son/net", "sonnet\n", "söñnet"])
def test_invalid_fallback_model_fails_before_any_call(repo, tmp_path, bad):
    node = FakeGateway()
    cfg, p = build(tmp_path, node)
    res = go(p, repo, fallback_model=bad)
    assert res["status"] == "failed" and res["retryable"] is False and "fallback_model" in res["reason"]
    assert node.chat_calls == []
    assert records(tmp_path)[0]["fallback_model"] is None


@pytest.mark.parametrize("ok", ["haiku", "claude-sonnet-4.5", "opus:4_1", "x" * 64])
def test_valid_fallback_model_accepted(repo, tmp_path, ok):
    node = FakeGateway()
    node.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, node)
    res = go(p, repo, fallback_model=ok)
    assert res["status"] == "done" and res["fallback_model"] == ok
    assert records(tmp_path)[0]["counterfactual"]["model"] == ok


def test_nodes_recorded_when_calls_land_on_several(repo, tmp_path):
    node = FakeGateway()
    node.nodes = ["http://node-b:11434", "http://node-c:11434"]
    node.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["node"] == "node-b"
    rec = records(tmp_path)[0]
    assert rec["node"] == "node-b" and rec["nodes"] == ["node-b", "node-c"]


def test_refuses_main_and_bad_paths(repo, tmp_path):
    node = FakeGateway()
    cfg, p = build(tmp_path, node)
    git(repo, "checkout", "-q", "main")
    r = go(p, repo)
    assert r["status"] == "failed" and "protected branch" in r["reason"]
    git(repo, "checkout", "-q", "feature/docs")
    r = go(p, repo, paths=["../x.md"])
    assert r["status"] == "failed" and "escapes" in r["reason"]
    assert node.chat_calls == []


def test_binary_and_oversize_refused(repo, tmp_path):
    (repo / "b.bin").write_bytes(b"\x00\x01")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "bin")
    cfg, p = build(tmp_path, FakeGateway(), pipeline={"max_file_bytes": 50})
    assert "binary" in go(p, repo, paths=["b.bin"])["reason"]
    assert "too large" in go(p, repo)["reason"]


def test_new_file_allowed_and_extra_file_rejected(repo, tmp_path):
    out = "<<<FILE docs/new.md>>>\n# New\n<<<END>>>\n<<<FILE docs/other.md>>>\nx\n<<<END>>>\nSUMMARY: s\n"
    ok = "<<<FILE docs/new.md>>>\n# New\n<<<END>>>\nSUMMARY: created\n"
    node = FakeGateway()
    node.responses = [out, ok, "[]"]
    cfg, p = build(tmp_path, node)
    res = go(p, repo, paths=["docs/new.md"])
    assert res["status"] == "done" and res["rounds"] == 2
    assert (repo / "docs" / "new.md").read_text() == "# New\n"
    assert not (repo / "docs" / "other.md").exists()
    assert "outside allowed" in node.chat_calls[1]["messages"][1]["content"]


def test_flagged_capped_at_30(repo, tmp_path):
    orig = "".join(f"line {i}\n" + "pad\n" * 10 for i in range(40))
    (repo / "docs" / "big.md").write_text(orig)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "big")
    new = orig.replace("line ", "fan line ")
    node = FakeGateway()
    node.responses = [f"<<<FILE docs/big.md>>>\n{new}<<<END>>>\nSUMMARY: s\n", "[]"]
    cfg, p = build(tmp_path, node)
    res = go(p, repo, paths=["docs/big.md"], context_paths=["docs/a.md"])
    assert res["status"] == "done"
    assert len(res["flagged"]) == 30 and res["flagged_truncated"] == 10
    assert "SOURCE" not in node.chat_calls[0]["messages"][1]["content"]
    assert "CONTEXT FILE (read-only): docs/a.md" in node.chat_calls[0]["messages"][1]["content"]
    assert records(tmp_path)[0]["flags"] == 40


# ---- a 5xx from one model group moves on to the next group ----
@pytest.mark.parametrize("code", [500, 502, 504])
def test_5xx_from_one_group_tries_the_next_group(repo, tmp_path, code):
    node = FakeGateway()
    node.status_by_model = {"qwen3-coder-next": code}
    node.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["status"] == "done" and res["model"] == "qwen3-coder:30b"
    assert [c["model"] for c in node.chat_calls[:2]] == ["qwen3-coder-next", "qwen3-coder:30b"]
    assert not p.router.in_cooldown()          # a server error is not a capacity signal


def test_5xx_from_every_group_is_failed_retryable_and_names_the_groups(repo, tmp_path):
    node = FakeGateway()
    node.status_chat = 500
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is True
    assert "qwen3-coder-next" in res["reason"] and "qwen3-coder:30b" in res["reason"]
    assert not p.router.in_cooldown()


def test_5xx_then_503_is_busy(repo, tmp_path):
    node = FakeGateway()
    node.status_by_model = {"qwen3-coder-next": 500, "qwen3-coder:30b": 503}
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["status"] == "busy" and p.router.in_cooldown()


# ---- a skipped critic must be impossible to miss ----
def test_critic_out_of_capacity_is_prominent_in_the_result_and_telemetry(repo, tmp_path):
    node = FakeGateway()
    node.status_by_model = {"qwen3:32b": 503}
    node.responses = [GOOD]
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["status"] == "done"
    assert res["critic"] == "skipped" and res["critic_skipped"] is True
    assert res["summary"].startswith("[CRITIC SKIPPED")
    assert "full diff" in res["warning"].lower() and "503" in res["warning"]
    assert any("critic skipped" in f["reason"] for f in res["flagged"])
    (rec,) = records(tmp_path)
    assert rec["critic"] == "skipped"


def test_unparsable_critic_output_counts_as_skipped(repo, tmp_path):
    node = FakeGateway()
    node.responses = [GOOD, "I think it looks fine."]
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["status"] == "done" and res["critic_skipped"] is True
    assert "not valid JSON" in res["warning"]


def test_normal_and_disabled_critic_are_not_alarming(repo, tmp_path):
    node = FakeGateway()
    node.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["critic"] == "ran" and "critic_skipped" not in res and "warning" not in res
    assert not res["summary"].startswith("[")
    git(repo, "checkout", "--", "docs/a.md")
    node2 = FakeGateway()
    node2.responses = [GOOD]
    cfg, p2 = build(tmp_path, node2, pipeline={"critic_enabled": False})
    res2 = go(p2, repo, job_id="nocritic")
    assert res2["critic"] == "off" and "critic_skipped" not in res2


# ---- realistic durations with the shipped router defaults ----
def test_short_replies_with_default_limits_never_lock_out_the_draft_groups_or_the_critic(repo, tmp_path):
    """120 tokens in 8 s (mostly prompt reading) and a critic that says "[]" after 4 s: the normal case."""
    node = FakeGateway()

    def draft(_payload):
        node.completion_tokens, node.duration_ms = 120, 8000
        return GOOD.replace("a new sentence", f"edit {len(node.chat_calls)}")

    def critic(_payload):
        node.completion_tokens, node.duration_ms = 2, 4000
        return "[]"

    node.responses = [draft, critic] * 4
    cfg, p = build(tmp_path, node, router={"max_wait_s": 120})
    for i in range(4):
        res = go(p, repo, job_id=f"j{i}")
        assert res["status"] == "done" and res["critic"] == "ran", res
        git(repo, "commit", "-qam", "x")
    assert asyncio.run(p.router.status())["local_available"] is True


# ---- files that contain the answer format itself ----
@pytest.mark.parametrize("line", ["<<<END>>>", "  <<<FILE x>>>", "end each one with <<<END>>>"])
def test_a_target_with_block_markers_is_refused_before_any_call(repo, tmp_path, line):
    (repo / "docs" / "a.md").write_text(ORIG + f"\n{line}\n\nThe rest must not be lost.\n")
    git(repo, "commit", "-qam", "format")
    node = FakeGateway()
    cfg, p = build(tmp_path, node)
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is False and "markers" in res["reason"]
    assert node.chat_calls == []


def test_a_draft_that_puts_an_end_marker_into_a_body_is_sent_back(repo, tmp_path):
    cut = GOOD.replace("More text", "<<<END>>>\n\nMore text")
    node = FakeGateway()
    node.responses = [cut, GOOD, "[]"]
    cfg, p = build(tmp_path, node)
    res = go(p, repo, context_paths=[])
    assert res["status"] == "done" and res["rounds"] == 2 and "new sentence" in (repo / "docs" / "a.md").read_text()
