import logging
from typing import Annotated

import anyio
import httpx
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.types import Command
from mcp import ClientSession, McpError
from mcp.client.sse import sse_client
from mcp.types import TextContent

from clients.stratus.configs.langgraph_tool_configs import LanggraphToolConfig
from clients.stratus.stratus_utils.truncate_by_token import truncate_to_tokens
from llm_backend.init_backend import get_llm_backend_for_agent

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("all.stratus.tools.jaeger")

langgraph_tool_config = LanggraphToolConfig()
# Bound the whole call, including setup. SSE keep-alives do not guarantee a tool reply.
JAEGER_MCP_TIMEOUT_SECONDS = 120


async def _run_jaeger_tool(
    name: str,
    tool_call_id: str,
    arguments: dict[str, str | int] | None = None,
    *,
    truncate: bool = False,
) -> Command:
    logger.info("Calling Jaeger MCP tool %s", name)
    try:
        with anyio.fail_after(JAEGER_MCP_TIMEOUT_SECONDS):
            async with (
                sse_client(url=langgraph_tool_config.jaeger_mcp_url) as streams,
                ClientSession(*streams) as session,
            ):
                await session.initialize()
                result = await session.call_tool(name, arguments=arguments)
    except* (httpx.HTTPError, McpError, anyio.BrokenResourceError, anyio.ClosedResourceError, anyio.EndOfStream) as exc:
        logger.warning("Jaeger MCP request for %s failed: %s", name, exc)
        text = f"Error: Jaeger {name} could not complete its MCP request."
    except* TimeoutError:
        logger.warning("Jaeger MCP request for %s timed out", name)
        text = f"Error: Jaeger {name} timed out after {JAEGER_MCP_TIMEOUT_SECONDS:g} seconds."
    else:
        text = "\n".join(part.text for part in result.content if isinstance(part, TextContent) and part.text)
        if result.isError:
            text = f"Error: Jaeger {name} failed." + (f" {text}" if text.strip() else "")
        elif not text.strip():
            text = f"Error: Jaeger {name} returned no text."
        elif truncate:
            truncated = truncate_to_tokens(text)
            text = truncated[0] if isinstance(truncated, tuple) else truncated

    return Command(update={"messages": [ToolMessage(content=text, tool_call_id=tool_call_id)]})


get_traces_docstring = """Get Jaeger traces for a given service in the last n minutes.

    Args:
        service (str): The name of the service for which to retrieve trace data.
        last_n_minutes (int): The time range (in minutes) to look back from the current time.
"""


@tool(description=get_traces_docstring)
async def get_traces(service: str, last_n_minutes: int, tool_call_id: Annotated[str, InjectedToolCallId]) -> Command:
    return await _run_jaeger_tool(
        "get_traces",
        tool_call_id,
        {"service": service, "last_n_minutes": last_n_minutes},
        truncate=True,
    )


def _summarize_traces(traces):
    logger.info("=== _summarize_traces called ===")

    system_prompt = """
        You are a tool for a Site Reliability Engineering team. Currently, the team faces an incident in the cluster and needs to fix it ASAP.
            Your job is to analyze and summarize given microservice traces, given in format of dictionaries.
            Read the given traces. Summarize the traces. Analyze what could be the root cause of the incident.
            Be succinct and concise. Include important traces that reflects the root cause of the incident in format of raw traces as strings, no need to prettify the json.
            DO NOT truncate the traces.

            Return your response in this format:
            SERVICE NAME: <insert service name>
            SUMMARY: <insert summary of traces>

            STRICTLY FOLLOW THIS FORMAT

            """
    llm = get_llm_backend_for_agent()
    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=traces),
    ]

    traces_summary = llm.inference(messages=messages, usage_type="tool")
    logger.info(f"Traces summary: {traces_summary}")
    return traces_summary


def _summarize_operations(operations):
    logger.info("=== _summarize_operations called ===")

    system_prompt = """
        You are a tool for a Site Reliability Engineering team. Currently, the team faces an incident in the cluster and needs to fix it ASAP.
            Your job is to analyze and summarize given microservice operations, given in format of dictionaries.
            Read the given operations. Summarize the operations. Analyze what could be the root cause of the incident.
            Be succinct and concise.

            Return your response in this format:
            SERVICE NAME: <insert service name>
            SUMMARY: <insert summary of operations>

            STRICTLY FOLLOW THIS FORMAT

            """
    llm = get_llm_backend_for_agent()
    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=operations),
    ]

    operations_summary = llm.inference(messages=messages, usage_type="tool")
    logger.info(f"Operations summary: {operations_summary}")
    return operations_summary


get_services_docstring = """
Retrieve the list of service names from the Grafana instance.

    Args:

    Returns:
        List[str]: A list of service names available in Grafana.
"""


@tool(description=get_services_docstring)
async def get_services(tool_call_id: Annotated[str, InjectedToolCallId]) -> Command:
    return await _run_jaeger_tool("get_services", tool_call_id)


get_operations_docstring = """
Query available operations for a specific service from the Grafana instance.

    Args:
        service (str): The name of the service whose operations should be retrieved.

    Returns:
        List[str]: A list of operation names associated with the specified service.
"""


@tool(description=get_operations_docstring)
async def get_operations(
    service: str,
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    return await _run_jaeger_tool("get_operations", tool_call_id, {"service": service})


get_dependency_graph_docstring = """
    Get service dependency graph from Jaeger's native dependencies API.
    Args:
        last_n_minutes (int): The time range (in minutes) to look back from the current time.
    Returns:
        str: JSON object representing the dependency graph.
"""


@tool(description=get_dependency_graph_docstring)
async def get_dependency_graph(
    last_n_minutes: int,
    tool_call_id: Annotated[str, InjectedToolCallId],
) -> Command:
    return await _run_jaeger_tool("get_dependency_graph", tool_call_id, {"last_n_minutes": last_n_minutes})
