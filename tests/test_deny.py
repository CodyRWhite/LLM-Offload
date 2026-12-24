"""Sensitive-path deny-list: the server reads files itself, so Claude's own read rules do not apply."""
import os

import pytest

from offload_mcp import gitops
from offload_mcp.config import PipelineCfg

from test_pipeline import GOOD, api_key, build, git, go, repo  # noqa: F401  (fixtures)
from fakes import FakeGateway


def patterns(**kw):
    return PipelineCfg(**kw)


@pytest.fixture
def tree(tmp_path):
    r = tmp_path / "r"
    for d in ("docs", "secrets", "keys", "config", ".ssh", "sub/secrets"):
        (r / d).mkdir(parents=True)
    for f in (".env", ".env.production", ".env.example", "keys/server.pem", "keys/id_rsa", "secrets/a.md",
              "docs/a.md", "config/prod.key", ".ssh/config", "sub/secrets/x.txt", "terraform.tfstate",
              "credentials.json", ".git-credentials", "docs/Secrets.MD"):
        (r / f).write_text("x\n")
    return r


@pytest.mark.parametrize("rel", [".env", ".env.production", "keys/server.pem", "keys/id_rsa",
                                 "secrets/a.md", "config/prod.key", ".ssh/config", "sub/secrets/x.txt",
                                 "terraform.tfstate", "credentials.json", ".git-credentials",
                                 "docs/../.env", "./.env", "docs/../secrets/a.md", ".ENV", "KEYS/SERVER.PEM"])
def test_default_deny_list_refuses(tree, rel):
    with pytest.raises(gitops.GitOpsError) as e:
        gitops.check_denied(tree.resolve(), [rel], patterns().deny_list())
    assert "deny-list" in e.value.reason and rel in e.value.reason


@pytest.mark.parametrize("rel", ["docs/a.md", ".env.example", "README.md"])
def test_ordinary_files_and_env_templates_pass(tree, rel):
    gitops.check_denied(tree.resolve(), [rel], patterns().deny_list())


def test_symlink_to_secret_is_refused_even_with_innocent_name(tree):
    os.symlink("../.env", tree / "docs" / "notes.md")
    os.symlink("../secrets", tree / "docs" / "shared")
    for rel in ("docs/notes.md", "docs/shared/a.md"):
        with pytest.raises(gitops.GitOpsError) as e:
            gitops.check_denied(tree.resolve(), [rel], patterns().deny_list())
        assert "symlink" in e.value.reason and rel in e.value.reason


def test_configured_patterns_add_to_defaults_and_defaults_can_be_switched_off(tree):
    extra = patterns(deny_paths=["internal/*", "*.sqlite"]).deny_list()
    for rel in ("internal/plan.md", "data/x.sqlite", ".env"):
        with pytest.raises(gitops.GitOpsError):
            gitops.check_denied(tree.resolve(), [rel], extra)
    off = patterns(deny_defaults=False, deny_paths=["*.sqlite"]).deny_list()
    gitops.check_denied(tree.resolve(), [".env"], off)


def test_all_offenders_are_reported_together(tree):
    with pytest.raises(gitops.GitOpsError) as e:
        gitops.check_denied(tree.resolve(), [".env", "docs/a.md", "keys/server.pem"], patterns().deny_list())
    assert ".env" in e.value.reason and "keys/server.pem" in e.value.reason and "docs/a.md" not in e.value.reason


@pytest.mark.parametrize("kw", [{"paths": [".env"]}, {"context_paths": ["keys/server.pem"]},
                                {"paths": ["docs/a.md"], "context_paths": ["docs/../.env"]}])
def test_pipeline_never_sends_denied_files_to_the_gateway(repo, tmp_path, kw):
    (repo / ".env").write_text("TOKEN=hunter2\n")
    (repo / "keys").mkdir()
    (repo / "keys" / "server.pem").write_text("-----BEGIN KEY-----\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "more")
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw)
    res = go(p, repo, **kw)
    assert res["status"] == "failed" and res["retryable"] is False and "deny-list" in res["reason"]
    assert gw.chat_calls == []


def test_pipeline_refuses_symlink_in_paths(repo, tmp_path):
    (repo / ".env").write_text("TOKEN=hunter2\n")
    os.symlink("../.env", repo / "docs" / "n.md")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "link")
    gw = FakeGateway()
    cfg, p = build(tmp_path, gw)
    res = go(p, repo, paths=["docs/n.md"])
    assert res["status"] == "failed" and "deny-list" in res["reason"] and gw.chat_calls == []
