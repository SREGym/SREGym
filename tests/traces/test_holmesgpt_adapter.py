"""
Tests for the HolmesGPT -> ATIF v2 adapter.

The fixture was written by ``clients/holmesgpt`` running HolmesGPT 0.50.0 against a fake model and a
fake cluster: two stages, each with one bash call and a final answer.
"""

import json
import shutil
from pathlib import Path

import atif
import pytest

from atif_converter import detect_agent
from atif_converter.adapters import holmesgpt
from atif_converter.errors import ConversionFailedError
from sregym.traces import convert
from sregym.traces.atif_v2 import root_entry, sregym_meta

FIXTURE = Path(__file__).parent / "fixtures" / "holmesgpt_run" / holmesgpt.TRANSCRIPT_NAME


def _records():
    return [json.loads(line) for line in FIXTURE.read_text().splitlines()]


def test_detect_agent():
    assert detect_agent(FIXTURE) == "holmesgpt"


def test_one_step_per_prompt_and_model_call():
    doc = holmesgpt.convert_file(FIXTURE)
    root = root_entry(doc)

    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    assert root.trajectory.agent.version == "0.50.0"
    assert [step.source for step in root.steps] == ["system", "user", "agent", "agent", "user", "agent", "agent"]
    (action,) = root.steps[2].actions
    assert action.name == "bash"
    assert action.arguments["command"] == "kubectl get pods -n shop"
    assert "CrashLoopBackOff" in action.output[0].text
    assert root.trajectory.final_metrics.total_input_tokens == 40000
    assert root.trajectory.final_metrics.total_cache_read_tokens == 16000
    assert root.steps[2].metrics.cost_usd == pytest.approx(0.00069)
    assert root.trajectory.final_metrics.total_cost_usd == pytest.approx(0.00276)


def test_driver_submission_marks_the_stage_boundary(tmp_path):
    run_dir = tmp_path / "results" / "b" / "holmesgpt" / "network_policy_block" / "run_1"
    run_dir.parent.mkdir(parents=True)
    shutil.copytree(FIXTURE.parent, run_dir)

    meta = sregym_meta(convert.convert_run(run_dir))

    assert meta["diagnosis_submitted_step"] == 4
    assert [stage["outcome"] for stage in meta["stages"]] == ["answered", "answered"]


def test_run_stopped_during_a_tool_call_keeps_the_call():
    records = [r for r in _records() if r["type"] != "submit"][:4]
    root = root_entry(holmesgpt.convert_records(records))

    assert root.steps[-1].actions[0].output == []


@pytest.mark.parametrize("missing_first", [False, True])
def test_repeated_tool_ids_match_their_own_output(missing_first):
    records = _records()
    for record in records:
        message = record.get("message", {})
        for call in message.get("tool_calls", []):
            call["id"] = "call_0"
        if message.get("role") == "tool":
            message.update(tool_call_id="call_0", content=record["stage"])
    if missing_first:
        records.pop(4)
    root = root_entry(holmesgpt.convert_records(records))
    first, second = [action for step in root.steps for action in step.actions or []]
    assert first.action_id != second.action_id
    assert [part.text for part in first.output] == ([] if missing_first else ["diagnosis"])
    assert [part.text for part in second.output] == ["mitigation"]


def test_tool_id_reuse_after_missing_output_in_same_stage():
    records = _records()
    root = root_entry(holmesgpt.convert_records([*records[:4], *records[3:6]]))
    first, second = [action for step in root.steps for action in step.actions or []]
    assert first.output == []
    assert "CrashLoopBackOff" in second.output[0].text


def test_transcript_without_model_calls_fails():
    with pytest.raises(ConversionFailedError):
        holmesgpt.convert_records([r for r in _records() if r["type"] != "model_call"])
