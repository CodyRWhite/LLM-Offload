"""Findings of the first live test against real servers (a small thinking model behind a LiteLLM gateway).
The reply shapes below are sanitized copies of what came back: usage with three keys only, thinking in
message.reasoning_content, an empty content, a run that ended with finish_reason "length"."""
from fakes import FakeGateway
from offload_mcp.gitops import restore_trailing_newlines
from offload_mcp.parse import parse_draft
from offload_mcp.tokens import cut_reason
from test_cutguard import GROUPS, pool, unchanged
from test_pipeline import GOOD, ORIG, api_key, git, go, records, repo  # noqa: F401


def real(content, *, finish="stop", pt=1332, ct=285, reasoning="Let me think about the file first. " * 20):
    return {"id": "chatcmpl-x", "created": 1766571600, "model": "m", "object": "chat.completion",
            "choices": [{"finish_reason": finish, "index": 0,
                         "message": {"content": content, "role": "assistant", "reasoning_content": reasoning}}],
            "usage": {"completion_tokens": ct, "prompt_tokens": pt, "total_tokens": pt + ct}}


RUNAWAY = real("", finish="length", pt=1332, ct=4600)        # thinking ate the room; nothing was answered
EMPTY = real("", finish="stop", ct=285)                       # content empty, text only in reasoning_content


def models(draft, critic=("b",)):
    return {"models": {"draft": {"docs": list(draft), "code": list(draft)}, "critic": list(critic)}}


# ---------------------------------------------------------------- a. finish_reason length
def test_a_reply_that_ran_out_of_room_is_not_called_a_cut_prompt(repo, tmp_path):
    gw = FakeGateway()
    gw.scale_prompt_tokens = False
    gw.default_response = RUNAWAY       # prompt 1332 + completion 4600 reaches a 6000 window: rule 2 would say "cut"
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is False
    assert "ran out of room" in res["reason"] and "cut the prompt" not in res["reason"]
    assert "a:" in res["reason"] and "b:" in res["reason"] and unchanged(repo)
    assert not p.router.in_cooldown() and [c["model"] for c in gw.chat_calls] == ["a", "b"]


def test_a_reply_that_ran_out_of_room_moves_on_to_the_next_group(repo, tmp_path):
    gw = FakeGateway()
    gw.scale_prompt_tokens = False
    gw.default_response = lambda pl: RUNAWAY if pl["model"] == "a" else (
        real("[]", ct=5) if "strict reviewer" in pl["messages"][0]["content"] else real(GOOD, ct=300))
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "done" and res["model"] == "b"
    assert records(tmp_path)[0]["local"]["calls"] >= 3      # the discarded call still shows as compute


def test_a_cut_prompt_that_also_ends_with_length_is_still_a_cut_prompt(repo, tmp_path):
    gw = FakeGateway()
    gw.scale_prompt_tokens = False
    gw.default_response = real(GOOD, finish="length", pt=40, ct=300)       # far fewer tokens than the text holds
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and "cut the prompt" in res["reason"] and unchanged(repo)


def test_cut_reason_skips_the_window_rules_for_length_but_not_the_floor():
    kw = dict(cached_tokens=0, context_tokens=8192, floor_tokens=1000, out_tokens=500, finish_reason="length")
    assert cut_reason(prompt_tokens=1332, completion_tokens=6860, **kw) is None
    assert "dropped" in cut_reason(prompt_tokens=200, completion_tokens=6860, **kw)
    kw["finish_reason"] = "stop"
    assert "reached the context" in cut_reason(prompt_tokens=1332, completion_tokens=6860, **kw)


# ---------------------------------------------------------------- b. empty content, text only in reasoning_content
def test_empty_content_with_reasoning_has_its_own_reason_and_is_never_used(repo, tmp_path):
    gw = FakeGateway()
    gw.scale_prompt_tokens = False
    gw.default_response = real("", reasoning="<<<FILE docs/a.md>>>\nNOT AN ANSWER\n<<<END>>>\nSUMMARY: x")
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and "empty answer" in res["reason"] and "reasoning_content" in res["reason"]
    assert unchanged(repo) and len(gw.chat_calls) == 2        # one call per group, not three rounds on the same one


# ---------------------------------------------------------------- c. chatter before the first block
def test_chatter_before_the_first_block_is_ignored():
    d = parse_draft("Understood, applying the requested changes to pkg/tiny.py.\n" + "<<<FILE pkg/tiny.py>>>\nx = 1\n<<<END>>>\nSUMMARY: did it\n")
    assert d.errors == [] and d.files == {"pkg/tiny.py": "x = 1\n"} and d.summary == "did it"


def test_text_between_or_after_blocks_is_still_rejected():
    two = "<<<FILE a.py>>>\nx = 1\n<<<END>>>\nAnd now the second file:\n<<<FILE b.py>>>\ny = 2\n<<<END>>>\n"
    assert any("outside the FILE blocks" in e for e in parse_draft(two).errors)
    after = "hello\n<<<FILE a.py>>>\nx = 1\n<<<END>>>\nHope this helps!\n"
    assert any("outside the FILE blocks" in e for e in parse_draft(after).errors)


def test_chatter_before_a_broken_block_is_still_an_error():
    assert parse_draft("Sure!\n<<<FILE a.py>>>\nx = 1\n").errors


def test_retry_feedback_says_plainly_that_only_file_blocks_may_be_sent():
    for text in ("no blocks at all", "<<<FILE a.py>>>\nx\n<<<END>>>\nthanks\n"):
        assert "only FILE blocks" in parse_draft(text).errors[0] or "send only FILE blocks" in parse_draft(text).errors[0]


