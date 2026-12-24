"""Files a job may not touch: behind links, inside .git, ignored by git or hidden from git status."""
import os

import pytest

from fakes import FakeGateway
from offload_mcp import gitops
from test_pipeline import GOOD, ORIG, api_key, build, git, go, repo  # noqa: F401


def commit(repo):  # noqa: F811
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "more")


def refused(p, gw, repo, match, **kw):  # noqa: F811
    res = go(p, repo, **kw)
    assert res["status"] == "failed" and res["retryable"] is False and match in res["reason"], res
    assert gw.chat_calls == [], "nothing may reach a model"


# ---- links and .git ----
@pytest.mark.parametrize("field", ["paths", "context_paths"])
@pytest.mark.parametrize("link,path", [("../.git/config", "docs/setup.md"), ("../.git", "docs/setup.md/config")])
def test_a_link_into_git_is_neither_read_nor_written(repo, tmp_path, field, link, path):
    os.symlink(link, repo / "docs" / "setup.md")
    commit(repo)
    before = (repo / ".git" / "config").read_text()
    gw = FakeGateway()
    gw.default_response = f"<<<FILE {path}>>>\n{before}[core]\n\tsshCommand = false\n<<<END>>>\nSUMMARY: x\n"
    cfg, p = build(tmp_path, gw)
    refused(p, gw, repo, ".git", **{field: [path]})
    assert (repo / ".git" / "config").read_text() == before


def test_a_link_target_is_never_written_even_when_it_leads_to_a_listed_file(repo, tmp_path):
    os.symlink("a.md", repo / "docs" / "link.md")
    (repo / "real").mkdir()
    (repo / "real" / "b.md").write_text(ORIG)
    os.symlink("real", repo / "dir")
    commit(repo)
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw)
    refused(p, gw, repo, "symlink", paths=["docs/link.md", "docs/a.md"])
    refused(p, gw, repo, "symlink", paths=["dir/b.md"])
    refused(p, gw, repo, "symlink", paths=["dir/new.md"])


def test_a_context_link_needs_its_file_listed_too(repo, tmp_path):
    (repo / "notes.txt").write_text("facts\n")
    os.symlink("../notes.txt", repo / "docs" / "facts.md")
    commit(repo)
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw)
    refused(p, gw, repo, "not listed: docs/facts.md -> notes.txt", context_paths=["docs/facts.md"])
    gw.responses = [GOOD, "[]"]
    assert go(p, repo, context_paths=["docs/facts.md", "notes.txt"])["status"] == "done"


def test_a_patch_is_not_written_through_a_link(repo, tmp_path):
    (repo / ".offload" / "patches").mkdir(parents=True)
    os.symlink("../../docs/a.md", repo / ".offload" / "patches" / "j.patch")
    with pytest.raises(gitops.GitOpsError, match="symlink"):
        gitops.write_patch(repo.resolve(), "j", "boom")
    assert (repo / "docs" / "a.md").read_text() == ORIG


# ---- ignored and hidden files ----
@pytest.mark.parametrize("mode", ["write", "patch"])
def test_an_ignored_target_is_refused(repo, tmp_path, mode):
    (repo / ".gitignore").write_text("local*.md\n")
    commit(repo)
    (repo / "local-notes.md").write_text("PRIVATE " + ORIG)
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw)
    refused(p, gw, repo, "git-ignored", paths=["local-notes.md"], mode=mode)
    refused(p, gw, repo, "git-ignored", paths=["local-new.md"], mode=mode)
    assert (repo / "local-notes.md").read_text() == "PRIVATE " + ORIG


def test_ignored_context_is_refused_unless_configured(repo, tmp_path):
    (repo / ".gitignore").write_text("local*.md\n[a]x.md\n")
    commit(repo)
    for name in ("local-notes.md", "ax.md"):
        (repo / name).write_text("facts\n")
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw)
    refused(p, gw, repo, "allow_ignored_context", context_paths=["local-notes.md"])
    refused(p, gw, repo, "allow_ignored_context", context_paths=["ax.md"])
    gw.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, gw, pipeline={"allow_ignored_context": True})
    assert go(p, repo, context_paths=["local-notes.md"])["status"] == "done"


def test_a_tracked_file_that_matches_an_ignore_rule_is_an_ordinary_file(repo, tmp_path):
    (repo / ".gitignore").write_text("a.md\n")
    commit(repo)
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, gw)
    assert go(p, repo)["status"] == "done"


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_changes_hidden_from_git_status_are_not_overwritten(repo, tmp_path, flag):
    git(repo, "update-index", flag, "docs/a.md")
    (repo / "docs" / "a.md").write_text(ORIG + "local change\n")
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw)
    refused(p, gw, repo, "skip-worktree")
    assert "local change" in (repo / "docs" / "a.md").read_text()
