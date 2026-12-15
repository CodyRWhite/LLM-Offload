"""Unified diffs, hunk splitting and flagging (PLAN section 5, step 5)."""
from __future__ import annotations

import difflib
import posixpath
import re
from dataclasses import dataclass, field

from .config import PipelineCfg
from .validate import MD_EXTS, SHELL_LANGS, Warn, scan_fences

CONFIG_LANGS = {"yaml", "yml", "json", "toml", "ini", "conf", "cfg", "env", "xml", "systemd",
                "properties", "dockerfile", "nginx", "hcl", "service", "jsonc"}
CONFIG_EXTS = {".yaml", ".yml", ".json", ".toml", ".ini", ".conf", ".cfg", ".env", ".service"}
_SHELL_LINE = re.compile(r"^\s*(\$ |sudo\s|#!/)")
NO_EOL = "\\ No newline at end of file"


@dataclass
class Hunk:
    header: str
    old_start: int
    old_len: int
    new_start: int
    new_len: int
    lines: list[str] = field(default_factory=list)          # raw diff lines incl. prefix
    plus: list[tuple[int, str]] = field(default_factory=list)   # (new line no, text)
    minus: list[tuple[int, str]] = field(default_factory=list)  # (old line no, text)

    def text(self) -> str:
        return "\n".join(self.lines)


def _rng(start: int, stop: int) -> str:
    """difflib/git style range: 'start,len', start alone when len == 1."""
    length = stop - start
    begin = start + 1
    if length == 1:
        return str(begin)
    if not length:
        begin -= 1
    return f"{begin},{length}"


def build_hunks(old: str | None, new: str, context: int = 3) -> list[Hunk]:
    """Unified-diff hunks. SequenceMatcher with autojunk disabled (the default heuristic
    degrades diffs of files with many repeated lines)."""
    a = (old or "").splitlines(keepends=True)
    b = new.splitlines(keepends=True)
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    hunks: list[Hunk] = []
    for group in sm.get_grouped_opcodes(context):
        i1, i2, j1, j2 = group[0][1], group[-1][2], group[0][3], group[-1][4]
        h = Hunk(f"@@ -{_rng(i1, i2)} +{_rng(j1, j2)} @@",
                 i1 + 1 if i2 > i1 else i1, i2 - i1, j1 + 1 if j2 > j1 else j1, j2 - j1)

        def emit(prefix: str, line: str) -> None:
            eol = line.endswith("\n")
            h.lines.append(prefix + (line[:-1] if eol else line))
            if not eol:
                h.lines.append(NO_EOL)

        for tag, x1, x2, y1, y2 in group:
            if tag == "equal":
                for line in a[x1:x2]:
                    emit(" ", line)
                continue
            if tag in ("replace", "delete"):
                for k in range(x1, x2):
                    h.minus.append((k + 1, a[k].rstrip("\n")))
                    emit("-", a[k])
            if tag in ("replace", "insert"):
                for k in range(y1, y2):
                    h.plus.append((k + 1, b[k].rstrip("\n")))
                    emit("+", b[k])
        hunks.append(h)
    return hunks


def file_patch(path: str, old: str | None, new: str) -> str:
    hunks = build_hunks(old, new)
    if not hunks:
        return ""
    head = [f"diff --git a/{path} b/{path}"]
    if old is None:
        head += ["new file mode 100644", "--- /dev/null"]
    else:
        head += [f"--- a/{path}"]
    head += [f"+++ b/{path}"]
    body = "\n".join(h.header + "\n" + h.text() for h in hunks)
    return "\n".join(head) + "\n" + body + "\n"


def count_changes(hunks: list[Hunk]) -> tuple[int, int]:
    return sum(len(h.plus) for h in hunks), sum(len(h.minus) for h in hunks)


def _line_kind(lang: str | None) -> str:
    if lang in SHELL_LANGS:
        return "shell commands in code block"
    if lang in CONFIG_LANGS:
        return "config block"
    return "code fence"


