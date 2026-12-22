"""
Golden tests for the Gemini CLI -> ATIF v2 adapter (clean port of Harbor's converter).

Uses a REAL captured run (results/0705_0304), JSONL session format.
``message_update`` / ``$rewindTo`` replay edge behaviors are covered in
test_gemini_edge_cases.py.
"""

from pathlib import Path

import atif
from atif.v2.documents import AtifTrajectoriesDocument

from atif_converter.adapters import gemini

FIXTURES = Path(__file__).parent / "fixtures"
REAL = FIXTURES / "gemini_run"


def _convert(fixture: Path) -> AtifTrajectoriesDocument:
    return gemini.convert_file(next((fixture / "sessions").rglob("session-*")))


def _root(doc):
    return next(e for e in doc.trajectories if e.trajectory.parent_trajectory_id is None)


def test_real_returns_valid_v2_document():
    doc = _convert(REAL)
    assert isinstance(doc, AtifTrajectoriesDocument)
    assert doc.meta.schema_version == "ATIF-v2.0"
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    root = _root(doc)
    assert root.trajectory.agent.name == "gemini"
    assert root.trajectory.agent.model.name == "gemini-3.5-flash"
    assert root.session_id == "fdaf509c-201f-40e3-96ab-1dc3816c36ed"
    assert root.steps[0].start_time == "2026-07-04T21:07:50.655Z"


def test_real_step_shape():
    steps = _root(_convert(REAL)).steps
    assert len(steps) == 70
    sources = [s.source for s in steps]
    assert sources.count("user") == 35
    assert sources.count("agent") == 35
    assert steps[0].source == "user"


def test_real_thoughts_become_reasoning():
    steps = _root(_convert(REAL)).steps
    assert sum(1 for s in steps if any(c.type == "reasoning" for c in s.content)) == 19


def test_real_tool_calls_all_matched_by_id():
    steps = _root(_convert(REAL)).steps
    actions = [a for s in steps for a in s.actions]
    assert len(actions) == 34
    assert sum(len(a.output) for a in actions) == 34
    for s in steps:
        assert [c.action_id for c in s.content if c.type == "action"] == [a.action_id for a in s.actions]


def test_real_metrics():
    doc = _convert(REAL)
    root = _root(doc)
    fm = root.trajectory.final_metrics
    assert fm.total_input_tokens == 975207
    assert fm.total_output_tokens == 9465
    assert fm.total_cache_read_tokens == 754649  # Gemini implicit caching (no config)
    assert fm.total_reasoning_tokens == 6748  # thoughts, a part of the output count
    assert fm.total_steps == 70
    # Every agent step carries metrics.
    assert sum(1 for s in root.steps if s.metrics) == 35
    assert doc.sessions[0].session.final_metrics == fm


def test_real_dump_and_load_round_trip(tmp_path):
    doc = _convert(REAL)
    path = tmp_path / "trajectory.atif.jsonl"
    atif.dump(doc, path)
    assert atif.dumps(atif.load(path)) == atif.dumps(doc)


def test_standalone_conversion_has_no_sregym_or_v1_metadata():
    doc = _convert(REAL)
    assert _root(doc).trajectory.extensions is None
    assert b"com.harborframework.v1" not in atif.dumps(doc)
