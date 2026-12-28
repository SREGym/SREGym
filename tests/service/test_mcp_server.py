import hashlib
import json
from unittest.mock import Mock, patch

import pytest
import requests
import yaml

from sregym.paths import BASE_PARENT_DIR, MCP_SERVER_K8S
from sregym.service.agent_visibility_policy import HIDDEN_LABELS, HIDDEN_NAMESPACES, is_hidden_resource
from sregym.service.kubectl import WAIT_FOR_POD_READY_TIMEOUT
from sregym.service.kubernetes_access_policy import pod_policy_id, restricted_cluster_role
from sregym.service.mcp_server import _POLICY_MODULES, MCPServer, _pod_policy
from tests.integration.test_agent_connectivity import _DiagnosticForward


@pytest.fixture
def rendered_manifests():
    # Use the real manifest resources. Kustomize adds labels and image names,
    # but does not change the RBAC rules under test.
    manifest = yaml.safe_load((MCP_SERVER_K8S / "kustomization.yaml").read_text())
    return yaml.safe_dump_all([yaml.safe_load((MCP_SERVER_K8S / path).read_text()) for path in manifest["resources"]])


def current_policy_id(filtered, baseline):
    _, revision = _pod_policy(baseline)
    return pod_policy_id(filtered, baseline, revision)


def verbs(role, resource, group="crd.projectcalico.org"):
    return {
        verb
        for rule in role["rules"]
        if group in rule["apiGroups"] and resource in rule["resources"]
        for verb in rule["verbs"]
    }


def customized_deployment():
    return {
        "metadata": {"generation": 1},
        "spec": {
            "replicas": 1,
            "template": {
                "spec": {
                    "nodeSelector": {"pool": "worker"},
                    "containers": [{"name": "mcp-server", "image": "mirror.example/mcp:1"}],
                }
            },
        },
        "status": dict(observedGeneration=1, replicas=1, readyReplicas=1, updatedReplicas=1, availableReplicas=1),
    }


def installed_commands(manifests, deployment, *, present="service/mcp-server\nserviceaccount/mcp-server\n"):
    def execute(command, **kwargs):
        if command.startswith("kubectl kustomize "):
            return manifests
        if command.startswith("kubectl get deployment "):
            return json.dumps(deployment) if deployment is not None else ""
        if command.startswith("kubectl get service/"):
            return present
        return ""

    return execute


def deployed_pod(calls, resources, reuse):
    patches = [call for call in calls if call.args[0].startswith("kubectl patch ")]
    if reuse:
        assert {body["kind"] for body in resources} == {"ClusterRole", "ClusterRoleBinding", "ConfigMap"}
        (update,) = patches
        assert "deployment/mcp-server -n sregym --type=strategic --patch-file=/dev/stdin" in update.args[0]
        pod = json.loads(update.kwargs["input_data"])["spec"]["template"]["spec"]
        assert set(pod) == {"containers", "volumes"}
        (container,) = pod["containers"]
        assert container["name"] == "mcp-server"
        assert set(container) == {"name", "command", "volumeMounts", "env"}
        assert {e["name"] for e in container["env"]} == {
            "BLOCK_WORKLOAD_CREATION",
            "RESTRICT_NETWORK_ACCESS",
            "KUBE_PROXY_BASELINE",
            "MCP_POD_POLICY_REVISION",
        }
        assert "apply" in calls[calls.index(update) - 1].args[0]
    else:
        assert not patches
        deployment = next(body for body in resources if body["kind"] == "Deployment")
        assert next(i for i, r in enumerate(resources) if r["kind"] == "ConfigMap") < resources.index(deployment)
        pod = deployment["spec"]["template"]["spec"]
    return pod


