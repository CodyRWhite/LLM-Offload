"""Token estimates and the check for answers that came from a silently shortened prompt.

Some servers (Ollama with its defaults) do not refuse a prompt that is longer than the context
window: they drop part of it and answer anyway, with HTTP 200 and no warning. The reported prompt
token count is then taken after the cut. Two things guard against that: a conservative size
check before the call (`estimate_tokens`, used with the group's `context_tokens`), and a check of
the usage block after it (`cut_reason`).
"""
from __future__ import annotations

import re
from typing import Any

from .config import RouterCfg

_NON_ASCII = re.compile(r"[^\x00-\x7f]")
_ASCII_SYMBOL = re.compile(r"[\x21-\x2f\x3a-\x40\x5b-\x60\x7b-\x7e]")   # ASCII punctuation, not letters/digits/space
_RUN = re.compile(r"(.)\1{2,}", re.DOTALL)

# Tokens per character for characters that tokenize badly. A non-ASCII character (CJK, many accents)
# is about one token or more; JSON, regexes and shell code are mostly punctuation, a token per one or two
# characters. These raise the estimate for such text and change it by about 2 % for English prose.
NON_ASCII_TOKENS = 1.0
SYMBOL_TOKENS = 0.7


def estimate_tokens(text: str, rc: RouterCfg) -> float:
    """An upper-leaning token estimate of `text`.

    router.dense_estimate false: plain len / chars_per_token (the older estimate). True (default):
    letters, digits and spaces at chars_per_token, ASCII punctuation at 0.7 token each and non-ASCII
    characters at one token each, so dense code, JSON and non-English text are not under-counted."""
    if not rc.dense_estimate:
        return len(text) / rc.chars_per_token
    non_ascii = len(_NON_ASCII.findall(text))
    symbols = len(_ASCII_SYMBOL.findall(text))
    plain = len(text) - non_ascii - symbols
    return plain / rc.chars_per_token + symbols * SYMBOL_TOKENS + non_ascii * NON_ASCII_TOKENS


def estimate_messages(messages: list[dict[str, str]], rc: RouterCfg) -> float:
    return sum(estimate_tokens(m["content"], rc) for m in messages)


def min_prompt_tokens(messages: list[dict[str, str]], rc: RouterCfg) -> float:
    """A lower bound of what the server must count for these messages: runs of one repeated character
    (indentation, rules, padding) shrink to two characters, the rest at cut_min_chars_per_token (well
    above what real text reaches). The template around the messages only ever adds tokens."""
    n = sum(len(_RUN.sub(lambda m: m.group(1) * 2, msg["content"])) for msg in messages)
    return n / rc.cut_min_chars_per_token


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def cached_extra(usage: dict) -> int:
    """Prompt tokens that a gateway reports apart from prompt_tokens. In the OpenAI shape
    (prompt_tokens_details.cached_tokens) they are already inside prompt_tokens: they only count here if
    larger than prompt_tokens, which shows they are not. Anthropic-style cache_read_input_tokens and
    cache_creation_input_tokens, and Ollama's prompt_eval_cached_count, are added only when larger too."""
    pt = _int(usage.get("prompt_tokens"))
    details = usage.get("prompt_tokens_details")
    found = [_int(details.get("cached_tokens")) if isinstance(details, dict) else 0,
             _int(usage.get("cache_read_input_tokens")), _int(usage.get("prompt_eval_cached_count"))]
    extra = sum(c for c in found if c > pt)
    return extra + _int(usage.get("cache_creation_input_tokens"))


def cut_reason(*, prompt_tokens: int | None, completion_tokens: int | None, cached_tokens: int,
               context_tokens: int | None, floor_tokens: float, out_tokens: float) -> str | None:
    """Why this reply must be treated as coming from a cut prompt, or None.

    Without a usage block there is nothing to compare: None (unprotected). Rules:
    1. fewer prompt tokens reported than the text can possibly hold (`floor_tokens`);
    2. prompt plus completion reached the context window (the start may have been shifted out while
       writing, or the prompt was cut to leave room);
    3. the prompt as counted leaves less room than the answer is expected to need (a server cuts a
       prompt down to just under the window, so this also catches a small cut)."""
    if prompt_tokens is None:
        return None
    seen = prompt_tokens + cached_tokens
    if seen < floor_tokens:
        return (f"the server counted {seen} prompt tokens but the text sent holds at least "
                f"{floor_tokens:.0f}: part of the prompt was dropped")
    if context_tokens:
        if completion_tokens is not None and seen + completion_tokens >= context_tokens:
            return (f"prompt ({seen}) plus completion ({completion_tokens}) tokens reached the context "
                    f"window of {context_tokens}: the prompt may have been cut")
        if seen + out_tokens > context_tokens:
            return (f"the server counted {seen} prompt tokens, which leaves no room for the expected "
                    f"answer in a context window of {context_tokens}: the prompt may have been cut")
    return None
