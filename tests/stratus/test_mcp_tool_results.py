"""
Stratus must read kubectl MCP results through the real fastmcp client.

Other Stratus tests replace these calls with fakes, so they cannot notice when
fastmcp changes what Client.call_tool returns.
"""

import asyncio
from unittest import mock

import pytest
from fastmcp import Client
from mcp.types import CallToolResult, TextContent

from clients.stratus.stratus_agent import rollback_agent
from clients.stratus.tools import jaeger_tools, kubectl_tools
from mcp_server import kubectl_mcp_tools


@pytest.fixture
def kubectl_toolset(monkeypatch):
    toolset = mock.Mock(action_stack=[])
    toolset.cmd_runner.exec_kubectl_cmd_safely.return_value = "NAME\npod-a"
    toolset.rollback_tool.rollback.return_value = "rolled back"
    toolset.rollback_tool.action_stack = "[]"
    monkeypatch.setattr(kubectl_mcp_tools, "extract_session_id", lambda ctx: "session-1")
    monkeypatch.setattr(kubectl_mcp_tools, "get_tools", lambda ssid: toolset)
    return toolset


def test_kubectl_tool_returns_the_command_output(kubectl_toolset):
    tool = mock.Mock(_client=Client(kubectl_mcp_tools.kubectl_mcp))

    text = asyncio.run(
        kubectl_tools._call_mcp_with_retry(tool, "exec_kubectl_cmd_safely", {"cmd": "kubectl get pods"}, max_retries=0)
    )

    assert text == "NAME\npod-a"


def test_rollback_records_the_tool_output(kubectl_toolset, monkeypatch):
    monkeypatch.setattr(rollback_agent, "get_client", lambda session_id: Client(kubectl_mcp_tools.kubectl_mcp))

    result = asyncio.run(rollback_agent.perform_rollback(["kubectl delete pod pod-a"], "session-1"))

    kubectl_toolset.rollback_tool.rollback.assert_called_once()
    assert result.rollback_stack == "rolled back, action_stack: []"


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (jaeger_tools.get_services, {}),
        (jaeger_tools.get_operations, {"service": "frontend"}),
        (jaeger_tools.get_dependency_graph, {"last_n_minutes": 30}),
    ],
    ids=["get_services", "get_operations", "get_dependency_graph"],
)
def test_jaeger_tools_return_only_the_text(monkeypatch, tool, arguments):
    """Newer MCP servers also send the result as structuredContent. The model should see it once."""
    result = CallToolResult(
        content=[TextContent(type="text", text="['cart']")], structuredContent={"result": "['cart']"}
    )
    session = mock.AsyncMock()
    session.__aenter__.return_value = session
    session.call_tool.return_value = result
    transport = mock.AsyncMock()
    transport.__aenter__.return_value = (mock.Mock(), mock.Mock())
    monkeypatch.setattr(jaeger_tools, "sse_client", lambda url: transport)
    monkeypatch.setattr(jaeger_tools, "ClientSession", lambda *streams: session)

    command = asyncio.run(tool.ainvoke({"name": tool.name, "args": arguments, "id": "call-1", "type": "tool_call"}))

    assert command.update["messages"][0].content == "['cart']"
