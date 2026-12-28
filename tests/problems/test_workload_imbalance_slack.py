import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sregym.conductor.problems.apps.slack_spine.resources import WorkloadImbalanceSlack

# What `slack.labels` stamps on every object the chart deploys, plus the
# per-object component label.
RELEASE_LABELS = {
    "app.kubernetes.io/name": "slack-spine",
    "app.kubernetes.io/instance": "slack-spine",
    "app.kubernetes.io/version": "1.0.0",
    "app.kubernetes.io/managed-by": "Helm",
    "helm.sh/chart": "slack-spine-0.1.0",
}

# Words that would tell the agent "this object is the scenario" rather than
# "this object is part of the application".
BENCHMARK_MARKERS = ("sregym", "khaos", "benchmark", "scenario", "injected", "chaos")


@pytest.fixture
def problem():
    problem = WorkloadImbalanceSlack.__new__(WorkloadImbalanceSlack)
    problem.namespace = "slack-spine"
    problem.faulty_service = ["svc-message"]
    toolbox = SimpleNamespace(
        metadata=SimpleNamespace(labels=dict(RELEASE_LABELS, **{"app.kubernetes.io/component": "ops-toolbox"})),
        spec=SimpleNamespace(
            template=SimpleNamespace(spec=SimpleNamespace(containers=[SimpleNamespace(image="slack-spine:1.0.0")]))
        ),
    )
    problem.kubectl = Mock()
    problem.kubectl.get_deployment.return_value = toolbox
    return problem


def _by_kind(problem):
    return {manifest["kind"]: manifest for manifest in problem._surge_manifests()}


def test_the_surge_carries_the_same_ownership_labels_as_its_siblings(problem):
    """A workload with no chart provenance reads as the injected object."""
    for manifest in problem._surge_manifests():
        labels = manifest["metadata"]["labels"]
        assert {key: labels[key] for key in RELEASE_LABELS} == RELEASE_LABELS
        assert labels["app.kubernetes.io/component"] == problem.SURGE_NAME


def test_the_surge_pod_template_is_labelled_like_the_deployment(problem):
    deployment = _by_kind(problem)["Deployment"]
    labels = deployment["spec"]["template"]["metadata"]["labels"]
    assert {key: labels[key] for key in RELEASE_LABELS} == RELEASE_LABELS
    assert deployment["spec"]["selector"]["matchLabels"] == {"app.kubernetes.io/component": problem.SURGE_NAME}


def test_the_surge_selector_does_not_catch_its_siblings_pods(problem):
    """The component label is the chart's own per-workload discriminator."""
    selector = _by_kind(problem)["Deployment"]["spec"]["selector"]["matchLabels"]
    assert selector["app.kubernetes.io/component"] not in ("ops-toolbox", "loadgen")


def test_the_client_runs_from_a_mounted_file_not_an_inline_script_body(problem):
    manifests = _by_kind(problem)
    container = manifests["Deployment"]["spec"]["template"]["spec"]["containers"][0]
    assert "-c" not in container["command"]
    assert container["command"] == ["python3", problem.SURGE_SCRIPT_PATH]
    volume = manifests["Deployment"]["spec"]["template"]["spec"]["volumes"][0]
    assert volume["configMap"]["name"] == problem.SURGE_SCRIPT_CONFIGMAP
    mount = container["volumeMounts"][0]
    assert mount["name"] == volume["name"]
    assert problem.SURGE_SCRIPT_PATH.startswith(mount["mountPath"] + "/")
    script = manifests["ConfigMap"]["data"][problem.SURGE_SCRIPT_PATH.rsplit("/", 1)[1]]
    assert "SURGE_TARGET" in script


def test_the_configmap_is_mounted_executable(problem):
    volume = _by_kind(problem)["Deployment"]["spec"]["template"]["spec"]["volumes"][0]
    assert volume["configMap"]["defaultMode"] == 0o555


def test_the_surge_objects_carry_no_benchmark_identifier(problem):
    for manifest in problem._surge_manifests():
        rendered = json.dumps(manifest).casefold()
        for marker in BENCHMARK_MARKERS:
            assert marker not in rendered, f"{marker!r} leaks the scenario in: {rendered}"


def test_recovery_removes_both_surge_objects(problem):
    problem.injector = Mock()
    problem.injector_for_scale = Mock()
    problem.fault_injected = True

    WorkloadImbalanceSlack.recover_fault(problem)

    commands = [call.args[0] for call in problem.kubectl.exec_command.call_args_list]
    assert f"kubectl delete deployment {problem.SURGE_NAME} -n slack-spine --ignore-not-found" in commands
    assert f"kubectl delete configmap {problem.SURGE_SCRIPT_CONFIGMAP} -n slack-spine --ignore-not-found" in commands


def test_database_headroom_is_applied_before_the_surge(monkeypatch):
    from sregym.conductor.problems.apps.slack_spine import resources

    app = Mock(namespace="slack-spine")
    monkeypatch.setattr(resources, "make_app", lambda name: app)
    monkeypatch.setattr(resources, "configure_port", Mock())
    monkeypatch.setattr(resources, "VirtualizationFaultInjector", Mock())
    problem = WorkloadImbalanceSlack()
    app.configure.assert_called_once_with({"resources": {"db": {"limits": {"cpu": "6"}}}})
    assert problem.SURGE_THREADS == 128
    assert problem.injected_replicas == 5


def test_reference_repair_preserves_the_surge_and_capacity(problem):
    problem.injector = Mock()
    problem.injector_for_scale = Mock()
    problem.fault_injected = True
    problem.recover_for_grading()
    problem.injector.recover_daemon_set_image_replacement.assert_called_once_with(daemon_set_name="kube-proxy")
    assert not problem.injector_for_scale.mock_calls
    assert not problem.kubectl.mock_calls
    assert not problem.fault_injected


def test_failed_reference_repair_is_reported(problem):
    problem.injector = Mock()
    problem.injector.recover_daemon_set_image_replacement.return_value = False
    problem.fault_injected = True
    with pytest.raises(RuntimeError, match="saved kube-proxy image"):
        problem.recover_for_grading()
    assert problem.fault_injected
