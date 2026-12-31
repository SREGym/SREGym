"""Edge-case coverage for the Claude Code adapter + convert dispatch.

These build tiny synthetic session logs (a few JSONL lines each) to exercise
branches the large golden fixture never hits: the false-positive submission
substring, the no-submission path, orphan tool_results, multiple session dirs,
and unreadable/malformed lines.
"""

import json
from pathlib import Path

import atif
import pytest

from atif_converter.adapters import claudecode
from sregym.traces import convert, postprocess, store
from sregym.traces.atif_v2 import root_entry, sregym_meta


def _write_session(run_dir: Path, records: list[dict], *, project: str = "-app") -> None:
    """Materialize ``records`` as a Claude session log under ``run_dir``."""
    logs = run_dir / "sessions" / "projects" / project
    logs.mkdir(parents=True, exist_ok=True)
    with (logs / "session.jsonl").open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")


def _session_file(run_dir: Path, project: str = "-app") -> Path:
    return run_dir / "sessions" / "projects" / project / "session.jsonl"


def _assistant(msg_id: str, content: list[dict], *, ts: str, usage: dict | None = None) -> dict:
    return {
        "type": "assistant",
        "uuid": f"a-{msg_id}-{ts}",
        "timestamp": ts,
        "sessionId": "sess",
        "version": "9.9.9",
        "message": {
            "id": msg_id,
            "role": "assistant",
            "model": "claude-sonnet-4-6",
            "content": content,
            "usage": usage or {"input_tokens": 1, "output_tokens": 2},
        },
    }


def _tool_result(call_id: str, content: str | dict, *, ts: str, is_error: bool = False) -> dict:
    return {
        "type": "user",
        "uuid": f"u-{call_id}-{ts}",
        "timestamp": ts,
        "sessionId": "sess",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": call_id,
                    "content": content,
                    "is_error": is_error,
                }
            ],
        },
        "toolUseResult": {"stdout": content, "stderr": "", "interrupted": False, "isImage": False},
    }