# ---------------------------------------------------------------- d. HTTP 408
def test_408_tries_the_next_group(repo, tmp_path):
    gw = FakeGateway()
    gw.status_by_model = {"a": 408}
    gw.error_body = {"error": {"message": "litellm.Timeout: request timed out"}}
    gw.responses = [GOOD, "[]"]
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "done" and res["model"] == "b" and not p.router.in_cooldown()


def test_408_everywhere_is_failed_and_retryable_without_a_cooldown(repo, tmp_path):
    gw = FakeGateway()
    gw.status_chat = 408
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is True and "too slow" in res["reason"]
    assert not p.router.in_cooldown() and len(gw.chat_calls) == 2


def test_401_and_403_still_stop_the_job_at_once(repo, tmp_path):
    for code in (401, 403):
        gw = FakeGateway()
        gw.status_chat = code
        cfg, p = pool(tmp_path, gw)
        res = go(p, repo)
        assert res["status"] == "failed" and res["retryable"] is False and len(gw.chat_calls) == 1, code


# ---------------------------------------------------------------- e. mixed failures
def test_busy_then_ran_out_of_room_names_both_and_cools_down_for_the_429(repo, tmp_path):
    gw = FakeGateway()
    gw.scale_prompt_tokens = False
    gw.status_by_model = {"a": 429}
    gw.default_response = RUNAWAY
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and p.router.in_cooldown()      # work was already spent: failed, not busy
    assert "busy" in res["reason"] and "a" in res["reason"] and "b: ran out of room" in res["reason"]


def test_error_then_ran_out_of_room_names_both_and_starts_no_cooldown(repo, tmp_path):
    gw = FakeGateway()
    gw.scale_prompt_tokens = False
    gw.status_by_model = {"a": 500}
    gw.default_response = RUNAWAY
    cfg, p = pool(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is True and not p.router.in_cooldown()
    assert "a: " in res["reason"] and "HTTP 500" in res["reason"] and "b: ran out of room" in res["reason"]


# ---------------------------------------------------------------- g. trailing blank lines
def test_dropped_trailing_blank_lines_are_put_back():
    assert restore_trailing_newlines("a\nb\n", "a\nb\n\n\n") == "a\nb\n\n\n"
    assert restore_trailing_newlines("a\nB", "a\nb\n\n") == "a\nB\n\n"
    assert restore_trailing_newlines("a\nb\n\n\n\n", "a\nb\n\n") == "a\nb\n\n\n\n"      # extra ones are not touched
    assert restore_trailing_newlines("a\nb\n", "a\nb") == "a\nb\n"                     # no original newline: left to conform
    assert restore_trailing_newlines("a\n", None) == "a\n" and restore_trailing_newlines("", "a\n\n") == ""


def test_a_job_keeps_the_original_trailing_blank_lines(repo, tmp_path):
    (repo / "docs" / "a.md").write_text(ORIG + "\n\n")
    git(repo, "commit", "-qam", "blank end")
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = pool(tmp_path, gw)
    assert go(p, repo)["status"] == "done"
    assert (repo / "docs" / "a.md").read_text().endswith("sentence.\n\n\n")


# ---------------------------------------------------------------- e (follow-up). our own concurrency limit in a mix
def test_a_full_group_plus_an_empty_reply_is_capacity_not_a_permanent_failure(repo, tmp_path):
    gw = FakeGateway()
    gw.scale_prompt_tokens = False
    gw.default_response = EMPTY
    cfg, p = pool(tmp_path, gw)
    p.router.begin_call = lambda m: m != "a"          # group a is at its concurrency limit when the call is made
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is True        # work was spent on b: capacity lost, waiting helps
    assert "a: at its concurrency limit" in res["reason"] and "b: empty answer" in res["reason"]
    assert not p.router.in_cooldown() and unchanged(repo)


def test_a_full_group_plus_a_too_big_group_is_busy_without_a_cooldown(repo, tmp_path):
    gw = FakeGateway()
    gw.status_by_model = {"b": 400}
    gw.error_body = {"error": {"message": "This model's maximum context length is 6000 tokens"}}
    cfg, p = pool(tmp_path, gw)
    p.router.begin_call = lambda m: m != "a"
    res = go(p, repo)
    assert res["status"] == "busy" and "a: at its concurrency limit" in res["reason"] and "b: the prompt does not fit" in res["reason"]
    assert not p.router.in_cooldown() and unchanged(repo)


# ---------------------------------------------------------------- shift not disabled: the window moves while writing
def test_a_reply_written_while_the_context_shifted_is_discarded_for_stop_and_for_length(repo, tmp_path):
    """Without shift:false Ollama may drop the oldest tokens while the answer fills the window. The usage then
    reaches the context window; the reply must not be written, whichever finish_reason it ends with."""
    for finish in ("stop", "length"):
        gw = FakeGateway()
        gw.scale_prompt_tokens = False
        gw.default_response = real(GOOD, finish=finish, pt=1500, ct=4500)      # 1500 + 4500 = the 6000 window
        cfg, p = pool(tmp_path, gw)
        res = go(p, repo)
        assert res["status"] == "failed" and unchanged(repo), finish
        assert ("reached the context" in res["reason"]) if finish == "stop" else ("ran out of room" in res["reason"])
        assert len(gw.chat_calls) == 2 and not p.router.in_cooldown()          # next group tried, then stopped
