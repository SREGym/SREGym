"""
Tests for the Codex session-JSONL -> ATIF v2 adapter (the atif SDK's).

Asserts the adapter against a REAL Codex run fixture.
"""

from pathlib import Path

import atif
from atif.v2.documents import AtifTrajectoriesDocument

from atif_converter.adapters import codex

FIXTURE = Path(__file__).parent / "fixtures" / "codex_run"
SESSION_FILE = next((FIXTURE / "sessions").rglob("*.jsonl"))

# Golden expectations for the committed fixture
EXPECTED_AGENT_STEPS = 21
EXPECTED_TOTAL_STEPS = 24
EXPECTED_TOOL_CALLS = 33
EXPECTED_MATCHED_RESULTS = 33
EXPECTED_METRICS_STEPS = 21


def _convert() -> AtifTrajectoriesDocument:
    return codex.convert_file(SESSION_FILE)


def _root(doc):
    return next(e for e in doc.trajectories if e.trajectory.parent_trajectory_id is None)


def test_to_atif_returns_validated_document():
    doc = _convert()
    assert isinstance(doc, AtifTrajectoriesDocument)
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    root = _root(doc)
    assert root.trajectory.agent.name == "codex"
    assert root.trajectory.agent.version == "0.142.4"
    assert root.trajectory.agent.model.name == "gpt-5.4-mini"
    assert root.session_id == "019f1451-1903-7092-b4ca-73a57d9bdd9d"


def test_steps_are_grouped_by_api_call():
    """Each token_count-delimited API call becomes exactly one agent step."""
    steps = _root(_convert()).steps
    assert len([s for s in steps if s.source == "agent"]) == EXPECTED_AGENT_STEPS
    assert len(steps) == EXPECTED_TOTAL_STEPS


def test_tool_calls_and_results_are_coalesced():
    """Each tool call carries its matching output."""
    actions = [a for s in _root(_convert()).steps for a in s.actions or []]
    assert len(actions) == EXPECTED_TOOL_CALLS
    assert len([a for a in actions if a.output]) == EXPECTED_MATCHED_RESULTS


def test_per_step_metrics_from_token_count():
    """Each agent step carries metrics from its delimiting token_count event."""
    assert len([s for s in _root(_convert()).steps if s.metrics]) == EXPECTED_METRICS_STEPS


def test_final_metrics_aggregate():
    """Final metrics come from the last token_count event's total_token_usage."""
    fm = _root(_convert()).trajectory.final_metrics
    assert fm is not None
    assert fm.total_input_tokens == 613279
    assert fm.total_output_tokens == 5721
    assert fm.total_cache_read_tokens == 541312
    assert fm.total_cost_usd is None
    assert fm.total_steps == EXPECTED_TOTAL_STEPS


def test_dump_and_load_round_trip(tmp_path):
    doc = _convert()
    path = tmp_path / "trajectory.atif.jsonl"
    atif.dump(doc, path)
    assert atif.dumps(atif.load(path)) == atif.dumps(doc)


def test_standalone_conversion_has_no_sregym_metadata():
    assert "org.sregym" not in (_root(_convert()).trajectory.extensions or {})
