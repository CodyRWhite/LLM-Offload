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
