from types import SimpleNamespace
from unittest.mock import Mock, patch

import yaml

from sregym.conductor.problems.apps.saleor.resources import PriorityPreemptionCascadeSaleor
from sregym.service.apps.saleor.application import Saleor


def test_cleanup_runs_support_and_application_cleanup_once():
    application_cleanup = Mock()
    app = SimpleNamespace(
        namespace="saleor", description="Saleor.", cleanup=application_cleanup, create_workload=Mock()
    )
    module = "sregym.conductor.problems.priority_preemption_cascade"
    with (
        patch("sregym.conductor.problems.apps.saleor.resources.make_app", return_value=app),
        patch("sregym.conductor.problems.apps.saleor.resources.configure_port"),
        patch(f"{module}.KubeCtl"),
        patch(f"{module}.client.AppsV1Api"),
        patch(f"{module}.client.CoreV1Api"),
        patch(f"{module}.client.SchedulingV1Api"),
        patch(f"{module}.LLMAsAJudgeOracle"),
    ):
        problem = PriorityPreemptionCascadeSaleor()
    problem._delete_support_resources = Mock()

    problem.app.cleanup()

    problem._delete_support_resources.assert_called_once_with()
    application_cleanup.assert_called_once_with()


def test_saleor_priority_preemption_sets_liveness_threshold_and_timeout():
    problem = object.__new__(PriorityPreemptionCascadeSaleor)
    assert problem.DEPLOYMENT_READY_TIMEOUT_S == 300

    with_liveness = SimpleNamespace(liveness_probe=SimpleNamespace(failure_threshold=3))
    patch_dict = problem._extra_target_container_patch(with_liveness)
    assert patch_dict == {"livenessProbe": {"failureThreshold": 12}}
    assert "startupProbe" not in patch_dict

    without_liveness = SimpleNamespace(liveness_probe=None)
    assert problem._extra_target_container_patch(without_liveness) == {}


def test_saleor_priority_preemption_configures_180s_window_and_baseline():
    app = SimpleNamespace(namespace="saleor", description="Saleor.", cleanup=Mock(), create_workload=Mock())
    cascade_mod = "sregym.conductor.problems.priority_preemption_cascade"
    env_mod = "sregym.conductor.problems.environment"
    saleor_mod = "sregym.conductor.problems.apps.saleor.resources"
    with (
        patch(f"{saleor_mod}.make_app", return_value=app),
        patch(f"{saleor_mod}.client.AppsV1Api"),
        patch(f"{saleor_mod}.client.CoreV1Api"),
        patch(f"{saleor_mod}.client.SchedulingV1Api"),
        patch(f"{cascade_mod}.KubeCtl"),
        patch(f"{cascade_mod}.client.AppsV1Api"),
        patch(f"{cascade_mod}.client.CoreV1Api"),
        patch(f"{cascade_mod}.client.SchedulingV1Api"),
        patch(f"{cascade_mod}.LLMAsAJudgeOracle"),
        patch(f"{env_mod}.KubeCtl"),
        patch(f"{env_mod}.LLMAsAJudgeOracle"),
    ):
        problem = PriorityPreemptionCascadeSaleor()

    assert problem.baseline_duration_s == 180
    assert problem.app.description.startswith("Saleor. ")
    assert "without reducing those requests" in problem.app.description
    assert problem.mitigation_oracle.oracles["app_health"].window_s == 180.0


def test_the_ground_truth_does_not_claim_an_outage_the_replica_count_prevents():
    """saleor.api runs two replicas, so one preempted pod is not an outage.

    The expected answer handed to the diagnosis judge said the Service "has no
    endpoints and the API is down". The injector preempts one API pod; the
    other keeps serving, so the Service keeps its endpoints. An agent that
    reported what the cluster actually shows -- one of two replicas Pending,
    the survivor saturated -- was graded against an overstatement of its own
    incident, and the oracle's Service-endpoint check never fires here either.
    """
    values = yaml.safe_load(Saleor.values_file.read_text())
    assert values["saleor"]["api"]["replicaCount"] > 1

    captured = Mock()
    app = SimpleNamespace(namespace="saleor", description="Saleor.", cleanup=Mock(), create_workload=Mock())
    module = "sregym.conductor.problems.priority_preemption_cascade"
    with (
        patch("sregym.conductor.problems.apps.saleor.resources.make_app", return_value=app),
        patch("sregym.conductor.problems.apps.saleor.resources.configure_port", captured),
        patch(f"{module}.KubeCtl"),
        patch(f"{module}.client.AppsV1Api"),
        patch(f"{module}.client.CoreV1Api"),
        patch(f"{module}.client.SchedulingV1Api"),
        patch(f"{module}.LLMAsAJudgeOracle"),
    ):
        PriorityPreemptionCascadeSaleor()

    description = captured.call_args.kwargs["description"]
    assert "has no endpoints" not in description
    assert "the API is down" not in description
    # It still has to name the real symptom, not go vague to pass this test.
    assert "replica count" in description and "Pending" in description
