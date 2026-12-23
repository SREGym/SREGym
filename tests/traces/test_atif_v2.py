"""Tests for writing and reading SREGym trajectories as ATIF v2 (trajectory.atif.jsonl)."""

import csv
import json
import shutil
from datetime import datetime
from pathlib import Path

import atif
import pytest
from atif.v2.documents import AtifTrajectoriesDocument, TrajectoryWithSteps
from atif.v2.models import AgentMetadata, DocumentMeta, Step, Trajectory

from atif_converter import convert
from sregym.traces import atif_v2, export, postprocess, store
from sregym.viewer.catalog import Catalog
from sregym.viewer.reader import field_value

FIXTURES = Path(__file__).parent / "fixtures"

# One raw log per agent adapter, as in tests/traces/test_convert.py.
AGENT_LOGS = {
    "claudecode": "claudecode_run/sessions/**/*.jsonl",
    "codex": "codex_run/sessions/**/*.jsonl",
    "copilot": "copilot_run_real/*.jsonl",
    "gemini": "gemini_run/sessions/**/*.jsonl",
    "opencode": "opencode_run/sessions/**/*.json",
    "stratus": "stratus_run/*.jsonl",
    "cloudthinker": "cloudthinker_run/*.json",
    "mini-sre": "mini_sre_run/*.jsonl",
}


def _v2_doc(agent: str) -> AtifTrajectoriesDocument:
    log = next(FIXTURES.glob(AGENT_LOGS[agent]))
    return convert(log, agent=agent)


def _v1_payload(agent: str) -> dict:
    (trajectory,) = atif.downgrade_to_v1(_v2_doc(agent))
    return trajectory.to_json_dict()


def _comparable(value):
    """Drop empty fields and compare timestamps as times: v2 may write UTC as ``Z`` instead of ``+00:00``."""
    if isinstance(value, dict):
        return {
            k: (datetime.fromisoformat(v) if k == "timestamp" and isinstance(v, str) else _comparable(v))
            for k, v in value.items()
            if v is not None
        }
    if isinstance(value, list):
        return [_comparable(v) for v in value]
    return value


def _run_dir(tmp_path: Path) -> Path:
    run_dir = tmp_path / "results" / "0629_1125" / "claudecode" / "service_port_conflict_hotel_reservation" / "run_1"
    run_dir.parent.mkdir(parents=True)
    shutil.copytree(FIXTURES / "claudecode_run", run_dir)
    return run_dir


@pytest.mark.parametrize("agent", sorted(AGENT_LOGS))
def test_v2_file_round_trip_loses_nothing(tmp_path, agent):
    payload = _v1_payload(agent)
    doc = atif_v2.to_v2(payload)
    path = tmp_path / atif_v2.V2_FILENAME

    atif.dump(doc, path)

    assert atif.validate_document(doc) == []
    assert _comparable(atif_v2.load_v1(path).to_json_dict()) == _comparable(payload)


@pytest.mark.parametrize("agent", sorted(AGENT_LOGS))
def test_converted_v2_document_survives_write_and_read(tmp_path, agent):
    doc = _v2_doc(agent)
    path = tmp_path / atif_v2.V2_FILENAME

    atif_v2.write_v2(doc, path)

    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    assert atif.dumps(atif.load(path)) == atif.dumps(doc)


@pytest.mark.parametrize(
    ("agent", "call_count", "reasoning", "cache_write"),
    [
        ("claudecode", 13, None, 17710),
        ("codex", 21, 2942, None),
        ("copilot", 0, None, None),
        ("gemini", 35, 6748, None),
        ("opencode", 13, 2388, 0),
        ("stratus", 22, None, None),
        ("cloudthinker", 2, None, None),
        ("mini-sre", 4, 20, None),
    ],
)
def test_native_v2_keeps_usage_in_the_viewer_and_sqlite(tmp_path, agent, call_count, reasoning, cache_write):
    path = tmp_path / atif_v2.V2_FILENAME
    doc = _v2_doc(agent)
    atif_v2.write_v2(doc, path)

    catalog = Catalog(tmp_path)
    (run,) = catalog.runs()
    assert run.error is None
    projection = catalog.load(run.key).trajectory
    db = tmp_path / "traces.db"
    tid = store.ingest_trajectory_file(path, db)
    assert tid
    stored = store.get(tid, db)
    assert stored is not None
    assert atif.dumps(stored) == atif.dumps(atif_v2.load_v2(path))
    stored_root = atif_v2.root_entry(stored).trajectory
    namespace = f"org.sregym.{agent.replace('-', '_')}"
    # The viewer still shows the v1 projection's call count until it reads v2.
    assert sum(step.llm_call_count or 0 for step in projection.steps) == call_count
    (run_row,) = export.iter_rows(db, "runs")
    assert (run_row["total_reasoning_tokens"], run_row["total_cache_write_tokens"]) == (reasoning, cache_write)
    assert stored_root.final_metrics is not None
    assert stored_root.final_metrics.total_reasoning_tokens == reasoning
    assert stored_root.final_metrics.total_cache_write_tokens == cache_write
    if agent == "mini-sre":
        step = next(step for step in projection.steps if step.source == "agent")
        assert json.loads(field_value(step, "extra"))["stage"] == "diagnosis"
        assert stored_root.extensions[namespace]["stages"][0]["stage"] == "diagnosis"
        assert stored_root.agent.extensions[namespace]["protocol"] == "mini"
        assert step.observation.results[0].extra["exit_code"] == 0
    if agent == "copilot":
        assert stored_root.extensions[namespace]["result"]["exitCode"] == 0


