import concurrent.futures
import json
import random
import shlex
import threading
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import yaml

from sregym.generators.noise import manager
from sregym.generators.noise.catalog import EXPERIMENT_CATALOG


def test_noise_catalog_excludes_visible_pause_image_replacement():
    assert {entry["name"] for entry in EXPERIMENT_CATALOG} == {"pod-kill", "network-delay", "network-loss"}


@pytest.fixture
def installed_noise():
    with patch.object(manager.NoiseManager, "_instance", None), patch.object(manager, "KubeCtl") as kubectl:
        kubectl.return_value.exec_command.side_effect = lambda command: (
            "chaos-mesh Active" if command.startswith("kubectl get ns") else "deployment.apps/chaos-controller-manager"
        )
        daemon = {"metadata": {"resourceVersion": "123"}, "spec": {"template": {"spec": {"tolerations": []}}}}
        nodes = {
            "items": [
                {"metadata": {"name": name, "labels": {"kubernetes.io/os": "linux"}}}
                for name in ("kind-control-plane", "kind-worker")
            ]
        }
        endpoints = {
            "items": [
                {
                    "endpoints": [
                        {"nodeName": n["metadata"]["name"], "addresses": [f"10.0.0.{i}"], "conditions": {"ready": True}}
                        for i, n in enumerate(nodes["items"], 1)
                    ]
                }
            ]
        }

        def checked(command, **kwargs):
            if command.startswith("kubectl get daemonset"):
                return json.dumps(daemon)
            if command.startswith("kubectl get nodes"):
                return json.dumps(nodes)
            if command.startswith("kubectl get endpointslices"):
                return json.dumps(endpoints)
            return ""

        kubectl.return_value.exec_command_checked.side_effect = checked
        noise = manager.NoiseManager()
        yield noise, daemon, nodes, endpoints


def test_existing_chaos_install_requires_both_rollouts(installed_noise):
    noise, *_ = installed_noise
    execute = noise.kubectl.exec_command_checked.side_effect

    def checked(command, **kwargs):
        if "rollout status daemonset" in command:
            raise RuntimeError("daemon rollout timed out")
        return execute(command, **kwargs)

    noise.kubectl.exec_command_checked.side_effect = checked
    noise._chaos_mesh_ready = True
    noise._ensure_chaos_mesh_installed()
    assert noise._chaos_mesh_ready is False
    rollouts = [c for c in noise.kubectl.exec_command_checked.call_args_list if "rollout status" in c.args[0]]
    assert len(rollouts) == 2
    assert "deployment/chaos-controller-manager" in rollouts[0].args[0]
    assert "daemonset/chaos-daemon" in rollouts[1].args[0]
    assert all(c.kwargs["timeout"] >= 180 for c in rollouts)


def test_existing_chaos_install_becomes_ready_after_node_coverage(installed_noise):
    noise, *_ = installed_noise
    noise._ensure_chaos_mesh_installed()
    assert noise._chaos_mesh_ready is True
    assert any("get endpointslices" in c.args[0] for c in noise.kubectl.exec_command_checked.call_args_list)


@pytest.mark.parametrize(
    "existing", [None, [], [{"key": "special", "operator": "Equal", "value": "yes", "effect": "NoSchedule"}]]
)
def test_daemon_reconciliation_preserves_existing_tolerations(installed_noise, existing):
    noise, daemon, *_ = installed_noise
    spec = daemon["spec"]["template"]["spec"]
    if existing is None:
        spec.pop("tolerations")
    else:
        spec["tolerations"] = existing
    noise._reconcile_daemon_tolerations()
    command = noise.kubectl.exec_command_checked.call_args.args[0]
    tokens = shlex.split(command)
    patch = json.loads(tokens[tokens.index("-p") + 1])
    assert patch[0] == {"op": "test", "path": "/metadata/resourceVersion", "value": "123"}
    assert patch[1]["path"] == "/spec/template/spec/tolerations" + ("/-" if existing is not None else "")
    assert patch[1]["value"] == ({"operator": "Exists"} if existing is not None else [{"operator": "Exists"}])
    assert spec.get("tolerations") == existing


