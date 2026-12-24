"""Git preconditions, path safety and applying results. Never commits, never pushes."""
from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import DENY_EXEMPT_SUFFIXES
from .flags import build_hunks, count_changes
from .paths import PathError, canonical_path

JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
PATCH_DIR = ".offload/patches"


class GitOpsError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    # Decode as UTF-8 whatever the locale (a Windows code page would garble or reject file names),
    # and ask git not to octal-escape non-ASCII names. File names are literal, not patterns: 'a[1].md'
    # as a pattern would match 'a1.md' and miss the file's own changes.
    r = subprocess.run(["git", "--literal-pathspecs", "-C", str(root), "-c", "core.quotepath=false", *args],
                       capture_output=True,
                       text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=30)
    if check and r.returncode != 0:
        raise GitOpsError(f"git {' '.join(args[:2])} failed: {r.stderr.strip()[:200]}")
    return r


def resolve_repo(repo: str) -> Path:
    p = Path(repo).expanduser()
    if not p.is_dir():
        raise GitOpsError(f"repo is not a directory: {repo}")
    root = p.resolve()
    r = _git(root, "rev-parse", "--show-toplevel", check=False)
    if r.returncode != 0:
        raise GitOpsError(f"not a git repository: {repo}")
    top = Path(r.stdout.strip()).resolve()
    if root != top and top not in root.parents:
        raise GitOpsError("repo path is outside its git work tree")
    return root


def validate_job_id(job_id: str) -> None:
    if not JOB_ID_RE.match(job_id):
        raise GitOpsError("invalid job_id (use letters, digits, '.', '_', '-')")


def current_branch(root: Path) -> str:
    r = _git(root, "rev-parse", "--abbrev-ref", "HEAD", check=False)
    if r.returncode != 0:
        raise GitOpsError("cannot determine current branch (no commits yet?)")
    return r.stdout.strip()


def _in_git_dir(rel: str) -> bool:
    """True if any part of `rel` is a .git, also spelled the way Windows or macOS would accept it."""
    return any(part.casefold().rstrip(". ") in (".git", "git~1") for part in rel.split("/"))


def safe_path(root: Path, rel: str, allowed: set[str] | list[str] | None = None) -> Path:
    """Resolve `rel` inside `root`. Rejects odd spellings, absolute paths, '..' escapes, symlink
    escapes, .git internals, and (when `allowed` is given) anything not listed."""
    try:
        norm = canonical_path(rel)
    except PathError as e:
        raise GitOpsError(e.reason) from None
    if _in_git_dir(norm):
        raise GitOpsError(f"path inside .git not allowed: {rel}")
    if allowed is not None and norm not in {canonical_path(a) for a in allowed}:
        raise GitOpsError(f"path not in allowed paths: {rel}")
    full = (root / norm).resolve()   # follows symlinks for every existing component
    if full != root and root not in full.parents:
        raise GitOpsError(f"path escapes repo (symlink?): {rel}")
    return full


def _deny_match(rel: str, patterns: list[str]) -> str | None:
    """First pattern that matches `rel` (a normalized relative posix path), else None."""
    parts = [x for x in rel.casefold().split("/") if x and x != "."]
    if not parts or parts[-1].endswith(DENY_EXEMPT_SUFFIXES):
        return None
    prefixes = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
    for pat in patterns:
        pl = pat.casefold().strip().strip("/")
        if not pl:
            continue
        if "/" in pl:
            if any(fnmatch.fnmatchcase(pre, pl) for pre in prefixes):
                return pat
        elif any(fnmatch.fnmatchcase(part, pl) for part in parts):
            return pat
    return None


def check_denied(root: Path, rels: list[str], patterns: list[str]) -> None:
    """Refuse sensitive files. Each path is checked as written (after '..' folding) and again after
    following symlinks, so an innocent-looking link to `.env` is caught. Reports every offender."""
    hits: list[str] = []
    for rel in rels:
        try:
            norm = canonical_path(rel)
        except PathError as e:
            raise GitOpsError(e.reason) from None
        hit = _deny_match(norm, patterns)
        via = ""
        if hit is None:
            try:
                real = safe_path(root, rel).relative_to(root).as_posix()
            except (GitOpsError, ValueError):
                continue   # path problems are reported by the normal checks
            hit = _deny_match(real, patterns)
            if hit is not None:
                via = f" via symlink to {real}"
        if hit is not None:
            hits.append(f"{rel} (matches '{hit}'{via})")
    if hits:
        raise GitOpsError(
            "refused by the sensitive-path deny-list, never read or sent to a model: " + "; ".join(hits)
            + ". Remove them from paths/context_paths, or use a cloud subagent.")


@dataclass(frozen=True)
class TextFormat:
    """How a file was stored, so an edit can put it back the same way."""

    bom: bool = False
    eol: str = "\n"            # "\n" or "\r\n" (the more common one; ties go to "\n")
    final_newline: bool = True


def decode_text(data: bytes, rel: str) -> tuple[str, TextFormat]:
    """UTF-8 bytes -> (text with LF line ends and no BOM, the format to restore on write)."""
    if b"\x00" in data:
        raise GitOpsError(f"binary file refused: {rel}")
    bom = data.startswith(b"\xef\xbb\xbf")
    try:
        text = data[3:].decode("utf-8") if bom else data.decode("utf-8")
    except UnicodeDecodeError:
        raise GitOpsError(f"file is not valid UTF-8: {rel}") from None
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    eol = "\r\n" if crlf > lf else "\n"
    text = text.replace("\r\n", "\n")
    final = text.endswith("\n") or not text
    return text, TextFormat(bom, eol, final)


