"""Check Stratus MCP results and session headers with the locked client libraries."""

import asyncio
import socket
from unittest import mock

import anyio
import httpx
import pytest
import uvicorn
from fastmcp import Client
from mcp.types import CallToolResult, ImageContent, TextContent

from clients.stratus.stratus_agent import rollback_agent
from clients.stratus.stratus_utils.str_to_tool import get_client
from clients.stratus.tools import jaeger_tools, kubectl_tools
from mcp_server import kubectl_mcp_tools
from mcp_server.sregym_mcp_server import app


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


def test_kubectl_session_header_reaches_mcp_over_sse(monkeypatch):
    toolsets = {}
    for session_id in ("session-a", "session-b"):
        toolset = mock.Mock(action_stack=[])
        toolset.cmd_runner.exec_kubectl_cmd_safely.return_value = f"pods for {session_id}"
        toolset.rollback_tool.rollback.return_value = f"rolled back {session_id}"
        toolset.rollback_tool.action_stack = []
        toolsets[session_id] = toolset

    lookup = mock.Mock(side_effect=toolsets.__getitem__)
    monkeypatch.setattr(kubectl_mcp_tools, "get_tools", lookup)

    async def check_sessions():
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{listener.getsockname()[1]}"
            monkeypatch.setenv("MCP_SERVER_URL", url)
            monkeypatch.setenv("NO_PROXY", "127.0.0.1")
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none", timeout_graceful_shutdown=2))
            server_task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                with anyio.fail_after(10):
                    while not server.started:
                        if server_task.done():
                            await server_task
                            pytest.fail("MCP test server stopped before it was ready")
                        await asyncio.sleep(0.01)

                    for session_id in toolsets:
                        tool = kubectl_tools.ExecKubectlCmdSafely(get_client(session_id), session_id)
                        command = await tool._arun("kubectl get pods", "call-1")
                        assert command.update["messages"][0].content == f"pods for {session_id}"
                        rollback = await rollback_agent.perform_rollback(["kubectl get pods"], session_id)
                        assert rollback.rollback_stack == f"rolled back {session_id}, action_stack: []"
            finally:
                server.should_exit = True
                await asyncio.wait_for(server_task, timeout=5)

    asyncio.run(check_sessions())
    assert lookup.call_args_list == [mock.call("session-a")] * 2 + [mock.call("session-b")] * 2


@pytest.fixture
def jaeger_session(monkeypatch):
    session = mock.AsyncMock()
    session.__aenter__.return_value = session
    transport = mock.AsyncMock()
    transport.__aenter__.return_value = (mock.Mock(), mock.Mock())
    monkeypatch.setattr(jaeger_tools, "sse_client", lambda url: transport)
    monkeypatch.setattr(jaeger_tools, "ClientSession", lambda *streams: session)
    return session, transport


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (jaeger_tools.get_services, {}),
        (jaeger_tools.get_operations, {"service": "frontend"}),
        (jaeger_tools.get_dependency_graph, {"last_n_minutes": 30}),
        (jaeger_tools.get_traces, {"service": "frontend", "last_n_minutes": 30}),
    ],
    ids=["get_services", "get_operations", "get_dependency_graph", "get_traces"],
)
def test_jaeger_tools_return_all_text_blocks_once(jaeger_session, tool, arguments):
    session, _ = jaeger_session
    session.call_tool.return_value = CallToolResult(
        content=[
            TextContent(type="text", text="['cart']"),
            ImageContent(type="image", data="AA==", mimeType="image/png"),
            TextContent(type="text", text="['checkout']"),
        ],
        structuredContent={"result": "['cart']\n['checkout']"},
    )

    command = asyncio.run(tool.ainvoke({"name": tool.name, "args": arguments, "id": "call-1", "type": "tool_call"}))

    assert command.update["messages"][0].content == "['cart']\n['checkout']"
    session.call_tool.assert_awaited_once_with(tool.name, arguments=arguments or None)


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (CallToolResult(content=[]), "Error: Jaeger get_services returned no text."),
        (CallToolResult(content=[TextContent(type="text", text="[]")]), "[]"),
        (
            CallToolResult(content=[TextContent(type="text", text="upstream unavailable")], isError=True),
            "Error: Jaeger get_services failed. upstream unavailable",
        ),
    ],
)
def test_jaeger_empty_and_error_results(jaeger_session, response, expected):
    session, _ = jaeger_session
    session.call_tool.return_value = response

    command = asyncio.run(jaeger_tools.get_services.coroutine("call-1"))

    assert command.update["messages"][0].content == expected


@pytest.mark.parametrize("stage", ("initialize", "call_tool"))
def test_jaeger_timeout_returns_error_and_closes_transport(monkeypatch, jaeger_session, stage):
    session, transport = jaeger_session
    monkeypatch.setattr(jaeger_tools, "JAEGER_MCP_TIMEOUT_SECONDS", 0.01)

    async def stall(*args, **kwargs):
        await anyio.sleep_forever()

    getattr(session, stage).side_effect = stall

    command = asyncio.run(jaeger_tools.get_services.coroutine("call-1"))

    assert command.update["messages"][0].content == "Error: Jaeger get_services timed out after 0.01 seconds."
    session.__aexit__.assert_awaited_once()
    transport.__aexit__.assert_awaited_once()


def test_jaeger_transport_failure_returns_error(jaeger_session):
    session, _ = jaeger_session
    session.call_tool.side_effect = ExceptionGroup("SSE task failed", [httpx.ConnectError("disconnected")])

    command = asyncio.run(jaeger_tools.get_services.coroutine("call-1"))

    assert command.update["messages"][0].content == "Error: Jaeger get_services could not complete its MCP request."
