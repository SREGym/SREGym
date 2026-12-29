"""
NoiseManager — schedules transient Chaos Mesh experiments to simulate
real-world system noise (CI/CD churn, transient network blips, etc.).

No MCP coupling: noise is injected as real Kubernetes CRDs, not by
intercepting tool responses.

The experiments and their targets are a fixed function of the problem, the
stage and the injection cycle, so every agent and attempt meets the same noise.
Targets are workloads: which of a workload's replicas is hit is not fixed.
"""

import contextlib
import copy
import json
import logging
import random
import shlex
import threading
import time
from pathlib import Path
from typing import Any

import yaml

from sregym.generators.noise.catalog import EXPERIMENT_CATALOG
from sregym.service.kubectl import KubeCtl

logger = logging.getLogger(__name__)

# ── Defaults ──────────────────────────────────────────────────────────
CHAOS_NAMESPACE = "chaos-mesh"
MAX_CONCURRENT = 2  # experiments per injection cycle
DURATION = 120  # seconds each experiment lives
COOLDOWN = 300  # seconds between injection cycles
STOP_TIMEOUT = 30  # seconds to wait for outstanding noise work
APPLY_TIMEOUT = 20  # seconds to create one experiment; below STOP_TIMEOUT so stop() can wait for it


class NoiseStartError(RuntimeError):
    """Noise was requested but cannot be injected."""


