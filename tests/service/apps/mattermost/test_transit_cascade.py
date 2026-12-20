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
    calls = scaler_at(app, monkeypatch, policy_file='{"max": 16}')
    assert app.policy_in_force("chat-gateway") == {"max": 16}
    assert [c[0] for c in calls] == ["get", "rollout", "exec"]


@pytest.mark.parametrize(
    "scaler",
    [{"replicas": ""}, {"replicas": "0"}, {"rollout_ok": False}, {"policy_file": ""}, {"policy_file": "{broken"}],
    ids=["deleted", "scaled_to_zero", "never_ready", "no_policy_file", "unreadable_policy_file"],
)
def test_no_policy_is_in_force_without_a_running_scaler_or_its_file(app, monkeypatch, scaler):
    scaler_at(app, monkeypatch, **scaler)
    assert app.policy_in_force("push-proxy") is None


# ---- teardown ----------------------------------------------------------


def test_the_application_namespace_is_torn_down_even_if_the_provider_is_slow(app, monkeypatch):
    provider_calls = []
    monkeypatch.setattr(app.provider, "command", lambda *args, **kwargs: provider_calls.append(args) or "")

    def slow_teardown(self):
        provider_calls.append(("application teardown",))
        raise subprocess.CalledProcessError(1, "kubectl")

    monkeypatch.setattr(MattermostCascadeApplication, "cleanup", slow_teardown)
    with pytest.raises(subprocess.CalledProcessError):
        app.cleanup()
    assert provider_calls[0][-1] == "--wait=false"
    assert provider_calls[1] == ("application teardown",)
    assert provider_calls[2][:2] == ("delete", "namespace") and "--wait=false" not in provider_calls[2]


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
