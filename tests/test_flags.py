from offload_mcp.config import PipelineCfg
from offload_mcp.flags import build_hunks, compute_flags, file_patch
from offload_mcp.validate import Warn

CFG = PipelineCfg()
BASE = "\n".join(f"Line {i} of plain prose here." for i in range(1, 41)) + "\n"


def edit(old, **repl):
    lines = old.splitlines()
    for k, v in repl.items():
        lines[int(k[1:]) - 1] = v
    return "\n".join(lines) + "\n"


def test_bash_block_hunk_flagged():
    old = BASE + "\n```bash\nls\n```\n"
    new = old.replace("ls\n", "ls -la\n")
    flags = compute_flags({"a.md": (old, new)}, [], [], CFG)
    assert len(flags) == 1
    assert flags[0]["file"] == "a.md" and flags[0]["hunk"].startswith("@@")
    assert "shell" in flags[0]["reason"]


def test_fan_curve_flagged_plain_prose_not():
    new = edit(BASE, L5="Set the fan curve to quiet mode.")
    flags = compute_flags({"a.md": (BASE, new)}, [], [], CFG)
    assert len(flags) == 1 and "fan" in flags[0]["reason"] and "curve" in flags[0]["reason"]
    plain = edit(BASE, L5="This sentence was reworded for clarity.")
    assert compute_flags({"a.md": (BASE, plain)}, [], [], CFG) == []


def test_pattern_does_not_match_inside_words():
    new = edit(BASE, L5="A fantastic and profound sentence about additions.")
    assert compute_flags({"a.md": (BASE, new)}, [], [], CFG) == []


def test_warnings_and_issues_attach_to_right_hunk():
    new = edit(BASE, L2="First reworded line.", L38="Last reworded line with a claim.")
    hunks = build_hunks(BASE, new)
    assert len(hunks) == 2
    flags = compute_flags(
        {"a.md": (BASE, new)},
        [Warn("a.md", 38, "relative link target missing: x.md"), Warn("a.md", None, "generic")],
        [{"file": "a.md", "quote": "Last reworded", "issue": "wrong", "severity": "medium"}],
        CFG)
    by_reason = {f["reason"]: f["hunk"] for f in flags}
    assert by_reason["validator: relative link target missing: x.md"] == hunks[1].header
    assert by_reason["validator: generic"] == hunks[0].header   # fallback: first hunk
    assert by_reason["critic[medium]: wrong"] == hunks[1].header


def test_new_file_patch_and_no_eol():
    p = file_patch("n.md", None, "a\nb")
    assert p.startswith("diff --git a/n.md b/n.md\nnew file mode 100644\n--- /dev/null\n+++ b/n.md\n@@ -0,0 +1,2 @@")
    assert "\\ No newline at end of file" in p
    assert file_patch("n.md", "a\n", "a\n") == ""
