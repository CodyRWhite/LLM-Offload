"""Only the change is kept: the kinds of damage seen when a model copies a whole file. All texts are invented."""
import random
import re

import pytest

from offload_mcp.keep import Unsure, has_frame_lines, keep_only_the_change, strip_frame
from fakes import FakeGateway
from test_lineendings import commit_bytes
from test_pipeline import api_key, build, git, go, repo  # noqa: F401

NB = "\u00a0"
GUIDE = f"""# Garden pump

The pump runs at 12{NB}V and draws about 3{NB}A when the
tank is half full. Check the filter every month,
and more often in autumn.

- Open the lid.
- Take the filter out.

Costs: 1{NB}250 kr for the pump.  
Next line after a hard break.

## Winter

Drain the hose before the first frost, or the
connector cracks.
"""
CODE = f'''"""Reads price tags."""
import re

BLANK = "{NB}"


def clean(text):
    # A tag has odd spaces between the digits,
    # which the shop's own page puts there.
    text = text.replace("{NB}", "").strip()
    if not text:
        return None
    return float(text)


def total(tags):
    result = 0
    for tag in tags:
        value = clean(tag)
        if value:
            result += value
    return result
'''


def same(path, old, new_wanted, returned):
    got, n = keep_only_the_change(path, old, returned)
    assert got == new_wanted
    return n


# ---- the kinds of damage from the trial, each next to a real edit
EDIT_GUIDE = ("Open the lid.", "Open the lid slowly.")
EDIT_CODE = ("return None", "return 0.0")
DAMAGE = {
    "special spaces": lambda t: t.replace(NB, " "),
    "extra blank line at the end": lambda t: t + "\n",
    "blank line at the end lost": lambda t: t.rstrip("\n"),
    "trailing spaces lost": lambda t: re.sub(r"[ \t]+$", "", t, flags=re.M),
    "blank lines doubled": lambda t: t.replace("\n\n", "\n\n\n"),
    "special space dropped": lambda t: t.replace(NB, ""),
}


@pytest.mark.parametrize("name", DAMAGE)
@pytest.mark.parametrize("path,old,edit", [("guide.md", GUIDE, EDIT_GUIDE), ("tags.py", CODE, EDIT_CODE)])
def test_damage_beside_a_real_edit_is_undone(name, path, old, edit):
    wanted = old.replace(*edit)
    assert wanted != old
    same(path, old, wanted, DAMAGE[name](wanted))


@pytest.mark.parametrize("path,old,edit", [("guide.md", GUIDE, EDIT_GUIDE), ("tags.py", CODE, EDIT_CODE)])
def test_all_damage_at_once(path, old, edit):
    wanted = old.replace(*edit)
    text = wanted
    for f in ("special spaces", "trailing spaces lost", "extra blank line at the end"):
        text = DAMAGE[f](text)
    assert same(path, old, wanted, text) >= 3


def test_prose_wrapped_anew_elsewhere_is_undone():
    wanted = GUIDE.replace(*EDIT_GUIDE)
    text = wanted.replace("frost, or the\nconnector cracks.", "frost,\nor the connector cracks.")
    text = text.replace("Check the filter every month,\nand more", "Check the filter every month, and more")
    assert text.count("\n") != wanted.count("\n")
    same("guide.md", GUIDE, wanted, text)


def test_wrapping_is_kept_up_to_the_next_line_that_starts_alike():
    old = "One two three four\nfive six seven eight\nnine ten eleven twelve\nthirteen fourteen\nfifteen.\n"
    draft = "One two three and a\nhalf four five six seven eight\nnine ten eleven\ntwelve thirteen\nfourteen fifteen.\n"
    wanted = "One two three and a\nhalf four five six seven eight\nnine ten eleven twelve\nthirteen fourteen\nfifteen.\n"
    same("a.txt", old, wanted, draft)


def test_columns_that_moved_with_the_edit_stay_and_others_come_back():
    old = "a = 1    # one\nb = 2    # two\n\nprint(a)\n\nc = 3    # three\n"
    new = "a = 1        # one\nb = 2222222  # two\n\nprint(a)\n\nc = 3    # three\n"
    same("x.sh", old, new, new.replace("3    #", "3 #"))


def test_comment_wrapped_anew_is_undone_but_not_an_uncommented_line():
    wanted = CODE.replace(*EDIT_CODE)
    text = wanted.replace("between the digits,\n    # which the", "between the\n    # digits, which the")
    same("tags.py", CODE, wanted, text)
    old = "# a = 1\n# b = 2\nc = 3\n"
    assert keep_only_the_change("x.py", old, "# a = 1\nb = 2\nc = 3\n")[0] == "# a = 1\nb = 2\nc = 3\n"


