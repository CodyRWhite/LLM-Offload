"""Deterministic validation of a draft (PLAN section 5, step 2). No LLM involved.

The only things ever executed: `bash -n` (syntax check), py_compile (in-process) and
`<allowlisted command> --help` with a short timeout.
"""
from __future__ import annotations

import difflib
import json
import os
import posixpath
import py_compile
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

import yaml

from .config import PipelineCfg
from .paths import PathError, canonical_path

SHELL_LANGS = {"sh", "bash", "shell", "zsh", "console", "shell-session", "shellsession"}
MD_EXTS = {".md", ".markdown", ".mdx"}
KNOWN_EXTS = {"md", "py", "sh", "yaml", "yml", "json", "toml", "txt", "cfg", "ini", "conf", "env",
              "service", "rst", "js", "ts", "go", "rs", "c", "h", "cpp"}
SHELL_BUILTINS = {
    "cd", "export", "if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case",
    "esac", "echo", "printf", "source", ".", "set", "unset", "alias", "read", "exit", "return", "eval",
    "exec", "test", "[", "[[", "{", "}", "(", ")", "function", "local", "declare", "export", "trap",
    "wait", "shift", "true", "false", ":", "time", "!", "in", "select", "umask", "ulimit", "type",
    "command", "builtin", "hash", "pwd", "history", "jobs", "fg", "bg", "kill", "let", "getopts",
}


@dataclass
class Warn:
    file: str
    line: int | None     # 1-based line in the new file, if known
    message: str


@dataclass
class ValidationResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[Warn] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)   # normalized path -> content


# ---------------------------------------------------------------- markdown helpers
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def scan_fences(lines: list[str]) -> tuple[list[bool], list[str | None], bool]:
    """Per line: inside a fence (markers included), the fence's language, and whether a fence is left open."""
    in_fence = [False] * len(lines)
    langs: list[str | None] = [None] * len(lines)
    open_ch, open_len, open_start, lang = None, 0, 0, ""
    for i, line in enumerate(lines):
        m = _FENCE.match(line)
        if open_ch is None:
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                open_ch, open_len, open_start = m.group(1)[0], len(m.group(1)), i
                info = m.group(2).strip()
                lang = info.split()[0].lower().strip("{}.") if info else ""
                in_fence[i], langs[i] = True, lang
        else:
            in_fence[i], langs[i] = True, lang
            if m and m.group(1)[0] == open_ch and len(m.group(1)) >= open_len and not m.group(2).strip():
                open_ch = None
    return in_fence, langs, open_ch is not None


def changed_lines(old: str | None, new: str) -> set[int]:
    """1-based new-file line numbers that were added or modified."""
    n = new.splitlines()
    if old is None:
        return set(range(1, len(n) + 1))
    sm = difflib.SequenceMatcher(None, old.splitlines(), n, autojunk=False)
    out: set[int] = set()
    for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
        if tag in ("replace", "insert"):
            out.update(range(j1 + 1, j2 + 1))
    return out


# ---------------------------------------------------------------- hard checks
def _check_syntax(path: str, text: str, cfg: PipelineCfg) -> str | None:
    ext = posixpath.splitext(path)[1].lower()
    if ext == ".py":
        with tempfile.TemporaryDirectory() as td:
            f = os.path.join(td, "m.py")
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(text)
            try:
                py_compile.compile(f, cfile=os.path.join(td, "m.pyc"), doraise=True)
            except py_compile.PyCompileError as e:
                return f"{path}: python syntax error: {str(e.msg).strip().splitlines()[-1] if e.msg else e}"
    elif ext == ".sh":
        bash = shutil.which("bash")
        if bash:
            with tempfile.TemporaryDirectory() as td:
                f = os.path.join(td, "s.sh")
                with open(f, "w", encoding="utf-8") as fh:
                    fh.write(text)
                try:
                    r = subprocess.run([bash, "-n", f], capture_output=True, text=True,
                                       encoding="utf-8", errors="replace",
                                       timeout=cfg.help_timeout_s, stdin=subprocess.DEVNULL)
                except subprocess.TimeoutExpired:
                    return f"{path}: bash -n timed out"
                if r.returncode != 0:
                    return f"{path}: shell syntax error: {r.stderr.strip().splitlines()[0] if r.stderr.strip() else 'bash -n failed'}"
    elif ext == ".json":
        try:
            json.loads(text)
        except ValueError as e:
            return f"{path}: invalid JSON: {e}"
    elif ext in (".yaml", ".yml"):
        try:
            list(yaml.safe_load_all(text))
        except yaml.YAMLError as e:
            return f"{path}: invalid YAML: {str(e).splitlines()[0]}"
    return None


