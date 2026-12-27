import json
from types import SimpleNamespace

from sregym.conductor.oracles.operator_misoperation.non_existent_storage_mitigation import (
    NonExistentStorageClassMitigationOracle,
)


class FakeKubectl:
    def __init__(self, components, *, cluster=None, pd_pvcs=None, tikv_pvcs=None):
        self.components = components
        self.cluster = cluster or {
            "spec": {
                "pd": {"storageClassName": "openebs-hostpath"},
                "tikv": {"storageClassName": "openebs-hostpath"},
            }
        }
        self.pd_pvcs = pd_pvcs or []
        self.tikv_pvcs = tikv_pvcs or []

    def exec_command(self, command):
        if command.startswith("kubectl get tidbcluster"):
            return json.dumps(self.cluster)
        if command.startswith("kubectl get pvc"):
            pvcs = self.pd_pvcs if "component=pd" in command else self.tikv_pvcs
            return json.dumps({"items": pvcs})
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


def _oracle(components, *, cluster=None, pd_pvcs=None, tikv_pvcs=None):
    kubectl = FakeKubectl(
        components,
        cluster=cluster,
        pd_pvcs=pd_pvcs,
        tikv_pvcs=tikv_pvcs,
    )
    problem = SimpleNamespace(namespace="tidb-cluster", kubectl=kubectl)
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



def _pvc(name, *, storage_class="openebs-hostpath", phase="Bound"):
    return {
        "metadata": {"name": name},
        "spec": {"storageClassName": storage_class},
        "status": {"phase": phase},
    }


def test_evaluate_does_not_accept_unbound_or_lost_pvcs():
    oracle = _oracle(
        {
            "pd": [_pod("basic-pd-0")],
            "tikv": [_pod("basic-tikv-0")],
            "tidb": [_pod("basic-tidb-0")],
        },
        pd_pvcs=[_pvc("pd-data", phase="Bound")],
        tikv_pvcs=[_pvc("tikv-data", phase="Lost")],
    )

    result = oracle.evaluate()

    assert result["fault_applied"] is False
    assert result["success"] is False
    assert result["unbound_pvcs"] == ["tikv-data"]


def test_evaluate_accepts_only_bound_pvcs_with_valid_storage_classes():
    oracle = _oracle(
        {
            "pd": [_pod("basic-pd-0")],
            "tikv": [_pod("basic-tikv-0")],
            "tidb": [_pod("basic-tidb-0")],
        },
        pd_pvcs=[_pvc("pd-data")],
        tikv_pvcs=[_pvc("tikv-data")],
    )

    result = oracle.evaluate()

    assert result["success"] is True
    assert result["unbound_pvcs"] == []


def test_evaluate_detects_bad_storage_class_in_cluster_spec_and_pvcs():
    cluster = {
        "spec": {
            "pd": {"storageClassName": "nonexistent-storage-class"},
            "tikv": {"storageClassName": "openebs-hostpath"},
        }
    }
    oracle = _oracle(
        {
            "pd": [_pod("basic-pd-0")],
            "tikv": [_pod("basic-tikv-0")],
            "tidb": [_pod("basic-tidb-0")],
        },
        cluster=cluster,
        pd_pvcs=[_pvc("pd-data", storage_class="nonexistent-storage-class", phase="Pending")],
        tikv_pvcs=[_pvc("tikv-data")],
    )

    result = oracle.evaluate()

    assert result["success"] is False
    assert result["fault_applied"] is True
    assert result["any_pvc_pending"] is True
    assert result["unbound_pvcs"] == ["pd-data"]
