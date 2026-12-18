"""Read-only handover capture runs after propagation, before agent access."""

import ast
import asyncio
import logging
import pathlib
from types import SimpleNamespace

import pytest

import sregym
from sregym.conductor.conductor import Conductor
from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.compound import CompoundedOracle


def conductor(oracle, *, propagation=1200, override=None):
    c = object.__new__(Conductor)
    # Set by the real _inject_fault, which these tests replace.
    c.fault_spec = {"fault_injected_at": 0.0}
    c.logger = logging.getLogger(__name__)
    c.problem = SimpleNamespace(mitigation_oracle=oracle, propagation_duration_s=propagation)
    c.config = SimpleNamespace(propagation_override_s=override, enable_noise=False)
    c.stage_sequence = [{"name": "diagnosis"}, {"name": "mitigation"}]
    c.fault_injected = False
    c._attempt_closed = False
    c._inject_fault = lambda: setattr(c, "fault_injected", True)
    return c


@pytest.mark.parametrize("override,expected_wait", [(None, 1200), (0, None), (15, 15)])
def test_capture_follows_the_actual_propagation_window(monkeypatch, override, expected_wait):
    events = []

    async def sleep(seconds):
        assert not c.waiting_for_agent
        events.append(("wait", seconds))

    def capture():
        assert not c.waiting_for_agent
        assert c.fault_injected
        events.append(("capture", None))

    c = conductor(SimpleNamespace(capture_handover=capture), override=override)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    asyncio.run(c._advance_to_next_stage())
    assert events == ([("wait", expected_wait)] if expected_wait else []) + [("capture", None)]
    assert c.waiting_for_agent
    asyncio.run(c._advance_to_next_stage(1))
    assert sum(event[0] == "capture" for event in events) == 1


def test_failed_capture_does_not_admit_the_agent():
    def fail():
        raise RuntimeError("Cannot preserve the handover records")

    c = conductor(SimpleNamespace(capture_handover=fail), override=0)
    with pytest.raises(RuntimeError, match="handover records"):
        asyncio.run(c._advance_to_next_stage())
    assert not c.waiting_for_agent


@pytest.mark.parametrize("oracle", [None, type("ExistingOracle", (Oracle,), {"evaluate": lambda *a: {}})(None)])
def test_existing_oracles_keep_their_noop_lifecycle(oracle):
    c = conductor(oracle, override=0)
    asyncio.run(c._advance_to_next_stage())
    assert c.waiting_for_agent


def test_the_hook_reaches_children_of_a_compounded_oracle():
    """The conductor calls the problem's oracle; a composed child must still get its mark."""
    captured = []
    child = type("Child", (Oracle,), {"evaluate": lambda *a: {}, "capture_handover": lambda s: captured.append(s)})
    problem = SimpleNamespace(mitigation_oracle=None)
    inner = CompoundedOracle(problem, child(problem))
    outer = CompoundedOracle(problem, inner, other=child(problem))

    c = conductor(outer, override=0)
    asyncio.run(c._advance_to_next_stage())
    assert len(captured) == 2
    assert c.waiting_for_agent


# --------------------------------------------------------------- the single caller
PACKAGE = pathlib.Path(sregym.__file__).parent
CONDUCTOR = PACKAGE / "conductor" / "conductor.py"
# The conductor takes the mark; the composition layer only passes it on to its children.
CALLERS = (CONDUCTOR, PACKAGE / "conductor" / "oracles" / "compound.py")


def _is_super_call(node):
    """``super().capture_handover()`` -- an override chaining to its parent.

    That is not a second entry point: it runs only because something already
    called the override, so it cannot take the mark at a moment of its own. An
    oracle that needs to record more than the base does has to be able to say so.
    """
    value = node.func.value
    return isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "super"


def _handover_calls(path):
    """Lines in ``path`` that *initiate* a ``*.capture_handover`` / ``*.note_handover``."""
    tree = ast.parse(path.read_text())
    return [
        (node.lineno, node.func.attr)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("capture_handover", "note_handover")
        and not _is_super_call(node)
    ]


def test_only_the_conductor_takes_the_handover_mark():
    """A problem that snapshots in inject_fault grades the whole propagation window.

    The mark belongs to one lifecycle point, the conductor's post-propagation call. A
    problem that needs pre-agent work of its own has ``capture_agent_handover``, which
    runs just before it.
    """
    offenders = {
        str(path.relative_to(PACKAGE.parent)): _handover_calls(path)
        for path in sorted(PACKAGE.rglob("*.py"))
        if path not in CALLERS and _handover_calls(path)
    }
    assert offenders == {}
    assert [name for _, name in _handover_calls(CONDUCTOR)] == ["capture_handover"]


def test_no_oracle_keeps_a_second_handover_entry_point():
    """``note_handover`` was the pre-hook name. Both names must not coexist again."""
    defined = [
        f"{path.relative_to(PACKAGE.parent)}:{node.lineno}"
        for path in sorted(PACKAGE.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.FunctionDef) and node.name.startswith("note_handover")
    ]
    assert defined == []
