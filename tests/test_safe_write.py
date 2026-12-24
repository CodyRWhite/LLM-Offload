"""What was read is what gets replaced: changes during a job, two jobs on one file, failing writes."""
import asyncio
import os

import pytest

from fakes import FakeGateway
from offload_mcp import gitops
from test_pipeline import GOOD, ORIG, api_key, build, git, go, records, repo  # noqa: F401

TWO = GOOD + GOOD.replace("docs/a.md", "docs/b.md")


@pytest.fixture
def two(repo):  # noqa: F811
    (repo / "docs" / "b.md").write_text(ORIG)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "b")
    return repo


@pytest.mark.parametrize("mode", ["write", "patch"])
@pytest.mark.parametrize("change", ["edit", "delete", "commit"])
def test_nothing_is_written_when_one_target_changed_meanwhile(two, tmp_path, change, mode):
    b = two / "docs" / "b.md"

    def slow(_payload):
        if change == "delete":
            b.unlink()
        else:
            b.write_text(ORIG + "made during the job\n")
        if change == "commit":
            git(two, "commit", "-qam", "meanwhile")
        return GOOD                                    # the model itself only changed a.md

    gw = FakeGateway()
    gw.responses = [slow, "[]"]
    cfg, p = build(tmp_path, gw)
    res = go(p, two, paths=["docs/a.md", "docs/b.md"], mode=mode)
    assert res["status"] == "failed" and res["retryable"] is True and "docs/b.md" in res["reason"], res
    assert (two / "docs" / "a.md").read_text() == ORIG and not (two / ".offload").exists()
    assert not b.exists() if change == "delete" else "made during" in b.read_text()


def test_a_new_file_that_appeared_meanwhile_is_kept(repo, tmp_path):
    new = repo / "docs" / "new.md"
    gw = FakeGateway()
    gw.responses = [lambda _p: new.write_text("mine\n") and GOOD.replace("docs/a.md", "docs/new.md"), "[]"]
    cfg, p = build(tmp_path, gw)
    res = go(p, repo, paths=["docs/new.md"])
    assert res["status"] == "failed" and new.read_text() == "mine\n"


def test_a_switch_to_a_protected_branch_meanwhile_stops_the_write(repo, tmp_path):
    gw = FakeGateway()
    gw.responses = [lambda _p: git(repo, "checkout", "-q", "main") or GOOD, "[]"]
    cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and "protected" in res["reason"]
    assert (repo / "docs" / "a.md").read_text() == ORIG


def test_a_second_job_on_the_same_file_is_busy_and_the_file_is_free_afterwards(two, tmp_path):
    gw = FakeGateway()
    gw.default_response = lambda payload: GOOD if payload["model"] != "qwen3:32b" else "[]"
    cfg, p = build(tmp_path, gw)

    def job(**kw):
        return p.run(**{**dict(task="docs", brief="x", paths=["docs/a.md"], repo=str(two), fallback_model="haiku"), **kw})

    async def both():
        return await asyncio.gather(job(), job(paths=["./docs//a.md", "docs/b.md"]))

    busy, done = sorted(asyncio.run(both()), key=lambda r: r["status"])    # either may get there first
    assert (busy["status"], done["status"]) == ("busy", "done")
    assert "docs/a.md" in busy["reason"] and len(records(tmp_path)) == 2
    git(two, "commit", "-qam", "x")
    gw.default_response = lambda payload: "[]" if payload["model"] == "qwen3:32b" else GOOD.replace("new", "newer")
    assert asyncio.run(job())["status"] == "done"


@pytest.mark.parametrize("fail_at", ["stage", "rename"])
def test_an_error_on_the_second_file_leaves_the_first_as_it_was(two, tmp_path, monkeypatch, fail_at):
    n = [0]
    real = gitops._stage if fail_at == "stage" else os.replace

    def second_fails(*a):
        n[0] += 1
        if n[0] == 2:
            raise OSError(28, "No space left on device")
        return real(*a)

    if fail_at == "stage":
        monkeypatch.setattr(gitops, "_stage", second_fails)
    else:
        monkeypatch.setattr(gitops.os, "replace", second_fails)
    gw = FakeGateway()
    gw.responses = [TWO, "[]"]
    cfg, p = build(tmp_path, gw)
    res = go(p, two, paths=["docs/a.md", "docs/b.md"])
    assert res["status"] == "failed" and "No space left" in res["reason"]
    assert git(two, "status", "--porcelain") == "" and sorted(os.listdir(two / "docs")) == ["a.md", "b.md"]


def test_permissions_are_kept(repo, tmp_path):
    f = repo / "docs" / "a.md"
    f.chmod(0o755)
    git(repo, "commit", "-qam", "x")
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, gw)
    assert go(p, repo)["status"] == "done"
    assert f.stat().st_mode & 0o777 == 0o755 and "new sentence" in f.read_text()


def test_a_read_only_target_is_refused_in_write_mode_and_left_alone(repo, tmp_path):
    f = repo / "docs" / "a.md"
    f.chmod(0o444)
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and res["retryable"] is False and "read-only" in res["reason"], res
    assert gw.chat_calls == [] and f.read_text() == ORIG and f.stat().st_mode & 0o777 == 0o444


def test_a_read_only_target_can_still_get_a_patch(repo, tmp_path):
    (repo / "docs" / "a.md").chmod(0o444)
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, gw)
    res = go(p, repo, mode="patch")
    assert res["status"] == "done" and (repo / "docs" / "a.md").read_text() == ORIG


def test_a_target_with_another_hard_link_is_refused(repo, tmp_path):
    os.link(repo / "docs" / "a.md", repo / "docs" / "link.md")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "link")
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "failed" and "hard link" in res["reason"] and gw.chat_calls == []
    assert (repo / "docs" / "link.md").read_text() == ORIG


def test_extended_attributes_stay_with_the_file(repo, tmp_path):
    f = repo / "docs" / "a.md"
    try:
        os.setxattr(f, "user.note", b"keep")
    except (AttributeError, OSError):
        pytest.skip("no user extended attributes here")
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, gw)
    assert go(p, repo)["status"] == "done"
    assert "new sentence" in f.read_text() and os.getxattr(f, "user.note") == b"keep"
