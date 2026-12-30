"""Keep only the change: a model returns whole files, and copying one is where it does damage.

It turns non-breaking spaces into ordinary ones, adds a blank line at the end, wraps untouched lines anew
and copies the line that framed the file in the prompt. `keep_only_the_change` compares the draft with the
original and puts back every difference that is only white space, outside the parts whose words changed.

How: both texts are read as words and signs with the white space between them. Two neighbours that are
unchanged neighbours in the original too get the original's white space back. The words themselves always
come from the draft, and the result is checked for that. Indentation is the one kind of white space that can
be meant (a block put inside an `if`): it stays when a whole run of lines moved by the same step right
beside a change. What cannot be told apart raises `Unsure`, and nothing is written.
"""
from __future__ import annotations

import difflib
import posixpath
import re
from dataclasses import dataclass

# Characters that show nothing (or a gap) and that a model swaps or drops while copying. str.isspace() has
# the spaces; these have no width.
_ZERO_WIDTH = "\u200b\u200c\u200d\u200e\u200f\u2060\u00ad\ufeff"
_GAP = rf"[\s{_ZERO_WIDTH}]"
_TOKEN = re.compile(rf"(?:(?!{_GAP})\w)+|(?!{_GAP})[^\w]")
_PLAIN = " \t\n"
# A line of a comment or quote starts with a sign that belongs to the wrapping, not to the words.
_PREFIX = re.compile(r"(#+|//+!?|\*|--|;+|>)(?=[ \t]|$)")
_FRAME = re.compile(r"[ \t]*={2,}[ \t]*(?:END[ \t]+)?(?:TARGET|CONTEXT)[ \t]+FILE\b.*", re.IGNORECASE)

MARKDOWN = {".md", ".markdown", ".mdx"}
INDENT_MEANS = {".py", ".pyi", ".yaml", ".yml", ".mk", ".coffee", ".pug", ".sass", ".styl", ".haml", ".slim", ".nim", ".fs"}
MAX_TOKENS = 20000      # per changed part; a larger one is taken as changed throughout


class Unsure(Exception):
    """The draft cannot be put back to "only the change" with certainty."""


def has_frame_lines(text: str) -> bool:
    """True if a file has a line that looks like the ones that frame a file in the prompt."""
    return any(_FRAME.fullmatch(ln) for ln in text.split("\n"))


def strip_frame(text: str) -> str:
    """Remove the prompt's framing lines from the start and the end of a returned file. The original has
    none (the caller refuses such files), so every one is the model's. One further inside means that the
    model went on after the file: Unsure."""
    lines = text.split("\n")
    a, b = 0, len(lines)
    while True:
        first = next((i for i in range(a, b) if lines[i].strip()), None)
        if first is None or not _FRAME.fullmatch(lines[first]):
            break
        a = first + 1
    cut = False
    while True:
        last = next((i for i in range(b - 1, a - 1, -1) if lines[i].strip()), None)
        if last is None or not _FRAME.fullmatch(lines[last]):
            break
        b, cut = last, True
    if any(_FRAME.fullmatch(ln) for ln in lines[a:b]):
        raise Unsure("a line that only frames the file in the prompt (=== ... TARGET FILE ... ===) is inside the file")
    return "\n".join(lines[a:b]) + ("\n" if cut and b > a else "")


# ---------------------------------------------------------------- reading a text
@dataclass
class _Text:
    tokens: list[str]
    gaps: list[str]          # gaps[i] stands before tokens[i]; the last one after the last token
    lines: list[tuple[int, int]]   # tokens [a, b) of every line that has any


def _read(text: str, markdown: bool) -> _Text:
    tokens: list[str] = []
    gaps: list[str] = []
    lines: list[tuple[int, int]] = []
    gap, before = "", None       # `before`: the comment sign that started the line above
    for n, line in enumerate(text.split("\n")):
        if n:
            gap += "\n"
        start, pos = len(tokens), 0
        body = line.lstrip()
        m = _PREFIX.match(body)
        sign = m.group(1) if m and (not markdown or m.group(1) == ">") else None
        if sign and sign == before:
            pos = len(line) - len(body) + len(sign)
            gap += line[:pos]
        before = sign
        for t in _TOKEN.finditer(line, pos):
            gaps.append(gap + line[pos:t.start()])
            tokens.append(t.group())
            gap, pos = "", t.end()
        gap += line[pos:]
        if len(tokens) > start:
            lines.append((start, len(tokens)))
    return _Text(tokens, [*gaps, gap], lines)


