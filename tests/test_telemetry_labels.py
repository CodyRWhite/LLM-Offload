"""Project/session labels, HTTP bearer token and a JSONL file shared by several processes."""
import asyncio
import json
import multiprocessing as mp

import pytest

from offload_mcp.backend import httpx
from offload_mcp.config import Config
from offload_mcp.telemetry import Telemetry

REC = {"schema": 2, "job_id": "j1", "route": "local"}


def make(tmp_path, sinks=None, **tel):
    cfg = Config.model_validate({"telemetry": {
        "sinks": sinks or [{"type": "jsonl", "path": str(tmp_path / "t.jsonl")}], **tel}})
    cfg.base_dir = tmp_path
    return cfg


def emit(cfg, rec=REC, transport=None):
    asyncio.run(Telemetry(cfg, transport=transport).emit(dict(rec)))


def lines(tmp_path):
    return [json.loads(x) for x in (tmp_path / "t.jsonl").read_text().splitlines()]


def test_labels_from_config(tmp_path):
    emit(make(tmp_path, project="homelab", session="sess-1"))
    (r,) = lines(tmp_path)
    assert r["project"] == "homelab" and r["session"] == "sess-1"


def test_labels_from_environment_and_unset_is_null(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFLOAD_PROJECT", "proj-env")
    monkeypatch.delenv("OFFLOAD_SESSION", raising=False)
    emit(make(tmp_path))
    (r,) = lines(tmp_path)
    assert r["project"] == "proj-env" and r["session"] is None


def test_config_label_beats_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFLOAD_PROJECT", "from-env")
    emit(make(tmp_path, project="from-config"))
    assert lines(tmp_path)[0]["project"] == "from-config"


@pytest.mark.parametrize("name", ["Home Garden", "Caf\u00e9", "group/app", "x" * 100])
def test_ordinary_folder_names_are_labels(tmp_path, name):
    emit(make(tmp_path, project=name))
    assert lines(tmp_path)[0]["project"] == name


@pytest.mark.parametrize("bad", ["multi\nline", "x" * 101, "<script>", "/srv/app", "~/app", "C:\\app", "C:/app", "a/../b", " app", ""])
def test_labels_are_names_only_anything_else_is_dropped(tmp_path, bad):
    emit(make(tmp_path, project=bad, session="ok-1"))
    (r,) = lines(tmp_path)
    assert r["project"] is None and r["session"] == "ok-1"


def http_cfg(tmp_path, **sink):
    return make(tmp_path, sinks=[{"type": "http", "url": "http://metrics.invalid/ingest", **sink}])


def test_http_sink_sends_bearer_token_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OFFLOAD_TELEMETRY_TOKEN", "tok-123")
    seen = []
    emit(http_cfg(tmp_path, token_env="OFFLOAD_TELEMETRY_TOKEN"),
         transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200)))
    assert len(seen) == 1 and seen[0].headers["authorization"] == "Bearer tok-123"


def test_http_sink_without_token_env_sends_no_auth_header(tmp_path):
    seen = []
    emit(http_cfg(tmp_path), transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200)))
    assert len(seen) == 1 and "authorization" not in seen[0].headers


def test_http_sink_with_unset_token_env_sends_nothing(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("OFFLOAD_TELEMETRY_TOKEN", raising=False)
    seen = []
    emit(http_cfg(tmp_path, token_env="OFFLOAD_TELEMETRY_TOKEN"),
         transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200)))
    assert seen == []                                  # never fall back to an unauthenticated post
    assert "OFFLOAD_TELEMETRY_TOKEN" in caplog.text and "tok" not in caplog.text.replace("TOKEN", "")


def _writer(path, n, tag, size):
    from offload_mcp.config import Config
    from offload_mcp.telemetry import Telemetry
    cfg = Config.model_validate({"telemetry": {"sinks": [{"type": "jsonl", "path": path}]}})
    t = Telemetry(cfg)
    for i in range(n):
        asyncio.run(t.emit({"job_id": f"{tag}-{i}", "pad": "x" * size}))


def test_concurrent_processes_do_not_corrupt_the_jsonl(tmp_path):
    path = str(tmp_path / "shared.jsonl")
    ctx = mp.get_context("fork")
    procs = [ctx.Process(target=_writer, args=(path, 20, f"p{k}", 200_000)) for k in range(6)]
    for p in procs:
        p.start()
    for p in procs:
        p.join()
    rows = [json.loads(x) for x in open(path).read().splitlines()]       # every line parses
    assert len(rows) == 120 and len({r["job_id"] for r in rows}) == 120
