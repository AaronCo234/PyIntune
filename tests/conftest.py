import json
import os
from importlib.resources import files

import anyio
import pytest
from mcp import Client

from intune_readonly_mcp import sample_graph
from intune_readonly_mcp.config import load_settings
from intune_readonly_mcp.sample_data import build_store
from intune_readonly_mcp.server import create_server

SAMPLE_FILES = str(files("intune_readonly_mcp").joinpath("sample_files"))


class Caller:
    def __init__(self, folder):
        self.folder = folder
        self.local = folder / "local"
        self.local.mkdir()
        self.output = folder / "output"
        self.environment = {}

    def raw(self, tool, **arguments):
        settings = load_settings({
            **self.environment,
            "INTUNE_MCP_OUTPUT_FOLDER": str(self.output),
            "INTUNE_MCP_LOCAL_FOLDERS": os.pathsep.join([SAMPLE_FILES, str(self.local)]),
        })

        async def send():
            async with Client(create_server(settings)) as client:
                return await client.call_tool(tool, arguments)

        return anyio.run(send)

    def __call__(self, tool, **arguments):
        result = self.raw(tool, **arguments)
        assert not result.is_error, result.content[0].text
        return result.structured_content or {"result": [json.loads(block.text) for block in result.content]}

    def error(self, tool, **arguments):
        result = self.raw(tool, **arguments)
        assert result.is_error
        return result.content[0].text


@pytest.fixture
def call(tmp_path):
    return Caller(tmp_path)


@pytest.fixture
def store(monkeypatch):
    data = build_store()
    monkeypatch.setattr(sample_graph, "build_store", lambda: data)
    return data
