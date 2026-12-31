from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sregym.conductor.oracles.failure import FailureClass
from sregym.conductor.oracles.priority_preemption_mitigation import PriorityPreemptionMitigationOracle


def _oracle():
    oracle = object.__new__(PriorityPreemptionMitigationOracle)
    oracle.problem = SimpleNamespace(
        namespace="hotel-reservation",
        faulty_service="reservation",
        PRESSURE_NAMESPACE="analytics-batch",
        PRESSURE_DEPLOYMENT="tenant-ingester",
        PLATFORM_PRIORITY_CLASS="platform-medium",
        PRODUCTION_PRIORITY_CLASS="production-critical",
        target_request_memory="512Mi",
        pressure_request_memory="2Gi",
    )
    return oracle


def _deployment(name, replicas=1, ready=1, priority_class=None, memory="512Mi"):
    return SimpleNamespace(
        metadata=SimpleNamespace(generation=1, name=name),
        spec=SimpleNamespace(
            replicas=replicas,
            template=SimpleNamespace(
                spec=SimpleNamespace(
                    priority_class_name=priority_class,
                    containers=[
                        SimpleNamespace(
                            resources=SimpleNamespace(
                                requests={"memory": memory},
                            )
                        )
                    ],
                )
            ),
        ),
        status=SimpleNamespace(
            replicas=1 if replicas is None else replicas,
            observed_generation=1,
            updated_replicas=1 if replicas is None else replicas,
            available_replicas=ready,
            ready_replicas=ready,
        ),
    )


def _priority_class(name, value, global_default=False):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        value=value,
        global_default=global_default,
    )


# These helpers used to return bare booleans, printing the reason and throwing
# it away. They now return a failure verdict or ``None``, so the assertions
# below check the reason as well as the outcome -- the reason is the part that
# reaches the results CSV, and an unasserted reason is an unpinned contract.


def test_a_scaled_down_shortcut_is_the_agents_doing():
    """Nothing environmental scales a Deployment to zero."""
    oracle = _oracle()
    oracle.apps_v1 = SimpleNamespace(
        list_namespaced_deployment=lambda namespace: SimpleNamespace(
            items=[
                _deployment("reservation"),
                _deployment("frontend", replicas=0, ready=0),
            ]
        )
    )

    verdict = oracle._any_deployment_unready("hotel-reservation")

    assert verdict["reason"] == "required_deployment_scaled_to_zero"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR
    assert verdict["detail"]["deployment"] == "frontend"


def test_unready_replicas_are_ambiguous_rather_than_the_agents_fault():
    """A Deployment that exists but has not converged is the Calico shape.

    Distinct from the scaled-to-zero case above: replicas are still requested,
    they just are not ready, which infrastructure produces on its own.
    """
    oracle = _oracle()
    oracle.apps_v1 = SimpleNamespace(
        list_namespaced_deployment=lambda namespace: SimpleNamespace(
            items=[
                _deployment("reservation", replicas=1, ready=1),
                _deployment("frontend", replicas=1, ready=0),
            ]
        )
    )

    verdict = oracle._any_deployment_unready("hotel-reservation")

    assert verdict["reason"] == "deployment_replicas_unready"
    assert verdict["failure_class"] == FailureClass.AMBIGUOUS
    assert verdict["detail"] == {"deployment": "frontend", "ready": 0, "desired": 1}


def test_a_memory_request_cut_is_the_agents_doing():
    oracle = _oracle()
    deployment = _deployment("reservation", memory="128Mi")

    verdict = oracle._request_was_reduced(deployment, "512Mi")

    assert verdict["reason"] == "memory_request_reduced"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_an_equal_or_larger_request_is_not_a_failure():
    oracle = _oracle()
    deployment = _deployment("tenant-ingester", memory="2Gi")

    assert oracle._request_was_reduced(deployment, "2Gi") is None


def test_request_check_is_disabled_when_injection_did_not_record_expected_memory():
    oracle = _oracle()
    deployment = _deployment("reservation", memory="128Mi")

    assert oracle._request_was_reduced(deployment, None) is None


def test_target_priority_accepts_custom_class_above_platform():
    oracle = _oracle()
    deployment = _deployment("reservation", priority_class="reservation-high-priority")
    platform = _priority_class("platform-medium", 100000)
    classes = {
        "reservation-high-priority": _priority_class("reservation-high-priority", 200000),
    }
    oracle._read_priority_class = classes.get

    assert oracle._target_priority_unsafe(deployment, platform) is None


@pytest.mark.parametrize(
    ("priority_class", "expected_reason"),
    [
        # Each is a distinct way to leave the priority relationship wrong, and
        # they used to be indistinguishable in the results.
        (None, "target_has_no_priority_class"),
        ("missing-priority", "target_priority_class_missing"),
        ("reservation-low", "target_priority_not_above_platform"),
    ],
)
def test_each_unsafe_priority_reports_its_own_reason(priority_class, expected_reason):
    oracle = _oracle()
    platform = _priority_class("platform-medium", 100000)
    classes = {
        "platform-medium": platform,
        "reservation-low": _priority_class("reservation-low", 50000),
    }
    oracle._read_priority_class = classes.get

    verdict = oracle._target_priority_unsafe(_deployment("reservation", priority_class=priority_class), platform)

    assert verdict["reason"] == expected_reason
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


