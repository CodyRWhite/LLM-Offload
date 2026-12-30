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
_DIGIT = re.compile(r"[0-9]")
_RUN = re.compile(r"(.)\1{2,}", re.DOTALL)
_NUMBER = re.compile(r"[0-9][0-9.,:/-]*")   # 3.14, 2026-12-24, 10:15:00, 1,234: every character is its own token
_BLOB = re.compile(r"[A-Za-z0-9+/=_-]{16,}")   # a long run without spaces: hash, UUID, base64, a number

# Tokens per character for text that tokenizes badly. Measured with the published Qwen3 tokenizer.json
# (the Qwen family splits every number into single digits), on random samples:
#   digits              1.00 token per character    hex                0.88
#   CSV of decimals     1.00                        UUID lines         0.88
#   base64              0.74                        log lines          0.78
#   minified JSON       0.60                        Japanese           0.57 (1.77 characters per token)
#   Python code, English or German prose: 3.9 to 4.3 characters per token.
# The factors below sit at or above those figures, so such text is not under-counted, and change the
# estimate for English prose by under 5 %.
NON_ASCII_TOKENS = 1.0
SYMBOL_TOKENS = 0.7
DIGIT_TOKENS = 1.0          # every ASCII digit is its own token in Qwen-family tokenizers
BLOB_TOKENS = 0.9           # other characters of a long digit-bearing run (hex, UUID, base64, hashes)
_BLOB_MIN_DIGIT_SHARE = 0.1  # a long run needs this share of digits to count as a blob: plain identifiers and paths do not


def estimate_tokens(text: str, rc: RouterCfg) -> float:
    """An upper-leaning token estimate of `text`.

    router.dense_estimate false: plain len / chars_per_token (the older estimate). True (default):
    letters and spaces at chars_per_token, ASCII digits at 1 token each (with the . , : / - inside a number), other ASCII punctuation at 0.7 and
    non-ASCII characters at 1, and a long space-free run that holds at least 10 % digits (hex, UUIDs, base64,
    hashes) at 0.9 per non-digit character, so dense text is not under-counted."""
    if not rc.dense_estimate:
        return len(text) / rc.chars_per_token
    blob = 0.0

    def take(m: re.Match) -> str:
        nonlocal blob
        run = m.group(0)
        digits = len(_DIGIT.findall(run))
        if digits < _BLOB_MIN_DIGIT_SHARE * len(run):
            return run
        blob += digits * DIGIT_TOKENS + (len(run) - digits) * BLOB_TOKENS
        return ""

    text = _BLOB.sub(take, text)
    numbers = sum(len(m) for m in _NUMBER.findall(text))     # digits and their separators: 1 token each
    text = _NUMBER.sub("", text)
    non_ascii = len(_NON_ASCII.findall(text))
    symbols = len(_ASCII_SYMBOL.findall(text))
    digits = len(_DIGIT.findall(text))
    plain = len(text) - non_ascii - symbols - digits
    return (blob + numbers * DIGIT_TOKENS + plain / rc.chars_per_token + symbols * SYMBOL_TOKENS + non_ascii * NON_ASCII_TOKENS
            + digits * DIGIT_TOKENS)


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
    """Prompt tokens that a gateway reports apart from prompt_tokens, to add to it.

    The cached figures (prompt_tokens_details.cached_tokens, cache_read_input_tokens, Ollama's
    prompt_eval_cached_count) can be the same number under two names, so the largest counts, not their sum.
    It is added only when larger than prompt_tokens: in the OpenAI shape the cached tokens are already
    inside prompt_tokens, and adding them again would hide a cut from the low-count rule and could trip the
    window rules. The same holds for cache_creation_input_tokens: an Anthropic-style usage keeps it apart from
    the prompt count, but a gateway may fold it in; it is added only if it alone is larger than prompt_tokens
    (proof that it is not inside). Both cases are then folded into one figure, the largest. A smaller figure
    is ignored: that errs towards a false alarm, which costs one job, never towards hiding a cut."""
    pt = _int(usage.get("prompt_tokens"))
    details = usage.get("prompt_tokens_details")
    found = [_int(details.get("cached_tokens")) if isinstance(details, dict) else 0,
             _int(usage.get("cache_read_input_tokens")), _int(usage.get("prompt_eval_cached_count")),
             _int(usage.get("cache_creation_input_tokens"))]
    big = max(found)
    return big if big > pt else 0


def cut_reason(*, prompt_tokens: int | None, completion_tokens: int | None, cached_tokens: int,
               context_tokens: int | None, floor_tokens: float, out_tokens: float,
               finish_reason: str | None = None) -> str | None:
    """Why this reply must be treated as coming from a cut prompt, or None.

    Without a usage block there is nothing to compare: None (unprotected). Rules:
    1. fewer prompt tokens reported than the text can possibly hold (`floor_tokens`);
    2. prompt plus completion reached the context window (the start may have been shifted out while
       writing, or the prompt was cut to leave room);
    3. the prompt as counted leaves less room than the answer is expected to need (a server cuts a
       prompt down to just under the window, so this also catches a small cut).

    A reply that ended with finish_reason "length" ran out of room while writing (often while thinking), which
    would trip rules 2 and 3 for an intact prompt. Only rule 1 is certain then; the caller reports the "length"
    ending as what it is (a cut prompt that ends this way still fails rule 1 or, with a count that looks plausible, is
    not distinguishable from a long answer)."""
    if prompt_tokens is None:
        return None
    seen = prompt_tokens + cached_tokens
    if seen < floor_tokens:
        return (f"the server counted {seen} prompt tokens but the text sent holds at least "
                f"{floor_tokens:.0f}: part of the prompt was dropped")
    if finish_reason == "length":
        return None
    if context_tokens:
        if completion_tokens is not None and seen + completion_tokens >= context_tokens:
            return (f"prompt ({seen}) plus completion ({completion_tokens}) tokens reached the context "
                    f"window of {context_tokens}: the prompt may have been cut")
        if seen + out_tokens > context_tokens:
            return (f"the server counted {seen} prompt tokens, which leaves no room for the expected "
                    f"answer in a context window of {context_tokens}: the prompt may have been cut")
    return None
