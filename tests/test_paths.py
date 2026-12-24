"""One spelling, one file: what is refused and what an accepted path stands for."""
import hashlib
import json
from pathlib import Path

import pytest

from fakes import FakeGateway
from offload_mcp import gitops
from offload_mcp.paths import PathError, canonical_path
from offload_mcp.validate import validate
from offload_mcp.config import PipelineCfg
from test_pipeline import ORIG, api_key, build, git, go, repo  # noqa: F401

TABLE = Path(__file__).with_name("path_cases.json")
CASES = json.loads(TABLE.read_text(encoding="utf-8"))
TABLE_SHA = "6c8593d4b034cbdb982678442c4d2f13fcceb0fbf458df05739f3fc6d6b2db07"


def test_the_table_is_the_one_the_plugin_uses():
    assert hashlib.sha256(TABLE.read_bytes()).hexdigest() == TABLE_SHA, (
        "the table changed: copy it to ClaudeBox's plugins/claudebox-offload/tests and update the hash in both tests")


@pytest.mark.parametrize("case", CASES["refused"], ids=lambda c: c["why"])
@pytest.mark.parametrize("field", ["paths", "context_paths"])
def test_refused_spellings_never_reach_a_model(repo, tmp_path, case, field):
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw)
    res = go(p, repo, **{field: [case["path"]]})
    assert res["status"] == "failed" and res["retryable"] is False and gw.chat_calls == []
    assert "path" in res["reason"]
    with pytest.raises(gitops.GitOpsError):
        gitops.safe_path(repo.resolve(), case["path"])


@pytest.mark.parametrize("case", CASES["read_as"], ids=lambda c: c["path"])
def test_accepted_spellings_name_exactly_one_file(repo, tmp_path, case):
    assert canonical_path(case["path"]) == case["is"]
    f = repo / case["is"]
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("MARK " + ORIG)
    git(repo, "add", "-A", "--", ".")
    git(repo, "commit", "-qm", "x")
    gw = FakeGateway()
    gw.responses = [f"<<<FILE {case['is']}>>>\nMARK {ORIG}One more.\n<<<END>>>\nSUMMARY: s\n", "[]"]
    cfg, p = build(tmp_path, gw)
    res = go(p, repo, paths=[case["path"]])
    assert res["status"] == "done", res.get("reason")
    assert "MARK" in gw.chat_calls[0]["messages"][1]["content"] and f.read_text().endswith("One more.\n")


def _commit_all(repo):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "x")


def _run(repo, tmp_path, name):
    gw = FakeGateway()
    gw.responses = [f"<<<FILE {name}>>>\n{ORIG}One more.\n<<<END>>>\nSUMMARY: s\n", "[]"]
    cfg, p = build(tmp_path, gw)
    return go(p, repo, paths=[name]), gw


@pytest.mark.parametrize("clean,dirty", [("docs/a[1].md", "docs/a1.md"), (":!n.md", "n.md"), ("docs/*.md", "docs/a.md")])
def test_uncommitted_work_in_another_file_is_not_blamed_on_a_name_that_looks_like_a_pattern(repo, tmp_path, clean, dirty):
    (repo / clean).write_text(ORIG)
    (repo / dirty).write_text(ORIG)
    _commit_all(repo)
    (repo / dirty).write_text(ORIG + "uncommitted work\n")
    res, gw = _run(repo, tmp_path, clean)
    assert res["status"] == "done", res.get("reason")


@pytest.mark.parametrize("name", [":(top)n.md", ":!n.md", "docs/a[1].md"])
def test_uncommitted_work_in_a_file_whose_name_looks_like_a_pattern_is_refused(repo, tmp_path, name):
    (repo / name).write_text(ORIG)
    _commit_all(repo)
    (repo / name).write_text(ORIG + "uncommitted work\n")
    res, gw = _run(repo, tmp_path, name)
    assert res["status"] == "failed" and "uncommitted" in res["reason"] and gw.chat_calls == []


def test_a_model_that_answers_with_an_odd_spelling_is_told_so():
    r = validate(files={"docs\\a.md": "x\n"}, originals={"docs/a.md": "y\n"}, allowed=["docs/a.md"], task="docs",
                 cfg=PipelineCfg(), repo_root=Path("/x"))
    assert r.files == {} and "outside allowed" in r.errors[0]


def test_deny_list_ignores_case_beyond_ascii(tmp_path):
    with pytest.raises(gitops.GitOpsError, match="deny-list"):
        gitops.check_denied(tmp_path.resolve(), ["\u017fecrets/x.md"], PipelineCfg().deny_list())   # long s


def test_path_error_kinds():
    for p, kind in [(" a", "spelling"), ("/a", "absolute"), ("../a", "outside")]:
        with pytest.raises(PathError) as e:
            canonical_path(p)
        assert e.value.kind == kind
