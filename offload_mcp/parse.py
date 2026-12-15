"""Parse model output: FILE blocks, SUMMARY line, critic JSON."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_BLOCK = re.compile(r"^[ \t]*<<<FILE[ \t]+(.+?)[ \t]*>>>[ \t]*\r?\n(.*?)(?:\r?\n)?[ \t]*<<<END>>>[ \t]*$",
                    re.DOTALL | re.MULTILINE)
_OPEN = re.compile(r"^[ \t]*<<<FILE\b", re.MULTILINE)
_SUMMARY = re.compile(r"^[ \t]*SUMMARY:[ \t]*(.*?)[ \t]*$", re.MULTILINE)


@dataclass
class Draft:
    files: dict[str, str] = field(default_factory=dict)
    summary: str = ""
    errors: list[str] = field(default_factory=list)


def strip_think(text: str) -> str:
    return _THINK.sub("", text)


def parse_draft(text: str) -> Draft:
    """Tolerates surrounding whitespace and ``` wrappers: blocks are located by their markers,
    so anything outside them (including a wrapping fence) is ignored."""
    text = strip_think(text).replace("\r\n", "\n")
    d = Draft()
    matches = list(_BLOCK.finditer(text))
    for m in matches:
        path = m.group(1).strip().strip("`")
        if path in d.files:
            d.errors.append(f"duplicate FILE block for {path}")
            continue
        d.files[path] = m.group(2) + "\n"
    n_open = len(_OPEN.findall(text))
    if not matches:
        d.errors.append("no <<<FILE path>>> ... <<<END>>> blocks found in output")
    elif n_open != len(matches):
        d.errors.append("unterminated or malformed FILE block (missing <<<END>>>)")
    outside = _BLOCK.sub("", text)
    sm = _SUMMARY.search(outside)
    if sm:
        d.summary = sm.group(1).strip()
    return d


def parse_issues(text: str) -> list[dict] | None:
    """Parse the critic's JSON array. Returns None if it cannot be parsed."""
    t = strip_think(text).strip()
    t = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", t).strip()
    start, end = t.find("["), t.rfind("]")
    if start < 0 or end < start:
        return None
    try:
        data = json.loads(t[start:end + 1])
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    out = []
    for it in data:
        if not isinstance(it, dict):
            continue
        sev = str(it.get("severity", "medium")).lower()
        if sev not in ("high", "medium", "low"):
            sev = "medium"
        out.append({"file": str(it.get("file", "")), "quote": str(it.get("quote", "")),
                    "issue": str(it.get("issue", "")), "severity": sev})
    return out
