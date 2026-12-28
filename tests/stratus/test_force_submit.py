"""force_submit must hand the submit tool a plain string.

Reasoning models (Gemini 3.x, Claude with extended thinking) return
``AIMessage.content`` as a list of ``thinking``/``text`` blocks. The MCP
``submit`` tool validates ``ans: str``; passing the list raised a pydantic
ValidationError, which crashed the agent process and recorded ``no_submission``
(SREGym-Lite run of internal_traffic_policy_local_astronomy_shop).
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import requests
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.constants import END

from clients.stratus.stratus_agent import base_agent, diagnosis_agent
from clients.stratus.stratus_agent.base_agent import message_text
from clients.stratus.stratus_agent.diagnosis_agent import DiagnosisAgent
from clients.stratus.stratus_agent.mitigation_agent import MitigationAgent

_BLOCKS = [
    {"type": "thinking", "thinking": "Let me reason about this."},
    {"type": "text", "text": "The root cause is internalTrafficPolicy=Local on service/recommendation."},
]


def test_message_text_flattens_block_lists():
    assert message_text(_BLOCKS) == "The root cause is internalTrafficPolicy=Local on service/recommendation."
    assert message_text("  plain  ") == "plain"
    assert message_text(["a", {"type": "text", "text": "b"}]) == "a\nb"
    assert message_text(None) == ""


def _agent(responses, cls=DiagnosisAgent):
    return cls(
        llm=SimpleNamespace(inference=Mock(side_effect=responses)),
        max_step=20,
        sync_tools=[],
        async_tools=[],
        submit_tool=SimpleNamespace(name="submit"),
    )


def test_force_submit_flattens_plain_text_fallback(monkeypatch):
    submitted = {}

    async def fake_submit(ans, *, stage):
        submitted["ans"] = ans
        submitted["stage"] = stage

    monkeypatch.setattr(base_agent, "manual_submit_tool", fake_submit)
    # First call: model answers without a tool call. Second call: block-list text.
    agent = _agent([AIMessage(content="I am not done yet."), AIMessage(content=_BLOCKS)])

    result = asyncio.run(agent.force_submit({"messages": []}))

    assert result["submitted"] is True
    assert submitted["stage"] == "diagnosis"
    assert isinstance(submitted["ans"], str)
    assert submitted["ans"] == "The root cause is internalTrafficPolicy=Local on service/recommendation."


def test_force_submit_uses_submit_tool_call_when_present(monkeypatch):
    submitted = {}

    async def fake_submit(ans, *, stage):
        submitted["ans"] = ans

    monkeypatch.setattr(base_agent, "manual_submit_tool", fake_submit)
    tool_call = {"name": "submit", "args": {"ans": "service/recommendation misconfigured"}, "id": "c1"}
    agent = _agent([AIMessage(content="", tool_calls=[tool_call])])

    asyncio.run(agent.force_submit({"messages": []}))

    assert submitted["ans"] == "service/recommendation misconfigured"


def test_only_unsubmitted_diagnosis_text_gets_one_reminder():
    agent = _agent([])
    plain_ai = AIMessage(content="Root cause is a NetworkPolicy blocking ingress.")

    state = {"messages": [plain_ai], "submitted": False, "num_steps": 4}
    assert agent.should_continue(state) == "remind"
    assert agent.should_continue({**state, "reminded": True}) == END
    assert agent.should_continue({"messages": [plain_ai], "submitted": True}) == END
    assert agent.should_continue({"messages": [HumanMessage(content="hi")], "submitted": False}) == END

    tool_ai = AIMessage(content="", tool_calls=[{"name": "get_pods", "args": {}, "id": "c1"}])
    assert agent.should_continue({"messages": [tool_ai], "submitted": False}) == "tool_node"


@pytest.mark.parametrize(
    "reply",
    [
        AIMessage(content="  "),
        AIMessage(content=[_BLOCKS[0]]),
        AIMessage(content=[{"type": "text", "text": None}]),
        AIMessage(content="Server side error"),
        AIMessage(content="Checking...", invalid_tool_calls=[{"name": "get_pods", "args": "{", "id": "bad"}]),
        AIMessage(content="Checking...", additional_kwargs={"function_call": {"name": "get_pods"}}),
        AIMessage(content="Checking...", additional_kwargs={"tool_calls": [{"id": "bad"}]}),
        AIMessage(content=["Checking...", {"type": "tool_use", "name": "get_pods"}]),
        AIMessage(content=["Checking...", {"type": "tool_call", "name": "get_pods"}]),
    ],
)
def test_no_early_submission_without_a_plain_answer(reply):
    assert _agent([]).should_continue({"messages": [reply], "submitted": False}) == END


def test_plain_mitigation_does_not_claim_step_limit_or_submission():
    agent = _agent([], MitigationAgent)
    state = {"messages": [AIMessage(content="Still checking.")], "submitted": False, "num_steps": 0}
    assert agent.should_continue(state) == END
    assert agent.next_turn({**state, "num_steps": agent.max_step}) == "force_submit"


def test_unavailable_time_budget_keeps_normal_diagnosis(monkeypatch):
    monkeypatch.setattr(requests, "get", Mock(side_effect=requests.Timeout()))
    monkeypatch.setattr(diagnosis_agent, "get_llm_backend_for_agent", Mock())
    agent, _, _ = diagnosis_agent.build_default_diagnosis_agent()
    assert agent.next_turn({"num_steps": 0, "submitted": False}) == "call_model"


def test_forced_submission_failure_propagates_without_retry(monkeypatch):
    submit = AsyncMock(side_effect=RuntimeError("rejected"))
    monkeypatch.setattr(base_agent, "manual_submit_tool", submit)
    state = {"messages": [], "num_steps": 20, "submitted": False}
    reply = AIMessage("", tool_calls=[{"name": "submit", "args": {"ans": "Ingress blocked."}, "id": "t"}])
    with pytest.raises(RuntimeError, match="rejected"):
        asyncio.run(_agent([reply]).force_submit(state))
    submit.assert_awaited_once()
    assert not state["submitted"]


@pytest.mark.parametrize("args", [{}, {"ans": " "}, {"ans": {"bogus": True}}, {"ans": "Server side error"}])
def test_unusable_forced_call_is_recorded_but_not_replayed(monkeypatch, args):
    submit = AsyncMock()
    monkeypatch.setattr(base_agent, "manual_submit_tool", submit)
    call = {"name": "submit", "args": args, "id": "c1"}
    agent = _agent([AIMessage(content="", tool_calls=[call]), AIMessage(content="Final answer")])
    result = asyncio.run(agent.force_submit({"messages": [], "num_steps": agent.max_step}))

    submit.assert_awaited_once_with(ans="Final answer", stage="diagnosis")
    assert len(agent.llm.inference.call_args.kwargs["messages"]) == 1
    error = result["messages"][2]
    assert isinstance(error, ToolMessage)
    assert error.tool_call_id == "c1"
    assert error.status == "error"
    assert result["messages"][-1].content == "Final answer"


@pytest.mark.parametrize("content", ["", "Server side error", [_BLOCKS[0]]])
def test_no_phantom_submission_when_step_limit_has_no_answer(monkeypatch, content):
    submit = AsyncMock()
    monkeypatch.setattr(base_agent, "manual_submit_tool", submit)
    agent = _agent([AIMessage(content=""), AIMessage(content=content)])
    result = asyncio.run(agent.force_submit({"messages": [], "num_steps": agent.max_step}))
    submit.assert_not_awaited()
    assert not result["submitted"]


def test_unparsed_call_is_not_replayed_and_model_failure_without_an_answer_propagates(monkeypatch):
    submit = AsyncMock()
    monkeypatch.setattr(base_agent, "manual_submit_tool", submit)
    reply = AIMessage("Checking...", additional_kwargs={"function_call": {"name": "get_pods"}})
    agent = _agent([reply, TimeoutError()])
    with pytest.raises(TimeoutError):
        asyncio.run(agent.force_submit({"messages": [HumanMessage("Diagnose")], "num_steps": agent.max_step}))
    assert reply not in agent.llm.inference.call_args.kwargs["messages"]
    submit.assert_not_awaited()
