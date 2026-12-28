"""TiDB operator image injection and recovery tests."""

import copy
import json
import shlex
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sregym.generators.fault import inject_operator


@pytest.fixture
def operator(monkeypatch, tmp_path):
    original = {
        "apiVersion": "pingcap.com/v1alpha1",
        "kind": "TidbCluster",
        "metadata": {"name": "basic", "namespace": "tidb-cluster", "uid": "cluster-resource-1"},
        "spec": {
            "version": "v8.1.0",
            "pvReclaimPolicy": "Retain",
            "pd": {"baseImage": "custom/pd", "replicas": 1, "storageClassName": "local"},
            "tikv": {"baseImage": "custom/tikv", "replicas": 1, "config": {"raftdb": {"max-open-files": 256}}},
            "tidb": {"baseImage": "custom/tidb", "replicas": 1, "config": {"log": {"level": "info"}}},
        },
    }
    state = SimpleNamespace(cluster=copy.deepcopy(original), original=original, log_claim=None, provision=True)
    kube = Mock()
    kube.core_v1_api.read_namespace.return_value.metadata.uid = "namespace-1"

    def execute(command, input_data=None, timeout=None):
        if command.startswith("kubectl delete statefulset") and state.provision and not state.log_claim:
            if any(v["name"] == "logs" for v in state.cluster["spec"]["pd"].get("storageVolumes", [])):
                state.log_claim = {
                    "metadata": {"uid": "logs-1", "resourceVersion": "42"},
                    "spec": {"storageClassName": "nonexistent-storage-class"},
                    "status": {"phase": "Pending"},
                }
        if command.startswith("kubectl get pvc"):
            return json.dumps(state.log_claim) if state.log_claim else ""
        if command.startswith("kubectl get tidbcluster"):
            return json.dumps(state.cluster) if state.cluster is not None else ""
        if command.startswith("kubectl patch"):
            args = shlex.split(command)
            patch = json.loads(args[args.index("-p") + 1])
            if "--type=merge" in args:
                for component, values in patch["spec"].items():
                    state.cluster["spec"][component].update(values)
            else:
                state.cluster["spec"] = patch[0]["value"]
        if command.startswith("kubectl delete tidbcluster"):
            state.cluster = None
        return "ok"

    kube.exec_command_checked.side_effect = execute
    monkeypatch.setattr(inject_operator, "KubeCtl", Mock(return_value=kube))
    monkeypatch.setattr(inject_operator, "RECOVERY_STATE_DIR", tmp_path)
    state.kube = kube
    state.injector = inject_operator.K8SOperatorFaultInjector("tidb-cluster")
    return state


@pytest.mark.parametrize(
    "fault,component,field",
    [
        ("overload_replicas", "tidb", "replicas"),
        ("invalid_affinity_toleration", "tidb", "tolerations"),
        ("security_context_fault", "tidb", "podSecurityContext"),
        ("wrong_update_strategy", "tidb", "statefulSetUpdateStrategy"),
        ("non_existent_storage", "pd", "storageVolumes"),
    ],
)
def test_operator_faults_only_change_the_intended_field(operator, fault, component, field):
    getattr(operator.injector, f"inject_{fault}")()
    changed = copy.deepcopy(operator.cluster["spec"])
    if field in operator.original["spec"][component]:
        changed[component][field] = operator.original["spec"][component][field]
    else:
        del changed[component][field]
    assert changed == operator.original["spec"]
    assert operator.cluster["spec"] != operator.original["spec"]


def test_repeated_injection_and_new_injector_restore_the_original_images(operator):
    operator.injector.inject_wrong_update_strategy()
    operator.injector.inject_wrong_update_strategy()
    restored = inject_operator.K8SOperatorFaultInjector("tidb-cluster")
    restored.recover_wrong_update_strategy()
    assert operator.cluster["spec"] == operator.original["spec"]
    assert not list(inject_operator.RECOVERY_STATE_DIR.glob("*.json"))
    commands = [call.args[0] for call in operator.kube.exec_command_checked.call_args_list]
    assert not any("delete tidbcluster" in command or "https://" in command for command in commands)


def test_recovery_refuses_a_recreated_cluster(operator):
    operator.injector.inject_security_context_fault()
    operator.cluster["metadata"]["uid"] = "different-resource"
    with pytest.raises(RuntimeError, match="recreated"):
        operator.injector.recover_security_context_fault()
    assert list(inject_operator.RECOVERY_STATE_DIR.glob("*.json"))


def test_recovery_without_a_snapshot_does_not_install_a_generic_image(operator):
    with pytest.raises(RuntimeError, match="Original TiDB configuration is missing"):
        operator.injector.recover_wrong_update_strategy()
    operator.kube.exec_command_checked.assert_not_called()