class NoiseManager:
    """Singleton that manages Chaos Mesh noise experiments."""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._initialized = True

        self.kubectl = KubeCtl()
        self.running = False
        self.current_stage: str | None = None
        self.target_namespace: str | None = None
        self.active_experiments: list[dict[str, str]] = []
        self._background_thread: threading.Thread | None = None
        self._last_injection_time: float = 0
        self._problem_id = ""
        self._workloads: list[str] | None = None  # possible targets, fixed before the fault
        self._window = 0  # start() calls for this problem: one per stage
        self._cycle = 0  # injections since the last start()
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._chaos_mesh_ready = False
        self._chaos_mesh_error = ""  # why the last readiness check failed
        self.experiments_applied = 0  # for the current problem
        self.experiments_failed = 0

    # ── Context from Conductor ────────────────────────────────────────

    def set_stage(self, stage: str):
        self.current_stage = stage
        logger.info(f"Noise stage set to: {stage}")

    def set_problem_context(self, context: dict[str, Any]):
        self.target_namespace = context.get("namespace")
        self._problem_id = context.get("problem_id") or ""
        self._window = 0
        self.experiments_applied = 0
        self.experiments_failed = 0
        self._workloads = None
        if self.target_namespace:
            try:
                self._workloads = sorted(self._list_workload_pods(include_pending=True))
            except Exception as e:
                logger.warning(f"Could not list noise targets; Chaos Mesh will pick a random pod: {e}")
        logger.info(f"Noise target namespace: {self.target_namespace}")

    # ── Lifecycle ─────────────────────────────────────────────────────

    def start(self):
        """Start the background noise injection loop.

        Raises NoiseStartError if Chaos Mesh is not usable. Returns without
        starting if stop() is called in the meantime.
        """
        with self._lifecycle_lock:
            if self.running:
                return
            if self._background_thread is not None:
                raise RuntimeError("Previous noise worker must be stopped before restarting noise")
            self._stop_event.clear()
            # Count by stage, not by total injections: how long an agent spends on
            # diagnosis must not change the noise it meets during mitigation.
            self._window += 1
            self._cycle = 0
            self._ensure_chaos_mesh_installed()
            if self._stop_event.is_set():
                return
            if not self._chaos_mesh_ready:
                raise NoiseStartError(f"Chaos Mesh is not ready: {self._chaos_mesh_error or 'unknown reason'}")
            self.running = True
            self._background_thread = threading.Thread(target=self._background_loop, daemon=True)
            self._background_thread.start()
            logger.info("Noise injection started.")

    def stop(self):
        """Stop injection before cleanup, raising if the worker cannot stop in time."""
        # Cancel a startup that may still hold the lifecycle lock.
        self._stop_event.set()
        if not self._lifecycle_lock.acquire(timeout=STOP_TIMEOUT):
            raise TimeoutError(f"Noise lifecycle operation did not finish within {STOP_TIMEOUT}s")
        try:
            self.running = False
            self._stop_event.set()
            if self._background_thread:
                self._background_thread.join(timeout=STOP_TIMEOUT)
                if self._background_thread.is_alive():
                    raise TimeoutError(f"Noise injection did not stop within {STOP_TIMEOUT}s")
            self._cleanup_experiments()
            # Strip finalizers so reconciliation can remove the chaos namespace.
            self._force_remove_all_chaos_resources()
            self._background_thread = None
            self._last_injection_time = 0
            logger.info("Noise injection stopped.")
        finally:
            self._lifecycle_lock.release()

    # ── Background loop ───────────────────────────────────────────────

    def _background_loop(self):
        while not self._stop_event.is_set():
            try:
                self._maybe_inject()
            except Exception as e:
                logger.error(f"Error in noise background loop: {e}")
            self._stop_event.wait(5)

    def _maybe_inject(self):
        if not self.target_namespace:
            return

        now = time.time()
        if now - self._last_injection_time < COOLDOWN:
            return

        if self._workloads == []:
            logger.warning(f"Skipping noise cycle: {self.target_namespace} has no target workloads")
            self._cycle += 1
            self._last_injection_time = now
            return

        rng = random.Random(f"{self._problem_id}:{self._window}:{self._cycle}")
        n = min(MAX_CONCURRENT, len(EXPERIMENT_CATALOG))
        selected = rng.sample(EXPERIMENT_CATALOG, n)

        # Resolve every target first: pod-kill changes which pods exist.
        for template, (workload, pod) in [(template, self._choose_target(rng)) for template in selected]:
            if self._stop_event.is_set():
                break
            if workload and not pod:
                # Another workload would give this attempt different noise.
                logger.warning(f"Skipping noise experiment {template['name']}: {workload} has no pods")
                continue
            self._apply_experiment(template, pod)

        self._cycle += 1
        self._last_injection_time = now

    def _list_workload_pods(self, *, include_pending: bool = False) -> dict[str, list[str]]:
        """Map each workload in the target namespace to its running pods."""
        selector = "" if include_pending else " --field-selector=status.phase=Running"
        output = self.kubectl.exec_command_checked(
            f"kubectl get pods -n {self.target_namespace}{selector} -o json",
            timeout=30,
        )
        phases = {"Pending", "Running"} if include_pending else {"Running"}
        workloads: dict[str, list[str]] = {}
        for pod in json.loads(output)["items"]:
            phase = (pod.get("status") or {}).get("phase")
            if phase not in phases:
                continue
            metadata = pod["metadata"]
            owners = metadata.get("ownerReferences") or []
            # Whether a Job's pod still exists depends on timing.
            if any(owner.get("kind") == "Job" for owner in owners):
                continue
            statefulset = next(
                (owner["name"] for owner in owners if owner.get("kind") == "StatefulSet" and owner.get("name")),
                None,
            )
            if statefulset:
                workload = statefulset
            else:
                # Drop the template hash, which changes when an agent edits a Deployment.
                template_hash = (metadata.get("labels") or {}).get("pod-template-hash")
                workload = metadata.get("generateName") or metadata["name"]
                if template_hash:
                    workload = workload.removesuffix(f"{template_hash}-")
                workload = workload.removesuffix("-")
            pods = workloads.setdefault(workload, [])
            if phase == "Running" and not metadata.get("deletionTimestamp"):
                pods.append(metadata["name"])
        return workloads

    def _choose_target(self, rng: random.Random) -> tuple[str | None, str | None]:
        """Choose a workload and one of its current pods.

        The workload comes from the list fixed at the start of the problem, so what
        happens to the application later cannot change the choice. Returns no pod
        if the workload has none, and neither if targets cannot be listed.
        """
        # Draw even if the lookup fails, so that later draws in this cycle do not shift.
        draw = rng.random()
        if not self._workloads:
            return None, None
        try:
            pods = self._list_workload_pods()
        except Exception as e:
            logger.warning(f"Could not list noise targets; Chaos Mesh will pick a random pod: {e}")
            return None, None
        workload = self._workloads[int(draw * len(self._workloads))]
        return workload, min(pods.get(workload) or [], default=None)

    # ── Experiment application ────────────────────────────────────────

    def _apply_experiment(self, template: dict, target_pod: str | None = None):
        spec = copy.deepcopy(template["spec"])
        duration_str = f"{DURATION}s"
        self._format_placeholders(spec, self.target_namespace or "default", duration_str)
        if target_pod:
            spec["selector"] = {"pods": {self.target_namespace: [target_pod]}}

        timestamp = int(time.time())
        rand_suffix = random.randint(100, 999)
        name = f"noise-{template['name']}-{timestamp}-{rand_suffix}"
        kind = template["kind"]

        crd = {
            "apiVersion": "chaos-mesh.org/v1alpha1",
            "kind": kind,
            "metadata": {
                "name": name,
                "namespace": CHAOS_NAMESPACE,
            },
            "spec": spec,
        }

        try:
            out = self.kubectl.exec_command_checked(
                ["kubectl", "apply", "-f", "-"], input_data=yaml.safe_dump(crd), timeout=APPLY_TIMEOUT
            )
            self.experiments_applied += 1
            logger.info(f"Applied noise experiment {name} to {target_pod or 'a random pod'}: {out}")

            with self._lock:
                self.active_experiments.append({"name": name, "kind": kind})
        except Exception as e:
            self.experiments_failed += 1
            logger.error(f"Failed to apply noise experiment {name}: {e}")
            # A timed-out request may still have created it.
            with self._lock:
                self.active_experiments.append({"name": name, "kind": kind})

    @staticmethod
    def _format_placeholders(d: dict, target_namespace: str, duration: str):
        """Recursively replace {target_namespace} and {duration} in a spec dict."""
        for k, v in d.items():
            if isinstance(v, dict):
                NoiseManager._format_placeholders(v, target_namespace, duration)
            elif isinstance(v, list):
                for i, item in enumerate(v):
                    if isinstance(item, str):
                        d[k][i] = item.format(target_namespace=target_namespace, duration=duration)
                    elif isinstance(item, dict):
                        NoiseManager._format_placeholders(item, target_namespace, duration)
            elif isinstance(v, str):
                d[k] = v.format(target_namespace=target_namespace, duration=duration)

    # ── Cleanup ───────────────────────────────────────────────────────

    def _cleanup_experiments(self):
        with self._lock:
            for exp in self.active_experiments:
                try:
                    # --wait=false returns as soon as deletionTimestamp is set,
                    # so a stuck chaos-mesh finalizer can't block the caller.
                    cmd = (
                        f"kubectl delete {exp['kind']} {exp['name']} -n {CHAOS_NAMESPACE} "
                        f"--ignore-not-found --wait=false --timeout=30s"
                    )
                    self.kubectl.exec_command(cmd)

                    # If the CR is still present, its finalizer is stuck
                    # (common when the target pod is in CrashLoopBackOff and
                    # chaos-mesh can't flush ip sets). Strip it so GC completes.
                    remaining = self.kubectl.exec_command(
                        f"kubectl get {exp['kind']} {exp['name']} -n {CHAOS_NAMESPACE} --ignore-not-found -o name"
                    )
                    if remaining and remaining.strip():
                        logger.warning(f"Finalizer stuck on {exp['name']}; stripping to force removal")
                        self.kubectl.exec_command(
                            f"kubectl patch {exp['kind']} {exp['name']} -n {CHAOS_NAMESPACE} "
                            f'--type=merge -p \'{{"metadata":{{"finalizers":[]}}}}\''
                        )
                    logger.info(f"Cleaned up noise experiment {exp['name']}")
                except Exception as e:
                    logger.error(f"Failed to clean up noise experiment {exp['name']}: {e}")
            self.active_experiments.clear()

    def _force_remove_all_chaos_resources(self):
        try:
            crd_output = self.kubectl.exec_command("kubectl get crd -o name 2>/dev/null | grep chaos-mesh.org || true")
        except Exception:
            return

        if not crd_output or "chaos-mesh.org" not in crd_output:
            return

        crd_names = [
            line.removeprefix("customresourcedefinition.apiextensions.k8s.io/")
            for line in crd_output.strip().splitlines()
            if line.strip()
        ]

        for crd in crd_names:
            # The resource plural name is the first segment of the CRD name
            # e.g.  "networkchaos.chaos-mesh.org" → "networkchaos"
            resource = crd.split(".")[0]
            try:
                items = self.kubectl.exec_command(
                    f"kubectl get {resource}.chaos-mesh.org --all-namespaces "
                    f"-o jsonpath='{{range .items}}{{.metadata.namespace}}/{{.metadata.name}} {{end}}' "
                    f"2>/dev/null || true"
                )
            except Exception:
                continue

            for item in (items or "").split():
                item = item.strip()
                if not item or "/" not in item:
                    continue
                ns, name = item.split("/", 1)
                with contextlib.suppress(Exception):
                    self.kubectl.exec_command(
                        f"kubectl patch {resource}.chaos-mesh.org {name} -n {ns} "
                        f'--type merge -p \'{{"metadata":{{"finalizers":[]}}}}\' '
                        f"2>/dev/null || true"
                    )

        logger.info("Stripped finalizers from chaos-mesh CRs; CRDs left in place for next run.")

    # ── Chaos Mesh installation ───────────────────────────────────────

    def wait_for_chaos_mesh_ready(self):
        """Reconcile existing installs and require a ready daemon on every Linux node."""
        timeout = 180
        self._reconcile_daemon_tolerations()
        for workload in ("deployment/chaos-controller-manager", "daemonset/chaos-daemon"):
            self.kubectl.exec_command_checked(
                f"kubectl rollout status {workload} -n {CHAOS_NAMESPACE} --timeout={timeout}s",
                timeout=timeout + 10,
            )
        self._wait_for_daemon_coverage(timeout)
        self._chaos_mesh_ready = True

    def _reconcile_daemon_tolerations(self):
        """Allow the daemon on tainted workload nodes without replacing existing tolerations."""
        daemon = json.loads(
            self.kubectl.exec_command_checked(
                f"kubectl get daemonset chaos-daemon -n {CHAOS_NAMESPACE} -o json", timeout=30
            )
        )
        pod_spec = daemon["spec"]["template"]["spec"]
        tolerations = pod_spec.get("tolerations") or []
        if not any(t.get("operator") == "Exists" and not t.get("key") and not t.get("effect") for t in tolerations):
            # Append rather than replace user tolerations. The version check prevents overwriting a concurrent edit.
            path = "/spec/template/spec/tolerations"
            patch = [
                {"op": "test", "path": "/metadata/resourceVersion", "value": daemon["metadata"]["resourceVersion"]}
            ]
            if isinstance(pod_spec.get("tolerations"), list):
                patch.append({"op": "add", "path": f"{path}/-", "value": {"operator": "Exists"}})
            else:
                patch.append({"op": "add", "path": path, "value": [{"operator": "Exists"}]})
            self.kubectl.exec_command_checked(
                f"kubectl patch daemonset chaos-daemon -n {CHAOS_NAMESPACE} --type=json -p {shlex.quote(json.dumps(patch))}",
                timeout=30,
            )

    def _wait_for_daemon_coverage(self, timeout: int):
        """Rollout status alone excludes nodes that the old DaemonSet could not schedule on."""
        deadline = time.monotonic() + timeout
        while True:
            nodes = json.loads(self.kubectl.exec_command_checked("kubectl get nodes -o json", timeout=30))
            required = {
                node["metadata"]["name"]
                for node in nodes["items"]
                if node["metadata"].get("labels", {}).get("kubernetes.io/os") == "linux"
                and not node["metadata"].get("deletionTimestamp")
            }
            endpoints = json.loads(
                self.kubectl.exec_command_checked(
                    f"kubectl get endpointslices -n {CHAOS_NAMESPACE} "
                    "-l kubernetes.io/service-name=chaos-daemon -o json",
                    timeout=30,
                )
            )
            covered = {
                endpoint["nodeName"]
                for item in endpoints["items"]
                for endpoint in item.get("endpoints", [])
                if endpoint.get("nodeName")
                and endpoint.get("addresses")
                and endpoint.get("conditions", {}).get("ready") is not False
            }
            missing = required - covered
            if required and not missing:
                return
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"Chaos Mesh has no ready daemon endpoint on nodes: {sorted(missing) or 'no Linux nodes'}"
                )
            time.sleep(2)

    def _ensure_chaos_mesh_installed(self):
        """Check if Chaos Mesh is installed; install if missing.

        Sets _chaos_mesh_ready, or _chaos_mesh_error when it is not ready.
        """
        self._chaos_mesh_ready = False
        self._chaos_mesh_error = ""
        try:
            ns_check = self.kubectl.exec_command(f"kubectl get ns {CHAOS_NAMESPACE}")
            if "Active" in ns_check:
                controller = self.kubectl.exec_command(
                    f"kubectl get deployment chaos-controller-manager -n {CHAOS_NAMESPACE} -o name"
                )
                if "deployment.apps/chaos-controller-manager" in controller:
                    self.wait_for_chaos_mesh_ready()
                    logger.info("Chaos Mesh is already installed and ready.")
                    return

            logger.info("Chaos Mesh not found. Installing...")
            self.kubectl.exec_command("helm repo add chaos-mesh https://charts.chaos-mesh.org")
            self.kubectl.exec_command("helm repo update chaos-mesh")
            self.kubectl.exec_command(f"kubectl create ns {CHAOS_NAMESPACE}")

            # Clean up orphaned CRDs if needed (strip finalizers first to avoid hanging)
            helm_check = self.kubectl.exec_command(f"helm list -n {CHAOS_NAMESPACE}")
            crd_check = self.kubectl.exec_command("kubectl get crd 2>/dev/null | grep chaos-mesh.org || true")
            if "chaos-mesh" not in helm_check and "chaos-mesh.org" in crd_check:
                logger.info("Cleaning up orphaned Chaos Mesh CRDs...")
                self._force_remove_all_chaos_resources()

            # Detect container runtime
            runtime, socket_path = "docker", "/var/run/docker.sock"
            try:
                nodes_info = self.kubectl.exec_command("kubectl get nodes -o wide")
                if "containerd" in nodes_info:
                    runtime = "containerd"
                    socket_path = "/run/containerd/containerd.sock"
                elif "crio" in nodes_info:
                    runtime = "crio"
                    socket_path = "/var/run/crio/crio.sock"
            except Exception:
                pass

            # Share the multiarch helper images used by ChaosInjector.
            values_file = Path(__file__).resolve().parent / "impl" / "chaos-mesh-values.yaml"
            install_cmd = (
                f"helm upgrade --install chaos-mesh chaos-mesh/chaos-mesh "
                f"-n {CHAOS_NAMESPACE} --create-namespace --version 2.8.0 "
                f"-f {shlex.quote(str(values_file))} "
                f"--set chaosDaemon.runtime={runtime} "
                f"--set chaosDaemon.socketPath={socket_path}"
            )
            result = self.kubectl.exec_command(install_cmd)
            if "Error" in result and "has no deployed releases" not in result:
                self._chaos_mesh_error = f"installation failed: {result.strip()}"
                logger.error(f"Failed to install Chaos Mesh: {result}")
                return

            self.wait_for_chaos_mesh_ready()
            logger.info("Chaos Mesh installed successfully.")
        except Exception as e:
            self._chaos_mesh_error = str(e)
            logger.error(f"Error ensuring Chaos Mesh installation: {e}")


def get_noise_manager() -> NoiseManager:
    """Global accessor for the singleton NoiseManager."""
    return NoiseManager()