def _match(old: _Text, new: _Text) -> tuple[list[int | None], list[tuple[int, int, int, int]]]:
    """For every token of `new` the token of `old` it is, or None; and the changed parts (i1, i2, j1, j2).
    First line by line, then word by word inside the parts whose lines differ."""
    a = [tuple(old.tokens[x:y]) for x, y in old.lines]
    b = [tuple(new.tokens[x:y]) for x, y in new.lines]
    to: list[int | None] = [None] * len(new.tokens)
    parts: list[tuple[int, int, int, int]] = []

    def at(t: _Text, line: int) -> int:
        return t.lines[line][0] if line < len(t.lines) else len(t.tokens)

    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        x1, x2, y1, y2 = at(old, i1), at(old, i2), at(new, j1), at(new, j2)
        if tag == "equal":
            for k in range(y2 - y1):
                to[y1 + k] = x1 + k
        elif tag != "replace" or max(x2 - x1, y2 - y1) > MAX_TOKENS:
            parts.append((x1, x2, y1, y2))
        else:
            sm = difflib.SequenceMatcher(None, old.tokens[x1:x2], new.tokens[y1:y2], autojunk=False)
            for t2, p1, p2, q1, q2 in sm.get_opcodes():
                if t2 == "equal":
                    for k in range(q2 - q1):
                        to[y1 + q1 + k] = x1 + p1 + k
                else:
                    parts.append((x1 + p1, x1 + p2, y1 + q1, y1 + q2))
    return to, parts


# ---------------------------------------------------------------- white space
def _split(gap: str) -> tuple[str, str, str]:
    """A gap with a line break: (end of the line above and empty lines, indentation, comment sign and space)."""
    head, _, last = gap.rpartition("\n")
    body = last.lstrip(" \t")
    return head + "\n", last[:len(last) - len(body)], body


def _signs(gap: str) -> list[str]:
    """The comment signs of the lines in a gap. They show, so a line of them more or less is a change."""
    return [m.group(1) for ln in gap.split("\n")[1:] if (m := _PREFIX.match(ln.lstrip()))]


def _special(gap: str) -> str:
    """The characters of a gap that are white space or show nothing, but are no ordinary space, tab or line break."""
    return "".join(c for c in gap if c not in _PLAIN and (c.isspace() or c in _ZERO_WIDTH))


def _step(old: str, new: str) -> int | str:
    """How far a line moved: a number of characters, "tabs" (the same depth in the other character) or "mixed"."""
    if old == new:
        return 0
    if set(old) | set(new) <= {" "} or set(old) | set(new) <= {"\t"}:
        return len(new) - len(old)
    for tabs, spaces in ((old, new), (new, old)):
        if tabs and spaces and set(tabs) == {"\t"} and set(spaces) == {" "} and len(spaces) / len(tabs) in (2, 3, 4, 8):
            return "tabs"
    return "mixed"


