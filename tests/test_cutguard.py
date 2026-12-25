"""Servers such as Ollama do not refuse a prompt that is longer than the context window: they cut it and
answer with HTTP 200 (the reported prompt token count is taken after the cut). These tests cover the check
before the call (every call, conservative estimate) and the check of the usage block after it."""
import asyncio
import json

import pytest

from fakes import FakeGateway, make_transport
from offload_mcp.backend import GatewayBackend
from offload_mcp.config import Config, RouterCfg
from offload_mcp.pipeline import Pipeline
from offload_mcp.router import Router
from offload_mcp.telemetry import Telemetry
from offload_mcp.tokens import cached_extra, cut_reason, estimate_tokens, min_prompt_tokens
from test_pipeline import GOOD, ORIG, api_key, build, git, go, records, repo  # noqa: F401

RC = RouterCfg()


def body(text, pt, ct=100, **usage):
    u = {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct, **usage}
    out = {"id": "c", "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}]}
    if pt is not None:
        out["usage"] = u
    return out


def msgs(n):
    return [{"role": "system", "content": "x" * 10}, {"role": "user", "content": "abcd efgh " * (n // 10)}]


GROUPS = {"a": {"context_tokens": 6000}, "b": {"context_tokens": 6000}}


def pool(tmp_path, gw, **over):
    over.setdefault("models", {"draft": {"docs": ["a", "b"], "code": ["a", "b"]}, "critic": ["b"]})
    over.setdefault("groups", GROUPS)
    return build(tmp_path, gw, **over)


def unchanged(repo):
    return (repo / "docs" / "a.md").read_text() == ORIG and git(repo, "status", "--porcelain").strip() == ""


# ------------------------------------------------------------------ estimate
def test_estimate_is_conservative_for_dense_and_non_english_text():
    prose = "The quick brown fox jumps over the lazy dog. " * 40
    js = json.dumps({"k%d" % i: [i, {"x": "y", "z": None}] for i in range(80)})
    cjk = "これは日本語の文章です。" * 100
    plain = RouterCfg(dense_estimate=False)
    assert estimate_tokens(prose, RC) == pytest.approx(estimate_tokens(prose, plain), rel=0.05)    # prose barely moves
    assert estimate_tokens(js, RC) > 1.4 * estimate_tokens(js, plain)       # JSON: about 2.3 characters per token
    assert estimate_tokens(cjk, RC) >= len(cjk) * 0.99                       # about a token per character
    assert estimate_tokens(cjk, plain) < len(cjk) / 3


@pytest.mark.parametrize("name,text,true_tokens", [
    ("digits", "1234567890" * 4000, 40000),                                        # one token per digit (Qwen3 tokenizer)
    ("csv", "\n".join(",".join("%.3f" % (i * 7.919 % 1000) for i in range(j, j + 8)) for j in range(0, 4800, 8)), None),
    ("hex", "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08" * 600, 35000),
    ("uuids", "\n".join("123e4567-e89b-12d3-a456-%012d" % i for i in range(1100)), 35000),
])
def test_dense_numeric_text_is_not_under_estimated(name, text, true_tokens):
    # measured with the published Qwen3 tokenizer.json: about 1 token per character for digits and CSV,
    # 0.88 for hex and UUIDs. The estimate must not fall below 0.9 of that.
    chars_per_token = {"digits": 1.0, "csv": 1.0, "hex": 0.88, "uuids": 0.88}[name]
    assert estimate_tokens(text, RC) >= 0.9 * len(text) * chars_per_token
    assert estimate_tokens(text, RouterCfg(dense_estimate=False)) < 0.4 * len(text)      # what the old one said


def test_ordinary_code_and_identifiers_are_not_inflated_by_the_dense_rules():
    code = "def long_function_name_with_underscores(self, some_argument_value):\n    return self.value + 1\n" * 50
    path = "src/offload_mcp/very_long_directory_name/another_long_module_name.py " * 50
    for t in (code, path):
        assert estimate_tokens(t, RC) < 0.5 * len(t)          # about 2.4 to 3.2 characters per token, never 1


def test_old_estimate_is_still_available_and_exact():
    assert estimate_tokens("a" * 350, RouterCfg(dense_estimate=False)) == pytest.approx(100)


def test_floor_ignores_runs_of_one_character_and_scales_with_text():
    spaced = [{"role": "user", "content": "x" + " " * 100_000 + "y"}]
    assert min_prompt_tokens(spaced, RC) < 5                                  # a padded file may be a few tokens
    assert min_prompt_tokens(msgs(6000), RC) == pytest.approx(6010 / 6, rel=0.01)


# ------------------------------------------------------------------ the rules
def test_cut_reason_rules():
    kw = dict(cached_tokens=0, context_tokens=16384, floor_tokens=3000, out_tokens=1000)
    assert cut_reason(prompt_tokens=8194, completion_tokens=900, **kw) is None
    assert "dropped" in cut_reason(prompt_tokens=2000, completion_tokens=900, **kw)           # fewer than the text holds
    assert "reached the context" in cut_reason(prompt_tokens=15653, completion_tokens=800, **kw)
    assert "no room" in cut_reason(prompt_tokens=15653, completion_tokens=100, **kw)          # cut to fit, short answer
    assert cut_reason(prompt_tokens=None, completion_tokens=None, **kw) is None               # no usage: unprotected
    assert cut_reason(prompt_tokens=15653, completion_tokens=None, **kw)                      # no completion count: rule 3
    kw["context_tokens"] = None
    assert cut_reason(prompt_tokens=15653, completion_tokens=800, **kw) is None               # no limit: only rule 1 applies
    assert cut_reason(prompt_tokens=10, completion_tokens=800, **kw)


def test_the_same_cached_number_under_two_names_counts_once():
    u = {"prompt_tokens": 50, "prompt_tokens_details": {"cached_tokens": 1000}, "cache_read_input_tokens": 1000}
    assert cached_extra(u) == 1000                    # not 2000
    assert cached_extra({**u, "prompt_eval_cached_count": 1000}) == 1000


def test_cache_creation_is_added_only_when_it_cannot_be_inside_the_prompt_count():
    assert cached_extra({"prompt_tokens": 1500, "cache_creation_input_tokens": 1200}) == 0      # may be inside: not added
    assert cached_extra({"prompt_tokens": 50, "cache_creation_input_tokens": 1200}) == 1200     # larger: kept apart
    assert cached_extra({"prompt_tokens": 1500, "cache_read_input_tokens": 100,
                         "cache_creation_input_tokens": 1200}) == 0


def test_cached_tokens_reported_apart_are_added_but_those_inside_are_not_counted_twice():
    assert cached_extra({"prompt_tokens": 50, "prompt_tokens_details": {"cached_tokens": 1000}}) == 1000
    assert cached_extra({"prompt_tokens": 50, "cache_read_input_tokens": 900}) == 900
    assert cached_extra({"prompt_tokens": 50, "prompt_eval_cached_count": 700}) == 700
    assert cached_extra({"prompt_tokens": 1500, "prompt_tokens_details": {"cached_tokens": 1000}}) == 0   # already inside
    assert cached_extra({"prompt_tokens": 1500, "prompt_tokens_details": None}) == 0
    assert cached_extra({"prompt_tokens": 1500, "prompt_tokens_details": {"cached_tokens": "x"}}) == 0
    assert cached_extra({}) == 0


# ------------------------------------------------------------------ after the reply: the draft
def cut_gateway(gw, pt=120):
    """What Ollama does with a too-long prompt: a normal answer, a prompt count taken after the cut."""
    gw.scale_prompt_tokens = False
    gw.prompt_tokens = pt


def test_a_cut_draft_is_never_written(repo, tmp_path):
    gw = FakeGateway()
    cut_gateway(gw)
    gw.default_response = GOOD
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is False and "cut the prompt" in res["reason"]
    assert unchanged(repo)
    assert [c["model"] for c in gw.chat_calls] == ["a", "b"]      # moved on to the next group, then stopped
    assert not p.router.in_cooldown()                              # not a capacity problem
    (rec,) = records(tmp_path)
    assert rec["route"] == "failed" and rec["files"] == 0


def test_check_off_writes_the_cut_draft_which_is_what_the_check_prevents(repo, tmp_path):
    gw = FakeGateway()
    cut_gateway(gw)
    gw.responses = [GOOD, "[]"]
    cfg, p = pool(tmp_path, gw, router={"cut_check": False})
    assert go(p, repo)["status"] == "done"
    assert "new sentence" in (repo / "docs" / "a.md").read_text()


def test_next_group_takes_over_when_the_first_cut_the_prompt(repo, tmp_path):
    gw = FakeGateway()
    gw.scale_prompt_tokens = False

    def reply(payload):
        if payload["model"] == "a" and payload["messages"][0]["content"].startswith("You are a careful"):
            return body(GOOD, 100)                  # cut
        return body("[]" if "strict reviewer" in payload["messages"][0]["content"] else GOOD,
                    1400 if "strict reviewer" not in payload["messages"][0]["content"] else 900)
    gw.default_response = reply
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "done" and res["model"] == "b" and res["critic"] == "ran"
    assert [c["model"] for c in gw.chat_calls] == ["a", "b", "b"]
    assert not p.router.in_cooldown()


def test_discarded_call_still_shows_in_the_usage_record_but_saves_nothing(repo, tmp_path):
    gw = FakeGateway()
    cut_gateway(gw)
    gw.default_response = GOOD
    cfg, p = pool(tmp_path, gw)
    go(p, repo)
    (rec,) = records(tmp_path)
    assert rec["local"]["calls"] == 2 and rec["counterfactual"]["in"] == 0


def test_cut_by_rule_two_and_three_with_a_small_context(repo, tmp_path):
    for pt, ct in [(5000, 1000), (5990, 5)]:      # prompt + completion reached the window; prompt fills it
        gw = FakeGateway()
        gw.scale_prompt_tokens = False
        gw.prompt_tokens, gw.completion_tokens = pt, ct
        gw.default_response = GOOD
        cfg, p = pool(tmp_path, gw, groups={"a": {"context_tokens": 6000}, "b": {"context_tokens": 6000}})
        res = go(p, repo)
        assert res["status"] == "failed" and "cut" in res["reason"], (pt, ct)
        assert unchanged(repo)


# ------------------------------------------------------------------ after the reply: the critic
def test_a_cut_critic_reply_does_not_count_as_a_critic_pass(repo, tmp_path):
    gw = FakeGateway()
    gw.scale_prompt_tokens = False

    def reply(payload):
        if "strict reviewer" in payload["messages"][0]["content"]:
            return body("[]", 30)                   # the critic saw only a sliver of the diff
        return body(GOOD, 1400)
    gw.default_response = reply
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "done"
    assert res["critic"] == "skipped" and res["critic_skipped"] is True
    assert "CRITIC SKIPPED" in res["warning"] and "cut the prompt" in res["warning"]
    assert "[CRITIC SKIPPED" in res["summary"]
    assert not p.router.in_cooldown()


def test_the_critic_prompt_is_checked_before_it_is_sent(repo, tmp_path):
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = pool(tmp_path, gw, groups={"a": {"context_tokens": 20000}, "b": {"context_tokens": 1200}})
    res = go(p, repo)
    assert res["critic"] == "skipped" and "too large" in res["warning"]
    assert [c["model"] for c in gw.chat_calls] == ["a"]          # nothing was sent to the small critic group


def test_retry_round_that_outgrows_the_context_is_not_sent(repo, tmp_path):
    gw = FakeGateway()
    huge = json.dumps([{"file": "docs/a.md", "quote": "q", "issue": "The sentence is wrong because " + "reason " * 2000,
                        "severity": "high"}])
    gw.responses = [GOOD, huge, GOOD, "[]"]
    cfg, p = pool(tmp_path, gw, models={"draft": {"docs": ["a"]}, "critic": ["a"]},
                  groups={"a": {"context_tokens": 4000}})
    res = go(p, repo)
    assert res["status"] == "failed" and "too large" in res["reason"] and res["rounds"] == 2
    assert len(gw.chat_calls) == 2                               # draft 1 and critic; round 2 never went out
    assert unchanged(repo)


# ------------------------------------------------------------------ what must not trip
def test_normal_replies_with_short_prompts_do_not_trip(repo, tmp_path):
    gw = FakeGateway()
    gw.scale_prompt_tokens = False
    # a real server counts the template too: at least the characters / 6, here close to chars / 4
    gw.responses = [GOOD, "[]"]
    gw.prompt_tokens = 330          # the draft prompt for this tiny job is about 1,500 characters
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo, brief="x")
    assert res["status"] == "done" and res["critic"] == "ran"


def test_missing_usage_keeps_working_but_is_not_protected(repo, tmp_path):
    gw = FakeGateway()
    gw.prompt_tokens = None
    gw.responses = [GOOD, "[]"]
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "done" and res["critic"] == "ran"


def test_cached_prompt_tokens_reported_apart_do_not_raise_a_false_alarm(repo, tmp_path):
    gw = FakeGateway()
    gw.scale_prompt_tokens = False
    gw.responses = [body(GOOD, 40, prompt_tokens_details={"cached_tokens": 1400}),
                    body("[]", 900)]
    cfg, p = pool(tmp_path, gw)
    assert go(p, repo)["status"] == "done"
    # the same counts without the cached figure are what a cut looks like
    (repo / "docs" / "a.md").write_text(ORIG)
    gw2 = FakeGateway()
    gw2.scale_prompt_tokens = False
    gw2.responses = [body(GOOD, 40), body(GOOD, 40)]
    cfg, p2 = pool(tmp_path, gw2)
    assert go(p2, repo, job_id="docs-2")["status"] == "failed"


def test_no_context_tokens_still_gets_the_low_count_rule(repo, tmp_path):
    gw = FakeGateway()
    cut_gateway(gw)
    gw.default_response = GOOD
    cfg, p = pool(tmp_path, gw, groups={})
    assert go(p, repo)["status"] == "failed" and unchanged(repo)


# ------------------------------------------------------------------ before the call
def test_non_english_file_is_checked_with_the_conservative_estimate(repo, tmp_path):
    jp = "これは日本語の文章です。\n" * 120          # about 1,440 characters, one token each, about 5 KB on disk
    (repo / "docs" / "a.md").write_text(jp)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "jp")
    gw = FakeGateway()
    cfg, p = pool(tmp_path, gw, groups={"a": {"context_tokens": 4000}, "b": {"context_tokens": 4000}})
    res = go(p, repo)
    assert res["status"] == "failed" and "too large" in res["reason"] and gw.chat_calls == []
    # the older estimate (characters / 3.5) would have sent it
    gw2 = FakeGateway()
    gw2.responses = [GOOD.replace("# Title", jp[:0] + "# Title"), "[]"]
    cfg, p2 = pool(tmp_path, gw2, router={"dense_estimate": False},
                   groups={"a": {"context_tokens": 4000}, "b": {"context_tokens": 4000}})
    go(p2, repo, job_id="docs-2")
    assert len(gw2.chat_calls) >= 1


def test_a_digits_heavy_file_is_refused_before_it_is_sent(repo, tmp_path):
    # 5,000 digits are about 5,000 tokens, and the model must write them again: 10,000 in all; the plain estimate says 2,900 and sends it into a window of 7,000
    nums = "\n".join("".join(str((i * j) % 10) for j in range(1, 51)) for i in range(100)) + "\n"
    (repo / "docs" / "a.md").write_text(nums)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "numbers")
    groups = {"a": {"context_tokens": 7000}, "b": {"context_tokens": 7000}}
    gw = FakeGateway()
    cfg, p = pool(tmp_path, gw, groups=groups)
    res = go(p, repo)
    assert res["status"] == "failed" and "too large" in res["reason"] and gw.chat_calls == []
    gw2 = FakeGateway()
    cfg, p2 = pool(tmp_path, gw2, groups=groups, router={"dense_estimate": False})
    go(p2, repo, job_id="docs-2")
    assert gw2.chat_calls                                  # the old estimate sent it


def test_missing_context_tokens_warns_once_at_start_and_shows_in_status(tmp_path, caplog):
    gw = FakeGateway()
    with caplog.at_level("WARNING", logger="offload.pipeline"):
        cfg, p = pool(tmp_path, gw, groups={"a": {"context_tokens": 6000}})
    msgs_ = [m for m in caplog.messages if "without context_tokens" in m]
    assert len(msgs_) == 1 and "b" in msgs_[0] and "a," not in msgs_[0]
    st = asyncio.run(p.router.status())
    assert st["no_context_limit"] == ["b"]
    cfg2, p2 = pool(tmp_path, gw)
    assert "no_context_limit" not in asyncio.run(p2.router.status())


# ------------------------------------------------------------------ per-group server options
def test_group_extra_body_is_merged_over_the_gateway_one(repo, tmp_path):
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = pool(tmp_path, gw, gateway={"extra_body": {"max_tokens": 4096, "keep": 1}},
                  groups={"a": {"context_tokens": 6000, "extra_body": {"max_tokens": 2048, "num_ctx": 6000}},
                          "b": {"context_tokens": 6000}})
    assert cfg.request_extra_body("a") == {"max_tokens": 2048, "keep": 1, "num_ctx": 6000}
    assert cfg.request_extra_body("b") == {"max_tokens": 4096, "keep": 1}
    assert cfg.request_extra_body("unlisted") == {"max_tokens": 4096, "keep": 1}
    go(p, repo)
    first, critic = gw.chat_calls
    assert (first["model"], first["max_tokens"], first["num_ctx"], first["keep"]) == ("a", 2048, 6000, 1)
    assert (critic["model"], critic["max_tokens"], "num_ctx" in critic) == ("b", 4096, False)