def conform_final_newline(text: str, fmt: TextFormat) -> str:
    """Make the end of `text` match the original file (drafts always end with a newline)."""
    if fmt.final_newline:
        return text if text.endswith("\n") or not text else text + "\n"
    return text[:-1] if text.endswith("\n") else text


def render_text(text: str, fmt: TextFormat) -> str:
    """LF text -> the str that is stored on disk (BOM as U+FEFF, original line ends)."""
    out = text if fmt.eol == "\n" else text.replace("\n", fmt.eol)
    return "\ufeff" + out if fmt.bom else out


def encode_text(text: str, fmt: TextFormat) -> bytes:
    return render_text(text, fmt).encode("utf-8")


def read_file(root: Path, rel: str, max_bytes: int) -> tuple[str, TextFormat] | None:
    """(LF-normalized text, format) of a repo file, or None if it does not exist."""
    p = safe_path(root, rel)
    if not p.exists():
        return None
    if not p.is_file():
        raise GitOpsError(f"not a regular file: {rel}")
    size = p.stat().st_size
    if size > max_bytes:
        raise GitOpsError(f"file too large: {rel} ({size} bytes > {max_bytes})")
    return decode_text(p.read_bytes(), rel)


def read_text(root: Path, rel: str, max_bytes: int) -> str | None:
    """LF-normalized UTF-8 text of a repo file, or None if it does not exist."""
    r = read_file(root, rel, max_bytes)
    return None if r is None else r[0]


def check_preconditions(root: Path, paths: list[str], protected: list[str]) -> str:
    """Branch is not protected and target paths have no uncommitted changes. Returns the branch."""
    branch = current_branch(root)
    if branch == "HEAD":
        raise GitOpsError("detached HEAD: check out a feature branch first")
    if any(fnmatch.fnmatchcase(branch, pat) for pat in protected):
        raise GitOpsError(f"refusing to run on protected branch '{branch}'")
    for rel in paths:
        safe_path(root, rel)
    r = _git(root, "status", "--porcelain", "--untracked-files=all", "--", *paths)
    if r.stdout.strip():
        dirty = [ln[3:] for ln in r.stdout.splitlines()][:5]
        raise GitOpsError("target paths have uncommitted changes: " + ", ".join(dirty))
    return branch


def _ensure_excluded(root: Path) -> None:
    """Keep .offload/ out of `git status` via .git/info/exclude (local only, not a commit)."""
    r = _git(root, "rev-parse", "--git-path", "info/exclude", check=False)
    if r.returncode != 0:
        return
    p = Path(r.stdout.strip())
    p = p if p.is_absolute() else root / p
    try:
        existing = p.read_text(encoding="utf-8") if p.exists() else ""
        if ".offload/" not in existing.splitlines():
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as fh:
                fh.write(("" if existing.endswith("\n") or not existing else "\n") + ".offload/\n")
    except OSError:
        pass


def apply_write(root: Path, files: dict[str, str], allowed: list[str],
                formats: dict[str, TextFormat] | None = None) -> None:
    """Write LF `files` to the tree, restoring each existing file's line ends, BOM and final newline."""
    for rel, text in files.items():
        full = safe_path(root, rel, allowed)
        full.parent.mkdir(parents=True, exist_ok=True)
        full = safe_path(root, rel, allowed)   # re-check after mkdir
        full.write_bytes(encode_text(text, (formats or {}).get(rel, TextFormat())))


def write_patch(root: Path, job_id: str, patch_text: str) -> str:
    validate_job_id(job_id)
    d = safe_path(root, PATCH_DIR)
    d.mkdir(parents=True, exist_ok=True)
    _ensure_excluded(root)
    out = safe_path(root, f"{PATCH_DIR}/{job_id}.patch")
    out.write_bytes(patch_text.encode("utf-8"))   # bytes: no platform newline translation
    return f"{PATCH_DIR}/{job_id}.patch"


def _stat_line(path: str, add: int, dele: int) -> str:
    return f" {path} | {add + dele} {'+' * min(add, 30)}{'-' * min(dele, 30)}"


def diffstat(root: Path, changes: dict[str, tuple[str | None, str]], mode: str) -> str:
    """Compact diffstat. write mode: `git diff --stat` for tracked files; new files and
    patch mode are computed from the diff."""
    counts = {p: count_changes(build_hunks(o, n)) for p, (o, n) in changes.items()}
    lines: dict[str, str] = {}
    if mode == "write":
        tracked = [p for p, (o, _n) in changes.items() if o is not None]
        if tracked:
            r = _git(root, "diff", "--stat=72", "--", *tracked, check=False)
            if r.returncode == 0:
                body = [ln for ln in r.stdout.splitlines() if "|" in ln]
                for p, ln in zip(tracked, body):
                    lines[p] = ln.rstrip()
    out = [lines.get(p) or _stat_line(p, *counts[p]) + ("  (new)" if changes[p][0] is None else "")
           for p in changes]
    add = sum(a for a, _ in counts.values())
    dele = sum(d for _, d in counts.values())
    n = len(changes)
    out.append(f" {n} file{'s' if n != 1 else ''} changed, {add} insertion{'s' if add != 1 else ''}(+), "
               f"{dele} deletion{'s' if dele != 1 else ''}(-)")
    return "\n".join(out)
