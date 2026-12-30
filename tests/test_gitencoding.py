"""Patch files are written byte-exact, and git output is decoded as UTF-8 whatever the locale."""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

from offload_mcp import gitops
from test_pipeline import git, repo  # noqa: F401


def test_write_patch_does_not_use_text_mode(repo, monkeypatch):
    # Text mode turns "\n" into "\r\n" on Windows, which breaks `git apply`. Linux cannot show that
    # translation, so guard the cause: the patch must be written as bytes.
    def boom(self, *a, **k):
        raise AssertionError("write_patch used Path.write_text (platform newline translation)")
    monkeypatch.setattr(Path, "write_text", boom)
    rel = gitops.write_patch(repo, "job-1", "line1\r\nline2\nüber\n")
    assert (repo / rel).read_bytes() == "line1\r\nline2\nüber\n".encode()


def test_git_output_decodes_as_utf8_under_an_ascii_locale(repo, tmp_path):
    (repo / "docs" / "über-ñandú.md").write_text("x\n")
    script = tmp_path / "probe.py"
    script.write_text(textwrap.dedent(f"""
        import locale, sys
        from pathlib import Path
        from offload_mcp import gitops
        assert locale.getpreferredencoding(False).lower() in ("ascii", "ansi_x3.4-1968", "us-ascii"), \\
            locale.getpreferredencoding(False)
        root = Path({str(repo)!r}).resolve()
        try:
            gitops.check_preconditions(root, ["docs"], ["main"])
        except gitops.GitOpsError as e:
            sys.stdout.buffer.write(e.reason.encode("utf-8"))
        else:
            sys.stdout.buffer.write(b"NO ERROR")
    """), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LC_", "LANG", "PYTHON"))}
    env.update(LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0",
               PYTHONPATH=os.pathsep.join(sys.path))
    r = subprocess.run([sys.executable, str(script)], capture_output=True, env=env)
    out = r.stdout.decode("utf-8", "replace")
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    assert "uncommitted changes" in out and "über-ñandú.md" in out   # not quoted as \303\274ber...