def keep_only_the_change(path: str, original: str, draft: str, _glued: bool = False) -> tuple[str, int]:
    """(the draft with the original's white space outside the changed parts, how many places were put back).
    Both texts have LF line ends. Raises Unsure."""
    if draft == original:
        return draft, 0
    ext = posixpath.splitext(path)[1].lower()
    ext = ".mk" if posixpath.basename(path).lower() in ("makefile", "gnumakefile") else ext
    md = ext in MARKDOWN
    old, new = _read(original, md), _read(draft, md)
    if not old.tokens or not new.tokens:
        return draft, 0
    to, parts = _match(old, new)
    glued = [(i1, i2, j1, j2) for i1, i2, j1, j2 in parts
             if i2 > i1 and "".join(old.tokens[i1:i2]) == "".join(new.tokens[j1:j2])]
    if glued:       # the same letters with a gap put in or taken out inside a word ("5 kg" -> "5kg"): only white space
        gaps, tokens = [list(new.gaps[:-1]), list(new.tokens)]
        for i1, i2, j1, j2 in reversed(glued):
            tokens[j1:j2] = old.tokens[i1:i2]
            gaps[j1 + 1:j2] = old.gaps[i1 + 1:i2]
        again = "".join(g + t for g, t in zip(gaps, tokens)) + new.gaps[-1]
        if again == draft or _glued:
            raise Unsure(f"{path}: white space inside words changed in a way that cannot be undone")
        text, n = keep_only_the_change(path, original, again, _glued=True)
        return text, n + len(glued)
    n_old, n_new = len(old.tokens), len(new.tokens)
    # -1 and the end count as unchanged, so the start and the end of the file are restored like the rest
    src = lambda j: -1 if j < 0 else n_old if j >= n_new else to[j]                      # noqa: E731
    joined = [src(j - 1) is not None and src(j) == src(j - 1) + 1 for j in range(n_new + 1)]
    out = list(new.gaps)
    line_no = _line_numbers(new)

    # A changed part with as many words as before is a word-for-word swap: its white space did not change.
    for i1, i2, j1, j2 in parts:
        if i2 - i1 == j2 - j1:
            for k in range(j2 - j1 + 1):
                o, g = old.gaps[i1 + k], new.gaps[j1 + k]
                if "\n" in o and "\n" in g or _special(o) and g and "\n" not in o + g:
                    _put(out, j1 + k, o, g)
        elif i2 > i1 and j2 > j1:      # the gaps at both ends still stand beside an unchanged word
            for i, j in ((i1, j1), (i2, j2)):
                if _special(old.gaps[i]) and new.gaps[j] and "\n" not in old.gaps[i] + new.gaps[j]:
                    out[j] = old.gaps[i]
        elif i2 == i1 and "\n" not in old.gaps[i1] and _special(old.gaps[i1]):
            if not (_special(new.gaps[j1]) or _special(new.gaps[j2])):      # words put in where one special space was
                raise Unsure(f"{path}: line {line_no(j1)}: text was put in at a special space (such as a non-breaking "
                             "one), and it is not certain on which side it belongs")

    _line_ends(old, new, src, out)
    starts = {a for a, _b in old.lines}
    rows = _rows(old, new, to, joined, starts)
    moved = _indentation(path, ext, old, new, to, joined, rows, out, line_no)

    # Lines wrapped in other places: put back between two lines that start alike in both texts, if every word
    # between them is unchanged. A paragraph with a change in it keeps the draft's wrapping.
    marks = [j for j in range(n_new + 1) if j == n_new or src(j) in starts and ("\n" in new.gaps[j] or j == 0)]
    for j1, j2 in zip(marks, marks[1:]):
        if j1 not in moved and all(joined[j1 + 1:j2]) and (joined[j2] or src(j2 - 1) + 1 in starts | {n_old}):
            for k in range(j1 + 1, j2):
                if ("\n" in old.gaps[to[k]]) != ("\n" in new.gaps[k]):
                    out[k] = old.gaps[to[k]]

    # White space inside a line. In a line with a change, and in lines of the same block (up to an empty line)
    # that only moved their columns with it, ordinary spaces are the draft's (tables, aligned comments);
    # special ones never.
    wider = [any(joined[k] and "\n" not in old.gaps[to[k]] + new.gaps[k] and old.gaps[to[k]].strip(" ") == new.gaps[k].strip(" ") == ""
                 and old.gaps[to[k]] and new.gaps[k] and old.gaps[to[k]] != new.gaps[k] for k in range(a + 1, b)) for a, b in new.lines]
    loose = [r.touched for r in rows]
    x = 0
    while x < len(rows):
        e = x + 1
        while e < len(rows) and new.gaps[rows[e].first].count("\n") == 1:
            e += 1
        if any(r.touched for r in rows[x:e]):
            loose[x:e] = [t or w for t, w in zip(loose[x:e], wider[x:e])]
        x = e
    for x, (a, b) in enumerate(new.lines):
        for k in range(a if a == 0 else a + 1, b):
            if joined[k] and "\n" not in old.gaps[to[k]] + new.gaps[k] \
                    and (not loose[x] or _special(old.gaps[to[k]]) or _special(new.gaps[k])):
                out[k] = old.gaps[to[k]]
    out[-1] = old.gaps[-1]                      # the end of the file is never part of a change

    text = "".join(g + t for g, t in zip(out, new.tokens)) + out[-1]
    if _read(text, md).tokens != new.tokens:
        raise Unsure(f"{path}: the white space of the original could not be put back without changing the text")
    return text, sum(g != n for g, n in zip(out, new.gaps))


def _put(out: list[str], j: int, old_gap: str, new_gap: str) -> None:
    """The original's gap, but the indentation stays the draft's: _indentation decides about that."""
    if "\n" not in old_gap:
        out[j] = old_gap
    elif _signs(old_gap) == _signs(new_gap):
        head, _, body = _split(old_gap)
        out[j] = head + _split(new_gap)[1] + body