# ---------------------------------------------------------------- warnings (markdown)
_LINK = re.compile(r"\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_TICK = re.compile(r"`([^`\n]+)`")
_BAD_PATH_CHARS = re.compile(r"[<>{}*$|;&()=?!\"'\\,@#:\[\]^%+ ]")


def _exists(root: Path, base_dir: str, rel: str, new_files: set[str]) -> bool:
    cands = [posixpath.normpath(posixpath.join(base_dir, rel)), posixpath.normpath(rel)]
    for c in cands:
        if c in new_files or (root / c).exists():
            return True
    return False


def _split_segments(line: str) -> list[str]:
    return [s for s in re.split(r"\|\||&&|\||;", line) if s.strip()]


class _HelpCache:
    def __init__(self, cfg: PipelineCfg) -> None:
        self.cfg = cfg
        self.cache: dict[str, str | None] = {}

    def get(self, cmd: str) -> str | None:
        if cmd in self.cache:
            return self.cache[cmd]
        out = None
        if cmd in self.cfg.allowlisted_commands:
            exe = shutil.which(cmd)
            if exe:
                try:
                    r = subprocess.run([exe, "--help"], capture_output=True, text=True,
                                       encoding="utf-8", errors="replace",
                                       timeout=self.cfg.help_timeout_s, stdin=subprocess.DEVNULL)
                    out = (r.stdout or "") + (r.stderr or "")
                except (subprocess.TimeoutExpired, OSError):
                    out = None
        self.cache[cmd] = out
        return out


def _shell_checks(path: str, i: int, line: str, in_console: bool, root: Path, base_dir: str,
                  new_files: set[str], helps: _HelpCache, out: list[Warn]) -> None:
    s = line.strip()
    if in_console:
        if not s.startswith("$ "):
            return
        s = s[2:]
    elif s.startswith("$ "):
        s = s[2:]
    if not s or s.startswith("#") or s.startswith("\\"):
        return
    for seg in _split_segments(s):
        try:
            words = shlex.split(seg, comments=True)
        except ValueError:
            words = seg.split()
        while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
            words = words[1:]
        if words and words[0] in ("sudo", "doas", "time", "nohup", "env") and len(words) > 1:
            words = words[1:]
            while words and words[0].startswith("-") and len(words) > 1:
                words = words[1:]
        if not words:
            continue
        cmd = words[0]
        if cmd in SHELL_BUILTINS or cmd[0] in "$(`'\"<>-!\\" or cmd.startswith(("{", "[")):
            continue
        if cmd.startswith(("/", "~")):
            found = True   # absolute paths are not verifiable from the repo
        elif "/" in cmd:
            found = _exists(root, base_dir, cmd, new_files)
        else:
            found = shutil.which(cmd) is not None or _exists(root, base_dir, cmd, new_files)
        if not found:
            out.append(Warn(path, i, f"command `{cmd}` not found in repo or on PATH"))
            continue
        help_text = helps.get(os.path.basename(cmd))
        if help_text:
            for w in words[1:]:
                if w.startswith("--") and len(w) > 2:
                    flag = w.split("=", 1)[0]
                elif re.fullmatch(r"-[A-Za-z0-9]", w):
                    flag = w
                else:
                    continue
                if not re.search(re.escape(flag) + r"(?![A-Za-z0-9-])", help_text):
                    out.append(Warn(path, i, f"flag `{flag}` not in `{os.path.basename(cmd)} --help`"))


