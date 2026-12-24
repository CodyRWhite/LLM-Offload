import os
import subprocess

import pytest

from offload_mcp import gitops
from offload_mcp.flags import file_patch


def git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@t")
    git(r, "config", "user.name", "t")
    (r / "docs").mkdir()
    (r / "docs" / "a.md").write_text("one\ntwo\n")
    (r / ".gitignore").write_text(".offload/\n")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "init")
    git(r, "checkout", "-q", "-b", "feature/x")
    return r


def test_refuses_main_and_integration(repo):
    root = gitops.resolve_repo(str(repo))
    gitops.check_preconditions(root, ["docs/a.md"], ["main", "integration"])   # ok on feature
    git(repo, "checkout", "-q", "main")
    with pytest.raises(gitops.GitOpsError, match="protected branch 'main'"):
        gitops.check_preconditions(root, ["docs/a.md"], ["main", "integration"])
    git(repo, "checkout", "-q", "-b", "integration")
    with pytest.raises(gitops.GitOpsError, match="integration"):
        gitops.check_preconditions(root, ["docs/a.md"], ["main", "integration"])


def test_refuses_dirty_target_but_not_other_dirty_files(repo):
    root = gitops.resolve_repo(str(repo))
    (repo / "other.txt").write_text("x")
    gitops.check_preconditions(root, ["docs/a.md"], ["main"])
    (repo / "docs" / "a.md").write_text("changed\n")
    with pytest.raises(gitops.GitOpsError, match="uncommitted"):
        gitops.check_preconditions(root, ["docs/a.md"], ["main"])


def test_path_safety(repo, tmp_path):
    root = gitops.resolve_repo(str(repo))
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, repo / "link")
    os.symlink(outside / "secret.md", repo / "docs" / "evil.md")
    for bad in ["../x.md", "/etc/passwd", "link/x.md", "docs/evil.md", ".git/config", "docs/../../x"]:
        with pytest.raises(gitops.GitOpsError):
            gitops.safe_path(root, bad)
    with pytest.raises(gitops.GitOpsError, match="not in allowed"):
        gitops.safe_path(root, "docs/b.md", allowed=["docs/a.md"])
    assert gitops.safe_path(root, "./docs/a.md", allowed=["docs/a.md"]) == (repo / "docs" / "a.md").resolve()
    with pytest.raises(gitops.GitOpsError):
        gitops.apply_write(root, {"link/x.md": "boom"}, ["link/x.md"])
    assert not (outside / "x.md").exists()


def test_read_text_limits(repo):
    root = gitops.resolve_repo(str(repo))
    (repo / "bin.dat").write_bytes(b"\x00\x01\x02")
    (repo / "big.md").write_text("x" * 100)
    with pytest.raises(gitops.GitOpsError, match="binary"):
        gitops.read_text(root, "bin.dat", 1000)
    with pytest.raises(gitops.GitOpsError, match="too large"):
        gitops.read_text(root, "big.md", 50)
    assert gitops.read_text(root, "nope.md", 50) is None
    assert gitops.read_text(root, "docs/a.md", 50) == "one\ntwo\n"


def test_patch_mode_leaves_tree_clean_and_patch_applies(repo):
    root = gitops.resolve_repo(str(repo))
    (repo / ".gitignore").unlink()
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "no ignore")
    changes = {"docs/a.md": ("one\ntwo\n", "one\nTWO\nthree\n"), "docs/new.md": (None, "# new\n")}
    patch = "".join(file_patch(p, o, n) for p, (o, n) in changes.items())
    rel = gitops.write_patch(root, "job-1", patch)
    assert rel == ".offload/patches/job-1.patch"
    assert git(repo, "status", "--porcelain") == ""          # tree clean (exclude entry added)
    git(repo, "apply", "--check", rel)                       # valid patch
    assert "2 files changed, 3 insertions(+), 1 deletion(-)" in gitops.diffstat(changes)


def test_write_mode_diffstat_and_no_commit(repo):
    root = gitops.resolve_repo(str(repo))
    changes = {"docs/a.md": ("one\ntwo\n", "one\nTWO\n"), "docs/new.md": (None, "# new\n")}
    head = git(repo, "rev-parse", "HEAD")
    gitops.apply_write(root, {p: n for p, (_o, n) in changes.items()}, list(changes))
    stat = gitops.diffstat(changes)
    assert "docs/a.md" in stat and "(new)" in stat and "2 files changed" in stat
    assert git(repo, "rev-parse", "HEAD") == head
    assert "M docs/a.md" in git(repo, "status", "--porcelain")


def test_bad_job_id(repo):
    root = gitops.resolve_repo(str(repo))
    with pytest.raises(gitops.GitOpsError):
        gitops.write_patch(root, "../evil", "x")


# ---- protected branch patterns ----



@pytest.mark.parametrize("branch,protected,refused", [
    ("release/1.2", ["release/*"], True),
    ("release/1.2/hotfix", ["release/*"], True),
    ("releases", ["release/*"], False),
    ("feature/x", ["release/*", "main"], False),
    ("main", ["main"], True),
    ("hotfix-1", ["hotfix-?"], True),
    ("feature/main", ["main"], False),
])
def test_protected_branches_accept_patterns(tmp_path, branch, protected, refused):
    r = tmp_path / "r"
    r.mkdir()
    run = lambda *a: subprocess.run(["git", "-C", str(r), *a], check=True, capture_output=True)  # noqa: E731
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@t")
    run("config", "user.name", "t")
    (r / "a.md").write_text("x\n")
    run("add", "-A")
    run("commit", "-qm", "i")
    if branch != "main":
        run("checkout", "-q", "-b", branch)
    if refused:
        with pytest.raises(gitops.GitOpsError, match="protected branch"):
            gitops.check_preconditions(r, ["a.md"], protected)
    else:
        assert gitops.check_preconditions(r, ["a.md"], protected) == branch


def test_diffstat_names_each_file_once_with_its_own_counts():
    stat = gitops.diffstat({"z.md": ("a\n", "a\nb\nc\n"), "docs/b.md": ("a\n", "b\n")}).splitlines()
    assert stat == [" z.md | 2 ++", " docs/b.md | 2 +-", " 2 files changed, 3 insertions(+), 1 deletion(-)"]
