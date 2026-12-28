"""Git preconditions, path safety and applying results. Never commits, never pushes."""
from __future__ import annotations

import fnmatch
import os
import re
import secrets
import stat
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


def _git(root: Path, *args: str, check: bool = True, literal: bool = True,
         stdin: str = "") -> subprocess.CompletedProcess[str]:
    # Decode as UTF-8 whatever the locale (a Windows code page would garble or reject file names),
    # and ask git not to octal-escape non-ASCII names. File names are literal, not patterns: '*.md'
    # would match other files, and git reads ':!a.md' as "everything but a.md".
    r = subprocess.run(["git", *(["--literal-pathspecs"] if literal else []), "-C", str(root),
                        "-c", "core.quotepath=false", *args],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", input=stdin, timeout=30)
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


def safe_path(root: Path, rel: str, allowed: set[str] | list[str] | None = None, *, write: bool = False) -> Path:
    """Resolve `rel` inside `root`. Rejects odd spellings, absolute paths, '..' escapes, symlink
    escapes, .git internals (also behind a link), and (when `allowed` is given) anything not listed.
    With `write`, no part of the path may be a link."""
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
    if _in_git_dir(full.relative_to(root).as_posix()):
        raise GitOpsError(f"path inside .git not allowed (symlink): {rel}")
    if write:
        at = root
        for part in norm.split("/"):
            at = at / part
            if at.is_symlink():
                raise GitOpsError(f"path is or goes through a symlink, which is never written to: {rel}")
    return full


def check_links(root: Path, targets: list[str], context: list[str]) -> None:
    """Targets must not be links. A context path may be one only if the file it leads to is listed
    too: otherwise the job would read a file that nobody named."""
    for rel in targets:
        safe_path(root, rel, write=True)
    listed = {*targets, *context}
    for rel in context:
        real = safe_path(root, rel).relative_to(root).as_posix()
        if real != rel and real not in listed:
            raise GitOpsError(f"context path is a symlink to a file that is not listed: {rel} -> {real}")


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
    mixed: bool = False        # both kinds of line end: they could not be put back line by line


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
    return text, TextFormat(bom, eol, final, bool(crlf and lf))


def conform_final_newline(text: str, fmt: TextFormat) -> str:
    """Make the end of `text` match the original file (drafts always end with a newline)."""
    if fmt.final_newline:
        return text if text.endswith("\n") or not text else text + "\n"
    return text[:-1] if text.endswith("\n") else text


def restore_trailing_newlines(text: str, original: str | None) -> str:
    """Put back the blank lines a draft dropped at the end of a file (models tend to drop them).

    Only when the draft ends with fewer newlines than the original did, and only that run is touched: the
    original's trailing newlines are kept, nothing else changes. A draft with more newlines is left alone."""
    if not original or not text.strip("\n"):
        return text
    want = len(original) - len(original.rstrip("\n"))
    have = len(text) - len(text.rstrip("\n"))
    return text.rstrip("\n") + "\n" * want if have < want else text


def render_text(text: str, fmt: TextFormat) -> str:
    """LF text -> the str that is stored on disk (BOM as U+FEFF, original line ends)."""
    out = text if fmt.eol == "\n" else text.replace("\n", fmt.eol)
    return "\ufeff" + out if fmt.bom else out


def encode_text(text: str, fmt: TextFormat) -> bytes:
    return render_text(text, fmt).encode("utf-8")


def read_bytes(root: Path, rel: str, max_bytes: int) -> bytes | None:
    """The bytes of a repo file, or None if it does not exist."""
    p = safe_path(root, rel)
    if not p.exists():
        return None
    if not p.is_file():
        raise GitOpsError(f"not a regular file: {rel}")
    size = p.stat().st_size
    if size > max_bytes:
        raise GitOpsError(f"file too large: {rel} ({size} bytes > {max_bytes})")
    return p.read_bytes()


def read_text(root: Path, rel: str, max_bytes: int) -> str | None:
    """LF-normalized UTF-8 text of a repo file, or None if it does not exist."""
    data = read_bytes(root, rel, max_bytes)
    return None if data is None else decode_text(data, rel)[0]


def _nested_repo(root: Path, rel: str) -> tuple[Path, str]:
    """The work tree that owns `rel` (a submodule or a nested clone has its own) and the name inside it."""
    parts = rel.split("/")
    for i in range(len(parts) - 1, 0, -1):          # the nearest enclosing work tree wins
        if (root.joinpath(*parts[:i]) / ".git").exists():
            return root.joinpath(*parts[:i]), "/".join(parts[i:])
    return root, rel


def _escape_glob(name: str) -> str:
    return re.sub(r"([\\*?\[])", r"\\\1", name)


def ignored(root: Path, rels: list[str]) -> list[str]:
    """Those of `rels` that git ignores (a tracked file never counts as ignored).

    check-ignore knows no --literal-pathspecs and reads each name as a pattern, skipping it when the
    pattern matches a tracked file ('a[1].md' next to a tracked 'a1.md'). So glob characters are
    escaped, and a leading './' keeps ':' from being read as magic. A path inside a submodule is asked
    of the submodule's own work tree: the superproject refuses it."""
    groups: dict[Path, list[str]] = {}
    for rel in rels:
        top, inner = _nested_repo(root, rel)
        groups.setdefault(top, []).append(inner)
    hits: list[str] = []
    for top, names in groups.items():
        spelled = {f"./{_escape_glob(x)}": x for x in names}
        r = _git(top, "check-ignore", "-z", "--stdin", check=False, literal=False,
                 stdin="".join(k + "\0" for k in spelled))
        if r.returncode not in (0, 1):
            raise GitOpsError(f"git check-ignore failed: {r.stderr.strip()[:200]}")
        prefix = top.relative_to(root).as_posix()
        hits += [spelled[x] if prefix == "." else f"{prefix}/{spelled[x]}" for x in r.stdout.split("\0") if x in spelled]
    return hits


def check_context_not_ignored(root: Path, context: list[str]) -> None:
    # after links: git refuses a name that goes through one
    hits = ignored(root, [safe_path(root, rel).relative_to(root).as_posix() for rel in context])
    if hits:
        raise GitOpsError("context files are git-ignored, so they may be private: " + ", ".join(hits[:5])
                          + " (pipeline.allow_ignored_context allows them)")


def check_replaceable(root: Path, paths: list[str]) -> None:
    """Targets that are written (replaced by a new file, see apply_write) must be ordinary: a file with
    no write permission is the one protection a user can put on a single file, and a file with other
    hard links would be cut off from them."""
    for rel in paths:
        full = safe_path(root, rel, write=True)
        try:
            st = full.stat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(st.st_mode):
            raise GitOpsError(f"target is not a regular file: {rel}")
        if not os.access(full, os.W_OK) or not st.st_mode & 0o222:
            raise GitOpsError(f"target is read-only, so it is not replaced (make it writable if it may be): {rel}")
        if st.st_nlink > 1:
            raise GitOpsError(f"target has {st.st_nlink - 1} other hard link(s), which a replacement would cut "
                              f"off from it: {rel}")


def check_preconditions(root: Path, paths: list[str], protected: list[str], write: bool = False) -> str:
    """Branch is not protected, and git has a copy of every target as it is now: no uncommitted
    changes, not ignored, not hidden from `git status`. With `write`, the targets can be replaced.
    Returns the branch."""
    branch = current_branch(root)
    if branch == "HEAD":
        raise GitOpsError("detached HEAD: check out a feature branch first")
    if any(fnmatch.fnmatchcase(branch, pat) for pat in protected):
        raise GitOpsError(f"refusing to run on protected branch '{branch}'")
    for rel in paths:
        safe_path(root, rel, write=True)
    if write:
        check_replaceable(root, paths)
    hits = ignored(root, paths)
    if hits:
        raise GitOpsError("target paths are git-ignored, so git has no copy to go back to: " + ", ".join(hits[:5]))
    r = _git(root, "status", "--porcelain", "--untracked-files=all", "--", *paths)
    if r.stdout.strip():
        dirty = [ln[3:] for ln in r.stdout.splitlines()][:5]
        raise GitOpsError("target paths have uncommitted changes: " + ", ".join(dirty))
    # 'S' and lower case tags: skip-worktree and assume-unchanged, whose changes status does not show
    r = _git(root, "ls-files", "-v", "-z", "--", *paths)
    hidden = [x[2:] for x in r.stdout.split("\0") if x and (x[0] == "S" or x[0].islower())]
    if hidden:
        raise GitOpsError("target paths are marked skip-worktree or assume-unchanged, so git would not show changes "
                          "in them: " + ", ".join(hidden[:5]))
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


class ChangedError(GitOpsError):
    """A target is no longer what the job read at its start."""


def check_unchanged(root: Path, before: dict[str, bytes | None]) -> None:
    """Every target still has the bytes that were read (None: it did not exist)."""
    changed = []
    for rel, data in before.items():
        p = safe_path(root, rel, write=True)
        try:
            same = p.read_bytes() == data
        except FileNotFoundError:
            same = data is None
        except OSError:
            same = False
        if not same:
            changed.append(rel)
    if changed:
        raise ChangedError("changed on disk while the job was running, so nothing was written: " + ", ".join(changed[:5]))


def _copy_xattrs(src: Path, dst: Path) -> None:
    """Extended attributes (user.*, ACLs, labels that can be set) go with the file; where the platform has
    none, or one cannot be set, the file simply goes without it."""
    try:
        for name in os.listxattr(src):
            try:
                os.setxattr(dst, name, os.getxattr(src, name))
            except OSError:
                pass
    except (AttributeError, OSError):
        pass


def _stage(full: Path, data: bytes) -> Path:
    """Write `data` next to `full`, with its permissions, ready to be renamed over it."""
    tmp = full.with_name(f".{full.name[:100]}.offload-{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o666)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if full.exists():
            os.chmod(tmp, stat.S_IMODE(full.stat().st_mode))
            _copy_xattrs(full, tmp)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def apply_write(root: Path, files: dict[str, str], allowed: list[str],
                formats: dict[str, TextFormat] | None = None, before: dict[str, bytes | None] | None = None) -> None:
    """Write LF `files` to the tree, restoring each existing file's line ends, BOM and final newline.

    All or nothing: every file is first written next to its target, then `before` (what the job read)
    is compared with the disk, then each file is renamed into place. A rename that fails puts back
    the ones before it."""
    staged: list[tuple[Path, Path, bytes | None]] = []    # temporary file, target, old bytes
    done: list[tuple[Path, bytes | None]] = []
    try:
        for rel, text in files.items():
            full = safe_path(root, rel, allowed, write=True)
            full.parent.mkdir(parents=True, exist_ok=True)
            full = safe_path(root, rel, allowed, write=True)   # re-check after mkdir
            old = full.read_bytes() if full.exists() else None
            staged.append((_stage(full, encode_text(text, (formats or {}).get(rel, TextFormat()))), full, old))
        check_unchanged(root, before or {})
        for tmp, full, old in staged:
            os.replace(tmp, full)
            done.append((full, old))
    except BaseException as e:
        for full, old in done:
            if old is None:
                full.unlink(missing_ok=True)
            else:
                os.replace(_stage(full, old), full)
        if isinstance(e, OSError):
            raise GitOpsError(f"could not write the result, nothing was changed: {type(e).__name__}: {e.strerror}") from e
        raise
    finally:
        for tmp, _full, _old in staged:
            tmp.unlink(missing_ok=True)


def write_patch(root: Path, job_id: str, patch_text: str) -> str:
    validate_job_id(job_id)
    rel = f"{PATCH_DIR}/{job_id}.patch"
    out = safe_path(root, rel, write=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    _ensure_excluded(root)
    os.replace(_stage(out, patch_text.encode("utf-8")), out)   # bytes: no platform newline translation
    return rel


def _stat_line(path: str, add: int, dele: int) -> str:
    return f" {path} | {add + dele} {'+' * min(add, 30)}{'-' * min(dele, 30)}"


def diffstat(changes: dict[str, tuple[str | None, str]]) -> str:
    """Compact diffstat in the style of `git diff --stat`, computed from the changes themselves."""
    counts = {p: count_changes(build_hunks(o, n)) for p, (o, n) in changes.items()}
    out = [_stat_line(p, *counts[p]) + ("  (new)" if changes[p][0] is None else "") for p in changes]
    add = sum(a for a, _ in counts.values())
    dele = sum(d for _, d in counts.values())
    n = len(changes)
    out.append(f" {n} file{'s' if n != 1 else ''} changed, {add} insertion{'s' if add != 1 else ''}(+), "
               f"{dele} deletion{'s' if dele != 1 else ''}(-)")
    return "\n".join(out)
