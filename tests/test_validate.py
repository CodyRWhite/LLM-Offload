from pathlib import Path

from offload_mcp.config import PipelineCfg
from offload_mcp.validate import validate


def run(files, originals=None, task="docs", repo=None, cfg=None, allowed=None):
    return validate(files=files, originals=originals or {k: None for k in files},
                    allowed=allowed or list(files), task=task, cfg=cfg or PipelineCfg(),
                    repo_root=repo or Path("/nonexistent-repo"))


def test_unbalanced_fence_is_hard_error():
    r = run({"a.md": "# t\n```bash\nls\n"})
    assert any("unbalanced code fence" in e for e in r.errors)
    assert not run({"a.md": "# t\n```bash\nls\n```\n"}).errors
    # a longer outer fence may contain a shorter inner one
    assert not run({"a.md": "````md\n```\nx\n```\n````\n"}).errors


def test_python_syntax_error_is_hard_error():
    r = run({"m.py": "def f(:\n    pass\n"}, task="code")
    assert any("python syntax error" in e for e in r.errors)
    assert not run({"m.py": "def f():\n    pass\n"}, task="code").errors


def test_shell_json_yaml_syntax():
    assert run({"s.sh": "if then\n"}).errors
    assert not run({"s.sh": "echo hi\n"}).errors
    assert run({"c.json": "{bad"}).errors
    assert run({"c.yaml": "a: [1, 2\n"}).errors
    assert not run({"c.yaml": "a: 1\n"}).errors


def test_missing_relative_link_is_warning(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "ok.md").write_text("x")
    text = "See [ok](ok.md) and [gone](missing.md) and [web](https://x.y/z) and [a](#anchor).\n"
    r = run({"docs/a.md": text}, repo=tmp_path)
    assert not r.errors
    msgs = [w.message for w in r.warnings]
    assert len(msgs) == 1 and "missing.md" in msgs[0]
    assert r.warnings[0].line == 1


def test_link_to_file_created_in_same_job_ok(tmp_path):
    r = run({"a.md": "[b](b.md)\n", "b.md": "# b\n"}, repo=tmp_path)
    assert not r.warnings


def test_backticked_paths(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_text("")
    r = run({"a.md": "Use `src/x.py` not `src/y.py`; also `and/or` and `foo bar`.\n"}, repo=tmp_path)
    assert [w.message for w in r.warnings] == ["backticked path not found in repo: src/y.py"]


def test_shrink_over_60_percent_docs_only():
    old = "word " * 100
    r = run({"a.md": "tiny\n"}, originals={"a.md": old})
    assert any("shrank" in e for e in r.errors)
    assert not run({"a.md": "tiny\n"}, originals={"a.md": old}, task="code").errors
    assert not run({"a.md": "word " * 50}, originals={"a.md": old}).errors


def test_outside_paths_is_hard_error():
    r = validate(files={"evil.md": "x\n", "./a.md": "y\n"}, originals={"a.md": "z\n"},
                 allowed=["a.md"], task="docs", cfg=PipelineCfg(), repo_root=Path("/x"))
    assert any("outside allowed" in e for e in r.errors)
    assert "a.md" in r.files


def test_shell_command_checks_only_changed_lines_and_allowlist_flags(tmp_path):
    text = "```bash\nzzznotacommand --x\nls -la\n$ cd /tmp\n```\n"
    r = run({"a.md": text}, repo=tmp_path)
    assert [w.message for w in r.warnings] == ["command `zzznotacommand` not found in repo or on PATH"]
    # unchanged lines are not warned about
    assert not run({"a.md": text}, originals={"a.md": text}, repo=tmp_path).warnings
    # flags checked only for allowlisted commands (python3 --help lists --version, not --bogus)
    t2 = "```bash\npython3 --version\npython3 --bogus\n```\n"
    assert not run({"a.md": t2}, repo=tmp_path).warnings
    r2 = run({"a.md": t2}, repo=tmp_path, cfg=PipelineCfg(allowlisted_commands=["python3"]))
    assert [w.message for w in r2.warnings] == ["flag `--bogus` not in `python3 --help`"]
