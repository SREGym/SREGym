import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pandas as pd
import pytest
from langchain_core.messages import AIMessage

from atif_converter.adapters import stratus
from clients.stratus.stratus_agent import base_agent, diagnosis_agent
from clients.stratus.stratus_agent.driver import driver
from llm_backend.usage_log import USAGE_LOG_PATH_ENV


def test_completed_run_adds_summary_usage_to_csv(monkeypatch, tmp_path):
    problem_id = "test_problem"
    monkeypatch.setenv("AGENT_LOGS_DIR", str(tmp_path))
    monkeypatch.setattr(driver, "resolve_problem_id", lambda: problem_id)

    async def fake_diagnosis_run(*, on_event=None):
        usage_record = {
            "usage_type": "summary",
            "input_tokens": 11,
            "output_tokens": 4,
            "total_tokens": 15,
            "duration_seconds": 0.25,
        }
        usage_log = os.environ[USAGE_LOG_PATH_ENV]
        with open(usage_log, "w", encoding="utf-8") as log_file:
            log_file.write(json.dumps(usage_record) + "\n")
        stats = {
            "input_tokens": 5,
            "output_tokens": 1,
            "total_tokens": 6,
            "time": "0.1",
            "steps": 1,
            "num_retry_attempts": "N/A",
            "rollback_stack": "N/A",
            "oracle_results": "N/A",
        }
        return stats, SimpleNamespace(values={"submitted": True}), []

    async def fake_stage_switch(**kwargs):
        return "diagnosis" if kwargs["current_stage"] == "setup" else "done"

    monkeypatch.setattr(driver, "diagnosis_with_localization_task_main", fake_diagnosis_run)
    monkeypatch.setattr(driver, "generate_run_summary", lambda *_args: "summary")
    monkeypatch.setattr(driver, "wait_for_stage_switch", fake_stage_switch)
    monkeypatch.setattr(driver, "save_combined_trajectory", lambda *_args, **_kwargs: None)

    asyncio.run(driver.main())

    output = pd.read_csv(tmp_path / f"{problem_id}_stratus_output.csv")
    assert output["agent_name"].tolist() == ["diagnosis_agent", "run_summary"]
    assert output["total_tokens"].tolist() == [6, 15]
    assert output["token_metrics_version"].tolist() == [2, 2]


@pytest.mark.parametrize("remaining", [None, 50])
def test_driver_saves_diagnosis_without_usage_and_only_waits_after_submit(monkeypatch, tmp_path, remaining):
    monkeypatch.setenv("AGENT_LOGS_DIR", str(tmp_path))
    monkeypatch.setattr(driver, "resolve_problem_id", lambda: "test_problem")
    monkeypatch.setattr(driver, "get_app_info", lambda: {"app_name": "test", "descriptions": "app", "namespace": "ns"})
    monkeypatch.setattr(diagnosis_agent, "get_agent_deadline", lambda: remaining)
    monkeypatch.setattr(base_agent, "monotonic", lambda: 0)
    answer = AIMessage("", tool_calls=[{"name": "submit_tool", "args": {"ans": "DNS failure."}, "id": "t"}])
    replies = [answer] if remaining else [AIMessage("Checking."), AIMessage("Still checking.")]
    llm = SimpleNamespace(inference=Mock(side_effect=replies))
    monkeypatch.setattr(diagnosis_agent, "get_llm_backend_for_agent", lambda: llm)
    submit = AsyncMock()
    monkeypatch.setattr(base_agent, "manual_submit_tool", submit)
    poll = AsyncMock(side_effect=["diagnosis", "done"])
    monkeypatch.setattr(driver, "wait_for_stage_switch", poll)
    summary = Mock(return_value="summary")
    monkeypatch.setattr(driver, "generate_run_summary", summary)

    asyncio.run(driver.main())

    expected = remaining is not None
    assert poll.await_count == 1 + int(expected)
    assert summary.call_count == submit.await_count == int(expected)
    (path,) = tmp_path.glob("*_stratus_agent_trajectory.jsonl")
    assert json.loads(path.read_text().splitlines()[-1])["submitted"] is expected
    meta = stratus.convert_file(path).trajectories[0].trajectory.extensions[stratus.STRATUS_EXTENSION]
    assert meta["submitted"] is expected
    assert ("diagnosis_submitted_step" in meta) is expected
    assert pd.read_csv(tmp_path / "test_problem_stratus_output.csv")["total_tokens"].isna().all()


def test_driver_checkpoints_completed_turns_before_an_interrupted_call(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_LOGS_DIR", str(tmp_path))
    monkeypatch.setattr(driver, "resolve_problem_id", lambda: "test_problem")
    monkeypatch.setattr(driver, "get_app_info", lambda: {"app_name": "test", "descriptions": "app", "namespace": "ns"})
    monkeypatch.setattr(driver, "wait_for_stage_switch", AsyncMock(return_value="diagnosis"))
    monkeypatch.setattr(diagnosis_agent, "get_agent_deadline", lambda: None)
    llm = SimpleNamespace(inference=Mock(side_effect=[AIMessage("Checking DNS."), TimeoutError("interrupted")]))
    monkeypatch.setattr(diagnosis_agent, "get_llm_backend_for_agent", lambda: llm)
    with pytest.raises(TimeoutError, match="interrupted"):
        asyncio.run(driver.main())

    (path,) = tmp_path.glob("*_stratus_agent_trajectory.jsonl")
    final = json.loads(path.read_text().splitlines()[-1])
    assert not final["submitted"]
    assert "Checking DNS." in [msg["content"] for msg in final["messages"]]
    trace = stratus.convert_file(path).trajectories[0].trajectory
    assert not trace.extensions[stratus.STRATUS_EXTENSION]["submitted"]
