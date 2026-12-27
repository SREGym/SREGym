"""
v2 rules the native adapters must keep even on odd input.

v2 counts and costs can't be negative, and it counts cache reads/writes inside ``input_tokens`` and reasoning inside
``output_tokens``, and action names must be non-empty. The atif SDK's v1 upgrade
used to guard these; the adapters now build v2 themselves.
"""

import json

import atif
import pytest
from atif.v2 import AgentMetadata, Step, StepMetrics
from fastapi.testclient import TestClient

from atif_converter import convert
from atif_converter.adapters._v2 import TOKENS_EXTENSION, UNNAMED_TOOL, build_document
from sregym.traces import atif_v2, export, postprocess, store
from sregym.viewer.app import create_app


def _errors(doc):
    return [f.message for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]


def _doc(**metrics):
    steps = [Step(step_id=1, source="agent", metrics=StepMetrics(**metrics))]
    return build_document(steps, agent=AgentMetadata(name="a"), trajectory_id="t")


@pytest.mark.parametrize(
    "metrics, moved",
    [
        ({"input_tokens": 10, "cache_read_tokens": 50}, ["cache_read_tokens"]),
        ({"cache_read_tokens": 50, "output_tokens": 5}, ["cache_read_tokens"]),
        (
            {"input_tokens": 10, "cache_read_tokens": 6, "cache_write_tokens": 6},
            ["cache_read_tokens", "cache_write_tokens"],
        ),
        ({"output_tokens": 10, "reasoning_tokens": 15}, ["reasoning_tokens"]),
        ({"input_tokens": 100, "reasoning_tokens": 0}, ["reasoning_tokens"]),
        ({"input_tokens": 10, "cost_usd": -1.0}, ["cost_usd"]),
        ({"input_tokens": -5, "output_tokens": 3}, ["input_tokens"]),
    ],
)
def test_token_parts_that_do_not_fit_are_kept_aside(metrics, moved):
    doc = _doc(**metrics)
    assert _errors(doc) == []
    step_metrics = doc.trajectories[0].steps[0].metrics
    for name in moved:
        assert getattr(step_metrics, name) is None
        assert step_metrics.extensions[TOKENS_EXTENSION][f"unpromoted_{name}"] == metrics[name]
    # Totals follow the steps.
    assert _errors(doc) == []


def test_token_parts_that_fit_are_untouched():
    doc = _doc(input_tokens=100, cache_read_tokens=50, output_tokens=10, reasoning_tokens=4)
    metrics = doc.trajectories[0].steps[0].metrics
    assert (metrics.cache_read_tokens, metrics.reasoning_tokens, metrics.extensions) == (50, 4, None)


def test_explicit_totals_are_checked_too():
    steps = [Step(step_id=1, source="agent")]
    doc = build_document(
        steps,
        agent=AgentMetadata(name="a"),
        trajectory_id="t",
        session_id="s",
        totals={"total_input_tokens": 10, "total_cache_read_tokens": 50},
    )
    assert _errors(doc) == []
    fm = doc.trajectories[0].trajectory.final_metrics
    assert fm.total_cache_read_tokens is None
    assert fm.extensions[TOKENS_EXTENSION]["unpromoted_total_cache_read_tokens"] == 50


def _write(tmp_path, name, records):
    path = tmp_path / name
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return path


def test_stratus_usage_with_cache_but_no_input(tmp_path):
    message = {
        "type": "AIMessage",
        "content": "x",
        "usage_metadata": {"output_tokens": 3, "input_token_details": {"cache_read": 9}},
    }
    event = {"type": "event", "stage": "diagnosis", "event_index": 0, "messages": [message]}
    path = _write(tmp_path, "p_stratus_agent_trajectory.jsonl", [event])
    assert _errors(convert(path, agent="stratus")) == []