@pytest.mark.parametrize("filtered", [True, False])
@pytest.mark.parametrize("already_running", [True, False])
def test_deploy_applies_final_permissions_before_exposing_mcp(rendered_manifests, filtered, already_running):
    with patch("sregym.service.mcp_server.KubeCtl"):
        server = MCPServer(restrict_network_access=filtered)
    events = Mock()
    events.attach_mock(server.kubectl.exec_command_checked, "command")
    server.kubectl.exec_command_checked.side_effect = installed_commands(
        rendered_manifests, customized_deployment() if already_running else None
    )
    server._is_port_forward_healthy = Mock(side_effect=[False, True])
    server.start_port_forward = Mock()
    events.attach_mock(server.start_port_forward, "expose")

    server.deploy()

    calls = server.kubectl.exec_command_checked.call_args_list
    applies = [call for call in calls if call.args[0].startswith("kubectl apply")]
    assert len(applies) == 1
    assert applies[0].args == ("kubectl apply -f -",)
    resources = list(yaml.safe_load_all(applies[0].kwargs["input_data"]))
    role = next(body for body in resources if body["kind"] == "ClusterRole")
    for resource in ("felixconfigurations", "networkpolicies", "globalnetworkpolicies"):
        assert ("create" in verbs(role, resource)) is (not filtered or resource != "felixconfigurations")
        assert {"get", "list", "watch"} <= verbs(role, resource)
    assert "patch" in verbs(role, "bgppeers")
    assert "patch" in verbs(role, "networkpolicies", "networking.k8s.io")
    assert "patch" in verbs(role, "configmaps", "")

    expected = str(filtered).lower()
    container = deployed_pod(calls, resources, already_running)["containers"][0]
    env = {entry["name"]: entry.get("value") for entry in container["env"]}
    assert env["RESTRICT_NETWORK_ACCESS"] == expected
    assert env["BLOCK_WORKLOAD_CREATION"] == expected
    assert env["KUBE_PROXY_BASELINE"] is None
    assert next(item for item in resources if item["kind"] == "ConfigMap")["data"]["baseline"] == ""
    assert not any("set env" in call.args[0] for call in calls)
    assert server.kubectl.wait_for_ready.called is not already_running

    assert "rollout status" in events.mock_calls[-2].args[0]
    rollout = next(call for call in calls if "rollout status" in call.args[0])
    assert f"--timeout={WAIT_FOR_POD_READY_TIMEOUT}s" in rollout.args[0]
    assert rollout.kwargs["timeout"] == WAIT_FOR_POD_READY_TIMEOUT + 10
    assert events.mock_calls[-1] == ("expose", (), {})


@pytest.mark.parametrize("already_running", [False, True])
def test_fault_isolation_applies_current_policy_on_fresh_and_reused_deployments(rendered_manifests, already_running):
    with patch("sregym.service.mcp_server.KubeCtl"):
        server = MCPServer(restrict_network_access=False)
    server.kube_proxy_baseline = "a" * 64
    server.kubectl.exec_command_checked.side_effect = installed_commands(
        rendered_manifests, customized_deployment() if already_running else None
    )
    signal = current_policy_id(False, server.kube_proxy_baseline)
    response = Mock(status_code=200, headers={"X-Pod-Policy": signal})
    with patch("sregym.service.mcp_server.requests.get", return_value=response):
        server.deploy()
    calls = server.kubectl.exec_command_checked.call_args_list
    assert not any("set env" in call.args[0] for call in calls)
    resources = list(yaml.safe_load_all(next(call.kwargs["input_data"] for call in calls if "apply" in call.args[0])))
    policy = next(item for item in resources if item["kind"] == "ConfigMap")
    pod = deployed_pod(calls, resources, already_running)
    assert policy["immutable"] and is_hidden_resource(policy, HIDDEN_NAMESPACES, HIDDEN_LABELS)
    container = pod["containers"][0]
    env = {item["name"]: item.get("value") for item in container["env"]}
    reference = next(item["valueFrom"] for item in container["env"] if item["name"] == "KUBE_PROXY_BASELINE")
    assert reference == {"configMapKeyRef": {"name": policy["metadata"]["name"], "key": "baseline"}}
    assert policy["data"]["baseline"] == server.kube_proxy_baseline
    assert server.kube_proxy_baseline not in json.dumps(pod)
    assert env["RESTRICT_NETWORK_ACCESS"] == "false"
    assert policy["metadata"]["name"] == f"mcp-pod-policy-{env['MCP_POD_POLICY_REVISION']}"
    volume = next(volume for volume in pod["volumes"] if "configMap" in volume)
    assert volume["configMap"]["name"] == policy["metadata"]["name"]
    mounts = [mount for mount in container["volumeMounts"] if mount["name"] == volume["name"]]
    assert {mount["mountPath"] for mount in mounts} == {
        "/app/mcp_server/sregym_mcp_server.py",
        "/app/sregym/service/k8s_proxy.py",
        "/app/sregym/service/kubernetes_access_policy.py",
    }
    assert set(policy["data"]) == {"baseline"} | {mount["subPath"] for mount in mounts}
    for mount in mounts:
        assert mount["readOnly"]
        source = policy["data"][mount["subPath"]]
        assert source == (BASE_PARENT_DIR / mount["mountPath"].removeprefix("/app/")).read_text()
        assert f"{hashlib.sha256(source.encode()).hexdigest()}  {mount['mountPath']}" in container["command"][-1]


