"""
Golden tests for the Copilot CLI -> ATIF v2 adapter.

Covers both event shapes ``copilot --output-format json`` can emit:

* ``copilot_run_flat``    — flat Anthropic schema (message/tool_use/tool_result/usage)
* ``copilot_run_real``    — real captured run (session-event GPT schema, ground truth)

Session-schema edge behaviors (interleaved parallel tool results, result payload)
are covered in test_copilot_edge_cases.py.
"""

from pathlib import Path

import atif
from atif.v2.documents import AtifTrajectoriesDocument

from atif_converter.adapters import copilot

FIXTURES = Path(__file__).parent / "fixtures"
FLAT = FIXTURES / "copilot_run_flat"
# Real captured run (post client-fix): session-event schema, claude-sonnet-4-6.
REAL = FIXTURES / "copilot_run_real"


def _convert(fixture: Path) -> AtifTrajectoriesDocument:
    return copilot.convert_file(fixture / "copilot-cli.jsonl")


def _root(doc):
    return next(e for e in doc.trajectories if e.trajectory.parent_trajectory_id is None)


def _texts(step):
    return [c.text for c in step.content if c.type == "text"]


def _assert_valid(doc):
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]


# --------------------------------------------------------------------------- #
# flat (Anthropic) schema
# --------------------------------------------------------------------------- #
def test_flat_returns_valid_v2_document():
    doc = _convert(FLAT)
    assert isinstance(doc, AtifTrajectoriesDocument)
    assert doc.meta.schema_version == "ATIF-v2.0"
    _assert_valid(doc)
    root = _root(doc)
    assert root.trajectory.agent.name == "copilot"
    assert root.trajectory.agent.model.name == "claude-sonnet-4-6"
    assert root.session_id == "copilot-cli"


def test_flat_step_shape():
    steps = _root(_convert(FLAT)).steps
    assert [s.source for s in steps] == ["user", "agent", "agent", "agent", "agent"]
    assert _texts(steps[0])[0].startswith("Diagnose")


def test_flat_tool_calls_and_matched_results():
    steps = _root(_convert(FLAT)).steps
    tool_steps = [s for s in steps if s.actions]
    assert len(tool_steps) == 2
    # Each tool_use action got its tool_result attached by id.
    action = tool_steps[0].actions[0]
    assert action.name == "bash"
    assert action.action_id == "toolu_1"
    assert "Pending" in action.output[0].text


def test_flat_tool_result_error_flag_preserved():
    action = next(s for s in _root(_convert(FLAT)).steps if s.actions).actions[0]
    # is_error rides along in the action's extension.
    assert action.extensions[copilot.COPILOT_EXTENSION]["result"] == {"is_error": False}
    assert action.errored is None


def test_flat_usage_summed():
    doc = _convert(FLAT)
    fm = _root(doc).trajectory.final_metrics
    assert fm.total_input_tokens == 1200 + 1500 + 1600
    assert fm.total_output_tokens == 40 + 30 + 25
    assert fm.total_steps == 5
    # Every copy of the totals agrees.
    assert doc.sessions[0].session.final_metrics.total_input_tokens == fm.total_input_tokens
    assert doc.meta.manifest.sessions[0].session.final_metrics.total_output_tokens == fm.total_output_tokens


def test_flat_dump_and_load_round_trip(tmp_path):
    doc = _convert(FLAT)
    path = tmp_path / "trajectory.atif.jsonl"
    atif.dump(doc, path)
    assert atif.dumps(atif.load(path)) == atif.dumps(doc)


# --------------------------------------------------------------------------- #
# REAL captured run (results/0704_2011) — ground-truth session-event schema
# --------------------------------------------------------------------------- #
def test_real_run_shape():
    doc = _convert(REAL)
    _assert_valid(doc)
    root = _root(doc)
    assert root.trajectory.agent.name == "copilot"
    assert root.trajectory.agent.model.name == "claude-sonnet-4-6"
    assert len(root.steps) == 9
    assert [s.source for s in root.steps].count("user") == 1
    assert root.steps[0].source == "user"
    # Timestamps keep the precision Copilot wrote.
    assert root.steps[0].start_time == "2026-07-04T14:18:29.585Z"


def test_real_run_reasoning_captured():
    """Copilot's ``reasoningText`` maps to a reasoning content part."""
    steps = _root(_convert(REAL)).steps
    reasoning = [c.reasoning.text for s in steps for c in s.content if c.type == "reasoning"]
    # The redundant standalone assistant.reasoning events must NOT double it.
    assert len(reasoning) == 4
    assert "hotel reservation" in reasoning[0].lower()


def test_real_run_tool_calls_all_matched():
    steps = _root(_convert(REAL)).steps
    actions = [a for s in steps for a in s.actions]
    assert len(actions) == 10
    assert all(len(a.output) == 1 for a in actions)


def test_real_run_metrics_and_result():
    root = _root(_convert(REAL))
    fm = root.trajectory.final_metrics
    assert fm.total_output_tokens == 1642
    assert fm.total_input_tokens is None  # session schema reports no input tokens
    assert fm.total_steps == 9
    result = root.trajectory.extensions[copilot.COPILOT_EXTENSION]["result"]
    assert result["exitCode"] == 0


def test_real_dump_and_load_round_trip(tmp_path):
    doc = _convert(REAL)
    path = tmp_path / "trajectory.atif.jsonl"
    atif.dump(doc, path)
    assert atif.dumps(atif.load(path)) == atif.dumps(doc)


# --------------------------------------------------------------------------- #
# Standalone metadata boundary
# --------------------------------------------------------------------------- #
def test_standalone_conversion_has_no_sregym_or_v1_metadata():
    doc = _convert(FLAT)
    assert _root(doc).trajectory.extensions is None
    assert b"com.harborframework.v1" not in atif.dumps(doc)
