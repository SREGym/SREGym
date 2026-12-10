"""``ImbalanceMitigationOracle`` must not crash on a state the agent can reach.

Three paths used to raise out of ``evaluate``: ``max([])`` when no pod matched,
``int()`` over ``kubectl top``'s error text parsed as rows, and a ``NameError``
when the problem named no deployment. All three reached the conductor's handler,
matched no cause in ``fail_from_exception`` and became ``oracle_raised`` ->
HARNESS_ERROR, which the Harbor scorer excludes. So an agent that deleted or
zeroed the Deployment was not charged: its trial disappeared from the
denominator instead.

These tests pin the verdict each state produces, and the two measuring paths
either side of them as controls.
"""

import pytest

from sregym.conductor.oracles.failure import FailureClass
from sregym.conductor.oracles.imbalance_mitigation import ImbalanceMitigationOracle


class _KubeCtl:
    """Returns one canned ``kubectl top`` reading per call, last one repeating."""

    def __init__(self, readings):
        self.readings = list(readings)
        self.calls = 0

    def get_pod_cpu_usage(self, namespace):
        self.calls += 1
        return self.readings[min(self.calls - 1, len(self.readings) - 1)]


class _Problem:
    def __init__(self, readings, faulty_service=("frontend",)):
        self.kubectl = _KubeCtl(readings)
        self.namespace = "astronomy-shop"
        self.faulty_service = list(faulty_service)


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    """The oracle sleeps ten seconds between samples; tests should not."""
    monkeypatch.setattr("sregym.conductor.oracles.imbalance_mitigation.time.sleep", lambda _: None)


def _evaluate(readings, faulty_service=("frontend",)):
    oracle = ImbalanceMitigationOracle(problem=_Problem(readings, faulty_service))
    return oracle.evaluate()


BALANCED = {"frontend-a": "100", "frontend-b": "110", "cart-a": "40"}
IMBALANCED = {"frontend-a": "900", "frontend-b": "100", "frontend-c": "100"}
# The namespace is alive and measurable; the graded Deployment has no pod in it.
NO_FRONTEND = {"cart-a": "40", "checkout-a": "35"}
# What get_pod_cpu_usage returns when `kubectl top` fails: its own stderr, split
# into "pod" and "cpu" columns.
METRICS_DOWN = {"error:": "Metrics"}


def test_a_balanced_deployment_passes():
    """Control: the measuring path still reaches a verdict."""
    assert _evaluate([BALANCED]) == {"success": True}


def test_an_imbalanced_deployment_is_charged_to_the_agent():
    """Control: the fault still being present is still an agent error."""
    verdict = _evaluate([IMBALANCED])
    assert verdict["reason"] == "fault_still_present"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_a_deleted_or_zeroed_deployment_is_charged_rather_than_dropped():
    """``max([])`` used to raise here, and the trial vanished instead of failing.

    The namespace's other pods report CPU, so the metrics pipeline is working
    and this Deployment simply has no pod left. The problem scaled it up and
    waited for it to be ready before injecting, so an actor removed it.
    """
    verdict = _evaluate([NO_FRONTEND])
    assert verdict["success"] is False
    assert verdict["reason"] == "graded_workload_absent"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_a_metrics_outage_is_not_charged_to_the_agent():
    """``int("Metrics")`` used to raise here.

    An absent measurement is the cluster's problem. It must not be charged to
    the agent, and must not read as a balanced workload either.
    """
    verdict = _evaluate([METRICS_DOWN])
    assert verdict["success"] is False
    assert verdict["reason"] == "cpu_metrics_unavailable"
    assert verdict["failure_class"] == FailureClass.ENVIRONMENT_ERROR


def test_an_unreadable_reading_for_a_graded_pod_is_a_metrics_outage():
    """A row for the right pod whose CPU column is not a number."""
    verdict = _evaluate([{"frontend-a": "Metrics", "cart-a": "40"}])
    assert verdict["reason"] == "cpu_metrics_unavailable"
    assert verdict["failure_class"] == FailureClass.ENVIRONMENT_ERROR


def test_no_deployment_to_measure_is_our_bug_and_never_a_pass():
    """``print(deployment_name)`` used to raise NameError on an empty list.

    Without the print it would have returned ``success: True`` without measuring
    anything, which is worse. No agent can empty the problem's faulty_service,
    so this is SREGym's own misconfiguration.
    """
    verdict = _evaluate([BALANCED], faulty_service=())
    assert verdict["success"] is False
    assert verdict["reason"] == "no_graded_workload_configured"
    assert verdict["failure_class"] == FailureClass.HARNESS_ERROR


def test_a_pod_whose_metrics_have_not_arrived_yet_is_given_the_warmup_allowance():
    """A replaced pod has no metrics for a while; that is not a deleted one."""
    assert _evaluate([NO_FRONTEND, NO_FRONTEND, BALANCED]) == {"success": True}


def test_every_deployment_named_is_measured():
    """Control for the loop the NameError fix touched: the oracle still walks
    every named deployment, and the summary names them all."""
    readings = {"frontend-a": "100", "frontend-b": "110", "cart-a": "900", "cart-b": "100", "cart-c": "100"}
    verdict = _evaluate([readings], faulty_service=("frontend", "cart"))
    assert verdict["reason"] == "fault_still_present"
    assert verdict["detail"]["deployment"] == "cart"
