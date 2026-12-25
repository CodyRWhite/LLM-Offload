"""Responses shaped like what a LiteLLM gateway in front of Ollama/Qwen returns.

IMPORTANT: these are hand-written to follow the documented shapes of LiteLLM and Ollama replies
(OpenAI chat-completion JSON, `<think>` reasoning from Qwen3, LiteLLM error bodies). They were NOT
recorded from a real server. Nothing in this repository has been run against real servers; the
real-world behaviour of the gateway and the models is still unverified.
"""
import asyncio

import pytest

from fakes import FakeGateway, make_transport
from offload_mcp.backend import CallMeta, GatewayBackend
from offload_mcp.config import GatewayCfg
from offload_mcp.parse import parse_draft, parse_issues, strip_think
from test_pipeline import GOOD, ORIG, api_key, build, git, go, records, repo  # noqa: F401

REASONING = ("Okay, the user wants a sentence added. Let me look at the file. The format is\n"
             "<<<FILE docs/a.md>>>\n...content...\n<<<END>>>\nand I must keep the rest identical.\n")


def litellm_body(content, *, finish="stop", usage=True, extra=None, model="qwen3-coder-next"):
    """OpenAI-style completion as LiteLLM returns it for an ollama_chat model."""
    msg = {"role": "assistant", "content": content, "tool_calls": None, "function_call": None}
    msg.update(extra or {})
    body = {"id": "chatcmpl-5f1c", "created": 1766571600, "model": f"ollama_chat/{model}",
            "object": "chat.completion", "system_fingerprint": None,
            "choices": [{"finish_reason": finish, "index": 0, "message": msg}]}
    if usage is True:
        body["usage"] = {"completion_tokens": 640, "prompt_tokens": 2100, "total_tokens": 2740,
                         "completion_tokens_details": {"reasoning_tokens": 410}}
    elif usage is not False:
        body["usage"] = usage
    return body


# ---------------------------------------------------------------- <think> handling
def test_closed_think_block_before_the_answer():
    d = parse_draft("<think>\nLet me plan.\n</think>\n\n" + GOOD)
    assert d.errors == [] and list(d.files) == ["docs/a.md"] and d.summary == "added a sentence"


def test_only_a_closing_tag_because_the_chat_template_opened_it():
    # Qwen3's template puts "<think>" into the prompt, so the reply starts mid-reasoning.
    d = parse_draft(REASONING + "</think>\n\n" + GOOD)
    assert d.errors == [] and list(d.files) == ["docs/a.md"] and d.summary == "added a sentence"
    assert parse_issues("The diff looks fine, nothing wrong.\n</think>\n[]") == []


def test_truncated_reasoning_has_no_answer_and_is_reported_as_such():
    d = parse_draft("<think>\nLet me think about " + "the structure of this document. " * 50)
    assert d.files == {} and d.errors


def test_think_tags_inside_a_file_body_are_content_not_reasoning():
    doc = ("<<<FILE docs/a.md>>>\n# Notes\n\nQwen3 wraps reasoning in <think> and </think> tags.\n<<<END>>>\n"
           "SUMMARY: documented the tags\n")
    d = parse_draft(doc)
    assert d.errors == [] and "<think> and </think>" in d.files["docs/a.md"]


def test_reasoning_in_a_separate_field_and_null_content():
    gw = FakeGateway()
    gw.responses = [litellm_body(GOOD, extra={"reasoning_content": "thinking out loud"}),
                    litellm_body(None, finish="length")]
    be = GatewayBackend(GatewayCfg(), make_transport(gw))
    meta = CallMeta("j", "docs", "draft", 1, "sonnet")
    r1 = asyncio.run(be.chat("m", [{"role": "user", "content": "x"}], meta))
    r2 = asyncio.run(be.chat("m", [{"role": "user", "content": "x"}], meta))
    assert r1.text == GOOD and r1.finish_reason == "stop" and r1.completion_tokens == 640
    assert r2.text == "" and r2.finish_reason == "length"


def test_job_survives_a_think_prefixed_draft_and_critic(repo, tmp_path):
    gw = FakeGateway()
    gw.responses = [litellm_body("<think>\nplan\n</think>\n" + GOOD), litellm_body("<think>\nchecking\n</think>\n[]")]
    cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "done" and res["critic"] == "ran"
    rec = records(tmp_path)[0]
    assert rec["local"]["out"] == 1280 and rec["local"]["in"] == 4200     # usage block read as sent


def test_truncated_output_tells_the_model_why_on_the_retry(repo, tmp_path):
    gw = FakeGateway()
    cut = "<<<FILE docs/a.md>>>\n# Title\n\nSome intro text that is long eno"
    seen = []
    gw.responses = [litellm_body(cut, finish="length"),
                    lambda payload: (seen.append(payload["messages"][-1]["content"]) or litellm_body(GOOD)),
                    litellm_body("[]")]
    cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "done" and res["rounds"] == 2
    assert "cut off" in seen[0] and "max_tokens" in seen[0]