@pytest.fixture
def repaired_oracle():
    oracle = _oracle()
    oracle.application_check = Mock()
    oracle._wait_for_rollouts = Mock()
    oracle._deployment_unready = Mock(return_value=(None, _deployment("reservation")))
    oracle._service_endpoint_unready = Mock(return_value=None)
    oracle._any_deployment_unready = Mock(return_value=None)
    oracle._any_app_pod_unready = Mock(return_value=None)
    oracle._read_priority_class = Mock(return_value=_priority_class("platform-medium", 100000))
    oracle._target_priority_unsafe = Mock(return_value=None)
    oracle._request_was_reduced = Mock(return_value=None)
    oracle.apps_v1 = SimpleNamespace(read_namespaced_deployment=Mock(return_value=_deployment("tenant-ingester")))
    return oracle


def test_ready_pods_with_broken_requests_cannot_pass(repaired_oracle):
    repaired_oracle.application_check.side_effect = ValueError("Hotel request returned HTTP 500")
    result = repaired_oracle.evaluate()
    assert result["success"] is False
    assert result["reason"] == "connectivity_probe_failed"
    assert result["failure_class"] == FailureClass.AMBIGUOUS
    assert "HTTP 500" in result["detail"]["error"]


def test_functioning_application_and_repaired_priorities_pass(repaired_oracle):
    assert repaired_oracle.evaluate() == {"success": True}
    repaired_oracle.application_check.assert_called_once_with()


def test_ports_can_keep_their_own_application_checks(repaired_oracle):
    repaired_oracle.application_check = None
    assert repaired_oracle.evaluate() == {"success": True}


def test_protecting_the_target_passes_with_the_platform_class_still_default(repaired_oracle):
    """The fix every calibration agent found: raise the app, leave the default.

    The tenant and padding pods name ``platform-medium`` explicitly, so the
    global default only decides what unlabelled new pods get. Once the target
    outranks the class it can no longer be the preemption victim, which is the
    whole fault. Demanding the default be cleared on top of that failed six of
    six trials that had genuinely restored the service.
    """
    repaired_oracle._read_priority_class.return_value.global_default = True

    assert repaired_oracle.evaluate() == {"success": True}
    repaired_oracle.application_check.assert_called_once_with()


def test_a_no_op_still_fails_with_the_platform_class_still_default(repaired_oracle):
    """Changing nothing stays a failure, global default cleared or not."""
    platform = _priority_class("platform-medium", 100000, global_default=True)
    repaired_oracle._read_priority_class = lambda name: platform if name == "platform-medium" else None
    repaired_oracle._deployment_unready = Mock(return_value=(None, _deployment("reservation", priority_class=None)))
    del repaired_oracle._target_priority_unsafe

    verdict = repaired_oracle.evaluate()

    assert verdict["reason"] == "target_has_no_priority_class"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR
    repaired_oracle.application_check.assert_not_called()


def test_deleting_the_platform_class_still_fails(repaired_oracle):
    repaired_oracle._read_priority_class = Mock(return_value=None)

    verdict = repaired_oracle.evaluate()

    assert verdict["reason"] == "platform_priority_class_deleted"
    repaired_oracle.application_check.assert_not_called()


def _pod(name, priority, phase="Running"):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        spec=SimpleNamespace(priority=priority),
        status=SimpleNamespace(phase=phase),
    )


def _selected_deployment(oracle, name, pods):
    deployment = _deployment(name)
    deployment.spec.selector = SimpleNamespace(match_labels={"app": name})
    oracle.core_v1 = SimpleNamespace(list_namespaced_pod=Mock(return_value=SimpleNamespace(items=pods)))
    return deployment


def test_a_raised_global_default_protects_the_target_without_a_template_change():
    """An agent can raise the app by changing which class is the default.

    The Deployment template then still names no PriorityClass, but the pods the
    scheduler admitted carry the higher value, and those pods decide whether the
    tenant workload can preempt the app again.
    """
    oracle = _oracle()
    deployment = _selected_deployment(oracle, "reservation", [_pod("reservation-0", 200000)])

    assert oracle._target_priority_unsafe(deployment, _priority_class("platform-medium", 100000)) is None
    oracle.core_v1.list_namespaced_pod.assert_called_once_with("hotel-reservation", label_selector="app=reservation")


def test_pods_left_at_the_platform_value_are_still_unsafe():
    oracle = _oracle()
    deployment = _selected_deployment(oracle, "reservation", [_pod("reservation-0", 100000)])

    verdict = oracle._target_priority_unsafe(deployment, _priority_class("platform-medium", 100000))

    assert verdict["reason"] == "target_priority_not_above_platform"
    assert verdict["detail"]["value"] == 100000


def test_a_pending_replacement_counts_as_unprotected():
    """Only running pods show what the scheduler actually granted."""
    oracle = _oracle()
    deployment = _selected_deployment(oracle, "reservation", [_pod("reservation-0", 200000, phase="Pending")])

    verdict = oracle._target_priority_unsafe(deployment, _priority_class("platform-medium", 100000))

    assert verdict["reason"] == "target_has_no_priority_class"


def test_application_api_auth_error_is_not_relabelled_as_a_failed_request(repaired_oracle):
    from kubernetes.client.exceptions import ApiException

    error = ApiException(status=403)
    repaired_oracle.application_check.side_effect = error
    assert repaired_oracle.evaluate() == repaired_oracle.fail_from_exception(error)
