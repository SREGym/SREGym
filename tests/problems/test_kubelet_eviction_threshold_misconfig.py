from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sregym.conductor.problems.apps.slack_spine.resources import KubeletEvictionThresholdMisconfigSlack
from sregym.conductor.problems.kubelet_eviction_threshold_misconfig import KubeletEvictionThresholdMisconfig


@pytest.fixture(params=[KubeletEvictionThresholdMisconfig, KubeletEvictionThresholdMisconfigSlack])
def fault(request, tmp_path):
    problem = request.param.__new__(request.param)
    problem.namespace = "application"
    problem.faulty_service = "target"
    problem.target_node = "worker-a"
    problem.kubectl = Mock()
    problem.injector = Mock()
    problem.injector.inject_disk_pressure.return_value = 95
    problem.fault_injected = False
    problem._pick_worker_node = Mock(return_value="worker-a")
    problem.diagnosis_oracle = Mock()
    if isinstance(problem, KubeletEvictionThresholdMisconfigSlack):
        problem._state_path = Mock(return_value=tmp_path / "node")
    return problem


def test_pressure_starts_only_after_pinned_replicas_replace_old_ones(fault):
    operations = []
    fault.target_node = "before-deployment"
    fault.kubectl.exec_command_checked.side_effect = lambda command: operations.append(command)
    fault.injector.inject_disk_pressure.side_effect = lambda **kwargs: operations.append("pressure") or 95

    fault.inject_fault()

    assert len(operations) == 4
    assert operations[0].startswith("kubectl patch deployment target -n application")
    assert '"nodeName":"worker-a"' in operations[0]
    assert operations[1] == "kubectl rollout status deployment/target -n application --timeout=300s"
    assert operations[2] == "pressure"
    assert operations[3] == "kubectl wait node/worker-a --for=condition=DiskPressure=True --timeout=180s"
    assert fault.injected_threshold == 95
    assert fault.fault_injected is True
    assert fault.diagnosis_oracle.expected == fault.root_cause
    assert "worker-a" in str(fault.root_cause)
    assert "before-deployment" not in str(fault.root_cause)
    fault.kubectl.exec_command.assert_not_called()


@pytest.mark.parametrize("failed_step", [0, 1, 2])
def test_injection_command_failures_propagate(fault, failed_step):
    fault.kubectl.exec_command_checked.side_effect = [None] * failed_step + [RuntimeError("command failed")]

    with pytest.raises(RuntimeError, match="command failed"):
        fault.inject_fault()

    assert fault.fault_injected is False
    if failed_step < 2:
        fault.injector.inject_disk_pressure.assert_not_called()


def test_recovery_unpins_after_partial_injection(fault):
    fault.kubectl.exec_command_checked.side_effect = RuntimeError("pin failed")
    with pytest.raises(RuntimeError, match="pin failed"):
        fault.inject_fault()

    fault.recover_fault()

    fault.injector.recover_disk_pressure.assert_called_once_with(node_name="worker-a")
    assert "remove" in fault.kubectl.exec_command.call_args_list[0].args[0]
    assert "/spec/template/spec/nodeName" in fault.kubectl.exec_command.call_args_list[0].args[0]
    assert all("delete pods" not in call.args[0] for call in fault.kubectl.exec_command.call_args_list)


FETCHER = {"app": "locust-fetcher", "job": "workload"}
LOAD_GENERATOR = {"opentelemetry.io/name": "load-generator"}


def pod(node, labels=None, volumes=None):
    return SimpleNamespace(
        metadata=SimpleNamespace(namespace="application", labels=labels),
        spec=SimpleNamespace(node_name=node, volumes=volumes),
    )


def nodes(*workers):
    control_plane = SimpleNamespace(
        metadata=SimpleNamespace(name="control-plane", labels={"node-role.kubernetes.io/control-plane": ""})
    )
    return [control_plane] + [SimpleNamespace(metadata=SimpleNamespace(name=name, labels={})) for name in workers]


