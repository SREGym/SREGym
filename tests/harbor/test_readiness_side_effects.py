"""Harbor's pre-agent readiness gate must leave the attempt as the problem built it.

``Backend.setup()`` evaluates the mitigation oracle after injection and
before it publishes the agent's kubeconfig. It used to do that through
``ConductorSession.grade()`` for every oracle that was not exactly a
``CompoundedOracle``, so an oracle that ended the attempt inside ``evaluate``
ended it before the agent had one: the customer-traffic thread of
``stale_hostaliases_dns_poisoning_astronomy_shop`` was joined for the whole
session.

These cover the gate itself. The structural ban on an oracle ever stopping a
problem's workload lives in ``tests/oracles/test_oracles_do_not_end_attempts``.
"""

import json
import logging
from types import SimpleNamespace

import pytest

from sregym.conductor.conductor import Conductor
from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.compound import CompoundedOracle
from sregym.harbor import protocol
from sregym.harbor.backend import Backend, ConductorSession

FAULT_LIVE = {"success": False, "reason": "fault_still_present", "failure_class": "agent_error"}


class WorkloadProblem:
    """A problem whose incident keeps a background workload running."""

    def __init__(self, oracle_factory):
        self.workload_running = True
        self.ends = 0
        self.mitigation_oracle = oracle_factory(self)

    def end_attempt(self):
        self.ends += 1
        self.workload_running = False


class MeasuringOracle(Oracle):
    """Measures the cluster. Takes the base class's readiness path."""

    def __init__(self, problem, verdict=FAULT_LIVE):
        super().__init__(problem)
        self.verdict = verdict
        self.calls = 0

    def evaluate(self):
        self.calls += 1
        return dict(self.verdict)


class StopsTheWorkload(MeasuringOracle):
    """The defect, as the five affected oracles were written."""

    def evaluate(self):
        self.problem.workload_running = False
        return super().evaluate()


def harbor_session(problem):
    """A ConductorSession over a real Conductor, as the Harbor backend builds it."""
    conductor = Conductor.__new__(Conductor)
    conductor.problem = problem
    conductor.logger = logging.getLogger("test.readiness")
    conductor.execution_start_time = 0.0
    session = ConductorSession("example", advertise_host="127.0.0.1", proxy_port=16443)
    session.conductor = conductor
    return session


def session_grade(problem):
    return harbor_session(problem).grade()


@pytest.mark.parametrize("has_reference_repair", [False, True])
def test_reference_recovery_uses_the_grading_hook_when_available(has_reference_repair):
    actions = []
    problem = SimpleNamespace(
        app=SimpleNamespace(namespaces=["shop"]),
        recover_fault=lambda: actions.append("recover"),
    )
    if has_reference_repair:
        problem.recover_for_grading = lambda: actions.append("repair")
    session = harbor_session(problem)
    session.conductor.kubectl = SimpleNamespace(wait_for_ready=lambda ns, **kwargs: actions.append(ns))
    session.recover()
    assert actions == ["repair" if has_reference_repair else "recover", "shop"]


def test_readiness_leaves_the_background_workload_running():
    problem = WorkloadProblem(MeasuringOracle)
    session = harbor_session(problem)

    assert session.check_fault()["reason"] == "fault_still_present"
    assert problem.workload_running
    assert problem.ends == 0


def test_the_terminal_grade_still_ends_the_attempt_before_it_measures():
    seen = []
    problem = WorkloadProblem(MeasuringOracle)
    problem.mitigation_oracle.evaluate = lambda: seen.append(problem.workload_running) or dict(FAULT_LIVE)

    assert session_grade(problem)["reason"] == "fault_still_present"
    assert problem.ends == 1
    # Ended before the measurement, exactly where the oracles used to stop the
    # workload themselves, so a drained measurement stays drained.
    assert seen == [False]


def test_a_problem_without_the_hook_still_grades():
    """Stand-in problems and adapters that are not Problem subclasses."""
    oracle = MeasuringOracle(None, {"success": True})
    problem = SimpleNamespace(mitigation_oracle=oracle)
    assert session_grade(problem)["success"] is True


def test_readiness_never_runs_the_terminal_grade_path():
    problem = WorkloadProblem(MeasuringOracle)
    session = harbor_session(problem)
    graded = []
    session.conductor._evaluate_mitigation = lambda solution: graded.append(solution) or dict(FAULT_LIVE)

    session.check_fault()
    assert graded == []