# ---------------------------------------------------------------- 429 / 503
LITELLM_429 = {"error": {"message": "litellm.RateLimitError: Max parallel request limit reached. "
                                    "Limit: 2, Current: 2", "type": "None", "param": "None", "code": "429"}}
LITELLM_503 = {"error": {"message": "litellm.ServiceUnavailableError: No deployments available for "
                                    "selected model, Try again in 5 seconds.", "type": None,
                         "param": None, "code": "503"}}


@pytest.mark.parametrize("code,body", [(429, LITELLM_429), (503, LITELLM_503)])
def test_litellm_error_bodies_are_busy_for_every_group(repo, tmp_path, code, body):
    gw = FakeGateway()
    gw.status_chat, gw.error_body = code, body
    cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "busy" and p.router.in_cooldown() and len(gw.chat_calls) == 2


def test_retry_after_header_lengthens_the_cooldown(repo, tmp_path):
    gw = FakeGateway()
    gw.status_chat, gw.error_body, gw.error_headers = 429, LITELLM_429, {"retry-after": "90"}
    cfg, p = build(tmp_path, gw)
    go(p, repo)
    assert 85 <= p.router.cooldown_remaining() <= 90             # configured cooldown_s is 30


def test_absurd_retry_after_is_capped_and_garbage_ignored(repo, tmp_path):
    gw = FakeGateway()
    gw.status_chat, gw.error_body, gw.error_headers = 429, LITELLM_429, {"retry-after": "86400"}
    cfg, p = build(tmp_path, gw)
    go(p, repo)
    assert p.router.cooldown_remaining() <= 300
    gw2 = FakeGateway()
    gw2.status_chat, gw2.error_body, gw2.error_headers = 429, LITELLM_429, {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}
    cfg, p2 = build(tmp_path, gw2)
    go(p2, repo, job_id="ra2")
    assert 28 <= p2.router.cooldown_remaining() <= 30


@pytest.mark.parametrize("message", [
    "litellm.ContextWindowExceededError: Input length (9000 tokens) exceeds the maximum context length (8192).",
    # the wordings of two models on Ollama with truncate: false, as seen through a live LiteLLM
    "litellm.BadRequestError: Ollama_chatException - the prompt is longer than the context length currently "
    "available to the model; shorten the prompt",
    "litellm.BadRequestError: Ollama_chatException - request (13788 tokens) exceeds the available context size "
    "(8192 tokens), try increasing it",
])
def test_context_window_error_from_a_small_group_moves_to_the_next(repo, tmp_path, message):
    gw = FakeGateway()
    gw.status_by_model = {"qwen3-coder-next": 400}
    gw.error_body = {"error": {"message": message, "code": "400"}}
    gw.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "done" and res["model"] == "qwen3-coder:30b"
    assert not p.router.in_cooldown()


def test_context_window_error_everywhere_is_failed_not_retryable(repo, tmp_path):
    gw = FakeGateway()
    gw.status_chat = 400
    gw.error_body = {"error": {"message": "This model's maximum context length is 8192 tokens", "code": "400"}}
    cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is False and "context" in res["reason"]


def test_plain_400_is_still_not_retried_on_another_group(repo, tmp_path):
    gw = FakeGateway()
    gw.status_chat = 400
    gw.error_body = {"error": {"message": "Invalid request: temperature must be <= 2", "code": "400"}}
    cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and len(gw.chat_calls) == 1


# ---------------------------------------------------------------- missing usage
@pytest.mark.parametrize("usage", [False, None, {}, {"prompt_tokens": 1200}, {"total_tokens": 9}])
def test_missing_or_partial_usage_does_not_break_a_job(repo, tmp_path, usage):
    gw = FakeGateway()
    gw.responses = [litellm_body(GOOD, usage=usage), litellm_body("[]", usage=usage)]
    cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "done"
    rec = records(tmp_path)[0]
    assert rec["local"]["out"] is None and rec["counterfactual"]["est_cost_usd"] is None


def test_speed_is_still_learned_when_usage_is_missing(repo, tmp_path):
    gw = FakeGateway()
    gw.duration_ms = 30000
    long = GOOD.replace("a new sentence.", "a new sentence." + " And one more fact." * 150)
    gw.responses = [litellm_body(long, usage=False), litellm_body("[]", usage=False)]
    cfg, p = build(tmp_path, gw)
    go(p, repo)
    tps = p.router.get_tps("qwen3-coder-next")
    assert tps is not None and 10 < tps < 100         # about len(text)/3.5 tokens over 30 s
