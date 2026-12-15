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
    assert {"task", "brief", "paths", "repo", "context_paths", "mode", "job_id", "max_wait_s"} <= set(props)
    assert "busy" in tools["offload_edit"].description


def test_report_not_found(tmp_path):
    cfg = Config.model_validate({"telemetry": {"sinks": [{"type": "jsonl", "path": str(tmp_path / "t.jsonl")}]}})
    s = server.create_server(config=cfg)
    res = asyncio.run(s.call_tool("offload_report", {"job_id": "nope"}))
    assert "not_found" in str(res)
