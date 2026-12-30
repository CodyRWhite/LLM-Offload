from offload_mcp.parse import parse_draft, parse_issues

TWO = """SUMMARY: updated two files
<<<FILE docs/a.md>>>
# A

text
<<<END>>>

<<<FILE docs/b.md>>>
# B
<<<END>>>
"""


def test_multiple_blocks_and_summary():
    d = parse_draft(TWO)
    assert d.errors == []
    assert list(d.files) == ["docs/a.md", "docs/b.md"]
    assert d.files["docs/a.md"] == "# A\n\ntext\n"
    assert d.files["docs/b.md"] == "# B\n"
    assert d.summary == "updated two files"


def test_wrapped_in_fence_and_whitespace():
    wrapped = "\n\n  ```markdown\n" + TWO + "\n```  \n\n"
    d = parse_draft(wrapped)
    assert d.errors == []
    assert d.files["docs/a.md"] == "# A\n\ntext\n"
    assert d.summary == "updated two files"


def test_inner_code_fences_preserved():
    txt = "<<<FILE x.md>>>\n```bash\nls\n```\n<<<END>>>\nSUMMARY: s\n"
    d = parse_draft("```\n" + txt + "```\n")
    assert d.files["x.md"] == "```bash\nls\n```\n"


def test_errors():
    assert parse_draft("just prose").errors
    assert parse_draft("<<<FILE a.md>>>\nno end").errors
    dup = "<<<FILE a>>>\n1\n<<<END>>>\n<<<FILE a>>>\n2\n<<<END>>>"
    assert parse_draft(dup).errors


def test_think_stripped_and_issues():
    d = parse_draft("<think>hmm <<<FILE z>>></think><<<FILE a.md>>>\nx\n<<<END>>>")
    assert list(d.files) == ["a.md"]
    assert parse_issues("```json\n[]\n```") == []
    iss = parse_issues('Here: [{"file":"a","quote":"q","issue":"i","severity":"HIGH"}]')
    assert iss[0]["severity"] == "high"
    assert parse_issues("nope") is None


# ---- markers and think tags inside file bodies ----
def test_an_end_marker_inside_a_body_is_an_error_not_a_shorter_file():
    for body in ("Blocks end with:\n\n<<<END>>>\n\nThe rest must not be lost.", "close each one with <<<END>>>\nThe rest."):
        d = parse_draft(f"<<<FILE a.md>>>\n{body}\n<<<END>>>\nSUMMARY: s\n")
        assert d.errors and "<<<END>>>" in d.errors[0]


def test_a_whole_example_block_inside_a_body_is_an_error():
    assert parse_draft("<<<FILE a.md>>>\nLike this:\n<<<FILE x>>>\ny\n<<<END>>>\nrest\n<<<END>>>\n").errors


def test_a_think_tag_in_a_body_after_a_summary_line_is_content():
    d = parse_draft("SUMMARY: s\n<<<FILE a.md>>>\nReasoning ends with </think> here.\n<<<END>>>\n")
    assert d.errors == [] and d.files == {"a.md": "Reasoning ends with </think> here.\n"} and d.summary == "s"


def test_reasoning_that_mentions_an_open_marker_is_still_removed():
    d = parse_draft("I start with\n<<<FILE a.md>>>\nand so on.\n</think>\n<<<FILE a.md>>>\nx\n<<<END>>>\n")
    assert d.errors == [] and d.files == {"a.md": "x\n"}


def test_one_end_line_inside_the_body_and_no_closing_end_is_an_error():
    """The file would be cut at the inner END and the rest dropped as prose."""
    reply = ("<<<FILE docs/format.md>>>\n# Format\n\nEach file ends with a line:\n\n<<<END>>>\n\n"
             "Then comes one summary line.\nSUMMARY: documented the format\n")
    d = parse_draft(reply)
    assert d.errors and "outside the FILE blocks" in d.errors[0]


def test_prose_around_the_blocks_is_an_error_but_a_fence_and_the_summary_are_not():
    block = "<<<FILE a.md>>>\nx\n<<<END>>>\n"
    assert parse_draft("Here you go:\n" + block + "SUMMARY: s\n").errors == []      # chatter BEFORE the first block is ignored
    assert parse_draft("Here you go:\n" + block + "More:\n" + block.replace("a.md", "b.md")).errors
    assert parse_draft(block + "SUMMARY: s\nI hope this helps.\n").errors
    assert parse_draft("```\n" + block + "SUMMARY: s\n```\n").errors == []
    assert parse_draft("\n\n" + block + "\nSUMMARY: s\n\n").errors == []
    assert parse_draft("<think>hmm\n</think>\n" + block + "SUMMARY: s\n").errors == []
