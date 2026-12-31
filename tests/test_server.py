import json
import os
import sys

import anyio
import pytest
from mcp import Client, StdioServerParameters, stdio_client

from every_tool import ANSWERS_WITHOUT_ROWS, EVERY_TOOL
from conftest import SAMPLE_FILES
from intune_readonly_mcp.config import load_settings
from intune_readonly_mcp.sample_graph import SampleGraph
from intune_readonly_mcp.server import create_server
from intune_readonly_mcp.session import Session
from intune_readonly_mcp.tenant_graph import TenantGraph

GUID = "11111111-1111-4111-8111-111111111111"


def list_tools():
    async def run():
        async with Client(create_server(load_settings({}))) as client:
            return (await client.list_tools()).tools

    return anyio.run(run)


def test_every_tool_is_covered_and_none_can_change_a_tenant():
    tools = list_tools()
    assert {tool.name for tool in tools} == set(EVERY_TOOL)
    assert len(tools) == 47
    assert [tool.name for tool in tools if not tool.annotations.read_only_hint] == ["process_local_files"]
    assert not any(tool.annotations.destructive_hint for tool in tools)
    assert all(tool.description for tool in tools)


@pytest.mark.parametrize("tool", EVERY_TOOL)
def test_every_tool_answers_with_sample_data(call, tool):
    result_file = call("list_devices", options={"save_file": True})["file"] if tool == "query_result_file" else ""
    arguments = json.dumps(EVERY_TOOL[tool]).replace("{local}", SAMPLE_FILES.replace("\\", "/")).replace("{result}", os.path.basename(result_file))
    answer = call(tool, **json.loads(arguments))
    if "result" in answer:
        assert answer["result"][0]["file"]
        return
    assert answer["source"] in ("sample", "local file")
    assert answer["summary"]
    assert (answer["rows"] == []) == (tool in ANSWERS_WITHOUT_ROWS)


def test_starts_over_stdio_with_sample_data(tmp_path):
    async def run():
        server = StdioServerParameters(
            command=sys.executable, args=["-I", "-m", "intune_readonly_mcp"], env={"INTUNE_MCP_OUTPUT_FOLDER": str(tmp_path)}
        )
        async with Client(stdio_client(server)) as client:
            return await client.call_tool("find_device", {"device": "PC-1001"})

    assert anyio.run(run).structured_content["source"] == "sample"


def test_settings_choose_the_tenant():
    single = {"INTUNE_MCP_CLIENT_ID": GUID, "INTUNE_MCP_TENANT_ID": GUID}
    ids = {"client_id": GUID, "tenant_id": GUID}
    several = {"INTUNE_MCP_ENVIRONMENTS": json.dumps({"Test": ids, "Production": ids})}
    assert isinstance(Session(load_settings({})).graph(None), SampleGraph)
    assert isinstance(Session(load_settings(single)).graph(None), TenantGraph)
    session = Session(load_settings(several))
    assert session.graph("test").environment == "Test"
    with pytest.raises(Exception, match="Say which environment"):
        session.graph(None)


@pytest.mark.parametrize("broken", [
    {"INTUNE_MCP_CLIENT_ID": GUID},
    {"INTUNE_MCP_CLIENT_ID": GUID, "INTUNE_MCP_TENANT_ID": "common"},
    {"INTUNE_MCP_ENVIRONMENTS": "[]"},
    {"INTUNE_MCP_ENVIRONMENTS": "{}"},
    {"INTUNE_MCP_ENVIRONMENTS": "not json"},
    {"INTUNE_MCP_ENVIRONMENTS": json.dumps(dict.fromkeys(["Prod (EU)", "Prod EU"], {"client_id": GUID, "tenant_id": GUID}))},
    {"INTUNE_MCP_ENVIRONMENTS": json.dumps({"\u0422\u0435\u0441\u0442": {"client_id": GUID, "tenant_id": GUID}})},
])
def test_broken_settings_stop_the_start(broken):
    with pytest.raises(SystemExit, match="INTUNE_MCP_CLIENT_ID"):
        load_settings(broken)