@pytest.mark.parametrize(
    "filtered,status,headers",
    [
        (True, 200, {}),
        (True, 200, {"X-Pod-Policy": "old"}),
        (True, 404, {}),
        (False, 200, {"X-Pod-Policy": "restricted-v1"}),
        (False, 200, {"X-Pod-Policy": current_policy_id(True, "")}),
        (True, 200, {"X-Pod-Policy": current_policy_id(False, "")}),
    ],
)
def test_fault_isolation_refuses_an_incompatible_forward_after_reconnect(rendered_manifests, filtered, status, headers):
    with patch("sregym.service.mcp_server.KubeCtl"):
        server = MCPServer()
    server.restrict_network_access = filtered
    server._existing_deployment = Mock(return_value=None)
    server.kubectl.exec_command_checked.return_value = rendered_manifests
    server.start_port_forward = Mock()
    server.stop_port_forward = Mock()
    with (
        patch("sregym.service.mcp_server.requests.get", return_value=Mock(status_code=status, headers=headers)),
        pytest.raises(RuntimeError, match="did not confirm"),
    ):
        server.deploy()
    server.start_port_forward.assert_called_once()
    server.stop_port_forward.assert_called_once()


@pytest.mark.parametrize("change", ["repair_expired", "proxy_source"])
def test_fault_isolation_reconnects_after_policy_change(rendered_manifests, monkeypatch, tmp_path, change):
    with patch("sregym.service.mcp_server.KubeCtl"):
        server = MCPServer()
    server.kubectl.exec_command_checked.return_value = rendered_manifests
    server.kube_proxy_baseline = "a" * 64
    if change == "proxy_source":
        monkeypatch.setattr("sregym.service.mcp_server.BASE_PARENT_DIR", tmp_path)
        for path in _POLICY_MODULES:
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / path).write_text("# original\n")
    old = Mock(status_code=200, headers={"X-Pod-Policy": current_policy_id(False, server.kube_proxy_baseline)})
    previous = next(item for item in server._deployment_resources() if item["kind"] == "Deployment")
    previous["metadata"]["generation"] = 1
    previous["status"] = dict(observedGeneration=1, replicas=1, readyReplicas=1, updatedReplicas=1, availableReplicas=1)
    server.kubectl.exec_command_checked.side_effect = installed_commands(rendered_manifests, previous)
    if change == "repair_expired":
        server.kube_proxy_baseline = ""
    else:
        (tmp_path / "sregym/service/k8s_proxy.py").write_text("# new proxy revision\n")
    # A forward can still point to the terminating pod after rollout.
    current = Mock(status_code=200, headers={"X-Pod-Policy": current_policy_id(False, server.kube_proxy_baseline)})
    server._kill_stale_port_forward = Mock()
    server.is_port_in_use = Mock(return_value=False)
    server._export_port_env = Mock()
    with (
        patch("sregym.service.mcp_server.subprocess.Popen") as launch,
        patch("sregym.service.mcp_server.requests.get", side_effect=lambda *a, **kw: current if launch.called else old),
    ):
        launch.return_value.poll.return_value = None
        server.deploy()
    server._kill_stale_port_forward.assert_called_once()
    launch.assert_called_once()
    current.close.assert_called()
    applied = next(
        call.kwargs["input_data"]
        for call in server.kubectl.exec_command_checked.call_args_list
        if "apply" in call.args[0]
    )
    assert "kind: Deployment" not in applied
    pod = deployed_pod(server.kubectl.exec_command_checked.call_args_list, list(yaml.safe_load_all(applied)), True)
    assert (
        pod["volumes"][0]["configMap"]["name"]
        != previous["spec"]["template"]["spec"]["volumes"][-1]["configMap"]["name"]
    )
    assert "mcp-pod-policy" in applied
    if change == "repair_expired":
        assert "a" * 64 not in applied