def rule_reasons(path: str, old: str | None, new: str, hunk: Hunk, cfg: PipelineCfg,
                 patterns: list[re.Pattern[str]] | None = None) -> list[str]:
    reasons: list[str] = []
    ext = posixpath.splitext(path)[1].lower()
    if ext in MD_EXTS:
        nf, nl, _ = scan_fences(new.splitlines())
        of, ol, _ = scan_fences((old or "").splitlines())
        for no, _t in hunk.plus:
            if nf[no - 1]:
                reasons.append(_line_kind(nl[no - 1]))
        for no, _t in hunk.minus:
            if of[no - 1]:
                reasons.append(_line_kind(ol[no - 1]))
    if ext in CONFIG_EXTS:
        reasons.append("config file change")
    changed = [t for _, t in hunk.plus] + [t for _, t in hunk.minus]
    if any(_SHELL_LINE.match(t) for t in changed):
        reasons.append("shell command")
    pats = patterns if patterns is not None else compile_patterns(cfg)
    hits: list[str] = []
    for t in changed:
        for p in pats:
            m = p.search(t)
            if m and m.group(0).strip().lower() not in hits:
                hits.append(m.group(0).strip().lower())
    if hits:
        reasons.append("flag pattern: " + ", ".join(hits[:6]))
    return list(dict.fromkeys(reasons))


def compile_patterns(cfg: PipelineCfg) -> list[re.Pattern[str]]:
    return [re.compile(p, re.IGNORECASE) for p in cfg.flag_patterns]


def compute_flags(changes: dict[str, tuple[str | None, str]], warnings: list[Warn],
                  issues: list[dict], cfg: PipelineCfg,
                  extra: list[tuple[str, str]] | None = None) -> list[dict]:
    """changes: path -> (old, new) for files with a diff. Returns [{file, hunk, reason}].

    Validator warnings and critic issues attach to the hunk that contains them
    (fallback: first hunk of the file). `extra` is [(file, reason)] pinned to the first hunk.
    """
    hunks_by_file = {p: build_hunks(o, n) for p, (o, n) in changes.items()}
    hunks_by_file = {p: h for p, h in hunks_by_file.items() if h}
    pats = compile_patterns(cfg)
    flags: list[dict] = []
    seen: set[tuple[str, str, str]] = set()

    def add(file: str, hunk: str, reason: str) -> None:
        k = (file, hunk, reason)
        if k not in seen:
            seen.add(k)
            flags.append({"file": file, "hunk": hunk, "reason": reason})

    for path, hs in hunks_by_file.items():
        old, new = changes[path]
        for h in hs:
            rs = rule_reasons(path, old, new, h, cfg, pats)
            if rs:
                add(path, h.header, "; ".join(rs))

    for w in warnings:
        hs = hunks_by_file.get(w.file)
        if not hs:
            continue
        target = hs[0]
        if w.line is not None:
            for h in hs:
                if h.new_len and h.new_start <= w.line < h.new_start + h.new_len:
                    target = h
                    break
        add(w.file, target.header, f"validator: {w.message}")

    for it in issues:
        f = it.get("file", "")
        hs = hunks_by_file.get(posixpath.normpath(f)) if f else None
        if not hs:
            f, hs = next(iter(hunks_by_file.items()), ("", []))
        if not hs:
            continue
        f = f if f in hunks_by_file else next(iter(hunks_by_file))
        quote = (it.get("quote") or "").strip()
        target = hs[0]
        if quote:
            for h in hs:
                if any(quote in line for line in h.lines):
                    target = h
                    break
        add(f, target.header, f"critic[{it.get('severity', 'medium')}]: {it.get('issue', '')}"[:300])

    for f, reason in extra or []:
        hs = hunks_by_file.get(f) or next(iter(hunks_by_file.values()), [])
        if hs:
            ff = f if f in hunks_by_file else next(iter(hunks_by_file))
            add(ff, hs[0].header, reason)
    return flags
