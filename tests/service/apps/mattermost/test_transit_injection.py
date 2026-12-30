"""The surge must cause an observable outage, not just a jammed provisioner."""

import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from sregym.conductor.problems.apps.mattermost import transit_saturation as transit


def sample(at, sent, served, *, impaired=True, requested=20, errors=3, provisioning=4, refused=5):
    return {
        "customers": {"at": at, "sent": sent, "served": served, "shed": sent - served},
        "transit": {"at": at, "impaired": impaired},
        "compute": {"at": at, "quota": 20, "in_use": 20 if impaired else 4, "refused": refused},
        "fleet": {"requested": requested, "provisioning": provisioning},
        "errors": errors,
    }


@pytest.fixture
def incident(monkeypatch, offline_kubectl):
    """Replay one sample per minute on the provider's clock; never sleep or run kubectl."""
    problem = transit.MattermostTransitSaturationProblem()
    healthy = sample(1000, 10000, 10000, impaired=False, requested=2, errors=0, provisioning=0, refused=4)

    def replay(*windows, initial=healthy):
        elapsed = 0

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds

        def current():
            return (initial, *windows)[elapsed // 60]

        monkeypatch.setattr(transit, "CASCADE_DEADLINE_SECONDS", 60 * len(windows))
        monkeypatch.setattr(transit, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
        problem.app = Mock(
            surge_rate=140,
            fleet_max=20,
            instance_quota=20,
            customer_stats=lambda: current()["customers"],
            transit_stats=lambda: current()["transit"],
            compute_stats=lambda: current()["compute"],
            gateway_fleet=lambda: current()["fleet"],
            provisioner_errors=lambda since_seconds: current()["errors"],
            scaler_decisions=lambda: [],
        )
        return problem

    return replay


@pytest.mark.parametrize(
    "window",
    [
        pytest.param(sample(1060, 19000, 19000), id="fully-served"),
        pytest.param(sample(1060, 19000, 18820), id="still-at-healthy-bar"),
        pytest.param(sample(1060, 19000, 13000, impaired=False), id="healthy-provider"),
        pytest.param(sample(1060, 19000, 13000, requested=19), id="below-maximum"),
        pytest.param(sample(1060, 19000, 13000, errors=0), id="no-descriptor-errors"),
        pytest.param(sample(1060, 19000, 13000, provisioning=0), id="no-stuck-instances"),
        pytest.param(sample(1060, 19000, 13000, refused=4), id="only-old-refusals"),
        pytest.param(sample(1060, 19000, 13000, refused=1), id="refusals-reset"),
        pytest.param(sample(1060, 10000, 10000), id="empty-window"),
        pytest.param(sample(1060, 2000, 1000), id="counter-reset"),
        pytest.param(sample(1060, 19000, 9000), id="served-reset"),
        pytest.param(sample(1000, 19000, 13000), id="stale-samples"),
    ],
)
def test_incomplete_cascade_times_out(incident, window):
    problem = incident(window)
    with pytest.raises(RuntimeError, match="did not cascade"):
        problem.inject_fault()
    assert not problem.fault_injected
    assert problem.surge_started  # recovery still has to undo the surge
    assert "cascade" not in problem.observed


@pytest.mark.parametrize(
    "source,change",
    [
        ("customers", {"at": 1000}),
        ("transit", {"at": 1000}),
        ("transit", {"impaired": "false"}),
        ("compute", {"at": 1000}),
        ("compute", {"quota": 0}),
        ("compute", {"quota": 30}),
        ("compute", {"in_use": 21}),
        ("compute", {"refused": None}),
        ("customers", {"served": None}),
        ("customers", {"sent": None}),
    ],
)
def test_each_sample_must_be_current_and_complete(incident, source, change):
    window = sample(1060, 19000, 13000)
    window[source].update(change)
    with pytest.raises(RuntimeError, match="did not cascade"):
        incident(window).inject_fault()


def test_provider_must_start_healthy(incident):
    problem = incident(sample(1060, 19000, 13000), initial=sample(1000, 10000, 10000))
    with pytest.raises(RuntimeError, match="before"):
        problem.inject_fault()
    problem.app.set_customer_rate.assert_not_called()


def test_retries_until_impact_and_impairment_coincide_after_fleet_hit_max(incident):
    problem = incident(
        sample(1060, 19000, 13000, impaired=False),
        sample(1120, 28000, 22000, requested=18),
        sample(1180, 37000, 27220, requested=18),
    )
    problem.inject_fault()
    problem.app.set_customer_rate.assert_called_once_with(140)
    assert problem.fault_injected
    cascade = problem.observed["cascade"]
    assert cascade["transit"] == {"at": 1180, "impaired": True}
    # A 58% served window is an outage relative to normal, even though a
    # repaired fleet may serve this much over the still-impaired network.
    assert cascade["served_ratio_60s"] == 0.58
    assert cascade["required_served_ratio"] == 0.43


def test_new_window_after_reset_can_show_a_total_outage(incident):
    problem = incident(sample(1060, 2000, 1000), sample(1120, 11000, 1000))
    problem.inject_fault()
    assert problem.observed["cascade"]["served_ratio_60s"] == 0.0
    assert problem.observed["cascade"]["transit"]["at"] == 1120


def test_waits_for_a_new_quota_refusal_even_if_inventory_since_freed_a_place(incident):
    after = sample(1120, 28000, 16000, refused=7)
    after["compute"]["in_use"] = 19
    problem = incident(sample(1060, 19000, 13000, refused=4), after)
    problem.inject_fault()
    assert problem.observed["healthy"]["compute"]["refused"] == 4
    assert problem.observed["cascade"]["compute"] == after["compute"]
    assert problem.observed["cascade"]["quota_refusals"] == 3


def test_bad_inventory_baseline_does_not_start_a_surge(incident):
    initial = sample(1000, 10000, 10000, impaired=False, refused=None)
    problem = incident(sample(1060, 19000, 13000), initial=initial)
    with pytest.raises(RuntimeError, match="before"):
        problem.inject_fault()
    problem.app.set_customer_rate.assert_not_called()


@pytest.fixture
def recovery(offline_kubectl):
    problem = transit.MattermostTransitSaturationProblem()
    problem.surge_started = problem.fault_injected = True
    replicas = {"capacity-scaler": 1, "provisioner": 1, "chat-gateway": 16, "push-proxy": 4}

    def command(*args, **kwargs):
        if args[:2] == ("get", "deployment"):
            assert "--ignore-not-found" in args
            assert replicas.keys() <= set(args)
            return json.dumps(
                {
                    "items": [
                        {"metadata": {"name": name}, "spec": {"replicas": count}}
                        for name, count in replicas.items()
                        if count is not None
                    ]
                }
            )
        if args[0] == "scale":
            group = args[1].removeprefix("deployment/")
            replicas[group] = int(args[2].removeprefix("--replicas="))
        elif args[:2] == ("rollout", "status"):
            assert replicas[args[2].split("/")[1]]
            if args[2] != "deployment/provisioner" and sum(replicas[g] or 0 for g in problem.app.capacity_groups) > 20:
                raise subprocess.CalledProcessError(1, "kubectl rollout status", stderr="instance quota exceeded")
        else:
            assert args[:3] == ("delete", "pod", "stuck")

    problem.app = Mock(
        capacity_groups=("chat-gateway", "push-proxy"),
        healthy_rate=60,
        transit_capacity_fixed=1000,
        command=Mock(side_effect=command),
        instances_provisioning=Mock(return_value=["stuck"]),
    )
    return problem, replicas


@pytest.mark.parametrize("scaler", [None, 0, 1], ids=["deleted", "disabled", "intact"])
def test_recovery_keeps_working_with_replacement_automation(recovery, scaler):
    problem, replicas = recovery
    replicas["capacity-scaler"] = scaler
    problem.recover_fault()
    app = problem.app
    assert app.method_calls[:2] == [call.set_transit_capacity(1000), call.set_customer_rate(60)]
    app.raise_open_files.assert_called_once_with(transit.REPAIRED_OPEN_FILES)
    if scaler:
        assert app.scaler_policy.call_count == 2
        assert all(c.kwargs["enabled"] is True for c in app.scaler_policy.call_args_list)
    else:
        app.scaler_policy.assert_not_called()
    app.command.assert_any_call("delete", "pod", "stuck", "--ignore-not-found", "--wait=false")
    assert not any(c.args[0] == "scale" for c in app.command.call_args_list)
    assert [c.args[2] for c in app.command.call_args_list if c.args[0] == "rollout"] == [
        "deployment/provisioner",
        "deployment/chat-gateway",
        "deployment/push-proxy",
    ]
    app.wait_for_gateway.assert_called_once_with(timeout=transit.GATEWAY_WAIT_SECONDS)
    assert not problem.surge_started and not problem.fault_injected


@pytest.mark.parametrize("scaler", [None, 0, 1], ids=["deleted", "scaled-down", "policy-disabled"])
@pytest.mark.parametrize("chat,push", [(20, 2), (20, 10), (14, 8)])
def test_excess_demand_is_trimmed_before_replacing_stuck_instances(recovery, scaler, chat, push):
    problem, replicas = recovery
    replicas.update({"capacity-scaler": scaler, "chat-gateway": chat, "push-proxy": push})
    problem.recover_fault()
    assert (replicas["chat-gateway"], replicas["push-proxy"]) == (min(16, chat), min(4, push))
    commands = [c.args[0] for c in problem.app.command.call_args_list]
    assert commands.count("scale") == (chat > 16) + (push > 4)
    assert "scale" not in commands[commands.index("delete") :]
    problem.app.wait_for_gateway.assert_called_once()


def test_failed_cleanup_scale_is_not_ignored(recovery):
    problem, replicas = recovery
    replicas["chat-gateway"] = 20
    command = problem.app.command.side_effect

    def fail_scale(*args, **kwargs):
        if args[0] == "scale":
            raise subprocess.CalledProcessError(1, "kubectl scale")
        return command(*args, **kwargs)

    problem.app.command.side_effect = fail_scale
    with pytest.raises(subprocess.CalledProcessError, match="kubectl scale"):
        problem.recover_fault()
    problem.app.instances_provisioning.assert_not_called()
    assert problem.surge_started and problem.fault_injected


@pytest.mark.parametrize("name", ["chat-gateway", "push-proxy", "provisioner"])
@pytest.mark.parametrize("count", [None, 0], ids=["deleted", "disabled"])
def test_recovery_does_not_wait_for_unavailable_deployments(recovery, name, count):
    problem, replicas = recovery
    replicas[name] = count
    problem.recover_fault()
    app = problem.app
    assert app.method_calls[:2] == [call.set_transit_capacity(1000), call.set_customer_rate(60)]
    if name == "provisioner":
        app.raise_open_files.assert_not_called()
        app.instances_provisioning.assert_not_called()
    elif name == "chat-gateway":
        app.wait_for_gateway.assert_not_called()
    else:
        app.wait_for_gateway.assert_called_once()
    assert not problem.surge_started and not problem.fault_injected


def test_recovery_does_not_treat_inventory_failure_as_a_deleted_deployment(recovery):
    problem, _ = recovery
    problem.app.command.side_effect = subprocess.CalledProcessError(1, "kubectl get deployment")
    with pytest.raises(subprocess.CalledProcessError):
        problem.recover_fault()
    assert problem.app.method_calls[:2] == [call.set_transit_capacity(1000), call.set_customer_rate(60)]
    problem.app.raise_open_files.assert_not_called()
    assert problem.surge_started and problem.fault_injected


@pytest.mark.parametrize("operation", ["set_transit_capacity", "scaler_policy", "wait_for_gateway"])
def test_errors_on_present_resources_still_fail_strict_recovery(recovery, operation):
    problem, _ = recovery
    getattr(problem.app, operation).side_effect = subprocess.CalledProcessError(1, "kubectl")
    with pytest.raises(subprocess.CalledProcessError):
        problem.recover_fault()
    assert problem.surge_started and problem.fault_injected
