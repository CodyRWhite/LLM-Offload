"""Line endings, BOM and final newline survive an edit."""
import subprocess

import pytest

from offload_mcp import gitops
from fakes import FakeGateway
from test_pipeline import GOOD, ORIG, api_key, build, git, go, records, repo  # noqa: F401


def commit_bytes(repo, data: bytes, name="docs/a.md"):
    (repo / name).write_bytes(data)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "eol")


def run(repo, tmp_path, **kw):
    gw = FakeGateway()
    gw.responses = [GOOD, "[]"]
    cfg, p = build(tmp_path, gw)
    return go(p, repo, **kw)


def numstat(repo):
    return git(repo, "diff", "--numstat").split()[:2]


def test_crlf_file_keeps_crlf_and_only_the_changed_line_differs(repo, tmp_path):
    commit_bytes(repo, ORIG.replace("\n", "\r\n").encode())
    res = run(repo, tmp_path)
    assert res["status"] == "done", res.get("reason")
    data = (repo / "docs" / "a.md").read_bytes()
    assert data.count(b"\r\n") == data.count(b"\n") and b"\n" in data
    assert b"now with a new sentence.\r\n" in data
    assert numstat(repo) == ["1", "1"]
    assert "1 insertion(+), 1 deletion(-)" in res["diffstat"]


def test_bom_is_kept(repo, tmp_path):
    commit_bytes(repo, b"\xef\xbb\xbf" + ORIG.encode())
    assert run(repo, tmp_path)["status"] == "done"
    data = (repo / "docs" / "a.md").read_bytes()
    assert data.startswith(b"\xef\xbb\xbf# Title") and not data.startswith(b"\xef\xbb\xbf\xef\xbb\xbf")
    assert numstat(repo) == ["1", "1"]


def test_missing_final_newline_is_kept(repo, tmp_path):
    commit_bytes(repo, ORIG.rstrip("\n").encode())
    res = run(repo, tmp_path)
    assert res["status"] == "done", res.get("reason")
    data = (repo / "docs" / "a.md").read_bytes()
    assert not data.endswith(b"\n") and data.endswith(b"new sentence.")
    assert numstat(repo) == ["1", "1"]


def test_crlf_patch_mode_applies_cleanly(repo, tmp_path):
    commit_bytes(repo, ORIG.replace("\n", "\r\n").encode())
    res = run(repo, tmp_path, mode="patch")
    assert res["status"] == "done", res.get("reason")
    patch = (repo / res["patch_path"]).read_bytes()
    assert b"+More text here, now with a new sentence.\r\n" in patch
    assert (repo / "docs" / "a.md").read_bytes().count(b"\r\n") == 5      # tree untouched
    r = subprocess.run(["git", "-C", str(repo), "apply", "--check", res["patch_path"]],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_unchanged_crlf_file_is_not_rewritten(repo, tmp_path):
    commit_bytes(repo, ORIG.replace("\n", "\r\n").encode())
    gw = FakeGateway()
    gw.responses = ["<<<FILE docs/a.md>>>\n" + ORIG + "<<<END>>>\nSUMMARY: none\n"]
    cfg, p = build(tmp_path, gw)
    res = go(p, repo)
    assert res["status"] == "done" and res["diffstat"] == "no changes"
    assert git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("raw,bom,eol,final", [
    (b"a\r\nb\r\n", False, "\r\n", True),
    (b"a\nb", False, "\n", False),
    (b"\xef\xbb\xbfa\r\nb", True, "\r\n", False),
    (b"", False, "\n", True),
    (b"a\r\nb\nc\r\n", False, "\r\n", True),     # mixed: majority wins, round trip not exact
])
def test_decode_encode_round_trip(raw, bom, eol, final):
    text, got = gitops.decode_text(raw, "x")
    assert (got.bom, got.eol, got.final_newline) == (bom, eol, final) and "\r" not in text
    if b"b\nc" not in raw:
        assert gitops.encode_text(text, got) == raw