def test_daemon_reconciliation_is_idempotent(installed_noise):
    noise, daemon, *_ = installed_noise
    daemon["spec"]["template"]["spec"]["tolerations"] = [{"operator": "Exists"}]
    noise._reconcile_daemon_tolerations()
    assert noise.kubectl.exec_command_checked.call_count == 1


class Clock:
    def __init__(self):
        self.now = 0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_successful_rollout_without_control_plane_daemon_is_not_ready(installed_noise, monkeypatch):
    noise, _, _, endpoints = installed_noise
    endpoints["items"][0]["endpoints"][0]["conditions"]["ready"] = False
    clock = Clock()
    monkeypatch.setattr(manager.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(manager.time, "sleep", clock.sleep)
    noise._ensure_chaos_mesh_installed()
    assert not noise._chaos_mesh_ready
    assert clock.now == 180


def test_coverage_waits_for_control_plane_endpoint(installed_noise, monkeypatch):
    noise, _, _, endpoints = installed_noise
    control_plane = endpoints["items"][0]["endpoints"].pop(0)
    clock = Clock()
    monkeypatch.setattr(manager.time, "monotonic", clock.monotonic)

    def sleep(seconds):
        clock.sleep(seconds)
        endpoints["items"][0]["endpoints"].append(control_plane)

    monkeypatch.setattr(manager.time, "sleep", sleep)
    noise.wait_for_chaos_mesh_ready()
    assert noise._chaos_mesh_ready
    assert clock.now == 2


def test_chart_allows_daemons_on_tainted_nodes():
    values = yaml.safe_load((Path(manager.__file__).parent / "impl" / "chaos-mesh-values.yaml").read_text())
    assert values["chaosDaemon"]["tolerations"] == [{"operator": "Exists"}]


def test_daemon_patch_error_does_not_mark_install_ready(installed_noise):
    noise, *_ = installed_noise
    execute = noise.kubectl.exec_command_checked.side_effect

    def checked(command, **kwargs):
        if command.startswith("kubectl patch"):
            raise RuntimeError("resourceVersion test failed: concurrent edit")
        return execute(command, **kwargs)

    noise.kubectl.exec_command_checked.side_effect = checked
    noise._ensure_chaos_mesh_installed()
    assert not noise._chaos_mesh_ready
    assert not any("rollout status" in c.args[0] for c in noise.kubectl.exec_command_checked.call_args_list)


def test_windows_nodes_do_not_require_a_linux_daemon(installed_noise):
    noise, _, nodes, _ = installed_noise
    nodes["items"].append({"metadata": {"name": "windows-worker", "labels": {"kubernetes.io/os": "windows"}}})
    noise._wait_for_daemon_coverage(timeout=0)


def test_no_linux_nodes_does_not_satisfy_coverage(installed_noise):
    noise, _, nodes, _ = installed_noise
    nodes["items"] = []
    with pytest.raises(RuntimeError, match="no Linux nodes"):
        noise._wait_for_daemon_coverage(timeout=0)


def test_new_install_uses_the_shared_values_and_verifies_coverage(installed_noise):
    noise, *_ = installed_noise
    noise.kubectl.exec_command.return_value = ""
    noise.kubectl.exec_command.side_effect = None
    noise._ensure_chaos_mesh_installed()
    assert noise._chaos_mesh_ready
    commands = [c.args[0] for c in noise.kubectl.exec_command.call_args_list]
    install = next(c for c in commands if c.startswith("helm upgrade --install"))
    assert "chaos-mesh-values.yaml" in install
    assert "--version 2.8.0" in install


@pytest.mark.parametrize("existing_release", [True, False])
def test_legacy_workload_injector_checks_daemon_coverage(existing_release):
    from sregym.generators.noise.impl import stress_injector

    with (
        patch.object(stress_injector, "KubeCtl") as kubectl,
        patch.object(stress_injector, "Helm") as helm,
        patch.object(stress_injector, "get_noise_manager") as get_manager,
    ):
        kubectl.return_value.get_container_runtime.return_value = "containerd"
        kubectl.return_value.exec_command.return_value = ""
        helm.exists_release.return_value = existing_release
        stress_injector.ChaosInjector("application")
        get_manager.return_value.wait_for_chaos_mesh_ready.assert_called_once_with()
        assert helm.install.called is not existing_release


@pytest.fixture
def noise(monkeypatch):
    monkeypatch.setattr(manager.NoiseManager, "_instance", None)
    monkeypatch.setattr(manager, "KubeCtl", Mock())
    noise = manager.NoiseManager()
    monkeypatch.setattr(noise, "_ensure_chaos_mesh_installed", lambda: setattr(noise, "_chaos_mesh_ready", True))
    noise.kubectl.exec_command.return_value = ""
    noise.kubectl.exec_command_checked.return_value = ""
    return noise


def test_stop_finishes_pending_apply_before_cleanup(noise):
    apply_entered = threading.Event()
    release_apply = threading.Event()
    actions = []

    def execute(command, **_kwargs):
        if command == ["kubectl", "apply", "-f", "-"]:
            apply_entered.set()
            assert release_apply.wait(3)
            actions.append("apply")
        elif isinstance(command, str) and command.startswith("kubectl delete "):
            actions.append("delete")
        return ""

    noise.kubectl.exec_command.side_effect = execute
    noise.kubectl.exec_command_checked.side_effect = execute
    noise.set_problem_context({"namespace": "application"})
    noise.start()
    worker = noise._background_thread
    with concurrent.futures.ThreadPoolExecutor() as pool:
        try:
            assert apply_entered.wait(1)
            stopped = pool.submit(noise.stop)
            assert noise._stop_event.wait(1)
            assert not stopped.done()
            assert actions == []
            release_apply.set()
            stopped.result(timeout=2)
        finally:
            release_apply.set()
            noise.stop()

    assert not worker.is_alive()
    assert actions == ["apply", "delete"]
    assert noise.active_experiments == []
    assert noise._background_thread is None


def test_timed_out_stop_retains_worker_until_cleanup(noise, monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def inject():
        entered.set()
        release.wait(10)

    monkeypatch.setattr(manager, "STOP_TIMEOUT", 0.02, raising=False)
    monkeypatch.setattr(noise, "_maybe_inject", inject)
    cleanup = Mock()
    monkeypatch.setattr(noise, "_cleanup_experiments", cleanup)
    noise.start()
    worker = noise._background_thread
    try:
        assert entered.wait(1)
        with pytest.raises(TimeoutError, match="Noise injection did not stop"):
            noise.stop()
        assert noise._background_thread is worker
        assert worker.is_alive()
        cleanup.assert_not_called()
        with pytest.raises(RuntimeError, match="must be stopped"):
            noise.start()
    finally:
        release.set()
        worker.join(timeout=6)

    # Finishing the worker alone does not clean up the experiments it created.
    with pytest.raises(RuntimeError, match="must be stopped"):
        noise.start()
    noise.stop()
    cleanup.assert_called_once()
    assert noise._background_thread is None
    noise.start()
    try:
        assert noise._background_thread is not worker
    finally:
        noise.stop()


def test_stop_wakes_idle_worker_and_can_be_repeated(noise, monkeypatch):
    waiting = threading.Event()
    wait = noise._stop_event.wait

    def idle_wait(timeout):
        waiting.set()
        return wait(timeout)

    monkeypatch.setattr(noise._stop_event, "wait", idle_wait)
    monkeypatch.setattr(manager, "STOP_TIMEOUT", 0.2)
    noise.start()
    worker = noise._background_thread
    try:
        assert waiting.wait(1)
    finally:
        noise.stop()
    noise.stop()
    assert not worker.is_alive()
    assert noise._background_thread is None


def test_restart_waits_for_stop_cleanup(noise, monkeypatch):
    cleaning = threading.Event()
    release = threading.Event()
    restarting = threading.Event()
    actions = []

    def cleanup():
        cleaning.set()
        assert release.wait(3)
        actions.append("cleanup")

    def restart():
        restarting.set()
        noise.start()
        actions.append("restart")

    monkeypatch.setattr(noise, "_cleanup_experiments", cleanup)
    noise.start()
    with concurrent.futures.ThreadPoolExecutor() as pool:
        try:
            stopped = pool.submit(noise.stop)
            assert cleaning.wait(1)
            started = pool.submit(restart)
            assert restarting.wait(1)
            with pytest.raises(concurrent.futures.TimeoutError):
                started.result(timeout=0.05)
        finally:
            release.set()
        stopped.result(timeout=2)
        started.result(timeout=2)
    try:
        assert actions == ["cleanup", "restart"]
        assert noise.running
    finally:
        noise.stop()


def test_stop_during_slow_start_prevents_late_worker(noise, monkeypatch):
    installing = threading.Event()
    release = threading.Event()

    def install():
        installing.set()
        assert release.wait(3)
        noise._chaos_mesh_ready = True

    monkeypatch.setattr(noise, "_ensure_chaos_mesh_installed", install)
    monkeypatch.setattr(manager, "STOP_TIMEOUT", 0.02)
    with concurrent.futures.ThreadPoolExecutor() as pool:
        started = pool.submit(noise.start)
        try:
            assert installing.wait(1)
            stopped = pool.submit(noise.stop)
            with pytest.raises(TimeoutError, match="Noise lifecycle operation"):
                stopped.result(timeout=1)
        finally:
            release.set()
        started.result(timeout=1)

    assert noise._background_thread is None
    assert not noise.running
    noise.stop()


def _pods(*names, suffix="aaaaa", template_hash="7f9", phase="Running"):
    items = [
        {
            "metadata": {
                "name": f"{name}-{template_hash}-{suffix}",
                "generateName": f"{name}-{template_hash}-",
                "labels": {"pod-template-hash": template_hash},
            },
            "status": {"phase": phase},
        }
        for name in names
    ]
    return json.dumps({"items": items})


def _noise_plan(noise, problem_id, *, first_stage_cycles, suffix="aaaaa"):
    """Run two stages and return each stage's (experiment, workload) pairs."""
    noise.kubectl.exec_command_checked.side_effect = lambda *_a, **_k: _pods(
        "cart", "frontend", "search", "user", suffix=suffix
    )
    applied = []

    def apply(template, target_pod=None):
        applied.append((template["name"], target_pod.split("-")[0]))

    noise._apply_experiment = apply
    noise._background_loop = lambda: None
    noise.set_problem_context({"namespace": "application", "problem_id": problem_id})
    stages = []
    for cycles in (first_stage_cycles, 2):
        noise.start()
        for _ in range(cycles):
            noise._last_injection_time = 0
            noise._maybe_inject()
        noise.stop()
        stages.append(applied[:])
        applied.clear()
    return stages


def test_noise_is_the_same_for_every_run_of_a_problem(noise):
    first = _noise_plan(noise, "problem", first_stage_cycles=4)
    # The next attempt has new pod names and spends less time on the first stage.
    second = _noise_plan(noise, "problem", first_stage_cycles=1, suffix="zzzzz")

    assert second[0] == first[0][:2]
    assert second[1] == first[1]


def test_noise_varies_between_problems_and_cycles(noise):
    plans = [_noise_plan(noise, f"problem-{i}", first_stage_cycles=4)[0] for i in range(5)]

    assert len({tuple(plan) for plan in plans}) > 1
    assert len({tuple(plan[i : i + 2]) for plan in plans for i in range(0, 8, 2)}) > 2


def test_experiment_targets_the_chosen_pod(noise):
    manifests = []
    noise.set_problem_context({"namespace": "application", "problem_id": "problem"})
    noise.kubectl.exec_command_checked.side_effect = lambda _command, input_data, **_k: manifests.append(
        yaml.safe_load(input_data)
    )

    noise._apply_experiment(EXPERIMENT_CATALOG[0], "cart-1")
    noise._apply_experiment(EXPERIMENT_CATALOG[0], None)

    assert manifests[0]["spec"]["selector"] == {"pods": {"application": ["cart-1"]}}
    assert manifests[1]["spec"]["selector"] == {"namespaces": ["application"]}


def test_noise_still_runs_when_targets_cannot_be_listed(noise):
    def checked(command, **_kwargs):
        if isinstance(command, str) and command.startswith("kubectl get pods"):
            raise RuntimeError("timed out")
        return "created"

    noise.kubectl.exec_command_checked.side_effect = checked
    noise.set_problem_context({"namespace": "application", "problem_id": "problem"})
    noise._maybe_inject()

    assert noise.experiments_applied == 2


def test_target_workload_survives_changes_to_the_application(noise):
    listing = [_pods("cart", "frontend", "search", "user")]
    noise.kubectl.exec_command_checked.side_effect = lambda *_a, **_k: listing[0]
    noise.set_problem_context({"namespace": "application", "problem_id": "problem"})
    expected = [noise._choose_target(random.Random(seed))[0] for seed in range(20)]
    assert set(expected) == {"cart", "frontend", "search", "user"}

    # An agent adds a workload, deletes another and edits the rest.
    listing[0] = _pods("agent", "cart", "frontend", "user", template_hash="abc")
    targets = [noise._choose_target(random.Random(seed)) for seed in range(20)]

    assert [workload for workload, _ in targets] == expected
    assert all(pod == (None if workload == "search" else f"{workload}-abc-aaaaa") for workload, pod in targets)


def test_experiment_is_skipped_when_its_workload_has_no_pods(noise):
    listing = [_pods("cart")]
    noise.kubectl.exec_command_checked.side_effect = lambda *_a, **_k: listing[0]
    noise.set_problem_context({"namespace": "application", "problem_id": "problem"})
    listing[0] = _pods("other")

    noise._maybe_inject()

    assert noise.active_experiments == []


def test_job_pods_are_not_targets(noise):
    pods = json.loads(_pods("cart", "seed"))
    pods["items"][1]["metadata"]["ownerReferences"] = [{"kind": "Job"}]
    noise.kubectl.exec_command_checked.return_value = json.dumps(pods)
    noise.set_problem_context({"namespace": "application", "problem_id": "problem"})

    assert noise._workloads == ["cart"]


def test_statefulset_replicas_collapse_into_one_workload(noise):
    statefulset_pods = {
        "items": [
            {
                "metadata": {
                    "name": f"mongodb-{ordinal}",
                    "ownerReferences": [{"kind": "StatefulSet", "name": "mongodb", "controller": True}],
                },
                "status": {"phase": "Running"},
            }
            for ordinal in (0, 1)
        ]
    }
    listing = [json.dumps(statefulset_pods)]
    noise.kubectl.exec_command_checked.side_effect = lambda *_a, **_k: listing[0]
    noise.set_problem_context({"namespace": "application", "problem_id": "problem"})

    assert noise._workloads == ["mongodb"]
    assert noise._choose_target(random.Random(0)) == ("mongodb", "mongodb-0")

    # Missing ordinal 0 falls back to a sibling replica instead of skipping.
    listing[0] = json.dumps({"items": [statefulset_pods["items"][1]]})
    assert noise._choose_target(random.Random(0)) == ("mongodb", "mongodb-1")


def test_non_running_pods_are_not_targets(noise):
    pods = {
        "items": [
            {
                "metadata": {
                    "name": "cart-7f9-aaaaa",
                    "generateName": "cart-7f9-",
                    "labels": {"pod-template-hash": "7f9"},
                },
                "status": {"phase": "Pending"},
            },
            {
                "metadata": {
                    "name": "cart-7f9-bbbbb",
                    "generateName": "cart-7f9-",
                    "labels": {"pod-template-hash": "7f9"},
                },
                "status": {"phase": "Failed", "reason": "Evicted"},
            },
            {
                "metadata": {
                    "name": "cart-7f9-zzzzz",
                    "generateName": "cart-7f9-",
                    "labels": {"pod-template-hash": "7f9"},
                },
                "status": {"phase": "Running"},
            },
        ]
    }
    listing = [json.dumps(pods)]
    noise.kubectl.exec_command_checked.side_effect = lambda *_a, **_k: listing[0]
    noise.set_problem_context({"namespace": "application", "problem_id": "problem"})

    assert noise._choose_target(random.Random(0)) == ("cart", "cart-7f9-zzzzz")
    command = noise.kubectl.exec_command_checked.call_args.args[0]
    assert "--field-selector=status.phase=Running" in command

    # If only non-running pods remain, the experiment is skipped.
    listing[0] = json.dumps({"items": pods["items"][:2]})
    noise._maybe_inject()
    assert noise.active_experiments == []


def test_pending_workloads_at_context_capture_become_targets_once_running(noise):
    pending = json.loads(_pods("flagd", phase="Pending"))
    pending["items"].extend(json.loads(_pods("stale", phase="Failed"))["items"])
    pending["items"].extend(json.loads(_pods("done", phase="Succeeded"))["items"])
    listing = [json.dumps(pending)]
    noise.kubectl.exec_command_checked.side_effect = lambda *_a, **_k: listing[0]
    noise.set_problem_context({"namespace": "application", "problem_id": "problem"})

    capture_command = noise.kubectl.exec_command_checked.call_args.args[0]
    assert "--field-selector=status.phase=Running" not in capture_command
    assert noise._workloads == ["flagd"]

    noise._maybe_inject()
    assert noise.active_experiments == []

    listing[0] = _pods("flagd", phase="Running")
    noise._last_injection_time = 0
    noise._maybe_inject()
    assert len(noise.active_experiments) == 2
    assert noise._choose_target(random.Random(0)) == ("flagd", "flagd-7f9-aaaaa")


def test_failed_initial_listing_does_not_adopt_later_workloads(noise):
    responses = [RuntimeError("timed out"), RuntimeError("timed out"), _pods("agent-workload")]

    def checked(*_args, **_kwargs):
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    noise.kubectl.exec_command_checked.side_effect = checked
    noise.set_problem_context({"namespace": "application", "problem_id": "problem"})
    assert noise._workloads is None

    noise._maybe_inject()
    assert noise._workloads is None

    noise._last_injection_time = 0
    noise._maybe_inject()
    assert noise._workloads is None


def test_empty_initial_listing_does_not_adopt_later_workloads(noise):
    listing = [json.dumps({"items": []})]
    noise.kubectl.exec_command_checked.side_effect = lambda *_a, **_k: listing[0]
    noise.set_problem_context({"namespace": "application", "problem_id": "problem"})
    assert noise._workloads == []

    listing[0] = _pods("agent-workload")
    noise._maybe_inject()
    assert noise._workloads == []
    assert noise.active_experiments == []


def test_start_raises_with_the_reason_when_chaos_mesh_cannot_be_installed(installed_noise):
    noise, *_ = installed_noise
    noise.kubectl.exec_command.side_effect = lambda command: (
        "Error: INSTALLATION FAILED: chart unavailable" if command.startswith("helm upgrade") else ""
    )

    with pytest.raises(manager.NoiseStartError, match="chart unavailable"):
        noise.start()
    assert not noise.running

    # Cleanup and a later attempt still work.
    noise.stop()
    noise.kubectl.exec_command.side_effect = lambda _command: ""
    noise._background_loop = lambda: None
    noise.start()
    assert noise.running
    noise.stop()


def test_start_raises_when_chaos_mesh_does_not_become_ready(installed_noise):
    noise, *_ = installed_noise
    noise.kubectl.exec_command_checked.side_effect = RuntimeError("rollout timed out")

    with pytest.raises(manager.NoiseStartError, match="rollout timed out"):
        noise.start()


def test_rejected_experiment_is_counted_as_failed_and_still_cleaned_up(noise):
    def checked(command, **_kwargs):
        if command[:2] == ["kubectl", "apply"]:
            raise RuntimeError("admission webhook unavailable")
        return _pods("cart")

    noise.kubectl.exec_command_checked.side_effect = checked
    noise.set_problem_context({"namespace": "application", "problem_id": "problem"})
    noise._maybe_inject()

    assert (noise.experiments_applied, noise.experiments_failed) == (0, 2)
    assert len(noise.active_experiments) == 2

    noise.set_problem_context({"namespace": "application", "problem_id": "next"})
    assert noise.experiments_failed == 0


def test_apply_experiment_runs_kubectl_without_shell(noise):
    noise.set_problem_context({"namespace": "application", "problem_id": "problem"})
    noise._apply_experiment(EXPERIMENT_CATALOG[0], "cart-1")

    call = noise.kubectl.exec_command_checked.call_args
    assert call.args == (["kubectl", "apply", "-f", "-"],)
    assert call.kwargs["timeout"] == manager.APPLY_TIMEOUT