def test_forked_codex_rollout_passes_through_writer_and_reader(tmp_path):
    run_dir = tmp_path / "results" / "b" / "codex" / "problem" / "run_1"
    sessions = run_dir / "sessions" / "logs"
    sessions.mkdir(parents=True)
    source = next(FIXTURES.glob(AGENT_LOGS["codex"]))
    found_session_meta = False
    with source.open(encoding="utf-8") as original, (sessions / source.name).open("w", encoding="utf-8") as fork:
        for line in original:
            event = json.loads(line)
            if event["type"] == "session_meta":
                found_session_meta = True
                event["payload"]["forked_from_id"] = "external-session"
            fork.write(json.dumps(event) + "\n")
    assert found_session_meta
    (run_dir / "problem_results.csv").write_text(
        "problem_id,attempt,run_status\nproblem,1,complete\n", encoding="utf-8"
    )

    path = postprocess.write_trajectory(run_dir)

    assert path is not None
    doc = atif.load(path)
    assert atif.validate_document(doc) == []
    root = atif_v2.root_entry(doc)
    assert root.trajectory.parent_trajectory_id == "external-session"
    assert root.trajectory.parent_reason == "fork"
    assert root.trajectory.status == "completed"
    (preview,) = doc.meta.manifest.trajectories
    assert preview.trajectory.status == root.trajectory.status
    assert atif_v2.sregym_meta(doc)["problem_id"] == "problem"
    assert store.ingest_trajectory_file(path, tmp_path / "traces.db") == root.trajectory_id


