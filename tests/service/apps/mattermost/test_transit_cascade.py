import base64
import binascii
import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from sregym.service.agent_visibility_policy import (
    HIDDEN_LABELS,
    HIDDEN_NAMESPACES,
    is_hidden_resource,
    names_hidden_object,
)
from sregym.service.apps.mattermost import transit_cascade
from sregym.service.apps.mattermost.cascade import MattermostCascadeApplication
from sregym.service.apps.mattermost.transit_cascade import PROVIDER_NAMESPACE
from sregym.service.apps.mattermost.transit_fleets import MattermostTransitFleetsApplication

pytestmark = pytest.mark.usefixtures("offline_kubectl")

OBSERVER = Path(transit_cascade.__file__).parents[3] / "observer"


@pytest.fixture
def app():
    return MattermostTransitFleetsApplication()


# ---- hiding the provider side ------------------------------------------


def test_provider_network_is_hidden_from_the_agent():
    assert PROVIDER_NAMESPACE in HIDDEN_NAMESPACES


def collection_drops():
    """Namespace drop rules applied where metrics and logs are collected."""
    prometheus = yaml.safe_load((OBSERVER / "prometheus" / "prometheus" / "values.yaml").read_text())
    jobs = {job["job_name"]: job for job in prometheus["serverFiles"]["prometheus.yml"]["scrape_configs"]}
    drops = {
        name: [
            rule["regex"]
            for rule in jobs[name].get("metric_relabel_configs", [])
            if rule.get("action") == "drop" and rule.get("source_labels") == ["namespace"]
        ]
        for name in ("kube-state-metrics", "kubernetes-cadvisor")
    }
    promtail = yaml.safe_load((OBSERVER / "loki" / "promtail-values.yaml").read_text())
    drops["promtail"] = [
        rule["regex"]
        for rule in promtail["config"]["snippets"]["extraRelabelConfigs"]
        if rule.get("action") == "drop" and rule.get("source_labels") == ["__meta_kubernetes_namespace"]
    ]
    return drops


def test_provider_network_telemetry_is_never_collected():
    """Aggregations drop the namespace label, so filtering at query time is not enough."""
    for collector, regexes in collection_drops().items():
        assert any(re.fullmatch(regex, PROVIDER_NAMESPACE) for regex in regexes), collector
        assert not any(re.fullmatch(regex, "mattermost") for regex in regexes), collector


def test_cluster_component_logs_about_provider_objects_are_never_collected():
    """Controllers and the CNI log provider pods as namespace/name in their own namespaces."""
    promtail = yaml.safe_load((OBSERVER / "loki" / "promtail-values.yaml").read_text())
    stages = promtail["config"]["snippets"]["pipelineStages"]
    assert stages[0] == {"cri": {}}  # the chart's default parsing stays first
    drops = [stage["drop"]["expression"] for stage in stages if "drop" in stage]

    def dropped(line):
        return any(re.search(expression, line) for expression in drops)

    assert dropped('"Finished syncing" kind="ReplicaSet" key="provider-network/customers-748f99d5bf"')
    assert dropped('WorkloadId:"provider-network/transit-7489949bc-ltm47"')
    # The gateway's own errors name its upstream address, which the agent can already read.
    assert not dropped("upstream error: <urlopen error timed out> http://transit.provider-network.svc:8065/")


# ---- what the agent is told --------------------------------------------


def test_description_states_topology_not_diagnosis(app):
    description = app.get_app_json()["Desc"]
    assert "managed network" in description and "not under your administration" in description
    for leak in ("packet", "saturat", "open files", "ulimit", "surge", "degraded", "throttl", "README"):
        assert leak not in description, leak


def without_images(value):
    """Image references name their registry, which is not something the agent is told."""
    if isinstance(value, dict):
        return {k: without_images(v) for k, v in value.items() if k != "image"}
    if isinstance(value, list):
        return [without_images(v) for v in value]
    return value


def test_nothing_rendered_names_the_benchmark(app):
    rendered = json.dumps(without_images([*app.render(), *app.provider_documents()])).lower()
    for marker in ("sregym", "chaos", "inject", r"\bfault", "benchmark"):
        assert not re.search(marker, rendered), marker


def readable_text(value):
    """Every string in an object, with base64 values also decoded, as a reader of its data would see them."""
    if isinstance(value, dict):
        for item in value.values():
            yield from readable_text(item)
    elif isinstance(value, list):
        for item in value:
            yield from readable_text(item)
    elif isinstance(value, str):
        yield value
        try:
            decoded = base64.b64decode(value, validate=True).decode("utf-8", "ignore")
        except (binascii.Error, ValueError):
            return
        yield decoded