def test_code_wrapped_anew_is_undone():
    old = "def f(a, b):\n    return g(a,\n             b)\n\n\nX = 1\n"
    same("x.py", old, old.replace("X = 1", "X = 2"), "def f(a, b):\n    return g(a, b)\n\n\nX = 2\n")


def test_a_swapped_number_keeps_the_special_space_beside_it():
    same("guide.md", GUIDE, GUIDE.replace(f"12{NB}V", f"24{NB}V"), GUIDE.replace(NB, " ").replace("12 V", "24 V"))
    same("guide.md", GUIDE, GUIDE.replace(f"12{NB}V", f"about 24{NB}V"), GUIDE.replace(NB, " ").replace("12 V", "about 24 V"))


def test_words_put_in_at_a_special_space_are_refused():
    with pytest.raises(Unsure, match="special space"):
        keep_only_the_change("guide.md", GUIDE, GUIDE.replace(NB, " ").replace("12 V", "12 or 24 V"))
    # the model kept it: nothing to decide
    text = GUIDE.replace(f"12{NB}V", f"12 or 24{NB}V")
    assert keep_only_the_change("guide.md", GUIDE, text) == (text, 0)


# ---- white space that is part of the change
def test_a_block_put_inside_an_if_stays_indented():
    text = CODE.replace("    for tag in tags:\n        value = clean(tag)\n        if value:\n            result += value\n",
                        "    if tags:\n        for tag in tags:\n            value = clean(tag)\n            if value:\n"
                        "                result += value\n")
    assert text != CODE
    assert keep_only_the_change("tags.py", CODE, text) == (text, 0)
    # and the damage elsewhere is still undone
    assert keep_only_the_change("tags.py", CODE, text.replace(NB, " ") + "\n")[0] == text


def test_a_block_taken_out_of_an_if_stays_moved():
    old = "def f(x):\n    if x:\n        a()\n        b()\n    return 1\n"
    new = "def f(x):\n    a()\n    b()\n    return 1\n"
    assert keep_only_the_change("x.py", old, new) == (new, 0)


def test_new_lines_with_their_blank_lines_stay():
    text = CODE.replace("\n\ndef total", "\n\ndef half(x):\n    return x / 2\n\n\ndef total")
    assert keep_only_the_change("tags.py", CODE, text) == (text, 0)
    text = GUIDE.replace("## Winter", "## Autumn\n\nRake the leaves.\n\n## Winter")
    assert keep_only_the_change("guide.md", GUIDE, text) == (text, 0)


def test_new_lines_at_the_end_of_the_file():
    text = GUIDE + "\n## Spring\n\nFill the hose.\n"
    same("guide.md", GUIDE, text, text.replace(NB, " ") + "\n\n")


def test_lone_indentation_change_is_refused_where_it_has_a_meaning():
    text = CODE.replace(*EDIT_CODE).replace("    return result\n", "        return result\n")
    with pytest.raises(Unsure, match="only the indentation"):
        keep_only_the_change("tags.py", CODE, text)
    old = "function f() {\n  a();\n  b();\n}\n\nlet x = 1;\nlet y = 2;\n"
    same("x.js", old, old.replace("y = 2", "y = 3"), old.replace("y = 2", "y = 3").replace("  b();", "    b();"))


def test_tabs_that_became_spaces_are_undone_or_refused():
    old = "func f() {\n\ta()\n\tif b {\n\t\tc()\n\t}\n}\n\nvar x = 1\n"
    wanted = old.replace("x = 1", "x = 2")
    same("x.go", old, wanted, wanted.replace("\t", "    "))
    with pytest.raises(Unsure, match="tabs and spaces"):
        keep_only_the_change("x.go", old, old.replace("\ta()\n", "\ta()\n\td()\n").replace("\t", "    "))


def test_a_file_indented_anew_is_refused():
    old = "a:\n  b:\n    c: 1\n    d: 2\n  e: 3\nf: 4\n"
    new = "a:\n    b:\n        c: 1\n        d: 5\n    e: 3\nf: 4\n"
    with pytest.raises(Unsure, match="indented anew"):
        keep_only_the_change("x.yaml", old, new)


def test_a_rewritten_text_is_left_alone():
    old = "alpha beta gamma\ndelta, epsilon\nzeta eta\n"
    new = "Something else, entirely new\nin two lines (and one more)\nzeta eta\n"
    assert keep_only_the_change("a.md", old, new) == (new, 0)


def test_random_damage_never_changes_words_and_comes_back_exactly():
    rnd = random.Random(7)
    for path, old, words in (("guide.md", GUIDE, ("month", "week")), ("tags.py", CODE, ("result = 0", "result = 0.5"))):
        wanted = old.replace(*words)
        for _ in range(300):
            text = "".join(" " if c == NB and rnd.random() < .5 else c for c in wanted)
            text = re.sub(r"\n\n", lambda m: rnd.choice(["\n\n", "\n\n\n", "\n \n"]), text)
            text = re.sub(r"(?<=\w)\n(?=\n)", lambda m: rnd.choice(["\n", "  \n"]), text)
            assert keep_only_the_change(path, old, text + rnd.choice(["", "\n", "\n\n"]))[0] == wanted


