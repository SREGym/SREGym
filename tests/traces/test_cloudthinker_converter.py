"""Tests for the CloudThinker session -> ATIF conversion."""

import json
import shutil
from pathlib import Path

import atif
from atif.v2.documents import AtifTrajectoriesDocument

from atif_converter import detect_agent
from atif_converter.adapters import cloudthinker
from sregym.traces import convert
from sregym.traces.atif_v2 import root_entry, sregym_meta

FIXTURE = Path(__file__).parent / "fixtures" / "cloudthinker_run" / "cloudthinker_session.json"


def _canonical_run_dir(tmp_path: Path, tool: str = "cloudthinker_rca") -> Path:
    """Materialize the fixture under a canonical results/ path layout."""
    run_dir = tmp_path / "results" / "0917_1648" / tool / "service_port_conflict_hotel_reservation" / "run_1"
    run_dir.mkdir(parents=True)
    shutil.copy(FIXTURE, run_dir / "cloudthinker_session.json")
    return run_dir


def _session() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_detect_agent_reads_the_session_schema():
    assert detect_agent(FIXTURE) == "cloudthinker"


def test_convert_file_builds_sequential_steps():
    doc = cloudthinker.convert_file(FIXTURE)
    assert isinstance(doc, AtifTrajectoriesDocument)
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    root = root_entry(doc)
    assert root.trajectory.agent.name == "cloudthinker"
    assert root.trajectory.agent.model.name == "model:bedrock/global.anthropic.claude-opus-5"
    assert root.session_id == "service_port_conflict_hotel_reservation"
    assert [s.step_id for s in root.steps] == [1, 2, 3, 4]
    assert [s.source for s in root.steps] == ["user", "agent", "user", "agent"]
    assert root.trajectory.final_metrics.total_steps == 4
    assert root.steps[0].start_time == "2026-09-17T16:58:12.633256Z"


def test_agent_step_carries_reasoning_and_attached_tool_results():
    step = root_entry(cloudthinker.convert_file(FIXTURE)).steps[1]
    assert [c.type for c in step.content][:2] == ["reasoning", "text"]
    assert step.content[0].reasoning.text
    assert [a.name for a in step.actions] == ["computer_cli_read", "computer_cli_read"]
    assert [c.action_id for c in step.content if c.type == "action"] == [a.action_id for a in step.actions]
    action = step.actions[0]
    assert isinstance(action.arguments, dict) and action.arguments
    assert len(action.output) == 1 and action.output[0].text
    details = action.extensions[cloudthinker.CLOUDTHINKER_EXTENSION]
    assert details["reasoning"] == "Listing pods in the hotel reservation namespace"
    assert details["runtime_s"] == 0.0


def test_stage_metadata_is_in_its_own_extension_without_v1_compat(tmp_path):
    doc = cloudthinker.convert_file(FIXTURE)
    meta = root_entry(doc).trajectory.extensions[cloudthinker.CLOUDTHINKER_EXTENSION]
    assert [s["stage"] for s in meta["stages"]] == ["diagnosis", "mitigation"]
    assert meta["diagnosis_submitted_step"] == 2
    assert b"com.harborframework.v1" not in atif.dumps(doc)
    path = tmp_path / "trajectory.atif.jsonl"
    atif.dump(doc, path)
    assert atif.dumps(atif.load(path)) == atif.dumps(doc)


def test_convert_run_dispatches_the_lane_name(tmp_path):
    traj = convert.convert_run(_canonical_run_dir(tmp_path))
    assert traj is not None
    assert root_entry(traj).trajectory.agent.name == "cloudthinker"
    assert root_entry(traj).trajectory_id.endswith("cloudthinker_rca/service_port_conflict_hotel_reservation/run_1")

    sregym = sregym_meta(traj)
    assert sregym["application"] == "Hotel Reservation"
    stages = sregym["stages"]
    assert [stage["stage"] for stage in stages] == ["diagnosis", "mitigation"]
    # The mitigation turn resumes the diagnosis conversation, so the split comes
    # from the driver's row watermark and not from a second conversation.
    assert stages[0]["conversation_id"] == stages[1]["conversation_id"]
    assert [stages[0]["first_step"], stages[0]["last_step"]] == [1, 2]
    assert [stages[1]["first_step"], stages[1]["last_step"]] == [3, 4]
    assert sregym["diagnosis_submitted_step"] == 2
    assert sregym["selection"] == "model:bedrock/global.anthropic.claude-opus-5"


def test_single_stage_session_has_no_diagnosis_boundary(tmp_path):
    session = _session()
    session["stages"] = session["stages"][:1]
    session["conversations"][0]["records"] = session["conversations"][0]["records"][:5]
    run_dir = _canonical_run_dir(tmp_path)
    (run_dir / "cloudthinker_session.json").write_text(json.dumps(session), encoding="utf-8")

    traj = convert.convert_run(run_dir)
    assert traj is not None
    assert len(root_entry(traj).steps) == 2
    assert "diagnosis_submitted_step" not in sregym_meta(traj)


def test_missing_or_empty_session_is_non_fatal(tmp_path):
    run_dir = tmp_path / "results" / "b" / "cloudthinker_rca" / "problem" / "run_1"
    run_dir.mkdir(parents=True)
    assert convert.convert_run(run_dir) is None

    (run_dir / "cloudthinker_session.json").write_text(
        json.dumps({"schema": "cloudthinker_session/v1", "stages": [], "conversations": []}),
        encoding="utf-8",
    )
    assert convert.convert_run(run_dir) is None


def test_unreadable_session_is_non_fatal(tmp_path):
    run_dir = _canonical_run_dir(tmp_path)
    (run_dir / "cloudthinker_session.json").write_text("{not json", encoding="utf-8")
    assert convert.convert_run(run_dir) is None