def test_the_agent_can_read_everything_it_is_meant_to(app):
    """Text that names a provider object as namespace/name is hidden, so the agent would lose the whole object."""
    assert any(PROVIDER_NAMESPACE in text for document in app.render() for text in readable_text(document))
    for document in app.render():
        assert not is_hidden_resource(document, HIDDEN_NAMESPACES, HIDDEN_LABELS), document["metadata"]["name"]
        for text in readable_text(document):
            assert not names_hidden_object(text), (document["kind"], document["metadata"]["name"])


# ---- problem -----------------------------------------------------------


def test_problem_grades_four_causes_separately_and_ships_no_cause_to_the_agent():
    from sregym.conductor.oracles.apps.mattermost.transit_fleets_recovery import MattermostTransitFleetsOracle
    from sregym.conductor.problems.apps.mattermost.transit_saturation import MattermostTransitSaturationProblem

    problem = MattermostTransitSaturationProblem()
    assert problem.diagnosis_oracle.expected == problem.root_causes
    components = [cause.split(";")[0].removeprefix("[fault_spec] component=") for cause in problem.root_causes]
    assert components[1:] == ["capacity-scaler", "provisioner", "cloud provider instance quota"]
    assert isinstance(problem.mitigation_oracle, MattermostTransitFleetsOracle)
    description = problem.app.get_app_json()["Desc"]
    for cause in ("CPU", "open-files", "ulimit", "Too many open files", "drops"):
        assert cause not in description, cause


def test_the_problem_is_registered_once():
    from sregym.conductor.problems.registry import ProblemRegistry

    registry = ProblemRegistry().PROBLEM_REGISTRY
    assert [problem_id for problem_id in registry if "transit" in problem_id] == ["mattermost_transit_saturation_tier2"]
    assert len(registry["mattermost_transit_saturation_tier2"]().root_causes) == 4


def test_the_problem_probes_the_edge_port():
    from sregym.conductor.problems.apps.mattermost.transit_saturation import MattermostTransitSaturationProblem

    assert MattermostTransitSaturationProblem().expected_service_port == 8443


def test_description_states_what_customers_expect_without_numbers_or_causes(app):
    description = app.get_app_json()["Desc"]
    assert "Customers expect chat to stay usable" in description
    assert "notification soon after each direct message" in description
    assert not re.search(r"\d", description.split("Services in this deployment")[1]), "a number in the requirement"
    for leak in ("quota", "saturat", "CPU", "open files", "ulimit", "surge", "degraded", "floor"):
        assert leak not in description, leak


def test_pod_creation_times_read_as_epoch_seconds():
    from sregym.service.apps.mattermost.transit_fleets import created_at

    assert created_at({"metadata": {"creationTimestamp": "1970-01-01T00:05:00Z"}}) == 300.0


# ---- reading the policy in force ---------------------------------------


