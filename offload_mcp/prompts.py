"""Prompt construction for the draft and critic passes."""
from __future__ import annotations

import json

FILE_OPEN = "<<<FILE {path}>>>"
FILE_END = "<<<END>>>"

DRAFT_SYSTEM = """You are a careful technical editor working in a repository. You receive a brief, \
read-only context files (the source of truth) and target files you may change.

Rules:
1. Only output files from the ALLOWED FILES list. Never output any other path.
2. Output each changed file IN FULL (never a diff, never a fragment) between the markers, exactly:
<<<FILE path/relative/to/repo>>>
...complete new file content...
<<<END>>>
3. Output only files that you changed. Keep everything you were not asked to change byte-for-byte identical: \
line breaks, special spaces and the end of the file too. The lines "=== TARGET FILE: ... ===" and \
"=== END TARGET FILE ===" only frame the files here and are never part of one.
4. Do not write any prose outside the markers, except exactly one line starting with "SUMMARY:" \
(one short sentence describing what you changed).
5. Do not invent facts, commands, flags, paths, numbers or hardware settings. If the context files \
do not support a statement, leave it out. Do not wrap the response in code fences.
6. Never delete large parts of a document unless the brief explicitly asks for it."""

CRITIC_SYSTEM = """You are a strict reviewer. You receive a brief, read-only context files (the \
source of truth) and a unified diff of proposed changes. Find statements in the ADDED lines that are \
wrong, unsupported by the context files, contradict the brief, or break structure (links, commands, \
flags, code blocks).

Return ONLY a JSON array, no prose, no code fences. Each element:
{"file": "<path>", "quote": "<short exact quote from an added line>", "issue": "<what is wrong>", \
"severity": "high|medium|low"}
Use "high" only for clear factual errors or contradictions with the context files. \
If you find no problems return [].""".strip()


def _ctx_block(label: str, path: str, text: str, note: str = "") -> str:
    return f"=== {label}: {path}{note} ===\n{text}\n=== END {label} ==="


def build_draft_messages(*, task: str, brief: str, allowed_paths: list[str],
                         context: dict[str, str], targets: dict[str, str | None],
                         errors: list[str] | None = None) -> list[dict[str, str]]:
    parts = [
        f"TASK TYPE: {task}",
        "ALLOWED FILES (you may output only these):\n" + "\n".join(f"- {p}" for p in allowed_paths),
        "BRIEF:\n" + brief.strip(),
    ]
    for p, t in context.items():
        parts.append(_ctx_block("CONTEXT FILE (read-only)", p, t))
    for p, t in targets.items():
        if t is None:
            parts.append(f"=== TARGET FILE: {p} (does not exist yet; create it if the brief requires) ===")
        else:
            parts.append(_ctx_block("TARGET FILE", p, t))
    if errors:
        parts.append(
            "YOUR PREVIOUS ATTEMPT WAS REJECTED. Fix all of these problems, then output the full "
            "files again:\n" + "\n".join(f"- {e}" for e in errors)
        )
    return [{"role": "system", "content": DRAFT_SYSTEM}, {"role": "user", "content": "\n\n".join(parts)}]


def build_critic_messages(*, brief: str, context: dict[str, str], diffs: dict[str, str]) -> list[dict[str, str]]:
    parts = ["BRIEF:\n" + brief.strip()]
    for p, t in context.items():
        parts.append(_ctx_block("CONTEXT FILE (read-only)", p, t))
    for p, d in diffs.items():
        parts.append(_ctx_block("DIFF", p, d))
    parts.append("Return the JSON array now.")
    return [{"role": "system", "content": CRITIC_SYSTEM}, {"role": "user", "content": "\n\n".join(parts)}]


def issues_to_errors(issues: list[dict]) -> list[str]:
    return [
        f"[{i.get('file')}] {i.get('issue')} (quote: {json.dumps(i.get('quote', ''))[:200]})"
        for i in issues
    ]
