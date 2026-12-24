"""
Tests for the OpenCode -> ATIF v2 adapter.

Uses a REAL OpenCode run fixture. Primary source is the exported session JSON
(``sessions/.../session-*.json``); ``opencode.txt`` is kept as a fallback.
"""

from pathlib import Path

import atif
from atif.v2.documents import AtifTrajectoriesDocument

from atif_converter.adapters import opencode

FIXTURE = Path(__file__).parent / "fixtures" / "opencode_run"
SESSION_FILE = next((FIXTURE / "sessions").rglob("session-*.json"))

EXPECTED_AGENT_STEPS = 13
EXPECTED_USER_STEPS = 1
EXPECTED_TOTAL_STEPS = 14
EXPECTED_TOOL_CALLS = 18
EXPECTED_MATCHED_RESULTS = 18
EXPECTED_METRICS_STEPS = 13
EXPECTED_REASONING_STEPS = 12


def _convert() -> AtifTrajectoriesDocument:
    return opencode.convert_file(SESSION_FILE)


def _root(doc):
    return next(e for e in doc.trajectories if e.trajectory.parent_trajectory_id is None)


def test_returns_valid_v2_document():
    doc = _convert()
    assert isinstance(doc, AtifTrajectoriesDocument)
    assert doc.meta.schema_version == "ATIF-v2.0"
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    root = _root(doc)
    assert root.trajectory.agent.name == "opencode"
    assert root.trajectory.agent.version == "1.17.11"
    assert root.trajectory.agent.model.name == "glm-5.2"
    assert root.session_id == "ses_0e8fabe63ffe91KaErs7Mh9g5O"


def test_user_step_from_session_json():
    """The session JSON provides the user turn the stream omits."""
    steps = _root(_convert()).steps
    assert len([s for s in steps if s.source == "user"]) == EXPECTED_USER_STEPS
    assert steps[0].source == "user"


def test_steps_are_grouped_by_message_boundaries():
    """Each assistant message becomes one agent step."""
    steps = _root(_convert()).steps
    assert len([s for s in steps if s.source == "agent"]) == EXPECTED_AGENT_STEPS
    assert len(steps) == EXPECTED_TOTAL_STEPS


def test_tool_calls_and_results_are_coalesced():
    """Each tool call is an action of its step, with its output attached."""
    steps = _root(_convert()).steps
    actions = [a for s in steps for a in s.actions]
    assert len(actions) == EXPECTED_TOOL_CALLS
    assert sum(len(a.output) for a in actions) == EXPECTED_MATCHED_RESULTS
    for step in steps:
        assert [c.action_id for c in step.content if c.type == "action"] == [a.action_id for a in step.actions]


def test_per_step_metrics_from_step_finish():
    """Each agent step carries metrics from its step-finish part."""
    assert len([s for s in _root(_convert()).steps if s.metrics]) == EXPECTED_METRICS_STEPS


def test_reasoning_content_captured():
    """Reasoning parts become a reasoning content part."""
    steps = _root(_convert()).steps
    assert len([s for s in steps if any(c.type == "reasoning" for c in s.content)]) == EXPECTED_REASONING_STEPS


def test_final_metrics_from_session_info():
    """Final metrics use the session JSON's authoritative info.tokens."""
    doc = _convert()
    fm = _root(doc).trajectory.final_metrics
    assert fm.total_input_tokens == 232529  # input + cache_read (ATIF convention)
    assert fm.total_output_tokens == 1963 + 2388  # output + reasoning
    assert fm.total_cache_read_tokens == 216704
    assert fm.total_reasoning_tokens == 2388
    assert fm.total_cache_write_tokens == 0
    assert fm.total_cost_usd is None  # opencode reports cost 0
    assert fm.total_steps == EXPECTED_TOTAL_STEPS
    # Raw uncached input remains available separately from the inclusive total.
    assert fm.extensions[opencode.OPENCODE_EXTENSION]["uncached_input_tokens"] == 15825
    # Every copy of the totals agrees.
    assert doc.sessions[0].session.final_metrics.total_input_tokens == 232529
    assert doc.meta.manifest.sessions[0].session.final_metrics.total_reasoning_tokens == 2388


def test_dump_and_load_round_trip(tmp_path):
    doc = _convert()
    path = tmp_path / "trajectory.atif.jsonl"
    atif.dump(doc, path)
    assert atif.dumps(atif.load(path)) == atif.dumps(doc)


def test_standalone_conversion_has_no_sregym_or_v1_metadata():
    doc = _convert()
    assert _root(doc).trajectory.extensions is None
    assert b"com.harborframework.v1" not in atif.dumps(doc)