@pytest.mark.parametrize("state", ["suspended", "old_replica", "not_updated", "custom_count"])
def test_fault_isolation_recovers_incomplete_mcp_rollout(rendered_manifests, state):
    with patch("sregym.service.mcp_server.KubeCtl"):
        server = MCPServer()
    deployment = customized_deployment()
    if state == "suspended":
        deployment["spec"]["replicas"] = 0
    elif state == "not_updated":
        deployment["status"]["updatedReplicas"] = 0
    elif state == "old_replica":
        deployment["status"]["replicas"] = 2
    else:
        deployment["spec"]["replicas"] = 3
    present = "service/mcp-server\n" if state == "old_replica" else ""
    server.kubectl.exec_command_checked.side_effect = installed_commands(
        rendered_manifests, deployment, present=present
    )
    server._is_port_forward_healthy = Mock(return_value=True)
    server.deploy()
    calls = server.kubectl.exec_command_checked.call_args_list
    applied = next(call.kwargs["input_data"] for call in calls if call.args[0].startswith("kubectl apply"))
    kinds = {obj["kind"] for obj in yaml.safe_load_all(applied)}
    assert "Deployment" not in kinds
    assert "ServiceAccount" in kinds
    assert ("Service" in kinds) is (not present)
    spec = json.loads(next(call.kwargs["input_data"] for call in calls if "kubectl patch" in call.args[0]))["spec"]
    if state == "suspended":
        assert spec["replicas"] == 1
    else:
        assert "replicas" not in spec
    assert "nodeSelector" not in spec["template"]["spec"]
    assert "rollout status" in calls[-1].args[0]
    server.kubectl.wait_for_ready.assert_called_once_with("sregym")


def test_restricted_role_does_not_change_the_open_manifest(rendered_manifests):
    original = next(body for body in yaml.safe_load_all(rendered_manifests) if body["kind"] == "ClusterRole")
    restricted = restricted_cluster_role(original)
    assert "create" in verbs(original, "globalnetworkpolicies")
    assert "create" in verbs(restricted, "globalnetworkpolicies")
    assert "create" not in verbs(restricted, "felixconfigurations")
    assert restricted_cluster_role(restricted) == restricted


@pytest.mark.parametrize("failed_command", ["get deployment", "kustomize", "apply", "patch deployment", "rollout"])
def test_failed_mcp_configuration_is_not_exposed(rendered_manifests, failed_command):
    with patch("sregym.service.mcp_server.KubeCtl"):
        server = MCPServer(restrict_network_access=True)
    server.start_port_forward = Mock()

    def execute(command, **kwargs):
        if failed_command in command:
            raise RuntimeError("configuration failed")
        if "get deployment" in command and failed_command == "patch deployment":
            return json.dumps(customized_deployment())
        return rendered_manifests if command.startswith("kubectl kustomize ") else ""

    server.kubectl.exec_command_checked.side_effect = execute
    with pytest.raises(RuntimeError, match="configuration failed"):
        server.deploy()
    server.start_port_forward.assert_not_called()


