"""
Tests for the mini-sre -> ATIF v2 adapter.

The fixture is a transcript written by ``clients/mini_sre/driver.py`` itself (in its
own tests, with a fake model): two stages, each ending in a submission by command.
"""

import json
import shutil
from pathlib import Path

import atif
import pytest
from atif.v2.documents import AtifTrajectoriesDocument

from atif_converter import detect_agent
from atif_converter.adapters import mini_sre
from atif_converter.errors import ConversionFailedError
from sregym.traces import convert
from sregym.traces.atif_v2 import root_entry, sregym_meta

FIXTURE = Path(__file__).parent / "fixtures" / "mini_sre_run" / "mini_sre_transcript.jsonl"
EXT = mini_sre.MINI_SRE_EXTENSION


def _convert(path: Path = FIXTURE) -> AtifTrajectoriesDocument:
    return mini_sre.convert_file(path)


def _assert_valid(doc):
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]


def test_detect_agent():
    assert detect_agent(FIXTURE) == "mini-sre"


def test_returns_valid_v2_document():
    doc = _convert()
    assert doc.meta.schema_version == "ATIF-v2.0"
    _assert_valid(doc)
    root = root_entry(doc)
    assert root.trajectory.agent.name == "mini-sre"
    assert root.trajectory.agent.version == "fake-1"
    assert root.trajectory.agent.model.name == "fake-model"
    assert root.session_id == "anon_test"
    assert root.trajectory.agent.extensions[EXT]["protocol"] == "mini"


def test_prompt_then_one_step_per_model_call():
    steps = root_entry(_convert()).steps
    assert [s.source for s in steps] == ["system", "user", "agent", "agent", "agent", "agent"]
    # The mini protocol is one command per reply, each becomes that step's only action.
    actions = [a for s in steps for a in s.actions]
    assert [a.action_id for a in actions] == ["diagnosis-1", "diagnosis-2", "mitigation-3", "mitigation-4"]
    assert all(a.name == "bash" for a in actions)
    assert actions[0].arguments == {"command": "kubectl get pods"}
    assert actions[0].output[0].text.startswith("<returncode>0</returncode>")
    assert actions[0].extensions[EXT]["exit_code"] == 0


def test_metrics_and_totals():
    root = root_entry(_convert())
    assert sum(1 for s in root.steps if s.metrics) == 4
    fm = root.trajectory.final_metrics
    assert fm.total_input_tokens == 400
    assert fm.total_output_tokens == 40
    assert fm.total_cache_read_tokens == 200
    assert fm.total_steps == 6
    assert fm.total_llm_calls == 4


def test_stages_and_submissions():
    meta = root_entry(_convert()).trajectory.extensions[EXT]
    assert meta["stages"] == [
        {"stage": "diagnosis", "reason": "submitted_by_command", "steps": 4},
        {"stage": "mitigation", "reason": "submitted_by_command", "steps": 6},
    ]
    assert meta["submissions"] == [{"stage": "diagnosis", "by": "command"}, {"stage": "mitigation", "by": "command"}]
    assert meta["return_code"] == 0


def test_reasoning_is_read_from_the_run_directory(tmp_path):
    shutil.copy(FIXTURE, tmp_path / FIXTURE.name)
    (tmp_path / "steps" / "step_02").mkdir(parents=True)
    (tmp_path / "steps" / "step_02" / "reasoning.txt").write_text("check the selector", encoding="utf-8")
    steps = root_entry(_convert(tmp_path / FIXTURE.name)).steps
    reasoning = [(s.step_id, c.reasoning.text) for s in steps for c in s.content if c.type == "reasoning"]
    assert reasoning == [(4, "check the selector")]


def test_cut_stream_and_refused_command(tmp_path):
    records = [
        {"type": "meta", "model": "m", "protocol": "mini", "submission_mode": "full"},
        {"type": "model_call", "stage": "diagnosis", "call": 1, "content": "go"},
        {
            "type": "command",
            "stage": "diagnosis",
            "command": "cat big.log",
            "exit_code": 1,
            "refused": True,
            "stdout": {"text": "abc", "chars": 9000, "sha256": "x", "stored_truncated": True},
        },
        {"type": "model_call", "stage": "diagnosis", "call": 2, "content": "no action here"},
    ]
    path = tmp_path / "mini_sre_transcript.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    doc = _convert(path)
    _assert_valid(doc)
    root = root_entry(doc)
    action = root.steps[0].actions[0]
    assert action.errored is True
    assert action.extensions[EXT]["streams"]["stdout"]["chars"] == 9000
    # A reply with no usable action is still a step, with no action.
    assert root.steps[1].actions == []
    # Without a session id the file name names the trajectory.
    assert root.trajectory_id == "mini_sre_transcript"


def test_transcript_without_model_calls_fails(tmp_path):
    path = tmp_path / "mini_sre_transcript.jsonl"
    path.write_text(json.dumps({"type": "meta", "protocol": "mini", "submission_mode": "full"}) + "\n")
    with pytest.raises(ConversionFailedError):
        _convert(path)


def test_dump_and_load_round_trip(tmp_path):
    doc = _convert()
    path = tmp_path / "trajectory.atif.jsonl"
    atif.dump(doc, path)
    assert atif.dumps(atif.load(path)) == atif.dumps(doc)
    assert b"com.harborframework.v1" not in atif.dumps(doc)


def test_convert_run_keeps_the_adapter_extension(tmp_path):
    run_dir = tmp_path / "results" / "b" / "mini-sre" / "service_port_conflict_hotel_reservation" / "run_1"
    run_dir.mkdir(parents=True)
    shutil.copy(FIXTURE, run_dir / FIXTURE.name)
    doc = convert.convert_run(run_dir)
    root = root_entry(doc).trajectory
    assert root_entry(doc).trajectory_id == "b/mini-sre/service_port_conflict_hotel_reservation/run_1"
    assert sregym_meta(doc)["problem_id"] == "service_port_conflict_hotel_reservation"
    assert EXT in root.extensions
