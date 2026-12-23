"""Edge-case coverage for the Codex session-JSONL adapter.

These build tiny synthetic session logs (a few JSONL lines each) to exercise
branches the real-run fixture may not hit: the false-positive submission
substring, the real submission envelope, orphan function_call_output, unknown
event types, and empty sessions dir.
"""

import json
from pathlib import Path

import atif
import pytest
from atif.v2.documents import AtifTrajectoriesDocument

from atif_converter.adapters import codex
from sregym.traces import convert, postprocess, store
from sregym.traces.atif_v2 import root_entry, sregym_meta


def _write_session(run_dir: Path, records: list[dict]) -> None:
    """Materialize ``records`` as a Codex session log under ``run_dir/sessions/``."""
    sessions = run_dir / "sessions" / "rollout-20260101000000"
    sessions.mkdir(parents=True, exist_ok=True)
    with (sessions / "session.jsonl").open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


def _session_file(run_dir: Path) -> Path:
    return run_dir / "sessions" / "rollout-20260101000000" / "session.jsonl"


def _session_meta(session_id: str = "sess-1", cli_version: str = "0.1.0") -> dict:
    return {
        "type": "session_meta",
        "payload": {
            "id": session_id,
            "cli_version": cli_version,
            "originator": "codex",
        },
    }


def _turn_context(model: str = "gpt-5") -> dict:
    return {
        "type": "turn_context",
        "payload": {"model": model, "turn_id": "turn-1"},
    }


def _turn_started(turn_id: str = "turn-1") -> dict:
    return {"type": "event_msg", "payload": {"type": "turn_started", "turn_id": turn_id}}


def _reasoning(text: str) -> dict:
    return {
        "type": "response_item",
        "timestamp": "2026-01-01T00:00:00Z",
        "payload": {
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": text}],
        },
    }


def _assistant_message(text: str, *, ts: str = "2026-01-01T00:00:01Z") -> dict:
    return {
        "type": "response_item",
        "timestamp": ts,
        "payload": {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        },
    }


def _user_message(text: str, *, ts: str = "2026-01-01T00:00:00Z") -> dict:
    return {
        "type": "response_item",
        "timestamp": ts,
        "payload": {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        },
    }


def _function_call(call_id: str, name: str, arguments: dict, *, ts: str = "2026-01-01T00:00:02Z") -> dict:
    return {
        "type": "response_item",
        "timestamp": ts,
        "payload": {
            "type": "function_call",
            "call_id": call_id,
            "name": name,
            "arguments": json.dumps(arguments),
        },
    }


def _function_call_output(call_id: str, output: str, *, ts: str = "2026-01-01T00:00:03Z") -> dict:
    return {
        "type": "response_item",
        "timestamp": ts,
        "payload": {
            "type": "function_call_output",
            "call_id": call_id,
            "output": output,
        },
    }


def _token_count(
    *,
    prompt: int = 100,
    completion: int = 10,
    cached: int = 0,
    total: int = 110,
    ts: str = "2026-01-01T00:00:04Z",
) -> dict:
    return {
        "type": "event_msg",
        "timestamp": ts,
        "payload": {
            "type": "token_count",
            "info": {
                "last_token_usage": {
                    "input_tokens": prompt,
                    "output_tokens": completion,
                    "cached_input_tokens": cached,
                    "reasoning_output_tokens": 0,
                    "total_tokens": total,
                },
                "total_token_usage": {
                    "input_tokens": prompt,
                    "output_tokens": completion,
                    "cached_input_tokens": cached,
                    "reasoning_output_tokens": 0,
                    "total_tokens": total,
                },
            },
        },
    }


def _canonical_run_dir(tmp_path: Path) -> Path:
    return tmp_path / "results" / "b" / "codex" / "p_hotel_reservation" / "run_1"


