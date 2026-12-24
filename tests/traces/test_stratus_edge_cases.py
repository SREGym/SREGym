"""Edge-case coverage for the Stratus -> ATIF v2 adapter."""

import json
from pathlib import Path

import atif
import pytest

from atif_converter.adapters import stratus
from atif_converter.adapters._v2 import TOKENS_EXTENSION
from sregym.traces import postprocess, store

TRAJ_NAME = "0705_0000_p_stratus_agent_trajectory.jsonl"


def _run_dir(tmp_path: Path) -> Path:
    d = tmp_path / "results" / "b" / "stratus" / "p_hotel_reservation" / "run_1"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write(run_dir: Path, lines: list) -> None:
    out = []
    for item in lines:
        out.append(item if isinstance(item, str) else json.dumps(item))
    (run_dir / TRAJ_NAME).write_text("\n".join(out) + "\n")


def _session_file(run_dir: Path) -> Path:
    return run_dir / TRAJ_NAME


def _convert(run_dir: Path):
    return stratus.convert_file(_session_file(run_dir))


def _steps(doc):
    return doc.trajectories[0].steps


def _meta(doc):
    return doc.trajectories[0].trajectory.extensions[stratus.STRATUS_EXTENSION]


def _event(stage, idx, messages, *, submitted=False, num_steps=0):
    return {
        "type": "event",
        "stage": stage,
        "event_index": idx,
        "num_steps": num_steps,
        "submitted": submitted,
        "rollback_stack": "",
        "messages": messages,
        "last_message": messages[-1] if messages else {},
    }


@pytest.mark.parametrize(
    "details, field, value",
    [
        ({"input_token_details": {"cache_creation": 9}}, "cache_write_tokens", 9),
        ({"output_token_details": {"reasoning": 7}}, "reasoning_tokens", 7),
        ({"output_token_details": {"reasoning": 0}}, "reasoning_tokens", 0),
    ],
)
def test_standalone_token_breakdowns_survive_readback(tmp_path, details, field, value):
    run_dir = _run_dir(tmp_path)
    msg = {"type": "AIMessage", "content": "done", "usage_metadata": details}
    _write(run_dir, [_event("diagnosis", 0, [msg])])
    path = postprocess.write_trajectory(run_dir)
    assert path is not None
    doc = atif.load(path)
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    metrics = _steps(doc)[0].metrics
    assert metrics is not None
    assert getattr(metrics, field) is None
    withheld = {f"unpromoted_{field}": value}
    assert metrics.extensions[TOKENS_EXTENSION] == withheld
    assert getattr(doc.trajectories[0].trajectory.final_metrics, f"total_{field}") is None

    db = tmp_path / "traces.db"
    tid = store.ingest_trajectory_file(path, db)
    assert tid is not None
    stored_metrics = _steps(store.get(tid, db))[0].metrics
    assert getattr(stored_metrics, field) is None
    assert stored_metrics.extensions[TOKENS_EXTENSION] == withheld


def test_no_trajectory_file_returns_none(tmp_path):
    assert stratus.convert_file(_session_file(_run_dir(tmp_path))) is None


def test_empty_file_returns_none(tmp_path):
    run_dir = _run_dir(tmp_path)
    (run_dir / TRAJ_NAME).write_text("")
    assert stratus.convert_file(_session_file(run_dir)) is None


