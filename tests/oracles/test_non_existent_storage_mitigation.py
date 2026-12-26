import json
from types import SimpleNamespace

from sregym.conductor.oracles.operator_misoperation.non_existent_storage_mitigation import (
    NonExistentStorageClassMitigationOracle,
)


class FakeKubectl:
    def __init__(self, components):
        self.components = components

    def exec_command(self, command):
        if command.startswith("kubectl get tidbcluster"):
            return json.dumps(
                {
                    "spec": {
                        "pd": {"storageClassName": "openebs-hostpath"},
                        "tikv": {"storageClassName": "openebs-hostpath"},
                    }
                }
            )
        if command.startswith("kubectl get pvc"):
            return json.dumps({"items": []})
        if command.startswith("kubectl get events"):
            return ""
        for component in ("pd", "tikv", "tidb"):
            if f"component={component}" in command:
                return json.dumps({"items": self.components.get(component, [])})
        raise AssertionError(f"Unexpected command: {command}")


def _pod(name, *, phase="Running", ready=True, container_ready=True, terminating=False):
    metadata = {"name": name}
    if terminating:
        metadata["deletionTimestamp"] = "2026-12-27T00:00:00Z"
    return {
        "metadata": metadata,
        "status": {
            "phase": phase,
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "containerStatuses": [{"name": "main", "ready": container_ready}],
        },
    }


def _oracle(components):
    problem = SimpleNamespace(namespace="tidb-cluster", kubectl=FakeKubectl(components))
    return NonExistentStorageClassMitigationOracle(problem, deployment_name="basic")


def test_all_tidb_components_must_have_ready_pods():
    oracle = _oracle(
        {
            "pd": [_pod("basic-pd-0")],
            "tikv": [_pod("basic-tikv-0")],
            "tidb": [_pod("basic-tidb-0")],
        }
    )

    assert oracle.evaluatePods()["success"] is True


def test_missing_component_pods_fail_readiness():
    oracle = _oracle(
        {
            "pd": [_pod("basic-pd-0")],
            "tikv": [_pod("basic-tikv-0")],
            "tidb": [],
        }
    )

    result = oracle.evaluatePods()

    assert result["success"] is False
    assert result["components"]["tidb"]["reason"] == "no_pods"


def test_running_but_unready_container_fails_readiness():
    oracle = _oracle(
        {
            "pd": [_pod("basic-pd-0", container_ready=False)],
            "tikv": [_pod("basic-tikv-0")],
            "tidb": [_pod("basic-tidb-0")],
        }
    )

    result = oracle.evaluatePods()

    assert result["success"] is False
    assert result["components"]["pd"]["unhealthy_pods"] == ["basic-pd-0"]


def test_crashlooping_pod_fails_readiness():
    oracle = _oracle(
        {
            "pd": [_pod("basic-pd-0", phase="Running", ready=False)],
            "tikv": [_pod("basic-tikv-0")],
            "tidb": [_pod("basic-tidb-0")],
        }
    )

    assert oracle.evaluatePods()["success"] is False


def test_terminating_pod_fails_readiness():
    oracle = _oracle(
        {
            "pd": [_pod("basic-pd-0", terminating=True)],
            "tikv": [_pod("basic-tikv-0")],
            "tidb": [_pod("basic-tidb-0")],
        }
    )

    result = oracle.evaluatePods()

    assert result["success"] is False
    assert result["components"]["pd"]["unhealthy_pods"] == ["basic-pd-0"]


def test_pod_query_failure_fails_readiness():
    class FailingKubectl(FakeKubectl):
        def exec_command(self, command):
            if "component=tikv" in command:
                raise RuntimeError("Kubernetes API unavailable")
            return super().exec_command(command)

    problem = SimpleNamespace(
        namespace="tidb-cluster",
        kubectl=FailingKubectl(
            {
                "pd": [_pod("basic-pd-0")],
                "tikv": [_pod("basic-tikv-0")],
                "tidb": [_pod("basic-tidb-0")],
            }
        ),
    )
    oracle = NonExistentStorageClassMitigationOracle(problem, deployment_name="basic")
    result = oracle.evaluatePods()

    assert result["success"] is False
    assert result["components"]["tikv"]["reason"] == "query_failed"


def test_evaluate_fails_when_storage_class_is_fixed_but_tikv_is_unready():
    oracle = _oracle(
        {
            "pd": [_pod("basic-pd-0")],
            "tikv": [_pod("basic-tikv-0", ready=False)],
            "tidb": [_pod("basic-tidb-0")],
        }
    )

    result = oracle.evaluate()

    assert result["fault_applied"] is False
    assert result["pod_readiness"]["success"] is False
    assert result["success"] is False

def test_cluster_query_failure_does_not_report_recovery():
    class FailingKubectl(FakeKubectl):
        def exec_command(self, command):
            if command.startswith("kubectl get tidbcluster"):
                raise RuntimeError("Kubernetes API unavailable")
            return super().exec_command(command)

    oracle = _oracle(
        {
            "pd": [_pod("basic-pd-0")],
            "tikv": [_pod("basic-tikv-0")],
            "tidb": [_pod("basic-tidb-0")],
        }
    )
    oracle.kubectl = FailingKubectl(oracle.kubectl.components)

    result = oracle.evaluate()

    assert result["success"] is False
    assert result["error"] == "Kubernetes API unavailable"


def test_pvc_query_failure_does_not_report_recovery():
    class FailingKubectl(FakeKubectl):
        def exec_command(self, command):
            if command.startswith("kubectl get pvc"):
                raise RuntimeError("PVC query failed")
            return super().exec_command(command)

    oracle = _oracle(
        {
            "pd": [_pod("basic-pd-0")],
            "tikv": [_pod("basic-tikv-0")],
            "tidb": [_pod("basic-tidb-0")],
        }
    )
    oracle.kubectl = FailingKubectl(oracle.kubectl.components)

    result = oracle.evaluate()

    assert result["success"] is False
    assert result["error"] == "PVC query failed"