# ---- the marker
@pytest.mark.parametrize("tail", ["=== END TARGET FILE ===\n", "\n=== END TARGET FILE ===\n\n", "  === end target file ===", "=== END TARGET FILE: a.md ==="])
def test_frame_lines_at_the_edges_are_removed(tail):
    assert strip_frame("a\nb\n" + tail).rstrip("\n") == "a\nb"
    assert strip_frame("=== TARGET FILE: a.md ===\na\nb\n") == "a\nb\n"


def test_frame_line_inside_is_refused_and_ordinary_rules_are_not():
    with pytest.raises(Unsure, match="frames the file"):
        strip_frame("a\n=== END TARGET FILE ===\nmore\n")
    assert strip_frame("a\n=====\nb\n=== END ===\n") == "a\n=====\nb\n=== END ===\n"
    assert has_frame_lines("x\n=== END TARGET FILE ===\n") and not has_frame_lines("x = '=== END TARGET FILE ==='\n")


# ---- through the pipeline
def reply(text, path="docs/a.md"):
    return f"<<<FILE {path}>>>\n{text}<<<END>>>\nSUMMARY: did it\n"


def test_pipeline_writes_only_the_change(repo, tmp_path):
    commit_bytes(repo, GUIDE.replace("\n", "\r\n").encode())
    gw = FakeGateway()
    wanted = GUIDE.replace(*EDIT_GUIDE)
    gw.responses = [reply(DAMAGE["special spaces"](wanted) + "\n=== END TARGET FILE ===\n"), "[]"]
    _cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "done", res
    assert (repo / "docs/a.md").read_bytes() == wanted.replace("\n", "\r\n").encode()
    assert git(repo, "diff", "--numstat").split()[:2] == ["1", "1"]
    assert res["restored"] == {"docs/a.md": 4}
    assert "+- Open the lid slowly." in gw.chat_calls[1]["messages"][1]["content"]
    assert "=== END TARGET" not in gw.chat_calls[1]["messages"][1]["content"]      # the critic sees the clean diff


def test_pipeline_refuses_white_space_only_and_writes_nothing(repo, tmp_path):
    commit_bytes(repo, GUIDE.encode())
    gw = FakeGateway()
    gw.responses = [reply(GUIDE.replace(NB, " "))]
    _cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and "nothing but white space" in res["reason"] and res["retryable"] is False
    assert git(repo, "status", "--porcelain") == "" and len(gw.chat_calls) == 1


def test_pipeline_unsure_is_fed_back_then_refused(repo, tmp_path):
    commit_bytes(repo, GUIDE.encode())
    gw = FakeGateway()
    gw.default_response = reply(GUIDE.replace(NB, " ").replace("12 V", "12 or 24 V"))
    _cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and "special space" in res["reason"] and res["rounds"] == 3
    assert "special space" in gw.chat_calls[1]["messages"][1]["content"]
    assert git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("data,why", [(b"a\r\nb\nc\r\n", "both kinds of line end"), (b"a\n=== END TARGET FILE ===\nb\n", "frame a file")])
def test_files_that_cannot_be_kept_are_refused_before_any_call(repo, tmp_path, data, why):
    commit_bytes(repo, data)
    gw = FakeGateway()
    _cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and why in res["reason"] and gw.chat_calls == []


def test_a_new_file_ends_with_one_line_break(repo, tmp_path):
    gw = FakeGateway()
    gw.responses = [reply("# New\n\n=== END TARGET FILE ===\n\n", "docs/new.md"), "[]"]
    _cfg, p = build(tmp_path, gw)
    res = go(p, repo, paths=["docs/new.md"])
    assert res["status"] == "done" and (repo / "docs/new.md").read_bytes() == b"# New\n"


@pytest.mark.parametrize("size,call,status", [(9000, None, "busy"), (11000, None, "done"), (11000, 60, "busy")])
def test_wait_limit_for_large_files(repo, tmp_path, size, call, status):
    text = ("word " * 15 + "\n") * (size // 76)
    commit_bytes(repo, text.encode())
    gw = FakeGateway()
    gw.responses = [reply(text.replace("word", "Word", 1)), "[]"]
    # about 2,700 to 3,600 tokens at 15 per second: 180 to 240 s, over the usual 120
    _cfg, p = build(tmp_path, gw, router={"max_wait_s": 120, "max_agent_slots": 2, "default_tps_fallback": 15})
    res = go(p, repo, **({"max_wait_s": call} if call else {}))
    assert res["status"] == status, res