def test_metadata_only_returns_none(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write(run_dir, [{"type": "metadata", "problem_id": "p", "total_stages": 0}])
    assert stratus.convert_file(_session_file(run_dir)) is None


def test_malformed_line_skipped(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write(
        run_dir,
        [
            {"type": "metadata", "problem_id": "p"},
            "this is not json { broken",
            _event("diagnosis", 0, [{"type": "HumanMessage", "content": "hi"}]),
        ],
    )
    doc = _convert(run_dir)
    assert doc is not None
    assert len(_steps(doc)) == 1


def test_uses_last_event_per_stage(tmp_path):
    """Cumulative snapshots: only the highest-event_index event of a stage is used."""
    run_dir = _run_dir(tmp_path)
    m0 = [{"type": "HumanMessage", "content": "start"}]
    m1 = m0 + [{"type": "AIMessage", "content": "step 1"}]
    m2 = m1 + [{"type": "AIMessage", "content": "step 2"}]
    _write(
        run_dir,
        [
            {"type": "metadata", "problem_id": "p"},
            _event("diagnosis", 0, m0),
            _event("diagnosis", 1, m1),
            _event("diagnosis", 2, m2),  # full snapshot
        ],
    )
    steps = _steps(_convert(run_dir))
    # 1 user + 2 agent from the last snapshot (not 1+1+2 from all snapshots).
    assert len(steps) == 3
    assert [s.source for s in steps] == ["user", "agent", "agent"]


def test_events_out_of_order_still_picks_max_index(tmp_path):
    run_dir = _run_dir(tmp_path)
    full = [
        {"type": "HumanMessage", "content": "hi"},
        {"type": "AIMessage", "content": "a"},
        {"type": "AIMessage", "content": "b"},
    ]
    _write(
        run_dir,
        [
            {"type": "metadata", "problem_id": "p"},
            _event("diagnosis", 1, full),  # highest index first in file
            _event("diagnosis", 0, [{"type": "HumanMessage", "content": "hi"}]),
        ],
    )
    assert len(_steps(_convert(run_dir))) == 3


def test_parallel_calls_positional_fallback(tmp_path):
    """No tool_call_id -> N ToolMessages map to the AIMessage's N calls in order."""
    run_dir = _run_dir(tmp_path)
    msgs = [
        {"type": "HumanMessage", "content": "go"},
        {
            "type": "AIMessage",
            "content": "",
            "tool_calls": [
                {"name": "t1", "args": {}, "id": "c1"},
                {"name": "t2", "args": {}, "id": "c2"},
            ],
        },
        {"type": "ToolMessage", "content": "out-1"},  # no tool_call_id
        {"type": "ToolMessage", "content": "out-2"},
    ]
    _write(run_dir, [{"type": "metadata", "problem_id": "p"}, _event("diagnosis", 0, msgs)])
    agent = next(s for s in _steps(_convert(run_dir)) if s.actions)
    results = {a.action_id: a.output[0].text for a in agent.actions}
    assert results == {"c1": "out-1", "c2": "out-2"}


def test_numeric_tool_ids_match_out_of_order_results(tmp_path):
    run_dir = _run_dir(tmp_path)
    calls = [{"name": name, "id": call_id} for name, call_id in (("zero", 0), ("numeric", 11), ("text", "11"))]
    messages = [{"type": "AIMessage", "content": "", "tool_calls": calls}]
    messages.extend(
        {"type": "ToolMessage", "tool_call_id": call_id, "content": output}
        for call_id, output in (("11", "text output"), (11, "numeric output"), (0, "zero output"))
    )
    _write(run_dir, [_event("diagnosis", 0, messages)])

    path = postprocess.write_trajectory(run_dir)

    assert path is not None
    doc = atif.load(path)
    assert not [finding for finding in atif.validate_document(doc) if finding.severity == atif.Severity.ERROR]
    (step,) = _steps(doc)
    assert {a.name: a.output[0].text for a in step.actions} == {
        "zero": "zero output",
        "numeric": "numeric output",
        "text": "text output",
    }
    db = tmp_path / "traces.db"
    tid = store.ingest_trajectory_file(path, db)
    assert tid is not None
    (stored,) = _steps(store.get(tid, db))
    assert {action.action_id: action.output[0].text for action in stored.actions} == {
        action.action_id: action.output[0].text for action in step.actions
    }


@pytest.mark.parametrize("bad_id", [{"bad": 11}, ["bad"], True, "unknown"], ids=["object", "array", "bool", "unknown"])
def test_unmatchable_tool_result_is_preserved_without_consuming_a_call(tmp_path, bad_id):
    run_dir = _run_dir(tmp_path)
    calls = [{"name": "pending", "id": 1}, {"name": "known", "id": "known"}]
    if not isinstance(bad_id, str):
        calls.append({"name": "malformed", "id": bad_id})
    messages = [
        {"type": "AIMessage", "content": "", "tool_calls": calls},
        {"type": "ToolMessage", "tool_call_id": bad_id, "content": "unmatched output"},
        {"type": "ToolMessage", "tool_call_id": "known", "content": "known output"},
        {"type": "ToolMessage", "tool_call_id": 1, "content": "pending output"},
    ]
    _write(run_dir, [_event("diagnosis", 0, messages)])

    path = postprocess.write_trajectory(run_dir)

    assert path is not None
    doc = atif.load(path)
    assert not [finding for finding in atif.validate_document(doc) if finding.severity == atif.Severity.ERROR]
    action_step, orphan_step = _steps(doc)
    outputs = {a.name: [part.text for part in a.output] for a in action_step.actions}
    assert outputs.pop("malformed", []) == []
    assert outputs == {"pending": ["pending output"], "known": ["known output"]}
    assert orphan_step.content[0].text == "unmatched output"
    assert orphan_step.extensions[stratus.STRATUS_EXTENSION]["tool_call_id"] == bad_id


def test_orphan_tool_message_kept_as_step(tmp_path):
    run_dir = _run_dir(tmp_path)
    msgs = [
        {"type": "HumanMessage", "content": "go"},
        {"type": "ToolMessage", "content": "orphan output"},  # no preceding call
    ]
    _write(run_dir, [{"type": "metadata", "problem_id": "p"}, _event("diagnosis", 0, msgs)])
    steps = _steps(_convert(run_dir))
    assert any(c.text == "orphan output" for s in steps if s.source == "user" for c in s.content)


def test_string_tool_args_normalized(tmp_path):
    run_dir = _run_dir(tmp_path)
    msgs = [
        {"type": "HumanMessage", "content": "patch"},
        {
            "type": "AIMessage",
            "content": "",
            "tool_calls": [{"name": "apply_patch", "args": "*** raw ***", "id": "c1"}],
        },
    ]
    _write(run_dir, [{"type": "metadata", "problem_id": "p"}, _event("diagnosis", 0, msgs)])
    action = next(s for s in _steps(_convert(run_dir)) if s.actions).actions[0]
    assert action.arguments == {"value": "*** raw ***"}


def test_multi_stage_submitted_any(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write(
        run_dir,
        [
            {"type": "metadata", "problem_id": "p"},
            _event("diagnosis", 0, [{"type": "AIMessage", "content": "d"}], submitted=False),
            _event("mitigation_attempt_0", 0, [{"type": "AIMessage", "content": "m"}], submitted=True),
        ],
    )
    assert _meta(_convert(run_dir))["submitted"] is True


def test_standalone_stratus_metadata_has_stages(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write(
        run_dir,
        [{"type": "metadata", "problem_id": "p"}, _event("diagnosis", 0, [{"type": "AIMessage", "content": "d"}])],
    )
    doc = _convert(run_dir)
    assert doc is not None
    assert "stages" in _meta(doc)


def test_roundtrip_multi_stage(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write(
        run_dir,
        [
            {"type": "metadata", "problem_id": "p"},
            _event("diagnosis", 0, [{"type": "HumanMessage", "content": "hi"}, {"type": "AIMessage", "content": "d"}]),
            _event("mitigation_attempt_0", 0, [{"type": "AIMessage", "content": "m"}]),
        ],
    )
    doc = _convert(run_dir)
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    path = tmp_path / "out.atif.jsonl"
    atif.dump(doc, path)
    assert atif.dumps(atif.load(path)) == atif.dumps(doc)


def test_generated_call_ids_stay_unique(tmp_path):
    """Calls without ids get generated ones; v2 needs them unique across the trajectory."""
    run_dir = _run_dir(tmp_path)
    call = {"type": "AIMessage", "content": "", "tool_calls": [{"name": "t", "args": {}}]}
    result = {"type": "ToolMessage", "content": "ok"}
    _write(
        run_dir,
        [{"type": "metadata", "problem_id": "p"}, _event("diagnosis", 0, [call, result, call, result])],
    )
    doc = _convert(run_dir)
    ids = [a.action_id for s in _steps(doc) for a in s.actions]
    assert len(ids) == 2 and len(set(ids)) == 2
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