@pytest.mark.parametrize(
    "content",
    [
        "old log line: Submission received earlier",
        {"message": "old log line: Submission received earlier"},
        {"stdout": "Submission received"},
    ],
    ids=["text", "data-unrelated-message", "data-unrelated-field"],
)
def test_submission_substring_in_tool_output_is_not_a_boundary(tmp_path, content):
    # An agent greps a prior log that merely *contains* the phrase. This must
    # NOT be treated as a submission boundary (no structured envelope).
    run_dir = tmp_path / "results" / "b" / "claudecode" / "p_hotel_reservation" / "run_1"
    run_dir.mkdir(parents=True)
    _write_session(
        run_dir,
        [
            _assistant(
                "m1",
                [{"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "grep x log"}}],
                ts="2026-06-29T05:00:00.000Z",
            ),
            _tool_result("c1", content, ts="2026-06-29T05:00:01.000Z"),
        ],
    )
    traj = convert.convert_run(run_dir)
    assert traj is not None
    assert "diagnosis_submitted_step" not in sregym_meta(traj)


@pytest.mark.parametrize(
    ("content", "part_type"),
    [
        ('{"status":"200","message":"Submission received"}', "text"),
        ({"status": "accepted", "message": "Submission received", "stage": "diagnosis"}, "data"),
    ],
    ids=["text", "data"],
)
def test_real_submission_envelope_is_detected(tmp_path, content, part_type):
    run_dir = tmp_path / "results" / "b" / "claudecode" / "p_hotel_reservation" / "run_1"
    run_dir.mkdir(parents=True)
    _write_session(
        run_dir,
        [
            _assistant(
                "m1",
                [{"type": "tool_use", "id": "c1", "name": "Bash", "input": {"command": "curl submit"}}],
                ts="2026-06-29T05:00:00.000Z",
            ),
            _tool_result(
                "c1",
                content,
                ts="2026-06-29T05:00:01.000Z",
            ),
        ],
    )
    path = postprocess.write_trajectory(run_dir)
    assert path is not None
    doc = atif.load(path)
    assert root_entry(doc).steps[0].actions[0].output[0].type == part_type
    assert sregym_meta(doc)["diagnosis_submitted_step"] == 1
    db = tmp_path / "traces.db"
    tid = store.ingest_trajectory_file(path, db)
    assert sregym_meta(store.get(tid, db))["diagnosis_submitted_step"] == 1


def test_no_submission_still_has_complete_sregym_meta(tmp_path):
    # Even with no submission, extra.sregym must be assembled from a single
    # source and carry the path-derived keys (regression guard for the
    # "extra only set inside the boundary branch" bug).
    run_dir = tmp_path / "results" / "0629_x" / "claudecode" / "p_social_network" / "run_2"
    run_dir.mkdir(parents=True)
    _write_session(
        run_dir,
        [_assistant("m1", [{"type": "text", "text": "thinking..."}], ts="2026-06-29T05:00:00.000Z")],
    )
    traj = convert.convert_run(run_dir)
    sregym = sregym_meta(traj)
    assert sregym["problem_id"] == "p_social_network"
    assert sregym["application"] == "Social Network"
    assert sregym["run"] == 2
    assert "diagnosis_submitted_step" not in sregym


@pytest.mark.parametrize("tool", ["claudecode", "claudecode_radar"])
def test_resumed_session_publishes_last_valid_cumulative_cost(tmp_path, tool):
    run_dir = tmp_path / "results" / "b" / tool / "problem" / "run_1"
    _write_session(run_dir, [_assistant("m1", [{"type": "text", "text": "Done."}], ts="2026-06-29T05:00:00Z")])
    (run_dir / "claude-code.txt").write_text(
        '{"type":"result","session_id":"sess","total_cost_usd":2.20}\n'
        '{"type":"result","session_id":"sess","total_cost_usd":2.25}\n'
        '{"type":"result","session_id":"sess","total_cost_usd":2.30}\n'
        '{"type":"assistant","total_cost_usd":42}\n'
        '{"type":"result","total_cost_usd":-1}\n'
        '{"type":"result","total_cost_usd":"NaN"}\n'
        '{"type":"result","total_cost_usd":false}\n'
        '{"type":"result","session_id":"sess","total_cost_usd":"unavailable"}\n'
        '{"type":"result","session_id":"sess","total_cost_usd":null}\n'
        "Resuming session...\n"
        '{"type":"result","session_id":"sess","total_cost_usd":',
        encoding="utf-8",
    )

    doc = atif.load(postprocess.write_trajectory(run_dir))
    assert root_entry(doc).trajectory.final_metrics.total_cost_usd == 2.30
    assert doc.sessions[0].session.final_metrics.total_cost_usd == 2.30
    assert doc.meta.manifest.sessions[0].session.final_metrics.total_cost_usd == 2.30


@pytest.mark.parametrize("cost", [None, 0.0])
def test_session_distinguishes_missing_cost_from_zero(tmp_path, cost):
    run_dir = tmp_path / "results" / "b" / "claudecode" / "problem" / "run_1"
    _write_session(run_dir, [_assistant("m1", [{"type": "text", "text": "Done."}], ts="2026-06-29T05:00:00Z")])
    (run_dir / "claude-code.txt").write_text(json.dumps({"type": "result", "total_cost_usd": cost}), encoding="utf-8")
    assert root_entry(convert.convert_run(run_dir)).trajectory.final_metrics.total_cost_usd == cost


def test_published_cost_survives_a_session_without_usage(tmp_path):
    run_dir = tmp_path / "results" / "b" / "claudecode" / "problem" / "run_1"
    event = _assistant("m1", [{"type": "text", "text": "Done."}], ts="2026-06-29T05:00:00Z")
    del event["message"]["usage"]
    _write_session(run_dir, [event])
    (run_dir / "claude-code.txt").write_text('{"type":"result","total_cost_usd":0.125}\n', encoding="utf-8")

    path = postprocess.write_trajectory(run_dir)

    doc = atif.load(path)
    assert atif.validate_document(doc) == []
    root = root_entry(doc)
    assert root.trajectory.final_metrics.total_cost_usd == 0.125
    assert root.trajectory.final_metrics.total_steps == 1
    assert root.trajectory.final_metrics.total_input_tokens is None
    (session,) = doc.sessions
    (preview,) = doc.meta.manifest.sessions
    assert session.session.final_metrics.total_cost_usd == preview.session.final_metrics.total_cost_usd == 0.125
    db = tmp_path / "traces.db"
    tid = store.ingest_trajectory_file(path, db)
    assert root_entry(store.get(tid, db)).trajectory.final_metrics.total_cost_usd == 0.125


def _assert_valid(doc):
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]


def test_orphan_tool_result_becomes_a_step(tmp_path):
    # A tool_result whose tool_use never appeared (e.g. replayed after
    # compaction) but that carries a tool name is preserved as a synthetic step.
    run_dir = tmp_path / "results" / "b" / "claudecode" / "kubelet_crash" / "run_1"
    run_dir.mkdir(parents=True)
    _write_session(
        run_dir,
        [
            _assistant("m1", [{"type": "text", "text": "hi"}], ts="2026-06-29T05:00:00.000Z"),
            {
                "type": "user",
                "uuid": "orphan-1",
                "timestamp": "2026-06-29T05:00:01.000Z",
                "sessionId": "sess",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "ghost",
                            "name": "Bash",
                            "content": "orphan output",
                            "is_error": False,
                        }
                    ],
                },
            },
        ],
    )
    traj = claudecode.convert_file(_session_file(run_dir))
    assert traj is not None
    _assert_valid(traj)
    ghost = [a for s in root_entry(traj).steps for a in s.actions or [] if a.action_id == "ghost"]
    assert len(ghost) == 1
    assert ghost[0].output[0].text == "orphan output"