def test_mcp_rollout_retries_once_and_logs_cluster_diagnostics(monkeypatch):
    server = object.__new__(MCPServer)
    server.namespace = "sregym"
    server.service_name = "mcp-server"
    server.kubectl = Mock()
    rollouts = 0

    def execute(command, **kwargs):
        nonlocal rollouts
        if "rollout status" in command:
            rollouts += 1
            if rollouts == 1:
                raise RuntimeError("rollout timeout")
        else:
            assert kwargs["timeout"] == 10
        return "pending pod" if "get pods" in command else "image pull in progress"

    server.kubectl.exec_command_checked.side_effect = execute
    monkeypatch.setattr("sregym.service.mcp_server.time.sleep", lambda _: None)

    server._wait_for_rollout()

    assert rollouts == 2
    assert server.kubectl.exec_command_checked.call_count == 4
    server.kubectl.exec_command.assert_not_called()


def test_mcp_diagnostic_failures_remain_bounded_and_do_not_hide_rollout_error(monkeypatch):
    server = object.__new__(MCPServer)
    server.namespace = "sregym"
    server.service_name = "mcp-server"
    server.kubectl = Mock()
    server.kubectl.exec_command_checked.side_effect = RuntimeError("command deadline")
    monkeypatch.setattr("sregym.service.mcp_server.MCP_ROLLOUT_ATTEMPTS", 1)

    with pytest.raises(RuntimeError, match="MCP rollout did not become ready.*command deadline"):
        server._wait_for_rollout()

    diagnostics = server.kubectl.exec_command_checked.call_args_list[1:]
    assert len(diagnostics) == 2
    assert all(call.kwargs["timeout"] == 10 for call in diagnostics)


@pytest.mark.parametrize("filtered, baseline", [(True, ""), (False, "a" * 64)])
def test_fault_isolation_connectivity_check_accepts_active_campaign_policy(filtered, baseline):
    response = Mock(status_code=200, headers={"X-Pod-Policy": current_policy_id(filtered, baseline)})
    with (
        patch("sregym.service.mcp_server.KubeCtl"),
        patch("sregym.service.mcp_server.requests.get", return_value=response),
    ):
        assert _DiagnosticForward()._is_port_forward_healthy()
        assert not MCPServer()._is_port_forward_healthy()
        response.headers.clear()
        assert not _DiagnosticForward()._is_port_forward_healthy()


@pytest.mark.parametrize("status", [200, 204, 401, 500, 503])
def test_port_forward_health_uses_healthz_without_opening_sse(status):
    server = object.__new__(MCPServer)
    server.port = 19954
    response = Mock(status_code=status, headers={"X-Pod-Policy": current_policy_id(False, "")})
    with patch("sregym.service.mcp_server.requests.get", return_value=response) as get:
        assert server._is_port_forward_healthy() is (status == 200)
    get.assert_called_once_with("http://127.0.0.1:19954/healthz", timeout=5)
    response.close.assert_called_once_with()


def test_port_forward_health_rejects_legacy_images_without_a_policy_signal():
    server = object.__new__(MCPServer)
    server.port = 19954
    missing_route = Mock(status_code=404)
    with patch("sregym.service.mcp_server.requests.get", return_value=missing_route) as get:
        assert not server._is_port_forward_healthy()
    get.assert_called_once_with("http://127.0.0.1:19954/healthz", timeout=5)
    missing_route.close.assert_called_once_with()


@pytest.mark.parametrize("error", [requests.ConnectionError, requests.Timeout])
def test_port_forward_health_rejects_disconnected_and_unresponsive_servers(error):
    server = object.__new__(MCPServer)
    server.port = 19954
    with patch("sregym.service.mcp_server.requests.get", side_effect=error("unavailable")) as get:
        assert not server._is_port_forward_healthy()
    assert get.call_count == 1


def test_deployment_progress_deadline_covers_rollout_timeout(rendered_manifests, monkeypatch):
    monkeypatch.setattr("sregym.service.mcp_server.MCP_ROLLOUT_TIMEOUT_SECONDS", 1800)
    with patch("sregym.service.mcp_server.KubeCtl"):
        server = MCPServer(restrict_network_access=False)
    server.kubectl.exec_command_checked.return_value = rendered_manifests

    resources = server._deployment_resources()
    deployment = next(body for body in resources if body["kind"] == "Deployment")
    assert deployment["spec"]["progressDeadlineSeconds"] == 1800
