"""
Golden tests for the Stratus -> ATIF v2 adapter.

Stratus is SREGym's own agent (no Harbor source). Two fixtures:

* ``stratus_run``     — a REAL run (results/0704_2055), pre-emitter-fix: ToolMessages
                        lack ``tool_call_id`` -> exercises the POSITIONAL fallback and
                        has no token metrics.
* ``stratus_run_ids`` — synthetic, post-emitter-fix: ToolMessages carry
                        ``tool_call_id`` and AIMessages carry ``usage_metadata`` ->
                        exercises ID-based matching + per-step metrics.
"""

from pathlib import Path

import atif
from atif.v2.documents import AtifTrajectoriesDocument

from atif_converter.adapters import stratus

FIXTURES = Path(__file__).parent / "fixtures"
REAL = FIXTURES / "stratus_run"
IDS = FIXTURES / "stratus_run_ids"


def _convert(fixture: Path) -> AtifTrajectoriesDocument:
    return stratus.convert_file(next(fixture.glob("*_stratus_agent_trajectory.jsonl")))


def _root(doc):
    return next(e for e in doc.trajectories if e.trajectory.parent_trajectory_id is None)


def _meta(doc):
    return _root(doc).trajectory.extensions[stratus.STRATUS_EXTENSION]


def _actions(doc):
    return [a for s in _root(doc).steps for a in s.actions]


# --------------------------------------------------------------------------- #
# REAL run (positional fallback, no metrics)
# --------------------------------------------------------------------------- #
def test_real_returns_valid_v2_document():
    doc = _convert(REAL)
    assert isinstance(doc, AtifTrajectoriesDocument)
    assert doc.meta.schema_version == "ATIF-v2.0"
    assert not [f for f in atif.validate_document(doc) if f.severity == atif.Severity.ERROR]
    root = _root(doc)
    assert root.trajectory.agent.name == "stratus"
    assert root.session_id == "service_port_conflict_hotel_reservation"
    # With no trajectory_id given, the session id names the trajectory.
    assert root.trajectory_id == "service_port_conflict_hotel_reservation"


def test_trajectory_id_is_used():
    doc = stratus.convert_file(next(REAL.glob("*.jsonl")), trajectory_id="results/b/stratus/p/run_1")
    assert _root(doc).trajectory_id == "results/b/stratus/p/run_1"


def test_real_stage_concatenation():
    doc = _convert(REAL)
    stages = _meta(doc)["stages"]
    assert [s["stage"] for s in stages] == [
        "diagnosis",
        "mitigation_attempt_0",
        "mitigation_attempt_1",
    ]
    # Stages are contiguous, non-overlapping, and cover all steps.
    assert stages[0]["first_step"] == 1
    assert stages[-1]["last_step"] == len(_root(doc).steps)
    for a, b in zip(stages, stages[1:], strict=False):
        assert b["first_step"] == a["last_step"] + 1


def test_real_step_counts():
    steps = _root(_convert(REAL)).steps
    assert len(steps) == 28
    sources = [s.source for s in steps]
    assert sources.count("system") == 3  # one per stage
    assert sources.count("user") == 3


def test_real_positional_tool_matching_all_linked():
    """Pre-fix run has no tool_call_id; positional fallback still gives every action its result."""
    doc = _convert(REAL)
    actions = _actions(doc)
    assert len(actions) == 30
    assert all(len(a.output) == 1 for a in actions)
    # Each action is referenced from its own step's content.
    for step in _root(doc).steps:
        refs = [c.action_id for c in step.content if c.type == "action"]
        assert refs == [a.action_id for a in step.actions]


def test_real_no_metrics_pre_fix():
    root = _root(_convert(REAL))
    assert all(s.metrics is None for s in root.steps)
    fm = root.trajectory.final_metrics
    assert fm.total_input_tokens is None
    assert fm.total_steps == 28


def test_real_submitted_and_boundary():
    meta = _meta(_convert(REAL))
    assert meta["submitted"] is True
    # diagnosis stage ends at its last step.
    diag = next(s for s in meta["stages"] if s["stage"] == "diagnosis")
    assert meta["diagnosis_submitted_step"] == diag["last_step"]


def test_real_dump_and_load_round_trip(tmp_path):
    doc = _convert(REAL)
    path = tmp_path / "trajectory.atif.jsonl"
    atif.dump(doc, path)
    assert atif.dumps(atif.load(path)) == atif.dumps(doc)


# --------------------------------------------------------------------------- #
# synthetic post-fix run (id-based matching + metrics)
# --------------------------------------------------------------------------- #
def test_ids_shape():
    doc = _convert(IDS)
    assert len(_root(doc).steps) == 8
    assert [s["stage"] for s in _meta(doc)["stages"]] == [
        "diagnosis",
        "mitigation_attempt_0",
    ]


def test_ids_id_based_tool_matching():
    doc = _convert(IDS)
    # The first agent step issues two parallel calls, matched by id.
    step = next(s for s in _root(doc).steps if len(s.actions) == 2)
    outputs = {a.action_id: a.output[0].text for a in step.actions}
    assert set(outputs) == {"call_d1", "call_d2"}
    assert outputs["call_d1"] == "recommendation-xyz 0/1 Pending"


def test_ids_metrics_populated():
    root = _root(_convert(IDS))
    metric_steps = [s for s in root.steps if s.metrics and s.metrics.input_tokens]
    assert len(metric_steps) == 4
    fm = root.trajectory.final_metrics
    assert fm.total_input_tokens == 1200 + 1500 + 1600 + 1700
    assert fm.total_output_tokens == 40 + 25 + 30 + 15
    assert fm.total_cache_read_tokens == 300  # only the first call reported cache_read
    assert fm.total_llm_calls == 4


def test_ids_totals_match_the_session_and_manifest():
    doc = _convert(IDS)
    fm = _root(doc).trajectory.final_metrics
    assert doc.sessions[0].session.final_metrics == fm
    assert doc.meta.manifest.sessions[0].session.final_metrics == fm


def test_ids_tool_name_preserved_on_action():
    action = _actions(_convert(IDS))[0]
    assert action.extensions[stratus.STRATUS_EXTENSION]["tool_name"] == "kubectl_get"


def test_ids_dump_and_load_round_trip(tmp_path):
    doc = _convert(IDS)
    path = tmp_path / "trajectory.atif.jsonl"
    atif.dump(doc, path)
    assert atif.dumps(atif.load(path)) == atif.dumps(doc)


def test_no_v1_compat_extension():
    """Stratus builds v2 itself, so nothing passes through the SDK's v1 upgrade."""
    assert b"com.harborframework.v1" not in atif.dumps(_convert(IDS))
