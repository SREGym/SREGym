"""Edge-case coverage for the Copilot CLI -> ATIF v2 adapter."""

import json
from pathlib import Path

import atif
import pytest

from atif_converter.adapters import copilot
from atif_converter.adapters._v2 import TOKENS_EXTENSION
from sregym.traces import atif_v2, export, postprocess, store


def _steps(doc):
    return doc.trajectories[0].steps


def _texts(step):
    return [c.text for c in step.content if c.type == "text"]


def _ext(obj):
    return (obj.extensions or {}).get(copilot.COPILOT_EXTENSION)


def _run_dir(tmp_path: Path) -> Path:
    d = tmp_path / "results" / "b" / "copilot" / "p_hotel_reservation" / "run_1"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_jsonl(run_dir: Path, lines: list) -> None:
    """Write mixed content (dicts -> JSON lines, str -> raw lines) to copilot-cli.jsonl."""
    out = []
    for item in lines:
        out.append(item if isinstance(item, str) else json.dumps(item))
    (run_dir / "copilot-cli.jsonl").write_text("\n".join(out) + "\n")


def _session_file(run_dir: Path) -> Path:
    return run_dir / "copilot-cli.jsonl"


def test_no_jsonl_file_returns_none(tmp_path):
    assert copilot.convert_file(_session_file(_run_dir(tmp_path))) is None


def test_empty_file_returns_none(tmp_path):
    run_dir = _run_dir(tmp_path)
    (run_dir / "copilot-cli.jsonl").write_text("")
    assert copilot.convert_file(_session_file(run_dir)) is None


