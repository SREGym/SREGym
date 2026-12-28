"""Exercise diagnosis submission through the graph, raw trajectory and ATIF export."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command

from atif_converter.adapters import stratus
from clients.stratus.stratus_agent import base_agent
from clients.stratus.stratus_agent.diagnosis_agent import DiagnosisAgent
from clients.stratus.stratus_agent.driver.driver import save_combined_trajectory


class _Inspector:
    name = "inspect"

    async def ainvoke(self, call):
        return Command(update={"messages": [ToolMessage("Observed", tool_call_id=call["id"])]})


def _inspect(index=0):
    return AIMessage("", tool_calls=[{"name": "inspect", "args": {}, "id": f"inspect-{index}"}])


def _run(monkeypatch, tmp_path, responses, answer, *, max_step=1, deadline=None, expire_on_last=False):
    submit = AsyncMock(return_value="Submitted")
    monkeypatch.setattr(base_agent, "manual_submit_tool", submit)
    inference = Mock(side_effect=[*responses, AssertionError("Unexpected model call after the final answer")])
    if expire_on_last:
        monkeypatch.setattr(base_agent, "monotonic", lambda: deadline if inference.call_count >= len(responses) else 0)

    async def accept(call):
        await submit(ans=call["args"]["ans"], stage="diagnosis")
        return Command(update={"submitted": True, "messages": [ToolMessage("Submitted", tool_call_id=call["id"])]})

    submit_tool = SimpleNamespace(name="submit_tool", ainvoke=accept)
    agent = DiagnosisAgent(
        deadline=deadline,
        llm=SimpleNamespace(inference=inference),
        max_step=max_step,
        sync_tools=[],
        async_tools=[_Inspector(), submit_tool],
        submit_tool=submit_tool,
    )
    agent.build_agent()
    last, events = asyncio.run(agent.arun([HumanMessage("Diagnose the outage.")]))
    if answer is None:
        submit.assert_not_awaited()
    else:
        submit.assert_awaited_once_with(ans=answer, stage="diagnosis")
    assert inference.call_count == len(responses)
    assert last.values["submitted"] is (answer is not None)

    path = save_combined_trajectory([{"stage": "diagnosis", "events": events}], "test", tmp_path)
    final = json.loads(path.read_text().splitlines()[-1])
    assert final["submitted"] is (answer is not None)
    trajectory = stratus.convert_file(path).trajectories[0]
    return final["messages"], [step for step in trajectory.steps if step.source == "agent"]


def _submit(answer):
    return AIMessage("", tool_calls=[{"name": "submit_tool", "args": {"ans": answer}, "id": "submit"}])


@pytest.mark.parametrize(
    ("deadline", "responses"),
    [
        (90, [_submit("late")]),
        (30, [_submit("late")]),
        (30, [AIMessage("draft")]),
        (30, [AIMessage("draft"), AIMessage("late")]),
    ],
)
def test_late_reply_is_recorded_without_submitting_or_retrying(monkeypatch, tmp_path, deadline, responses):
    messages, steps = _run(monkeypatch, tmp_path, responses, None, deadline=deadline, expire_on_last=True)
    assert [m["content"] for m in messages if m["type"] == "AIMessage"] == [r.content for r in responses]
    assert len(steps) == len(responses)


@pytest.mark.parametrize("keep_investigating", [False, True])
def test_early_text_gets_a_reminder_not_an_automatic_submission(monkeypatch, tmp_path, keep_investigating):
    answer = "NetworkPolicy blocked ingress."
    responses = [_inspect(i) for i in range(4)] + [AIMessage("I suspect DNS.")]
    if keep_investigating:
        responses.append(_inspect(4))
    responses.append(_submit(answer))
    messages, steps = _run(monkeypatch, tmp_path, responses, answer, max_step=20)

    _, reminder = [msg["content"] for msg in messages if msg["type"] == "HumanMessage"]
    assert "continue" in reminder.lower() and "submit_tool" in reminder
    assert [action.name for step in steps for action in step.actions] == ["inspect"] * (4 + keep_investigating) + [
        "submit_tool"
    ]


def test_ignored_reminder_does_not_loop_or_grade_a_progress_update(monkeypatch, tmp_path):
    _run(monkeypatch, tmp_path, [AIMessage("Investigating."), AIMessage("Still checking.")], None, max_step=20)


def test_near_deadline_after_plain_text_asks_only_for_a_final_answer(monkeypatch, tmp_path):
    times = iter([100])
    monkeypatch.setattr(base_agent, "monotonic", lambda: next(times, 140))
    messages, _ = _run(monkeypatch, tmp_path, [AIMessage("Checking."), _submit("DNS")], "DNS", deadline=200)
    assert "time" in messages[-3]["content"].lower()
    assert "continue investigating" not in str(messages).lower()


def test_time_limit_requests_a_final_answer_before_another_investigation(monkeypatch, tmp_path):
    times = iter([100])
    monkeypatch.setattr(base_agent, "monotonic", lambda: next(times, 101))
    messages, _ = _run(monkeypatch, tmp_path, [_inspect(), _submit("DNS")], "DNS", max_step=20, deadline=161)
    assert "time" in messages[-3]["content"].lower()
    assert "step limit" not in messages[-3]["content"].lower()


def test_deadline_checked_at_start_and_never_extended(monkeypatch, tmp_path):
    monkeypatch.setattr(base_agent, "monotonic", lambda: 100)
    messages, _ = _run(monkeypatch, tmp_path, [_submit("DNS")], "DNS", max_step=20, deadline=159)
    assert "time" in messages[1]["content"].lower()
    _run(monkeypatch, tmp_path, [], None, max_step=20, deadline=100)


def test_step_limit_preserves_submit_call_result_and_usage(monkeypatch, tmp_path):
    answer = "DNS failure."
    call = {"name": "submit_tool", "id": "submit-1", "args": {"ans": answer}}
    usage = {"input_tokens": 20, "output_tokens": 5, "total_tokens": 25}
    response = AIMessage("", tool_calls=[call], usage_metadata=usage)
    messages, steps = _run(monkeypatch, tmp_path, [_inspect(), response], answer)

    request, result = messages[-2:]
    assert request["type"] == "AIMessage"
    assert request["tool_calls"] == response.tool_calls
    assert request["usage_metadata"] == usage
    assert result["type"] == "ToolMessage"
    assert result["tool_call_id"] == call["id"]
    (action,) = steps[-1].actions
    assert (action.action_id, action.name, action.arguments) == (call["id"], call["name"], call["args"])
    assert action.output[0].text == result["content"]
    assert (steps[-1].metrics.input_tokens, steps[-1].metrics.output_tokens) == (20, 5)


def test_step_limit_preserves_both_plain_fallback_generations(monkeypatch, tmp_path):
    first, answer = "I need another check.", "The database is unreachable."
    responses = [_inspect(), AIMessage(first), AIMessage(answer)]
    messages, steps = _run(monkeypatch, tmp_path, responses, answer)

    assert [m["content"] for m in messages if m["type"] == "AIMessage"] == ["", first, answer]
    assert [step.content[0].text for step in steps[1:]] == [first, answer]
    assert [action.name for step in steps for action in step.actions] == ["inspect"]


@pytest.mark.parametrize("call_id", ["same-id", None])
def test_forced_submission_links_only_the_accepted_call_to_success(monkeypatch, tmp_path, call_id):
    calls = [{"name": "submit_tool", "args": {"ans": answer}, "id": call_id} for answer in ("first", "second")]
    _, steps = _run(monkeypatch, tmp_path, [_inspect(), AIMessage("", tool_calls=calls)], "first")
    first, second = steps[-1].actions
    assert first.action_id != second.action_id
    assert "Submission complete" in first.output[0].text
    assert "not executed" in second.output[0].text


def test_malformed_text_block_does_not_prevent_export(monkeypatch, tmp_path):
    reply = AIMessage([{"type": "text", "text": {"unexpected": True}}, {"type": "text", "text": "Visible"}])
    _, steps = _run(monkeypatch, tmp_path, [reply, _submit("Confirmed")], "Confirmed")
    assert "Visible" in steps[0].content[0].text