@pytest.mark.parametrize(
    ("result", "status"),
    [
        ({"run_status": "complete", "Diagnosis.success": "True"}, "completed"),
        ({"run_status": "complete", "Diagnosis.success": "False"}, "completed"),
        ({"run_status": "incomplete", "incomplete_reason": "agent_timeout"}, "failed"),
        ({"run_status": "complete", "timed_out": "True"}, "failed"),
        ({"run_status": "incomplete", "incomplete_reason": "agent_exited_before_all_stages_completed"}, "failed"),
        ({"run_status": "incomplete", "agent_return_code": "-9"}, "failed"),
        ({"run_status": "incomplete", "incomplete_reason": "unscored_stage_results"}, None),
        ({"run_status": "incomplete", "incomplete_reason": "cleanup_failed"}, None),
        ({"run_status": "complete", "problem_id": "another_problem"}, None),
        ({"run_status": "complete", "attempt": 2}, None),
        (None, None),
    ],
)
def test_written_file_uses_the_matching_attempt_outcome(tmp_path, result, status):
    run_dir = _run_dir(tmp_path)
    if result is not None:
        row = {"problem_id": run_dir.parent.name, "attempt": 1, **result}
        with (run_dir / f"{run_dir.parent.name}_results.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(row))
            writer.writeheader()
            writer.writerow(row)

    out = postprocess.write_trajectory(run_dir)

    doc = atif.load(out)
    (root,) = doc.trajectories
    (preview,) = doc.meta.manifest.trajectories
    assert preview.trajectory_id == root.trajectory_id
    assert preview.trajectory.status == root.trajectory.status == status
    assert len(root.steps) == len(atif_v2.load_v1(out).steps)


@pytest.mark.parametrize("malformed", [True, False], ids=["malformed", "duplicate"])
def test_invalid_or_ambiguous_result_leaves_status_unset(tmp_path, malformed):
    run_dir = _run_dir(tmp_path)
    problem = run_dir.parent.name
    rows = '"unterminated\n' if malformed else f"{problem},1,complete\n" * 2
    (run_dir / f"{problem}_results.csv").write_text("problem_id,attempt,run_status\n" + rows, encoding="utf-8")

    out = postprocess.write_trajectory(run_dir)

    assert atif.load(out).trajectories[0].trajectory.status is None


def test_root_outcome_does_not_mark_subagent_completed():
    root = _v1_payload("codex")
    root["trajectory_id"] = "root"
    root["subagent_trajectories"] = [
        {
            "schema_version": root["schema_version"],
            "session_id": "worker",
            "trajectory_id": "worker",
            "agent": root["agent"],
            "steps": [{"step_id": 1, "source": "agent", "message": "Still running"}],
        },
    ]

    baseline = atif_v2.to_v2(root)
    doc = atif_v2.to_v2(root, outcome="completed")

    assert len(doc.trajectories) == 2
    root_entry, child_entry = doc.trajectories
    assert root_entry.trajectory.status == "completed"
    assert child_entry.trajectory.parent_trajectory_id == "root"
    assert child_entry.trajectory.status == baseline.trajectories[1].trajectory.status
    assert {entry.trajectory_id: entry.trajectory.status for entry in doc.meta.manifest.trajectories} == {
        entry.trajectory_id: entry.trajectory.status for entry in doc.trajectories
    }


def test_write_failure_is_logged_not_raised(tmp_path, monkeypatch):
    run_dir = _run_dir(tmp_path)

    def broken_dump(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(atif_v2.atif, "write_records", broken_dump)

    assert postprocess.write_trajectory(run_dir) is None
    assert not (run_dir / atif_v2.V2_FILENAME).exists()


def test_failed_rewrite_leaves_previous_v2_file_readable(tmp_path, monkeypatch):
    run_dir = _run_dir(tmp_path)
    path = postprocess.write_trajectory(run_dir)
    original = path.read_bytes()

    def fail_replace(*args, **kwargs):
        raise OSError("simulated atomic replacement failure")

    monkeypatch.setattr(atif.codec.os, "replace", fail_replace)

    assert postprocess.write_trajectory(run_dir) is None
    assert path.read_bytes() == original
    assert atif_v2.load_v1(path).steps
    assert not list(run_dir.glob(".trajectory.atif.jsonl.*.tmp"))


@pytest.mark.parametrize("limit", ["max_line_bytes", "max_document_bytes", "max_total_bytes"])
def test_export_that_exceeds_read_limits_keeps_previous_file(tmp_path, monkeypatch, caplog, limit):
    run_dir = _run_dir(tmp_path)
    path = postprocess.write_trajectory(run_dir)
    original = path.read_bytes()
    size = max(map(len, original.split(b"\n"))) if limit == "max_line_bytes" else len(original)

    with monkeypatch.context() as patch:
        patch.setattr(atif_v2, "_READ_LIMITS", atif.ReadLimits(**{limit: size - 1}))
        assert postprocess.write_trajectory(run_dir) is None

    assert f"{size - 1}-byte limit" in caplog.text
    assert path.read_bytes() == original
    assert atif_v2.load_v1(path).steps
    assert not list(run_dir.glob(".trajectory.atif.jsonl.*.tmp"))


def test_native_v2_opens_in_the_viewer_and_round_trips_through_the_store(tmp_path):
    doc = AtifTrajectoriesDocument(
        meta=DocumentMeta(schema_version="ATIF-v2.0", document_type="trajectories"),
        trajectories=[
            TrajectoryWithSteps(
                trajectory_id="native",
                trajectory=Trajectory(agent=AgentMetadata(name="native-adapter", version="1"), status="completed"),
                steps=[
                    Step(
                        step_id=1,
                        source="agent",
                        content=[
                            {"type": "text", "text": "Read the logs"},
                            {"type": "action", "action_id": "a1"},
                        ],
                        actions=[
                            {
                                "action_id": "a1",
                                "name": "get_logs",
                                "arguments": {"component": "frontend"},
                                "output": [{"type": "text", "text": "All clear"}],
                            },
                        ],
                        metrics={"input_tokens": 10, "output_tokens": 5},
                    ),
                ],
            ),
        ],
    )
    path = tmp_path / atif_v2.V2_FILENAME
    atif.dump(doc, path)

    assert atif.validate_document(atif.load(path)) == []
    catalog = Catalog(tmp_path)
    (run,) = catalog.runs()
    assert run.error is None
    projection = catalog.load(run.key).trajectory
    assert projection.schema_version == "ATIF-v1.8"

    db = tmp_path / "traces.db"
    assert store.ingest_trajectory_file(path, db) == "native"
    stored = store.get("native", db)
    assert atif.dumps(stored) == atif.dumps(atif.load(path))
    (step,) = atif_v2.root_entry(stored).steps
    assert step.content[0].text == "Read the logs"
    assert step.actions[0].arguments == {"component": "frontend"}
    assert step.actions[0].output[0].text == "All clear"
    assert (step.metrics.input_tokens, step.metrics.output_tokens) == (10, 5)


def test_invalid_v2_step_ids_are_rejected_before_projection(tmp_path):
    payload = _v1_payload("codex")
    payload["trajectory_id"] = "duplicate-steps"
    doc = atif_v2.to_v2(payload)
    steps = doc.trajectories[0].steps
    steps[1].step_id = steps[0].step_id
    path = tmp_path / atif_v2.V2_FILENAME
    atif.dump(doc, path)

    with pytest.raises(ValueError, match="non-contiguous-step-id"):
        atif_v2.load_v1(path)
    (run,) = Catalog(tmp_path).runs()
    assert run.status == "Invalid trace"
    assert "non-contiguous-step-id" in run.error
    db = tmp_path / "traces.db"
    assert store.ingest_trajectory_file(path, db) is None
    assert not db.exists()


def test_large_codex_tool_result_round_trips_through_writer_and_readers(tmp_path):
    run_dir = tmp_path / "results" / "batch" / "codex" / "test_fault" / "run_1"
    sessions = run_dir / "sessions" / "fixture"
    sessions.mkdir(parents=True)
    output = "x" * (17 * 1024 * 1024)
    events = [
        {"type": "session_meta", "payload": {"id": "large-tool-result", "cli_version": "1"}},
        {
            "type": "response_item",
            "payload": {"type": "function_call", "call_id": "1", "name": "read_logs", "arguments": "{}"},
        },
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "1", "output": output}},
    ]
    with (sessions / "session.jsonl").open("w", encoding="utf-8") as stream:
        for event in events:
            stream.write(json.dumps(event) + "\n")

    path = postprocess.write_trajectory(run_dir)

    assert path is not None
    assert 16 * 1024 * 1024 < path.stat().st_size < 64 * 1024 * 1024
    catalog = Catalog(run_dir)
    (run,) = catalog.runs()
    assert run.error is None
    trajectory = catalog.load(run.key).trajectory
    db = tmp_path / "trace.db"
    tid = store.ingest_trajectory_file(path, db)
    assert tid is not None
    assert trajectory.steps[0].observation.results[0].content == output
    assert atif_v2.root_entry(store.get(tid, db)).steps[0].actions[0].output[0].text == output