@pytest.mark.parametrize(
    ("earlier_count", "reported", "expected"),
    [
        (False, {"input_tokens": 2100, "output_tokens": 320, "cached_input_tokens": 1040}, (2100, 320, 1040, None)),
        (True, {"input_tokens": 160, "output_tokens": 27, "reasoning_output_tokens": 4}, (160, 27, None, 4)),
        (False, {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}, (0, 0, 0, None)),
        (False, {"input_tokens": True, "output_tokens": -1}, (60, 7, 0, 0)),
        (False, {"input_tokens": 5, "cached_input_tokens": 6}, (60, 7, 0, 0)),
        (False, None, (60, 7, 0, 0)),
    ],
    ids=["resumed", "two-counts-one-step", "zero", "malformed", "inconsistent", "no-cumulative-count"],
)
def test_final_metrics_use_reported_cumulative_usage(tmp_path, earlier_count, reported, expected):
    run_dir = _canonical_run_dir(tmp_path)
    events = [_session_meta(), _turn_context(), _turn_started(), _assistant_message("Inspecting.")]
    if earlier_count:
        events.append(_token_count(prompt=100, completion=20, total=120))
    count = _token_count(prompt=60, completion=7, total=67)
    count["payload"]["info"]["total_token_usage"] = reported
    events.extend([count, {"type": "event_msg", "payload": {"type": "token_count", "info": None}}])
    _write_session(run_dir, events)

    path = postprocess.write_trajectory(run_dir)

    assert path is not None
    doc = atif.load(path)
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    root = root_entry(doc)
    (session,) = doc.sessions
    (preview,) = doc.meta.manifest.sessions
    for final in (root.trajectory.final_metrics, session.session.final_metrics, preview.session.final_metrics):
        assert (
            final.total_input_tokens,
            final.total_output_tokens,
            final.total_cache_read_tokens,
            final.total_reasoning_tokens,
        ) == expected
        assert final.total_steps == len(root.steps)
    # Run totals must not overwrite the SDK's per-step counts.
    assert root.steps[-1].metrics.input_tokens == 60

    db = tmp_path / "traces.db"
    tid = store.ingest_trajectory_file(path, db)
    stored = store.get(tid, db)
    final = stored.final_metrics
    assert (
        final.total_prompt_tokens,
        final.total_completion_tokens,
        final.total_cached_tokens,
        (final.extra or {}).get("reasoning_tokens"),
    ) == expected


def test_no_sessions_returns_none(tmp_path):
    """Without a sessions/ dir, the adapter returns None gracefully."""
    run_dir = _canonical_run_dir(tmp_path)
    run_dir.mkdir(parents=True)
    assert codex.convert_file(_session_file(run_dir)) is None


def test_empty_sessions_dir_returns_none(tmp_path):
    """sessions/ dir exists but has no .jsonl files -> None."""
    run_dir = _canonical_run_dir(tmp_path)
    (run_dir / "sessions").mkdir(parents=True)
    assert codex.convert_file(_session_file(run_dir)) is None


def test_unknown_event_types_are_skipped_gracefully(tmp_path):
    """Unknown event types should be silently skipped, not raise."""
    run_dir = _canonical_run_dir(tmp_path)
    run_dir.mkdir(parents=True)
    _write_session(
        run_dir,
        [
            _session_meta(),
            _turn_context(),
            _turn_started(),
            _reasoning("Plan the fix."),
            _assistant_message("Running a command."),
            _function_call("call_1", "shell", {"command": "echo hi"}),
            _function_call_output("call_1", "hi"),
            _token_count(),
            # An unknown event type should not break conversion.
            {"type": "some_future_event", "payload": {"foo": "bar"}},
            _assistant_message("Done."),
            _token_count(prompt=150, completion=5, total=155),
        ],
    )
    traj = codex.convert_file(_session_file(run_dir))
    assert isinstance(traj, AtifTrajectoriesDocument)
    assert root_entry(traj).trajectory.agent.name == "codex"
    agent_steps = [s for s in root_entry(traj).steps if s.source == "agent"]
    assert len(agent_steps) == 2