def test_withheld_step_counts_are_visible_and_do_not_inflate_totals(tmp_path):
    run_dir = tmp_path / "batch" / "stratus" / "problem" / "run_1"
    run_dir.mkdir(parents=True)
    usage = [
        {"output_tokens": 3, "input_token_details": {"cache_read": 9}},
        {"input_tokens": 10, "output_tokens": 5, "input_token_details": {"cache_read": 5}},
    ]
    messages = [{"type": "AIMessage", "content": "step", "usage_metadata": counts} for counts in usage]
    _write(run_dir, "p_stratus_agent_trajectory.jsonl", [{"type": "event", "stage": "diagnosis", "messages": messages}])
    path = postprocess.write_trajectory(run_dir)
    assert path is not None
    doc = atif.load(path)
    assert _errors(doc) == []
    withheld = {"unpromoted_cache_read_tokens": 9}
    assert doc.trajectories[0].steps[0].metrics.extensions[TOKENS_EXTENSION] == withheld

    db = tmp_path / "traces.db"
    tid = store.ingest_trajectory_file(path, db)
    assert tid is not None
    stored = atif_v2.root_entry(store.get(tid, db))
    first, second = stored.steps
    assert first.metrics.cache_read_tokens is None
    assert first.metrics.extensions[TOKENS_EXTENSION] == withheld
    assert second.metrics.cache_read_tokens == 5
    (row,) = export.iter_rows(db, "runs")
    assert row["total_cache_read_tokens"] == 5

    app = create_app(path)
    (run,) = app.state.catalog.runs()
    with TestClient(app) as viewer:
        response = viewer.get("/text", params={"run": run.key, "step": 1, "field": "metrics"})
        assert response.status_code == 200
        assert "unpromoted_cache_read_tokens" in response.text
        assert viewer.get("/download", params={"run": run.key}).content == path.read_bytes()


def test_withheld_reported_totals_are_visible_without_becoming_totals(tmp_path):
    doc = build_document(
        [Step(step_id=1, source="agent")],
        agent=AgentMetadata(name="stratus"),
        trajectory_id="trace",
        totals={"total_input_tokens": 10, "total_cache_read_tokens": 50, "total_cost_usd": -1.25},
    )
    path = tmp_path / atif_v2.V2_FILENAME
    atif_v2.write_v2(doc, path)
    assert _errors(atif.load(path)) == []
    db = tmp_path / "traces.db"
    tid = store.ingest_trajectory_file(path, db)
    assert tid is not None
    final = atif_v2.root_entry(store.get(tid, db)).trajectory.final_metrics
    assert final.total_input_tokens == 10
    assert final.total_cache_read_tokens is None
    assert final.total_cost_usd is None
    assert final.extensions[TOKENS_EXTENSION] == {
        "unpromoted_total_cache_read_tokens": 50,
        "unpromoted_total_cost_usd": -1.25,
    }
    app = create_app(path)
    (run,) = app.state.catalog.runs()
    with TestClient(app) as viewer:
        response = viewer.get("/", params={"run": run.key, "tab": "metadata"})
        assert response.status_code == 200
        assert "unpromoted_total_cache_read_tokens" in response.text
        assert "unpromoted_total_cost_usd" in response.text


@pytest.mark.parametrize(
    "agent, name, records",
    [
        (
            "copilot",
            "copilot-cli.jsonl",
            [{"type": "message", "role": "user", "content": "go"}, {"type": "tool_use", "id": "t1", "input": {}}],
        ),
        (
            "stratus",
            "p_stratus_agent_trajectory.jsonl",
            [
                {
                    "type": "event",
                    "stage": "diagnosis",
                    "event_index": 0,
                    "messages": [{"type": "AIMessage", "content": "", "tool_calls": [{"id": {"bad": 1}, "args": {}}]}],
                }
            ],
        ),
    ],
)
def test_missing_tool_name_and_odd_ids(tmp_path, agent, name, records):
    doc = convert(_write(tmp_path, name, records), agent=agent)
    assert _errors(doc) == []
    actions = [a for s in doc.trajectories[0].steps for a in s.actions]
    assert [a.name for a in actions] == [UNNAMED_TOOL]


def test_gemini_and_opencode_missing_tool_name(tmp_path):
    gemini = tmp_path / "session-x.json"
    gemini.write_text(
        json.dumps({"sessionId": "x", "messages": [{"type": "gemini", "content": "", "toolCalls": [{"id": "c1"}]}]})
    )
    opencode = tmp_path / "session-y.json"
    tool = {"type": "tool", "callID": "c1", "state": {"input": {}, "output": "o"}}
    opencode.write_text(
        json.dumps({"info": {"id": "y"}, "messages": [{"info": {"role": "assistant"}, "parts": [tool]}]})
    )
    for agent, path in (("gemini", gemini), ("opencode", opencode)):
        doc = convert(path, agent=agent)
        assert _errors(doc) == []
        assert doc.trajectories[0].steps[0].actions[0].name == UNNAMED_TOOL