def test_storage_recovery_can_resume_after_failed_cleanup(operator):
    operator.injector.inject_non_existent_storage()
    execute = operator.kube.exec_command_checked.side_effect

    def fail_once(command, **kwargs):
        if command.startswith("kubectl delete statefulset"):
            raise RuntimeError("delete failed")
        return execute(command, **kwargs)

    operator.kube.exec_command_checked.side_effect = fail_once
    with pytest.raises(RuntimeError, match="delete failed"):
        operator.injector.recover_non_existent_storage()
    assert list(inject_operator.RECOVERY_STATE_DIR.glob("*.json"))
    operator.kube.exec_command_checked.side_effect = execute
    operator.injector.recover_non_existent_storage()
    assert operator.cluster["spec"] == operator.original["spec"]
    assert not list(inject_operator.RECOVERY_STATE_DIR.glob("*.json"))


def test_recovery_state_is_scoped_to_the_namespace_uid(operator):
    operator.injector.inject_wrong_update_strategy()
    operator.kube.core_v1_api.read_namespace.return_value.metadata.uid = "another-namespace"
    with pytest.raises(RuntimeError, match="Original TiDB configuration is missing"):
        operator.injector.recover_wrong_update_strategy()


def test_storage_recovery_preserves_the_cluster_and_data_claims(operator):
    existing = {"name": "audit", "storageSize": "1Gi"}
    operator.cluster["spec"]["pd"]["storageVolumes"] = [existing]
    original = copy.deepcopy(operator.cluster)
    operator.injector.inject_non_existent_storage()
    operator.injector.inject_non_existent_storage()
    volumes = operator.cluster["spec"]["pd"]["storageVolumes"]
    assert len(volumes) == 2
    assert volumes[0] == existing
    assert volumes[1]["storageClassName"] == "nonexistent-storage-class"
    operator.injector.recover_non_existent_storage()
    assert operator.cluster == original
    commands = [call.args[0] for call in operator.kube.exec_command_checked.call_args_list]
    assert not any("delete tidbcluster" in cmd for cmd in commands)
    assert not any("delete pvc" in cmd for cmd in commands)
    operator.kube.core_v1_api.delete_namespaced_persistent_volume_claim.assert_called_once_with(
        "pd-logs-basic-pd-0",
        "tidb-cluster",
        body={"preconditions": {"uid": "logs-1", "resourceVersion": "42"}},
        _request_timeout=10,
    )


@pytest.mark.parametrize("claim", [None, {"spec": {"storageClassName": "local", "volumeName": "used"}}])
def test_storage_recovery_does_not_delete_missing_or_repaired_claims(operator, claim):
    operator.injector.inject_non_existent_storage()
    operator.log_claim = claim
    operator.injector.recover_non_existent_storage()
    assert operator.cluster == operator.original
    operator.kube.core_v1_api.delete_namespaced_persistent_volume_claim.assert_not_called()
    assert not any("delete pvc" in call.args[0] for call in operator.kube.exec_command_checked.call_args_list)


def test_injection_refuses_a_leftover_volume_without_mutating_cluster(operator):
    operator.log_claim = {"spec": {"storageClassName": "local", "volumeName": "used"}}
    with pytest.raises(RuntimeError, match="already exists"):
        operator.injector.inject_non_existent_storage()
    assert operator.cluster == operator.original
    assert not any("delete" in call.args[0] for call in operator.kube.exec_command_checked.call_args_list)


def test_injection_fails_when_the_operator_never_creates_the_claim(operator, monkeypatch):
    operator.provision = False
    monkeypatch.setattr(inject_operator.time, "sleep", lambda _: None)
    with pytest.raises(RuntimeError, match="Pending"):
        operator.injector.inject_non_existent_storage()
    operator.injector.recover_non_existent_storage()
    assert operator.cluster == operator.original


def test_cleanup_before_injection_and_after_recovery_is_a_noop(operator, monkeypatch):
    from sregym.conductor.problems.operator_misoperation import non_existent_storage as fault

    for name in ("FleetCast", "KubeCtl", "LLMAsAJudgeOracle"):
        monkeypatch.setattr(fault, name, Mock())
    problem = fault.K8SOperatorNonExistentStorageFault()
    problem.recover_fault()
    operator.kube.exec_command_checked.assert_not_called()
    problem.inject_fault()
    problem.recover_fault()
    operator.kube.exec_command_checked.reset_mock()
    problem.recover_fault()
    operator.kube.exec_command_checked.assert_not_called()


def test_cleanup_after_partial_injection_restores_the_original_spec(operator, monkeypatch):
    from sregym.conductor.problems.operator_misoperation import non_existent_storage as fault

    for name in ("FleetCast", "KubeCtl", "LLMAsAJudgeOracle"):
        monkeypatch.setattr(fault, name, Mock())
    problem = fault.K8SOperatorNonExistentStorageFault()
    operator.provision = False
    monkeypatch.setattr(inject_operator.time, "sleep", lambda _: None)
    with pytest.raises(RuntimeError, match="Pending"):
        problem.inject_fault()
    assert operator.cluster != operator.original
    problem.recover_fault()
    assert operator.cluster == operator.original
