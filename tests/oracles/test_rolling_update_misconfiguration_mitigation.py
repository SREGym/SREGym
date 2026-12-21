import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

import sregym.conductor.oracles.rolling_update_misconfiguration_mitigation as rolling_update_module
from sregym.conductor.oracles.rolling_update_misconfiguration_mitigation import RollingUpdateMitigationOracle
from sregym.conductor.problems import environment
from sregym.conductor.problems.apps.frappe import controllers


def _deployment(
    *,
    generation=1,
    observed_generation=1,
    replicas=3,
    updated=3,
    ready=3,
    available=3,
    unavailable=0,
    max_unavailable="25%",
    max_surge="25%",
):
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "custom-service", "generation": generation},
        "spec": {
            "replicas": replicas,
            "template": {
                "metadata": {"labels": {"app": "custom-service"}},
                "spec": {
                    "containers": [
                        {
                            "name": "custom-service-main",
                            "image": "python:3.9-slim",
                        }
                    ]
                },
            },
            "strategy": {
                "type": "RollingUpdate",
                "rollingUpdate": {
                    "maxUnavailable": max_unavailable,
                    "maxSurge": max_surge,
                },
            },
        },
        "status": {
            "replicas": replicas,
            "observedGeneration": observed_generation,
            "updatedReplicas": updated,
            "readyReplicas": ready,
            "availableReplicas": available,
            "unavailableReplicas": unavailable,
        },
    }


class _KubeCtl:
    def __init__(self, initial_deployment, json_deployments, *, patch_error_on=None):
        self.initial_deployment = initial_deployment
        self.json_deployments = list(json_deployments)
        self.patch_error_on = patch_error_on
        self.patch_commands = []
        self.patches = []

    def exec_command_checked(self, command):
        if command.endswith("-o yaml"):
            return yaml.safe_dump(self.initial_deployment)
        if command.endswith("-o json"):
            if not self.json_deployments:
                raise AssertionError("No deployment status queued")
            return json.dumps(self.json_deployments.pop(0))
        if "--patch-file" in command:
            self.patch_commands.append(command)
            if len(self.patch_commands) == self.patch_error_on:
                raise RuntimeError("patch request failed")
            patch_path = command.split("--patch-file ", 1)[1]
            with open(patch_path) as patch_file:
                self.patches.append(yaml.safe_load(patch_file))
            return "deployment.apps/custom-service patched\n"
        raise AssertionError(f"Unexpected command: {command}")


def _oracle(kubectl):
    problem = SimpleNamespace(namespace="social-network", kubectl=kubectl)
    oracle = RollingUpdateMitigationOracle(problem, "custom-service")
    oracle.poll_interval_seconds = 0
    return oracle


def test_rejects_original_strategy_without_triggering_probe():
    deployment = _deployment(max_unavailable="100%", max_surge="0%")
    kubectl = _KubeCtl(deployment, [])

    assert _oracle(kubectl).evaluate()["success"] is False
    assert kubectl.patch_commands == []


def test_accepts_safe_strategy_after_stable_probe_rollout(monkeypatch, capsys):
    monkeypatch.setattr(rolling_update_module.time, "time_ns", lambda: 1234)
    initial = _deployment()
    probe_started = _deployment(
        generation=2,
        observed_generation=1,
        updated=0,
        ready=3,
        available=3,
    )
    probe_progress = _deployment(
        generation=2,
        observed_generation=2,
        updated=1,
        ready=3,
        available=3,
    )
    probe_complete = _deployment(generation=2, observed_generation=2)
    restore_started = _deployment(
        generation=3,
        observed_generation=2,
        updated=0,
        ready=3,
        available=3,
    )
    restore_complete = _deployment(generation=3, observed_generation=3)
    kubectl = _KubeCtl(
        initial,
        [
            initial,
            probe_started,
            probe_progress,
            probe_complete,
            restore_started,
            restore_complete,
        ],
    )

    assert _oracle(kubectl).evaluate()["success"] is True
    assert kubectl.json_deployments == []
    assert len(kubectl.patch_commands) == 2
    probe_container = kubectl.patches[0]["spec"]["template"]["spec"]["initContainers"][0]
    assert probe_container["image"] == "busybox:1.36"
    assert probe_container["imagePullPolicy"] == "IfNotPresent"
    restored_template = kubectl.patches[1]["spec"]["template"]
    assert restored_template["spec"]["initContainers"] is None
    assert restored_template["metadata"]["annotations"]["rollout-readiness-check"] is None
    out = capsys.readouterr().out
    assert "Probe rollout for deployment/custom-service finished in " in out
    assert "Restore rollout for deployment/custom-service completed in " in out


def test_restore_wait_timeout_is_a_harness_error(monkeypatch):
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(
        rolling_update_module,
        "time",
        SimpleNamespace(
            time_ns=lambda: 1234,
            monotonic=lambda: clock.now,
            sleep=lambda seconds: setattr(clock, "now", clock.now + seconds),
        ),
    )
    initial = _deployment()
    probe_complete = _deployment(generation=2, observed_generation=2)
    restore_started = _deployment(
        generation=3,
        observed_generation=2,
        updated=0,
        ready=3,
        available=3,
    )
    kubectl = _KubeCtl(
        initial,
        [
            initial,
            probe_complete,
            probe_complete,
            *[restore_started] * 6,
        ],
    )
    oracle = _oracle(kubectl)
    oracle.rollout_timeout_seconds = 10
    oracle.poll_interval_seconds = 2

    result = oracle.evaluate()
    assert result["success"] is False
    assert result["reason"] == "rollout_probe_restore_failed"
    assert result["failure_class"] == "harness_error"
    assert result["detail"]["probe_result"] == {"success": True}
    assert clock.now == 10


