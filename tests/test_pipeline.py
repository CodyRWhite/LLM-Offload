import asyncio
import json
import subprocess

import pytest

from fakes import FakeNode, make_transport
from offload_mcp.backend import OllamaBackend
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


def build(tmp_path, nodes, **over):
    raw = {
        "nodes": {n: {"url": f"http://{n}:11434", "max_agent_slots": 2} for n in nodes},
        "router": {"max_wait_s": 1000},
        "telemetry": {"sinks": [{"type": "jsonl", "path": str(tmp_path / "tel.jsonl")}],
                      "counterfactual": {"agent_turns": 4, "tokenizer_factor": 1.0,
                                         "cached_prefix_tokens": 100, "cache_write_tokens": 50}},
    }
    for k, v in over.items():
        raw.setdefault(k, {}).update(v)
    cfg = Config.model_validate(raw)
    cfg.base_dir = tmp_path
    be = OllamaBackend(cfg.ollama, make_transport(nodes))
    return cfg, Pipeline(cfg, be, Router(cfg, be), Telemetry(cfg))


def records(tmp_path):
    return [json.loads(x) for x in (tmp_path / "tel.jsonl").read_text().splitlines()]


def go(p, repo, **kw):
    args = dict(task="docs", brief="Add a sentence.", paths=["docs/a.md"], repo=str(repo))
    args.update(kw)
    return asyncio.run(p.run(**args))


def test_retry_then_done_end_to_end(repo, tmp_path):
    node = FakeNode()
    node.responses = [BAD, GOOD, "[]"]
    cfg, p = build(tmp_path, {"dgx1": node})
    res = go(p, repo, job_id="docs-test-1")
    assert res["status"] == "done" and res["route"] == "local" and res["rounds"] == 2
    assert res["node"] == "dgx1" and res["model"] == "qwen3-coder-next"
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
    assert rec["local"]["calls"] == 3 and rec["local"]["rounds"] == 2
    assert rec["local"]["in"] == 1500 and rec["local"]["out"] == 300
    assert rec["local"]["by_stage"] == {"draft": {"in": 1000, "out": 200}, "critic": {"in": 500, "out": 100}}
    # counterfactual: successful draft round only (500 in, 100 out), 4 turns
    cf = rec["counterfactual"]
    assert (cf["in"], cf["out"], cf["cache_read"], cf["cache_write"]) == (2000, 100, 400, 50)
    assert cf["est_cost_usd"] is None and rec["est_savings_usd"] is None
    assert rec["est_savings_tokens"] > 0


def test_patch_mode_leaves_tree_untouched(repo, tmp_path):
    node = FakeNode()
    node.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, {"dgx1": node})
    res = go(p, repo, mode="patch", job_id="pj")
    assert res["status"] == "done" and res["patch_path"] == ".offload/patches/pj.patch"
    assert (repo / "docs" / "a.md").read_text() == ORIG
    assert git(repo, "status", "--porcelain") == ""
    git(repo, "apply", "--check", res["patch_path"])


def test_flags_from_critic_and_rules_capped(repo, tmp_path):
    new = GOOD.replace("a new sentence", "a new sentence about the fan curve")
    issue = json.dumps([{"file": "docs/a.md", "quote": "fan curve", "issue": "unsupported", "severity": "medium"}])
    node = FakeNode()
    node.responses = [new, issue]
    cfg, p = build(tmp_path, {"dgx1": node})
    res = go(p, repo)
    assert res["status"] == "done"
    reasons = " | ".join(f["reason"] for f in res["flagged"])
    assert "fan" in reasons and "critic[medium]: unsupported" in reasons
    assert all(set(f) == {"file", "hunk", "reason"} for f in res["flagged"])


def test_high_severity_critic_retries_then_fails_when_out_of_rounds(repo, tmp_path):
    high = json.dumps([{"file": "docs/a.md", "quote": "x", "issue": "contradicts source", "severity": "high"}])
    node = FakeNode()
    node.responses = [GOOD, high, GOOD, high]
    cfg, p = build(tmp_path, {"dgx1": node}, pipeline={"max_rounds": 2})
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is False and "high-severity" in res["reason"]
    assert (repo / "docs" / "a.md").read_text() == ORIG          # nothing written
    assert records(tmp_path)[0]["route"] == "failed"


def test_busy_emits_telemetry(repo, tmp_path):
    node = FakeNode()
    cfg, p = build(tmp_path, {"dgx1": node})
    res = go(p, repo, max_wait_s=1)
    assert res["status"] == "busy" and res["route"] == "busy" and res["best_est_wait_s"] > 1
    assert node.chat_calls == []
    (rec,) = records(tmp_path)
    assert rec["route"] == "busy" and rec["local"]["calls"] == 0 and rec["counterfactual"]["in"] == 0


def test_node_dies_mid_job_retries_on_other_node(repo, tmp_path):
    n1, n2 = FakeNode(), FakeNode()
    n1.status_chat = 503
    n2.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, {"dgx1": n1, "dgx2": n2})
    res = go(p, repo)
    assert res["status"] == "done" and res["node"] == "dgx2"
    assert p.router.in_cooldown("dgx1")


def test_only_node_dies_is_failed_retryable(repo, tmp_path):
    n1 = FakeNode()
    n1.status_chat = 503
    cfg, p = build(tmp_path, {"dgx1": n1})
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is True


def test_refuses_main_and_bad_paths(repo, tmp_path):
    node = FakeNode()
    cfg, p = build(tmp_path, {"dgx1": node})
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
    cfg, p = build(tmp_path, {"dgx1": FakeNode()}, pipeline={"max_file_bytes": 50})
    assert "binary" in go(p, repo, paths=["b.bin"])["reason"]
    assert "too large" in go(p, repo)["reason"]


def test_new_file_allowed_and_extra_file_rejected(repo, tmp_path):
    out = "<<<FILE docs/new.md>>>\n# New\n<<<END>>>\n<<<FILE docs/other.md>>>\nx\n<<<END>>>\nSUMMARY: s\n"
    ok = "<<<FILE docs/new.md>>>\n# New\n<<<END>>>\nSUMMARY: created\n"
    node = FakeNode()
    node.responses = [out, ok, "[]"]
    cfg, p = build(tmp_path, {"dgx1": node})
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
    node = FakeNode()
    node.responses = [f"<<<FILE docs/big.md>>>\n{new}<<<END>>>\nSUMMARY: s\n", "[]"]
    cfg, p = build(tmp_path, {"dgx1": node})
    res = go(p, repo, paths=["docs/big.md"], context_paths=["docs/a.md"])
    assert res["status"] == "done"
    assert len(res["flagged"]) == 30 and res["flagged_truncated"] == 10
    assert "SOURCE" not in node.chat_calls[0]["messages"][1]["content"]
    assert "CONTEXT FILE (read-only): docs/a.md" in node.chat_calls[0]["messages"][1]["content"]
    assert records(tmp_path)[0]["flags"] == 40
