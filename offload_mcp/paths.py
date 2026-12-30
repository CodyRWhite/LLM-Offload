"""How a path in `paths` or `context_paths` is read.

A caller may check a path before this server sees it (a permission hook, for example). That only
works when both read the same text as the same file, so an unusual spelling is refused, never
rewritten: rewriting is what lets a check see one file and the server open another.
tests/path_cases.json lists the cases; ClaudeBox's offload plugin has the same function and table.
"""
from __future__ import annotations

import posixpath
import re
import unicodedata

# control characters, invisible format characters, lone surrogates, line and paragraph separators
_BAD_CATEGORIES = ("Cc", "Cf", "Cs", "Zl", "Zp")


class PathError(ValueError):
    """`kind` is "spelling", "absolute" or "outside"."""

    def __init__(self, reason: str, kind: str = "spelling") -> None:
        super().__init__(reason)
        self.reason, self.kind = reason, kind


def canonical_path(p: str) -> str:
    """The one repo-relative path that `p` stands for ('./', '//', '..' and a trailing '/' folded as
    text, links not followed). Everything else is literal: '~', '$X' and '*' mean themselves."""
    if not isinstance(p, str) or not p:
        raise PathError("invalid path: it is empty or not text")
    if "\\" in p:
        raise PathError(f"invalid path (use '/', not a backslash): {p!r}")
    if any(unicodedata.category(c) in _BAD_CATEGORIES for c in p):
        raise PathError(f"invalid path (control or invisible character): {p!r}")
    if any(part != part.strip() for part in p.split("/")):
        raise PathError(f"invalid path (a name starts or ends with white space): {p!r}")
    if unicodedata.normalize("NFC", p) != p:
        raise PathError(f"invalid path (accents must be in composed form, Unicode NFC): {p!r}")
    if p.startswith("/") or re.match(r"[A-Za-z]:", p):
        raise PathError(f"absolute path not allowed: {p}", "absolute")
    norm = posixpath.normpath(p)
    if norm == ".." or norm.startswith("../"):
        raise PathError(f"path escapes repo: {p}", "outside")
    if norm == ".":
        raise PathError(f"invalid path (it names the folder itself): {p!r}")
    return norm