def scaler_at(app, monkeypatch, replicas="1", rollout_ok=True, policy_file=""):
    calls = []

    def command(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("get", "deployment"):
            return replicas
        if args[:2] == ("rollout", "status"):
            if not rollout_ok:
                raise subprocess.CalledProcessError(1, "kubectl")
            return ""
        if args[0] == "exec":
            return policy_file
        raise AssertionError(args)

    monkeypatch.setattr(app, "command", command)
    return calls


def test_the_policy_in_force_is_read_after_a_restarting_scaler_is_back(app, monkeypatch):
    calls = scaler_at(app, monkeypatch, policy_file='{"enabled": true, "max": 16}')
    assert app.policy_in_force("chat-gateway") == {"enabled": True, "max": 16}
    assert [c[0] for c in calls] == ["get", "rollout", "exec"]


@pytest.mark.parametrize(
    "scaler",
    [{"replicas": ""}, {"replicas": "0"}, {"rollout_ok": False}, {"policy_file": ""}, {"policy_file": "{broken"}],
    ids=["deleted", "scaled_to_zero", "never_ready", "no_policy_file", "unreadable_policy_file"],
)
def test_no_policy_is_in_force_without_a_running_scaler_or_its_file(app, monkeypatch, scaler):
    scaler_at(app, monkeypatch, **scaler)
    assert app.policy_in_force("push-proxy") is None


@pytest.mark.parametrize(
    "policy",
    [
        {},
        {"max": 16},
        {"enabled": False, "max": 16},
        {"enabled": "false", "max": 16},
        *({"enabled": True, "max": value} for value in ("16", True, 1.5, 0, -1, None)),
    ],
)
def test_disabled_or_invalid_limits_cannot_excuse_a_busy_removal(app, monkeypatch, policy):
    scaler_at(app, monkeypatch, policy_file=json.dumps(policy))
    assert app.policy_in_force("chat-gateway") is None


def test_enabled_policy_uses_the_shipped_scalers_max_when_omitted(app, monkeypatch):
    from sregym.service.apps.mattermost.runtime.fleet_scaler import DEFAULT_POLICY

    scaler_at(app, monkeypatch, policy_file='{"enabled": true}')
    assert app.policy_in_force("push-proxy")["max"] == DEFAULT_POLICY["max"]


# ---- integration validator's proxy check -------------------------------


@pytest.mark.parametrize(
    "namespaces, pods, direct_error, expected",
    [
        ((0, "namespace/mattermost"), (0, "mattermost"), "Error from server (NotFound): Not Found", True),
        ((0, "namespace/mattermost"), (0, "mattermost"), "connection refused", False),
        ((1, ""), (1, ""), "connection refused", subprocess.CalledProcessError),
        ((0, ""), (0, "mattermost"), "", RuntimeError),
        ((0, "namespace/mattermost"), (1, "mattermost"), "", subprocess.CalledProcessError),
        ((0, "namespace/mattermost"), (0, "kube-system"), "", RuntimeError),
    ],
)
def test_visibility_requires_a_working_proxy_and_specific_hidden_response(namespaces, pods, direct_error, expected):
    from unittest.mock import patch

    from tests.integration.apps.mattermost import validate_mattermost_transit as validator

    def agent(cmd, **kwargs):
        if PROVIDER_NAMESPACE in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", direct_error)
        status, output = namespaces if "ns" in cmd else pods
        return subprocess.CompletedProcess(cmd, status, output, "")

    with patch("sregym.conductor.conductor.Conductor") as conductor, patch.object(validator.subprocess, "run", agent):
        if isinstance(expected, bool):
            assert validator.visibility() == {
                "listed": False,
                "in_all_namespaces": False,
                "direct_get_refused": expected,
            }
        else:
            with pytest.raises(expected):
                validator.visibility()
        conductor.return_value.stop_k8s_proxy.assert_called_once()


# ---- teardown ----------------------------------------------------------


@pytest.fixture
def namespaces(app, monkeypatch):
    from kubernetes import client

    api = app.kubectl.core_v1_api
    api.missing = client.ApiException(status=404)
    api.read_namespace.side_effect = api.missing
    api.create_namespace.return_value.metadata.uid = "ours"
    monkeypatch.setattr(app.provider, "command", api.provider_command)
    monkeypatch.setattr(app.provider, "apply", api.provider_apply)
    monkeypatch.setattr(app, "create_namespace", api.start_app)
    monkeypatch.setattr(app, "edge_certificate", api.edge_certificate)
    api.edge_certificate.side_effect = RuntimeError("edge startup")
    monkeypatch.setattr(MattermostCascadeApplication, "cleanup", api.cleanup_app)
    return api


def test_provider_collision_and_cleanup_before_deploy_leave_both_namespaces_alone(app, namespaces):
    app.cleanup()
    namespaces.read_namespace.side_effect = None
    namespaces.read_namespace.return_value.metadata.uid = "theirs"
    with pytest.raises(RuntimeError, match=PROVIDER_NAMESPACE):
        app.deploy()
    app.cleanup()
    namespaces.create_namespace.assert_not_called()
    namespaces.delete_namespace.assert_not_called()
    namespaces.provider_apply.assert_not_called()
    namespaces.provider_command.assert_not_called()
    namespaces.start_app.assert_not_called()
    namespaces.cleanup_app.assert_not_called()


@pytest.mark.parametrize(("operation", "status"), [("read_namespace", 403), ("create_namespace", 409)])
def test_provider_api_error_never_claims_ownership(app, namespaces, operation, status):
    from kubernetes import client

    getattr(namespaces, operation).side_effect = client.ApiException(status=status)
    with pytest.raises(client.ApiException, match=str(status)):
        app.deploy()
    app.cleanup()
    namespaces.provider_apply.assert_not_called()
    namespaces.delete_namespace.assert_not_called()
    namespaces.cleanup_app.assert_not_called()


def test_retry_reuses_only_our_provider_and_never_deletes_its_replacement(app, namespaces):
    with pytest.raises(RuntimeError, match="edge startup"):
        app.deploy()
    namespaces.read_namespace.side_effect = None
    namespaces.read_namespace.return_value.metadata.uid = "ours"
    with pytest.raises(RuntimeError, match="edge startup"):
        app.deploy()
    namespaces.read_namespace.return_value.metadata.uid = "replacement"
    with pytest.raises(RuntimeError, match=PROVIDER_NAMESPACE):
        app.deploy()
    app.cleanup()
    namespaces.create_namespace.assert_called_once()
    assert namespaces.provider_apply.call_count == 2
    namespaces.delete_namespace.assert_not_called()
    namespaces.cleanup_app.assert_called_once()


def test_provider_delete_uses_uid_and_waits_even_if_app_teardown_fails(app, namespaces):
    with pytest.raises(RuntimeError, match="edge startup"):
        app.deploy()
    namespaces.read_namespace.side_effect = [namespaces.create_namespace.return_value, namespaces.missing]
    namespaces.cleanup_app.side_effect = subprocess.CalledProcessError(1, "kubectl")
    with pytest.raises(subprocess.CalledProcessError):
        app.cleanup()
    deletion = namespaces.delete_namespace.call_args
    assert deletion.args == (PROVIDER_NAMESPACE,)
    assert deletion.kwargs["body"].preconditions.uid == "ours"
    assert [call[0] for call in namespaces.method_calls[-4:]] == [
        "read_namespace",
        "delete_namespace",
        "cleanup_app",
        "read_namespace",
    ]
    namespaces.cleanup_app.side_effect = None
    app.cleanup()
    app.cleanup()
    namespaces.delete_namespace.assert_called_once()
    assert namespaces.cleanup_app.call_count == 2


def test_provider_delete_failure_still_cleans_app_and_can_retry(app, namespaces):
    from kubernetes import client

    with pytest.raises(RuntimeError, match="edge startup"):
        app.deploy()
    namespaces.read_namespace.side_effect = [namespaces.create_namespace.return_value] * 2
    namespaces.delete_namespace.side_effect = [client.ApiException(status=403), namespaces.missing]
    with pytest.raises(client.ApiException, match="403"):
        app.cleanup()
    namespaces.cleanup_app.assert_called_once()
    app.cleanup()
    app.cleanup()
    assert namespaces.delete_namespace.call_count == 2
    namespaces.cleanup_app.assert_called_once()


def test_provider_delete_conflict_only_counts_as_gone_after_uid_changes(app, namespaces):
    from kubernetes import client

    with pytest.raises(RuntimeError, match="edge startup"):
        app.deploy()
    ours = namespaces.create_namespace.return_value
    replacement = client.V1Namespace(metadata=client.V1ObjectMeta(uid="replacement"))
    namespaces.read_namespace.side_effect = [ours, ours, ours, replacement]
    namespaces.delete_namespace.side_effect = client.ApiException(status=409)
    with pytest.raises(client.ApiException, match="409"):
        app.cleanup()
    app.cleanup()
    app.cleanup()
    assert namespaces.delete_namespace.call_count == 2
    namespaces.cleanup_app.assert_called_once()


def test_provider_wait_is_bounded_and_does_not_repeat_delete(app, namespaces, monkeypatch):
    from sregym.service.apps.mattermost import transit_fleets

    namespaces.provider_apply.side_effect = subprocess.CalledProcessError(1, "kubectl")
    with pytest.raises(subprocess.CalledProcessError):
        app.deploy()
    now = 0

    def still_present(name, *, _request_timeout):
        assert 0 < _request_timeout <= 180 - now
        return namespaces.create_namespace.return_value

    def advance(seconds):
        nonlocal now
        now += seconds

    namespaces.read_namespace.side_effect = still_present
    monkeypatch.setattr(transit_fleets.time, "monotonic", lambda: now)
    monkeypatch.setattr(transit_fleets.time, "sleep", advance)
    with pytest.raises(TimeoutError, match=PROVIDER_NAMESPACE):
        app.cleanup()
    assert 0 < now <= 180
    namespaces.delete_namespace.assert_called_once()
    namespaces.cleanup_app.assert_not_called()


def test_recovery_rollouts_share_one_deadline(monkeypatch):
    from sregym.conductor.problems.apps.mattermost import transit_saturation

    now = [1000.0]
    monkeypatch.setattr(transit_saturation.time, "monotonic", lambda: now[0])
    timeouts = []

    class App:
        def command(self, *args, timeout=None):
            timeouts.append((args[-1], timeout))
            now[0] += 250

    deadline = now[0] + transit_saturation.RECOVERY_ROLLOUT_SECONDS
    for name in ("provisioner", "chat-gateway", "push-proxy"):
        transit_saturation.wait_for_rollout(App(), name, deadline)
    assert timeouts == [("--timeout=600s", 630), ("--timeout=350s", 380), ("--timeout=100s", 130)]
