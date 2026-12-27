"""
Tests for the Claude Code -> ATIF v2 adapter (the atif SDK's, plus SREGym glue).

Asserts the adapter against a REAL Claude Code run fixture.
"""

from pathlib import Path

import atif
from atif.v2.documents import AtifTrajectoriesDocument

from atif_converter.adapters import claudecode

FIXTURE = Path(__file__).parent / "fixtures" / "claudecode_run"

# Golden expectations for the committed fixture
EXPECTED_AGENT_STEPS = 13  # distinct assistant message.ids (31 raw events coalesce)
EXPECTED_USER_STEPS = 1
EXPECTED_TOTAL_STEPS = 14
EXPECTED_MATCHED_RESULTS = 16  # tool_result blocks matched to their tool_call
EXPECTED_TOTAL_COST_USD = 0.2282426


def _convert() -> AtifTrajectoriesDocument:
    session_files = list((FIXTURE / "sessions" / "projects" / "-logs").glob("*.jsonl"))
    return claudecode.convert_files(session_files, total_cost_usd=EXPECTED_TOTAL_COST_USD)


def _root(doc):
    return next(e for e in doc.trajectories if e.trajectory.parent_trajectory_id is None)


def test_to_atif_returns_validated_document():
    doc = _convert()
    assert isinstance(doc, AtifTrajectoriesDocument)
    assert doc.meta.schema_version == "ATIF-v2.0"
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    root = _root(doc)
    assert root.trajectory.agent.name == "claudecode"
    assert root.trajectory.agent.version == "2.1.195"
    assert root.trajectory.agent.model.name == "claude-sonnet-4-6"
    assert root.session_id == "74bfdd52-f1bd-477d-98c8-306bde810080"


def test_steps_are_coalesced_by_message_id():
    steps = _root(_convert()).steps
    agent_steps = [s for s in steps if s.source == "agent"]
    user_steps = [s for s in steps if s.source == "user"]

    # 13 distinct assistant message.ids => 13 agent steps (NOT 31).
    assert len(agent_steps) == EXPECTED_AGENT_STEPS
    # One real user prompt; the 16 tool_result user records attach to agent
    # steps and do not create separate steps.
    assert len(user_steps) == EXPECTED_USER_STEPS
    assert len(steps) == EXPECTED_TOTAL_STEPS


def test_tool_results_attach_to_correct_tool_call():
    # Every tool result is the output of its own action.
    # A regression that drops results would lower this count.
    matched = sum(1 for s in _root(_convert()).steps for a in s.actions or [] if a.output)
    assert matched == EXPECTED_MATCHED_RESULTS


def test_total_cost_from_stream_json():
    doc = _convert()
    root = _root(doc)
    assert root.trajectory.final_metrics.total_cost_usd == EXPECTED_TOTAL_COST_USD
    # The session record and the manifest copies agree.
    assert doc.sessions[0].session.final_metrics.total_cost_usd == EXPECTED_TOTAL_COST_USD
    assert doc.meta.manifest.sessions[0].session.final_metrics.total_cost_usd == EXPECTED_TOTAL_COST_USD


def test_token_totals_not_double_counted():
    root = _root(_convert())
    fm = root.trajectory.final_metrics
    # Sum of per-step output tokens equals the final aggregate, and each
    # message.id contributes its usage exactly once (no inflation from the 31 raw events).
    per_step_output = sum(
        s.metrics.output_tokens for s in root.steps if s.metrics and s.metrics.output_tokens is not None
    )
    assert fm.total_output_tokens == per_step_output
    # Exactly the coalesced agent steps carry metrics (one per message.id).
    assert len([s for s in root.steps if s.metrics is not None]) == EXPECTED_AGENT_STEPS


def test_dump_and_load_round_trip(tmp_path):
    doc = _convert()
    path = tmp_path / "trajectory.atif.jsonl"
    atif.dump(doc, path)
    assert atif.dumps(atif.load(path)) == atif.dumps(doc)


def test_fragments_of_one_session_are_joined_once(tmp_path):
    """SREGym can archive one session as several files; repeated events count once."""
    source = next((FIXTURE / "sessions" / "projects" / "-logs").glob("*.jsonl"))
    lines = source.read_text(encoding="utf-8").splitlines()
    half = len(lines) // 2
    (tmp_path / "a.jsonl").write_text("\n".join(lines[: half + 5]) + "\n", encoding="utf-8")
    (tmp_path / "b.jsonl").write_text("\n".join(lines[half:]) + "\n", encoding="utf-8")
    joined = claudecode.convert_files([tmp_path / "a.jsonl", tmp_path / "b.jsonl"])
    whole = claudecode.convert_files([source])
    assert len(_root(joined).steps) == len(_root(whole).steps) == EXPECTED_TOTAL_STEPS
    assert _root(joined).trajectory.final_metrics == _root(whole).trajectory.final_metrics