def test_orphan_function_call_output_becomes_tool_step(tmp_path):
    """A function_call_output without a matching function_call still converts."""
    run_dir = _canonical_run_dir(tmp_path)
    run_dir.mkdir(parents=True)
    _write_session(
        run_dir,
        [
            _session_meta(),
            _turn_context(),
            _turn_started(),
            _assistant_message("Inspecting."),
            _function_call_output("orphan_1", "stale output"),
            _token_count(),
        ],
    )
    traj = codex.convert_file(_session_file(run_dir))
    assert isinstance(traj, AtifTrajectoriesDocument)
    # The orphan output creates its own tool_call step within the same API call group.
    actions = [a for s in root_entry(traj).steps for a in s.actions or []]
    assert [a.action_id for a in actions] == ["orphan_1"]


def test_real_submission_envelope_is_detected_as_boundary(tmp_path):
    """The conductor submit-response envelope in tool output marks the boundary."""
    run_dir = _canonical_run_dir(tmp_path)
    run_dir.mkdir(parents=True)
    _write_session(
        run_dir,
        [
            _session_meta(),
            _turn_context(),
            _turn_started(),
            _reasoning("Diagnosing."),
            _assistant_message("Submitting diagnosis."),
            _function_call(
                "call_1",
                "shell",
                {"command": "curl -sS -X POST http://host/submit -d '{}'"},
            ),
            _function_call_output(
                "call_1",
                '{"status":"200","message":"Submission received"}',
            ),
            _token_count(),
        ],
    )
    traj = convert.convert_run(run_dir)
    assert isinstance(traj, AtifTrajectoriesDocument)
    sregym = sregym_meta(traj)
    # The diagnosis_submitted_step should be set (step containing the submit output).
    assert "diagnosis_submitted_step" in sregym
    boundary = sregym["diagnosis_submitted_step"]
    step = next(s for s in root_entry(traj).steps if s.step_id == boundary)
    blob = " ".join(part.text or "" for action in step.actions or [] for part in action.output or [])
    assert "Submission received" in blob


def test_submission_substring_in_tool_output_is_not_a_boundary(tmp_path):
    """A bare phrase 'Submission received' without the JSON envelope is ignored."""
    run_dir = _canonical_run_dir(tmp_path)
    run_dir.mkdir(parents=True)
    _write_session(
        run_dir,
        [
            _session_meta(),
            _turn_context(),
            _turn_started(),
            _assistant_message("Checking old logs."),
            _function_call("call_1", "shell", {"command": "grep x log"}),
            _function_call_output("call_1", "old log: Submission received earlier"),
            _token_count(),
        ],
    )
    traj = convert.convert_run(run_dir)
    assert isinstance(traj, AtifTrajectoriesDocument)
    sregym = sregym_meta(traj)
    # No structured envelope -> no boundary detected.
    assert "diagnosis_submitted_step" not in sregym


def test_round_trip_through_model_validate(tmp_path):
    """The trajectory produced must round-trip through Trajectory.model_validate."""
    run_dir = _canonical_run_dir(tmp_path)
    run_dir.mkdir(parents=True)
    _write_session(
        run_dir,
        [
            _session_meta(),
            _turn_context(),
            _turn_started(),
            _reasoning("Plan."),
            _assistant_message("Running a command."),
            _function_call("call_1", "shell", {"command": "pwd"}),
            _function_call_output("call_1", "/workspace"),
            _token_count(),
        ],
    )
    traj = codex.convert_file(_session_file(run_dir))
    assert isinstance(traj, AtifTrajectoriesDocument)
    # Round-trip: serialize -> parse -> serialize.
    path = tmp_path / "trajectory.atif.jsonl"
    atif.dump(traj, path)
    assert atif.dumps(atif.load(path)) == atif.dumps(traj)


def test_missing_model_name_does_not_crash(tmp_path):
    """If no turn_context with model is present, model_name is None."""
    run_dir = _canonical_run_dir(tmp_path)
    run_dir.mkdir(parents=True)
    _write_session(
        run_dir,
        [
            _session_meta(),
            _turn_started(),
            _assistant_message("Hello."),
            _token_count(),
        ],
    )
    traj = codex.convert_file(_session_file(run_dir))
    assert isinstance(traj, AtifTrajectoriesDocument)
    assert root_entry(traj).trajectory.agent.model is None