def test_load_v1_rejects_a_v1_file(tmp_path):
    path = tmp_path / atif_v2.V2_FILENAME
    path.write_text(json.dumps(_v1_payload("codex")), encoding="utf-8")

    with pytest.raises((ValueError, atif.AtifError)):
        atif_v2.load_v1(path)


# Run-directory name (the agent the suite launched) -> fixture folder.
RUN_FIXTURES = {
    "claudecode": "claudecode_run",
    "codex": "codex_run",
    "copilot": "copilot_run_real",
    "gemini": "gemini_run",
    "opencode": "opencode_run",
    "stratus": "stratus_run",
    "cloudthinker_rca": "cloudthinker_run",
    "mini-sre": "mini_sre_run",
}


@pytest.mark.parametrize("agent", sorted(RUN_FIXTURES))
def test_store_ingests_written_runs(tmp_path, agent):
    """Every agent's run is written, keeps the run id, and is stored"""
    problem = "service_port_conflict_hotel_reservation"
    run_dir = tmp_path / "results" / "0629_1125" / agent / problem / "run_1"
    run_dir.parent.mkdir(parents=True)
    shutil.copytree(FIXTURES / RUN_FIXTURES[agent], run_dir)
    out = postprocess.write_trajectory(run_dir)
    db = tmp_path / "traces.db"

    (stored_id,) = store.ingest_tree(tmp_path / "results", db)

    assert stored_id == f"0629_1125/{agent}/{problem}/run_1"
    stored = store.get(stored_id, db)
    assert atif_v2.sregym_meta(stored)["problem_id"] == problem
    assert atif.dumps(stored) == atif.dumps(atif.load(out))