def _line_ends(old: _Text, new: _Text, src, out: list[str]) -> None:
    """The end of an unchanged word's line (two spaces mean a line break in Markdown), also before a new line."""
    for j in range(1, len(out)):
        i = src(j - 1)
        if i is None or i + 1 >= len(old.gaps):
            continue
        a, b = old.gaps[i + 1], out[j]
        if "\n" in a and "\n" in b:
            out[j] = a[:a.index("\n")] + b[b.index("\n"):]


def _line_numbers(t: _Text):
    def number(j: int) -> int:
        return 1 + sum(g.count("\n") for g in t.gaps[:j + 1])
    return number


@dataclass
class _Row:
    """One line of the draft."""
    first: int                 # its first word
    step: int | str | None     # how far it moved; None: a new line
    touched: bool              # a word in it changed, or the line above it is another one


def _rows(old: _Text, new: _Text, to: list[int | None], joined: list[bool], starts: set[int]) -> list[_Row]:
    rows = []
    for a, b in new.lines:
        i = to[a]
        touched = not joined[a] or any(to[k] is None or not joined[k] for k in range(a + 1, b))
        if i is not None and i in starts and 2 * sum(to[k] is not None for k in range(a, b)) > b - a:
            step = _step(_indent(old, i), _indent(new, a))
        else:
            step = None if touched else 0        # an unchanged line that only starts elsewhere: wrapped anew
        rows.append(_Row(a, step, touched))
    return rows


def _indentation(path: str, ext: str, old: _Text, new: _Text, to: list[int | None], joined: list[bool],
                 rows: list[_Row], out: list[str], line_no) -> set[int]:
    """Put the indentation back or leave it, line by line. Returns the first words of the lines that stay moved."""
    chains: list[tuple[int, int]] = []                    # runs of lines that moved
    for k, r in enumerate(rows):
        if r.step:
            if chains and chains[-1][1] == k:
                chains[-1] = (chains[-1][0], k + 1)
            else:
                chains.append((k, k + 1))

    tabs = [r.first for r in rows if r.step == "tabs"]
    if tabs:
        kind = _indent(old, to[tabs[0]])[:1]
        odd = [r.first for r in rows if r.step not in (0, "tabs") and _indent(new, r.first)[:1] not in ("", kind)]
        if odd:
            raise Unsure(f"{path}: tabs and spaces were swapped in the indentation, also in the changed lines "
                         f"(line {line_no(odd[0])})")
    # The same factor everywhere (two spaces became four): the file was indented anew, not moved.
    pairs = [(len(_indent(old, to[a])), len(_indent(new, a))) for a in (r.first for r in rows if r.step is not None) if "\n" in old.gaps[to[a]]]
    factors = {n / o for o, n in pairs if o}
    if not tabs and len(factors) == 1 and factors != {1.0} and sum(o > 0 for o, _n in pairs) > 2 \
            and (len(chains) > 1 or len({n - o for o, n in pairs if o}) > 1):
        raise Unsure(f"{path}: the whole file was indented anew (line {line_no(rows[chains[0][0]].first)} and on)")

    moved: set[int] = set()
    for k, e in chains:
        a = rows[k].first
        steps = {r.step for r in rows[k:e]}
        around = [rows[x] for x in (k - 1, e) if 0 <= x < len(rows)]
        beside = any(r.touched for r in [*rows[k:e], *around])
        if "mixed" in steps:
            raise Unsure(f"{path}: line {line_no(a)}: tabs and spaces changed in the indentation in a way that cannot be undone")
        if steps != {"tabs"}:
            if beside:
                moved |= {r.first for r in rows[k:e]}
                continue
            if ext in INDENT_MEANS:
                raise Unsure(f"{path}: line {line_no(a)}: only the indentation changed, away from any other change, and it "
                             "has a meaning in this kind of file")
        for j in (r.first for r in rows[k:e]):
            if "\n" in out[j]:
                head, _, body = _split(out[j])
                out[j] = head + _indent(old, to[j]) + body
    # the other parts of the gaps between unchanged lines: empty lines, line ends, comment signs
    for a in (r.first for r in rows):
        if joined[a] and "\n" in new.gaps[a] and "\n" in old.gaps[to[a]]:
            _put(out, a, old.gaps[to[a]], out[a])
    return moved


def _indent(t: _Text, j: int) -> str:
    gap = t.gaps[j]
    return _split(gap)[1] if "\n" in gap else gap[:len(gap) - len(gap.lstrip(" \t"))]

