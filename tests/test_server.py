import asyncio

from offload_mcp import server
from offload_mcp.config import Config


def names(s):
    return sorted(t.name for t in asyncio.run(s.list_tools()))


def test_tools_registered():
    assert names(server.mcp) == ["offload_edit", "offload_report", "offload_status"]
    assert names(server.create_server(config=Config())) == ["offload_edit", "offload_report", "offload_status"]


def test_tool_schema_is_small_and_typed():
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    props = tools["offload_edit"].input_schema["properties"] if hasattr(tools["offload_edit"], "input_schema") \
        else tools["offload_edit"].inputSchema["properties"]
    assert {"task", "brief", "paths", "repo", "fallback_model", "context_paths", "mode", "job_id",
            "max_wait_s"} <= set(props)
    schema = tools["offload_edit"].inputSchema if hasattr(tools["offload_edit"], "inputSchema") \
        else tools["offload_edit"].input_schema
    assert "fallback_model" in schema["required"]
    desc = tools["offload_edit"].description
    assert "busy" in desc
    assert "fallback_model: the cloud model you would run this job on yourself (and will, if this returns" in desc
    assert "Cost baseline; with effort routing it also picks the local tier" in desc


def test_report_not_found(tmp_path):
    cfg = Config.model_validate({"telemetry": {"sinks": [{"type": "jsonl", "path": str(tmp_path / "t.jsonl")}]}})
    s = server.create_server(config=cfg)
    res = asyncio.run(s.call_tool("offload_report", {"job_id": "nope"}))
    assert "not_found" in str(res)


def test_edit_requires_and_validates_fallback_model(tmp_path):
    import pytest
    cfg = Config.model_validate({"telemetry": {"sinks": [{"type": "jsonl", "path": str(tmp_path / "t.jsonl")}]}})
    s = server.create_server(config=cfg)
    base = {"task": "docs", "brief": "b", "paths": ["a.md"], "repo": str(tmp_path)}
    with pytest.raises(Exception):
        asyncio.run(s.call_tool("offload_edit", base))                       # missing arg
    res = asyncio.run(s.call_tool("offload_edit", {**base, "fallback_model": "bad model!"}))
    assert "failed" in str(res) and "fallback_model" in str(res)


def test_status_tool_uses_gateway(tmp_path):
    from fakes import FakeGateway, make_transport
    gw = FakeGateway()
    s = server.create_server(config=Config(), transport=make_transport(gw))
    res = asyncio.run(s.call_tool("offload_status", {}))
    assert "gateway_reachable" in str(res) and "local_available" in str(res)


def test_example_config_loads_gateway_only():
    from pathlib import Path
    from offload_mcp.config import load_config
    cfg = load_config(Path(__file__).resolve().parent.parent / "config" / "offload.example.yaml")
    assert cfg.gateway.url == "http://litellm:4000" and cfg.gateway.api_key_env == "LITELLM_API_KEY"
    assert cfg.router.max_agent_slots == 4 and cfg.router.cooldown_s == 30
    assert not hasattr(cfg, "nodes") and not hasattr(cfg.telemetry.counterfactual, "model")
    assert cfg.models.draft["docs"][0] == "small"
