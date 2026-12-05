"""No oracle may stop a problem's workload. Structural, over the whole tree.

An oracle's ``evaluate()`` is run far more often than once at the end of an
attempt: Harbor polls it after injection as its pre-agent fault-readiness gate
(``harbor/backend.py``), polls it again after the reference recovery until it
passes, and the problem validator polls it until it fails. A ``stop_*`` control
joins a thread or cancels a workload for good, and nothing the oracle does
afterwards brings it back -- so one of these calls inside an evaluation ends
the incident for the whole session, before the agent has even been handed the
cluster. That is what killed the customer traffic of
``stale_hostaliases_dns_poisoning_astronomy_shop`` and the team activity of the
GitLab notification problems.

Where the measurement genuinely needs a quiet cluster, the conductor ends the
attempt first through ``Problem.end_attempt()``.

The banned names are *derived* from the problems tree rather than listed here,
so a problem that adds a new ``stop_*`` control is covered the day it lands.
Deliberately not banned:

- ``pause_*``/``resume_*``, which restore the workload. ``ops_notifications``
  and ``channel_counts`` pause inside a ``try`` and resume in its ``finally``.
- ``start_*``, which creates rather than destroys. ``rpc_retry_storm`` starts
  the load generator that *is* its measurement.
"""

import ast
from pathlib import Path

import sregym

ROOT = Path(sregym.__file__).parent / "conductor"
PROBLEMS, ORACLES = ROOT / "problems", ROOT / "oracles"


def teardown_controls(tree: ast.AST) -> set[str]:
    """``stop_*`` methods defined on a class in this module."""
    return {
        item.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        for item in node.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("stop_")
    }


def references(tree: ast.AST, names: set[str]) -> list[tuple[int, str]]:
    """Where this module names one of ``names``, as an attribute or as a string.

    The string form is the one the oracles actually used:
    ``getattr(self.problem, "stop_activity", None)``.
    """
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in names:
            found.append((node.lineno, node.attr))
        elif isinstance(node, ast.Constant) and node.value in names:
            found.append((node.lineno, node.value))
    return sorted(set(found))


def banned_names() -> set[str]:
    names: set[str] = set()
    for path in PROBLEMS.rglob("*.py"):
        names |= teardown_controls(ast.parse(path.read_text()))
    return names


def test_the_problems_tree_declares_workload_teardown_controls():
    """Guards the two tests below against silently checking nothing.

    ``stop_traffic`` is the one the fix below is about, so it is named rather
    than only counted; the count keeps the scan honest if that method is ever
    renamed.
    """
    names = banned_names()
    assert "stop_traffic" in names
    assert len(names) >= 2


def test_no_oracle_stops_a_problems_workload():
    names = banned_names()
    offenders = [
        f"{path.relative_to(ROOT.parent.parent)}:{line} calls {name}()"
        for path in sorted(ORACLES.rglob("*.py"))
        for line, name in references(ast.parse(path.read_text()), names)
    ]
    assert not offenders, (
        "An oracle measures the attempt, it does not end it. Harbor evaluates the mitigation "
        "oracle before the agent starts, so these stop the problem's workload for the whole "
        "session. Move the call into the problem's end_attempt(), which the conductor calls "
        "before the terminal grade:\n  " + "\n  ".join(offenders)
    )


def test_the_scan_catches_both_shapes_of_the_call():
    source = """
class O:
    def evaluate(self):
        self.problem.stop_traffic()
        stop = getattr(self.problem, "stop_activity", None)
        self.problem.pause_activity()
"""
    hits = references(ast.parse(source), {"stop_traffic", "stop_activity"})
    assert hits == [(4, "stop_traffic"), (5, "stop_activity")]