def _markdown_warnings(path: str, text: str, old: str | None, root: Path, new_files: set[str],
                       helps: _HelpCache) -> list[Warn]:
    lines = text.splitlines()
    in_fence, langs, _ = scan_fences(lines)
    changed = changed_lines(old, text)
    base_dir = posixpath.dirname(path)
    out: list[Warn] = []
    for idx, line in enumerate(lines):
        ln = idx + 1
        if ln not in changed:
            continue
        if in_fence[idx]:
            lang = langs[idx] or ""
            if lang in SHELL_LANGS and not _FENCE.match(line):
                _shell_checks(path, ln, line, lang in ("console", "shell-session", "shellsession"),
                              root, base_dir, new_files, helps, out)
            continue
        for m in _LINK.finditer(line):
            tgt = m.group(1)
            if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", tgt) or tgt.startswith("#"):
                continue
            tgt = unquote(re.split(r"[#?]", tgt, maxsplit=1)[0])
            if not tgt:
                continue
            cand = tgt.lstrip("/") if tgt.startswith("/") else posixpath.join(base_dir, tgt)
            cand = posixpath.normpath(cand)
            if cand not in new_files and not (root / cand).exists():
                out.append(Warn(path, ln, f"relative link target missing: {tgt}"))
        for m in _TICK.finditer(line):
            p = m.group(1).strip()
            if (not p or _BAD_PATH_CHARS.search(p) or p.startswith(("/", "~", "-", "."))
                    and not p.startswith(("./", "../"))):
                continue
            last = p.rstrip("/").rsplit("/", 1)[-1]
            ext = last.rsplit(".", 1)[-1].lower() if "." in last else ""
            has_ext = bool(ext) and ext.isalnum() and len(ext) <= 6 and last != ext
            if "/" in p:
                first = p.split("/", 1)[0]
                if not (has_ext or p.endswith("/") or (root / first).is_dir()):
                    continue
            elif not (has_ext and ext in KNOWN_EXTS):
                continue
            if not _exists(root, base_dir, p.rstrip("/"), new_files):
                out.append(Warn(path, ln, f"backticked path not found in repo: {p}"))
    return out


# ---------------------------------------------------------------- entry point
def validate(*, files: dict[str, str], originals: dict[str, str | None], allowed: list[str],
             task: str, cfg: PipelineCfg, repo_root: Path) -> ValidationResult:
    res = ValidationResult()
    allowed_n = {canonical_path(a) for a in allowed}
    norm_files: dict[str, str] = {}
    for raw, text in files.items():
        try:
            p = canonical_path(raw)
        except PathError as e:
            res.errors.append(f"file outside allowed paths: {e.reason}")
            continue
        if p in norm_files:
            res.errors.append(f"duplicate output for {p}")
        elif p not in allowed_n:
            res.errors.append(f"file outside allowed paths: {raw}")
        else:
            norm_files[p] = text
    res.files = norm_files
    new_files = {p for p, o in originals.items() if o is None} | set(norm_files)
    helps = _HelpCache(cfg)
    for p, text in norm_files.items():
        old = originals.get(p)
        ext = posixpath.splitext(p)[1].lower()
        if ext in MD_EXTS:
            _, _, unclosed = scan_fences(text.splitlines())
            if unclosed:
                res.errors.append(f"{p}: unbalanced code fence (a ``` block is never closed)")
        err = _check_syntax(p, text, cfg)
        if err:
            res.errors.append(err)
        if task == "docs" and old and len(old) > 0:
            shrink = (len(old) - len(text)) / len(old)
            if shrink > cfg.shrink_threshold:
                res.errors.append(f"{p}: file shrank by {shrink:.0%} (limit {cfg.shrink_threshold:.0%}); "
                                  "do not delete content that was not asked to be removed")
        if ext in MD_EXTS:
            res.warnings.extend(_markdown_warnings(p, text, old, repo_root, new_files, helps))
    return res