def test_restore_patch_command_failure_cannot_pass():
    initial = _deployment()
    probe = _deployment(generation=2, observed_generation=2)
    kubectl = _KubeCtl(initial, [initial, probe, probe], patch_error_on=2)
    result = _oracle(kubectl).evaluate()
    assert result["reason"] == "rollout_probe_restore_failed"
    assert result["failure_class"] == "harness_error"
    assert result["detail"]["probe_result"] == {"success": True}
    assert "patch request failed" in result["detail"]["error"]


@pytest.mark.parametrize(("generation", "during_rollout"), [(2, False), (3, False), (4, True)])
def test_restore_requires_the_original_template_not_just_a_ready_generation(generation, during_rollout):
    initial = _deployment()
    probe = _deployment(generation=2, observed_generation=2)
    not_restored = _deployment(generation=generation, observed_generation=generation)
    not_restored["spec"]["template"]["metadata"]["annotations"] = {"rollout-readiness-check": "1234"}
    restoring = [_deployment(generation=3, observed_generation=2)] if during_rollout else []
    kubectl = _KubeCtl(initial, [initial, probe, probe, *restoring, not_restored])
    result = _oracle(kubectl).evaluate()
    assert result["reason"] == "rollout_probe_restore_failed"
    assert "template" in result["detail"]["error"]


def test_probe_patch_transport_failure_still_attempts_restore():
    initial = _deployment()
    restored = _deployment(generation=3, observed_generation=3)
    kubectl = _KubeCtl(initial, [initial, restored, restored], patch_error_on=1)
    result = _oracle(kubectl).evaluate()
    assert result["success"] is False
    assert result["reason"] != "rollout_probe_restore_failed"
    assert len(kubectl.patch_commands) == 2


def test_rollout_timeout_seconds_override():
    problem = SimpleNamespace(namespace="social-network", kubectl=_KubeCtl(_deployment(), []))
    assert RollingUpdateMitigationOracle(problem, "custom-service").rollout_timeout_seconds == 120
    assert (
        RollingUpdateMitigationOracle(problem, "custom-service", rollout_timeout_seconds=240).rollout_timeout_seconds
        == 240
    )


@pytest.mark.parametrize(
    ("reason", "runs_health"), [("rollout_probe_restore_failed", False), ("fault_still_present", True), (None, True)]
)
def test_frappe_skips_health_only_when_the_oracle_cannot_restore(monkeypatch, reason, runs_health):
    app = SimpleNamespace(namespace="frappe", create_workload=Mock())
    monkeypatch.setattr(controllers, "make_app", lambda _: app)
    monkeypatch.setattr(environment, "KubeCtl", Mock())
    monkeypatch.setattr(environment, "LLMAsAJudgeOracle", Mock())
    problem = controllers.RollingUpdateMisconfiguredIA()
    compound = problem.mitigation_oracle
    fault = compound.oracles["fault"]
    verdict = fault.fail(reason) if reason else {"success": True}
    monkeypatch.setattr(fault, "evaluate", Mock(return_value=verdict))
    health = Mock(return_value={"success": True})
    monkeypatch.setattr(compound.oracles["app_health"], "evaluate", health)

    result = compound.evaluate()
    assert result["success"] is (reason is None)
    assert health.called is runs_health
    assert compound.evaluation_timeout_seconds == 1200


def test_rejects_zero_availability_during_probe(monkeypatch):
    monkeypatch.setattr(rolling_update_module.time, "time_ns", lambda: 1234)
    initial = _deployment()
    probe_started = _deployment(
        generation=2,
        observed_generation=1,
        updated=0,
        ready=3,
        available=3,
    )
    outage = _deployment(
        generation=2,
        observed_generation=2,
        updated=0,
        ready=0,
        available=0,
        unavailable=3,
    )
    restored = _deployment(generation=3, observed_generation=3)
    kubectl = _KubeCtl(initial, [initial, probe_started, outage, restored, restored])

    assert _oracle(kubectl).evaluate()["reason"] == "lost_all_available_replicas"
    assert len(kubectl.patch_commands) == 2


def test_rejects_probe_that_does_not_advance_generation(monkeypatch):
    monkeypatch.setattr(rolling_update_module.time, "time_ns", lambda: 1234)
    initial = _deployment()
    kubectl = _KubeCtl(initial, [initial, initial, initial, initial])

    assert _oracle(kubectl).evaluate()["reason"] == "rollout_probe_ineffective"
    assert len(kubectl.patch_commands) == 2


def test_restore_preserves_the_repaired_template():
    original_template = _deployment()["spec"]["template"]
    original_template["metadata"]["annotations"] = {"agent.example/repair": "kept"}
    original_template["spec"]["initContainers"] = [
        {
            "name": "agent-setup",
            "image": "busybox:1.36",
            "command": ["sh", "-c", "true"],
        }
    ]
    kubectl = _KubeCtl(_deployment(), [])

    _oracle(kubectl)._restore_pod_template(original_template)

    restored_template = kubectl.patches[0]["spec"]["template"]
    assert restored_template["metadata"]["annotations"]["agent.example/repair"] == "kept"
    assert restored_template["metadata"]["annotations"]["rollout-readiness-check"] is None
    assert restored_template["spec"]["initContainers"] == original_template["spec"]["initContainers"]