def test_only_non_json_lines_returns_none(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_jsonl(run_dir, ["booting...", "some stderr noise", "not json at all"])
    assert copilot.convert_file(_session_file(run_dir)) is None


def test_non_json_lines_are_skipped_not_fatal(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_jsonl(
        run_dir,
        [
            "stderr: starting copilot",
            {"type": "message", "role": "user", "content": "hi"},
            "stderr: some warning",
            {"type": "message", "role": "assistant", "content": "hello", "model": "m"},
        ],
    )
    doc = copilot.convert_file(_session_file(run_dir))
    assert doc is not None
    assert [s.source for s in _steps(doc)] == ["user", "agent"]


def test_auth_error_file_returns_none(tmp_path):
    run_dir = _run_dir(tmp_path)
    (run_dir / "copilot-cli.jsonl").write_text("Error: No authentication information found\nplease log in\n")
    assert copilot.convert_file(_session_file(run_dir)) is None


def test_malformed_event_is_salvaged_not_dropped(tmp_path):
    run_dir = _run_dir(tmp_path)
    # assistant.message with no `data` key raises KeyError inside the handler.
    _write_jsonl(
        run_dir,
        [
            {"type": "message", "role": "user", "content": "hi"},
            {"type": "assistant.message"},  # missing "data" -> salvaged
            {"type": "message", "role": "assistant", "content": "recovered"},
        ],
    )
    doc = copilot.convert_file(_session_file(run_dir))
    assert doc is not None
    salvaged = [s for s in _steps(doc) if _ext(s) and "parse_error" in _ext(s)]
    assert len(salvaged) == 1
    assert _ext(salvaged[0])["raw_event"]["type"] == "assistant.message"
    # The run still parses the surrounding events.
    assert any(_texts(s) == ["recovered"] for s in _steps(doc))


def test_orphan_tool_result_kept_as_own_step(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_jsonl(
        run_dir,
        [
            {"type": "message", "role": "user", "content": "go"},
            # tool_result with no preceding tool_use for its id.
            {"type": "tool_result", "tool_use_id": "orphan", "content": "leftover output"},
        ],
    )
    doc = copilot.convert_file(_session_file(run_dir))
    assert doc is not None
    orphan = next(s for s in _steps(doc) if _ext(s) and _ext(s).get("source_call_id") == "orphan")
    assert _texts(orphan) == ["leftover output"]


def test_unknown_event_types_do_not_break(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_jsonl(
        run_dir,
        [
            {"type": "session.started", "data": {}},
            {"type": "assistant.turn_start", "data": {}},
            {"type": "message", "role": "user", "content": "hi"},
        ],
    )
    doc = copilot.convert_file(_session_file(run_dir))
    assert doc is not None
    # Only the user message becomes a step; lifecycle events are skipped.
    assert [s.source for s in _steps(doc)] == ["user"]


def test_non_object_line_skipped(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_jsonl(
        run_dir,
        [
            [1, 2, 3],  # valid JSON, but not an event object
            {"type": "message", "role": "user", "content": "hi"},
        ],
    )
    doc = copilot.convert_file(_session_file(run_dir))
    assert doc is not None
    assert len(_steps(doc)) == 1


def test_tool_use_string_arguments_normalized(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_jsonl(
        run_dir,
        [
            {"type": "message", "role": "user", "content": "patch it"},
            {"type": "tool_use", "id": "t1", "name": "apply_patch", "input": "*** raw patch text ***"},
        ],
    )
    action = next(s for s in _steps(copilot.convert_file(_session_file(run_dir))) if s.actions).actions[0]
    assert action.arguments == {"value": "*** raw patch text ***"}


def test_standalone_extra_unset(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_jsonl(run_dir, [{"type": "message", "role": "user", "content": "hi"}])
    doc = copilot.convert_file(_session_file(run_dir))
    assert doc is not None
    assert doc.trajectories[0].trajectory.extensions is None


def test_roundtrip_after_salvage(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_jsonl(
        run_dir,
        [
            {"type": "message", "role": "user", "content": "hi"},
            {"type": "assistant.message"},  # salvaged
        ],
    )
    doc = copilot.convert_file(_session_file(run_dir))
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    path = tmp_path / "out.atif.jsonl"
    atif.dump(doc, path)
    assert atif.dumps(atif.load(path)) == atif.dumps(doc)


def test_interleaved_parallel_tool_results_matched_by_id(tmp_path):
    """Session schema: parallel calls whose results arrive out of order.

    An assistant.message issues call_1 and call_2; their tool.execution_complete
    events arrive reversed (call_2 first). Both must attach to the issuing step
    by id, not position.
    """
    run_dir = _run_dir(tmp_path)
    _write_jsonl(
        run_dir,
        [
            {"type": "user.message", "data": {"content": "go"}},
            {
                "type": "assistant.message",
                "data": {
                    "content": "checking",
                    "model": "gpt-5.2",
                    "outputTokens": 10,
                    "toolRequests": [
                        {"toolCallId": "call_1", "name": "bash", "arguments": {"command": "a"}},
                        {"toolCallId": "call_2", "name": "bash", "arguments": {"command": "b"}},
                    ],
                },
            },
            {"type": "tool.execution_complete", "data": {"toolCallId": "call_2", "result": {"stdout": "out-2"}}},
            {"type": "tool.execution_complete", "data": {"toolCallId": "call_1", "result": {"stdout": "out-1"}}},
        ],
    )
    agent_step = next(s for s in _steps(copilot.convert_file(_session_file(run_dir))) if s.actions)
    assert len(agent_step.actions) == 2
    results = {a.action_id: a.output[0].text for a in agent_step.actions}
    assert set(results) == {"call_1", "call_2"}
    assert "out-1" in results["call_1"]
    assert "out-2" in results["call_2"]


def test_result_payload_preserved_on_trajectory(tmp_path):
    run_dir = _run_dir(tmp_path)
    _write_jsonl(
        run_dir,
        [
            {"type": "user.message", "data": {"content": "go"}},
            {"type": "assistant.message", "data": {"content": "done", "model": "m", "outputTokens": 3}},
            {"type": "result", "exitCode": 0, "usage": {"totalTokens": 100}},
        ],
    )
    doc = copilot.convert_file(_session_file(run_dir))
    assert _ext(doc.trajectories[0].trajectory)["result"]["exitCode"] == 0


def test_failed_tool_is_errored_and_missing_ids_are_generated_unique(tmp_path):
    """v2 needs non-empty, unique action ids; a tool error marks the action errored."""
    run_dir = _run_dir(tmp_path)
    _write_jsonl(
        run_dir,
        [
            {"type": "message", "role": "user", "content": "go"},
            {"type": "tool_use", "name": "bash", "input": {}},
            {"type": "tool_use", "name": "bash", "input": {}},
            {
                "type": "assistant.message",
                "data": {"content": "", "toolRequests": [{"toolCallId": "c9", "name": "bash", "arguments": {}}]},
            },
            {"type": "tool.execution_complete", "data": {"toolCallId": "c9", "error": {"message": "denied"}}},
        ],
    )
    doc = copilot.convert_file(_session_file(run_dir))
    actions = [a for s in _steps(doc) for a in s.actions]
    ids = [a.action_id for a in actions]
    assert all(ids) and len(set(ids)) == 3
    assert actions[-1].errored is True
    assert actions[-1].output[0].text == "denied"
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]


@pytest.mark.parametrize("attached", [True, False])
def test_cli_totals_exclude_out_of_bounds_usage(tmp_path, attached):
    run_dir = _run_dir(tmp_path)
    first = {"type": "message", "role": "assistant" if attached else "user", "content": "one"}
    _write_jsonl(
        run_dir,
        [
            first,
            {"type": "usage", "input_tokens": 10, "output_tokens": 5, "cached_input_tokens": 50},
            {"type": "message", "role": "assistant", "content": "two"},
            {"type": "usage", "input_tokens": 100, "output_tokens": 5, "cached_input_tokens": 5},
        ],
    )
    path = postprocess.write_trajectory(run_dir)
    assert path is not None
    doc = atif.load(path)
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    final = doc.trajectories[0].trajectory.final_metrics
    assert (final.total_input_tokens, final.total_cache_read_tokens) == (110, 5)
    assert doc.sessions[0].session.final_metrics == final
    assert doc.meta.manifest.sessions[0].session.final_metrics == final
    withheld = {"unpromoted_cache_read_tokens": 50}
    if attached:
        invalid_step = _steps(doc)[0].metrics
        assert invalid_step.cache_read_tokens is None
        assert invalid_step.extensions[TOKENS_EXTENSION] == withheld

    db = tmp_path / "traces.db"
    tid = store.ingest_trajectory_file(path, db)
    assert tid is not None
    stored = atif_v2.root_entry(store.get(tid, db)).trajectory.final_metrics
    assert stored.total_cache_read_tokens == 5
    assert stored.extensions[TOKENS_EXTENSION]["withheld_cli_usage"] == [withheld]
    (row,) = export.iter_rows(db, "runs")
    assert row["total_cache_read_tokens"] == 5


@pytest.mark.parametrize("valid_span", [True, False])
def test_otel_totals_exclude_out_of_bounds_usage(tmp_path, valid_span):
    run_dir = _run_dir(tmp_path)
    _write_jsonl(
        run_dir,
        [
            {"type": "assistant.message", "data": {"content": "done"}},
            {
                "type": "assistant.usage",
                "data": {"inputTokens": 100, "outputTokens": 10, "cacheReadTokens": 3, "reasoningTokens": 1},
            },
        ],
    )
    spans = [
        {
            "gen_ai.operation.name": "chat",
            "gen_ai.usage.input_tokens": 10,
            "gen_ai.usage.output_tokens": 5,
            "gen_ai.usage.cache_read.input_tokens": 50,
            "gen_ai.usage.reasoning.output_tokens": 8,
        },
        {"gen_ai.operation.name": "chat", "gen_ai.usage.cache_creation.input_tokens": 6},
    ]
    if valid_span:
        spans.append(
            {
                "gen_ai.operation.name": "chat",
                "gen_ai.usage.input_tokens": 100,
                "gen_ai.usage.output_tokens": 20,
                "gen_ai.usage.cache_read.input_tokens": 5,
                "gen_ai.usage.reasoning.output_tokens": 2,
            }
        )
    otel = run_dir / "otel"
    otel.mkdir()
    # An incomplete record must not suppress a later complete record for the same span.
    entries = [
        {"span_id": span_id, "attributes": attrs} for span_id, attrs in zip(("s1", "s2", "s2"), spans, strict=False)
    ]
    (otel / "spans.jsonl").write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    path = postprocess.write_trajectory(run_dir)
    assert path is not None
    doc = atif.load(path)
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    final = doc.trajectories[0].trajectory.final_metrics
    assert final.total_input_tokens == (110 if valid_span else 10)
    assert final.total_output_tokens == (25 if valid_span else 5)
    assert final.total_cache_read_tokens == (5 if valid_span else 3)
    assert final.total_reasoning_tokens == (2 if valid_span else 1)
    assert final.total_cache_write_tokens is None
    assert final.extensions[TOKENS_EXTENSION]["withheld_otel_usage"] == [
        {"unpromoted_cache_read_tokens": 50, "unpromoted_reasoning_tokens": 8},
        {"unpromoted_cache_write_tokens": 6},
    ]
    step = _steps(doc)[0]
    assert (step.metrics.cache_read_tokens, step.metrics.reasoning_tokens) == (3, 1)