def backend_over(problem, tmp_path, **options):
    """The real Backend and ConductorSession, with only the deploy stubbed out."""
    session = harbor_session(problem)
    kubeconfig = tmp_path / "agent-kubeconfig"
    kubeconfig.write_text("kubeconfig")
    session.setup = lambda: str(kubeconfig)
    session.close = lambda: None
    backend = Backend(
        session,
        problem_id="example",
        shared_dir=tmp_path / "shared",
        output_dir=tmp_path / "output",
        solution_path=tmp_path / "solution" / "solve.sh",
        grade_token="grade-token",
        fault_live_interval_s=0,
        **options,
    )
    return backend


def test_setup_hands_the_agent_a_cluster_whose_workload_is_still_running(tmp_path):
    """The whole chain: Backend.setup -> readiness -> READY, then the verifier grades."""
    problem = WorkloadProblem(MeasuringOracle)
    backend = backend_over(problem, tmp_path)

    assert backend.setup() is True
    assert (backend.shared_dir / protocol.STATE_NAME).read_text().strip() == protocol.STATE_READY
    assert problem.workload_running and problem.ends == 0

    assert backend.grade()["mitigation"]["reason"] == "fault_still_present"
    assert not problem.workload_running and problem.ends == 1


def test_setup_refuses_to_start_the_agent_when_the_fault_is_not_live(tmp_path, without_kubectl):
    problem = WorkloadProblem(lambda p: MeasuringOracle(p, {"success": True}))
    backend = backend_over(problem, tmp_path, fault_live_timeout_s=0)

    assert backend.setup() is False
    assert (backend.shared_dir / protocol.STATE_NAME).read_text().strip() == protocol.STATE_FAILED
    error = json.loads((backend.shared_dir / protocol.STATUS_NAME).read_text())["error"]
    assert "had not seen the fault" in error
    assert problem.workload_running


class NarrowerCompound(CompoundedOracle):
    """A subclass. ``type(oracle) is CompoundedOracle`` excluded these."""


def test_a_compounded_oracle_subclass_takes_the_cheap_readiness_path():
    fault = MeasuringOracle(None)
    health = MeasuringOracle(None, {"success": True})
    problem = SimpleNamespace(mitigation_oracle=NarrowerCompound(None, fault=fault, app_health=health))

    verdict = harbor_session(problem).check_fault()

    assert verdict["failure_class"] == "agent_error"
    assert [child["name"] for child in verdict["oracles"]] == ["fault"]
    assert (fault.calls, health.calls) == (1, 0)


def test_the_workload_check_is_not_vacuous():
    """An oracle written the old way still loses the workload through readiness.

    So the assertions above fail if the fix is reverted in an oracle rather
    than in the gate.
    """
    problem = WorkloadProblem(StopsTheWorkload)
    harbor_session(problem).check_fault()
    assert not problem.workload_running


@pytest.mark.parametrize(
    "problem_module,problem_class",
    [
        (
            "sregym.conductor.problems.stale_hostaliases_dns_poisoning_astronomy_shop",
            "StaleHostAliasesDNSPoisoningAstronomyShop",
        ),
    ],
)
def test_each_affected_problem_stops_its_workload_from_end_attempt(problem_module, problem_class):
    """What the oracles used to do in evaluate(), the problems now do once."""
    import importlib

    klass = getattr(importlib.import_module(problem_module), problem_class)
    problem = object.__new__(klass)
    stopped = []
    for name in ("stop_activity", "stop_traffic"):
        if hasattr(klass, name):
            setattr(problem, name, lambda name=name: stopped.append(name))
    problem._prepared = True  # the hostaliases migration guard

    problem.end_attempt()
    assert len(stopped) == 1


def test_the_hostaliases_hook_does_not_drain_an_unprepared_problem():
    """Cleanup calls recover_fault() before preparation; there is no thread yet."""
    from sregym.conductor.problems.stale_hostaliases_dns_poisoning_astronomy_shop import (
        StaleHostAliasesDNSPoisoningAstronomyShop,
    )

    problem = object.__new__(StaleHostAliasesDNSPoisoningAstronomyShop)
    problem._prepared = False
    problem.stop_traffic = lambda: pytest.fail("an unprepared problem has no traffic to drain")
    problem.end_attempt()