@pytest.mark.parametrize(
    "labels",
    [
        {"app": "locust-fetcher"},
        {"job": "workload"},
        {"app.kubernetes.io/component": "loadgen"},
        {"opentelemetry.io/name": "load-generator"},
    ],
)
def test_node_selection_protects_workload_helpers(fault, labels):
    del fault._pick_worker_node
    fault.kubectl.core_v1_api.list_pod_for_all_namespaces.return_value.items = [
        pod("worker-a", labels),
        pod("worker-b", volumes=[SimpleNamespace(persistent_volume_claim=object())]),
    ]
    fault.kubectl.list_nodes.return_value.items = nodes("worker-a", "worker-b", "worker-c")
    assert fault._pick_worker_node() == "worker-c"
    fault.kubectl.list_nodes.return_value.items = nodes("worker-a")
    with pytest.raises(RuntimeError, match="workload helpers"):
        fault._pick_worker_node()


def test_injection_may_move_the_fetcher(fault):
    fault.inject_fault()

    fault._pick_worker_node.assert_called_once_with(move_fetcher=True)


def test_fetcher_moves_beside_the_load_generator_when_no_worker_is_free(fault):
    del fault._pick_worker_node
    fault.app = Mock()
    fault.kubectl.list_nodes.return_value.items = nodes("worker-a", "worker-b")
    fault.kubectl.core_v1_api.list_pod_for_all_namespaces.side_effect = [
        SimpleNamespace(items=[pod("worker-a", FETCHER), pod("worker-b", LOAD_GENERATOR)]),
        SimpleNamespace(items=[pod("worker-b", FETCHER), pod("worker-b", LOAD_GENERATOR)]),
    ]

    assert fault._pick_worker_node(move_fetcher=True) == "worker-a"
    fault.app.wrk.create_fetcher.assert_called_once_with(node_name="worker-b")


def test_fetcher_move_failure_stops_before_injecting_pressure(fault):
    del fault._pick_worker_node
    fault.app = Mock()
    fault.app.wrk.create_fetcher.side_effect = RuntimeError("Replacement fetcher did not become Ready")
    fault.kubectl.list_nodes.return_value.items = nodes("worker-a", "worker-b")
    fault.kubectl.core_v1_api.list_pod_for_all_namespaces.return_value.items = [
        pod("worker-a", FETCHER),
        pod("worker-b", LOAD_GENERATOR),
    ]

    with pytest.raises(RuntimeError, match="Replacement fetcher did not become Ready"):
        fault.inject_fault()

    fault.kubectl.core_v1_api.list_pod_for_all_namespaces.assert_called_once_with()
    fault.kubectl.exec_command_checked.assert_not_called()
    fault.injector.inject_disk_pressure.assert_not_called()
    assert fault.fault_injected is False


@pytest.mark.parametrize(
    ("move_fetcher", "placement", "workers"),
    [
        (False, [("worker-a", FETCHER), ("worker-b", LOAD_GENERATOR)], ["worker-a", "worker-b"]),
        (True, [("worker-a", FETCHER)], ["worker-a"]),
        (
            True,
            [
                ("worker-a", FETCHER),
                ("worker-a", LOAD_GENERATOR),
                ("worker-b", {"app.kubernetes.io/component": "loadgen"}),
            ],
            ["worker-a", "worker-b"],
        ),
        (True, [("worker-a", LOAD_GENERATOR), ("worker-b", LOAD_GENERATOR)], ["worker-a", "worker-b"]),
    ],
    ids=["not-requested", "no-other-helper", "fetcher-not-alone", "no-fetcher"],
)
def test_fetcher_stays_when_moving_it_frees_no_worker(fault, move_fetcher, placement, workers):
    del fault._pick_worker_node
    fault.app = Mock()
    fault.kubectl.list_nodes.return_value.items = nodes(*workers)
    fault.kubectl.core_v1_api.list_pod_for_all_namespaces.return_value.items = [
        pod(node, labels) for node, labels in placement
    ]

    with pytest.raises(RuntimeError, match="workload helpers"):
        fault._pick_worker_node(move_fetcher=move_fetcher)
    fault.app.wrk.create_fetcher.assert_not_called()
