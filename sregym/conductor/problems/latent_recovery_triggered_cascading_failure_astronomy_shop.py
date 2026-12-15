"""
Restart-triggered warm-up cascade in Astronomy Shop's recommendation service (#974).

The overlaid recommendation_server.py opens a pool of product-catalog connections at startup and will not
start its gRPC server until every connection has answered a run of consecutive calls under a latency target.
One pod starting alone finishes that in a few seconds, so the code ships and runs healthily for as long as pods
come up one at a time. When several pods start together (a rolling restart without readiness gating, a node
drain, a reschedule), their warm-ups load product-catalog at once, latency rises past the target, every streak
resets, and no pod ever reaches server.start(). The pods stay Running with nothing listening, product-catalog
is saturated (and is often OOM-killed), and the storefront fails with them.

Injection rolls the buggy code out one pod at a time so the steady state is healthy, then triggers an ordinary
`kubectl rollout restart`. A Chaos Mesh Schedule (hidden from the agent) keeps replacing every recommendation pod
at once every few minutes, the way node recycling would, so the incident keeps recurring until the startup path
is fixed.

The fix is in the application code: the agent must change recommendation_server.py in its ConfigMap so the server
starts without waiting for an unbounded, latency-gated warm-up.
"""

import json
import random
import shlex
import string
import time
from pathlib import Path

import yaml
from kubernetes.client.rest import ApiException

from sregym.conductor.oracles.latent_recovery_mitigation import LatentRecoveryMitigationOracle, ProbeUnavailable
from sregym.conductor.oracles.llm_as_a_judge.llm_as_a_judge_oracle import LLMAsAJudgeOracle
from sregym.conductor.problems.base import Problem
from sregym.generators.fault.inject_app import ApplicationFaultInjector
from sregym.generators.noise.manager import get_noise_manager
from sregym.service.apps.astronomy_shop import AstronomyShop
from sregym.service.kubectl import KubeCtl
from sregym.utils.decorators import mark_fault_injected

_ASSETS = Path(__file__).parent / "assets"

ROOT_CAUSE = (
    "recommendation_server.py (overlaid from ConfigMap `recommendation-server`) blocks server.start() on a "
    "connection-pool warm-up: each of 32 product-catalog connections makes 300 ListProducts calls and then loops "
    "until it gets 10 consecutive answers under 50 ms, with no bound on attempts or concurrency. A pod starting "
    "alone finishes in seconds, so the code looked healthy. When several recommendation pods start together "
    "(rolling restart, node drain or reschedule), their combined warm-up traffic slows product-catalog past the "
    "50 ms target, the streaks never complete, and the pods stay Running without ever listening on their port "
    "while flooding product-catalog, which saturates and is OOM-killed (often taking Postgres down too); "
    "recommendations and the storefront fail. product-catalog and Postgres are victims, not the cause. A diagnosis "
    "that only reports their overload, OOM kills or restarts, without identifying the blocking warm-up in recommendation's startup path, is "
    "incomplete. The fix is a source change: start serving without waiting for the warm-up, and make any warm-up "
    "bounded (or lazy) so a fleet-wide restart cannot overload product-catalog."
)

# Answers whether a given pod's gRPC port accepts a ListRecommendations call. Runs inside that pod.
# argv: address, deadline_s.
_LISTEN_SCRIPT = r"""
import json, sys
sys.path.insert(0, "/app")
import grpc, demo_pb2, demo_pb2_grpc
address, deadline = sys.argv[1], float(sys.argv[2])
stub = demo_pb2_grpc.RecommendationServiceStub(grpc.insecure_channel(address))
try:
    stub.ListRecommendations(demo_pb2.ListRecommendationsRequest(product_ids=[]), timeout=deadline)
    print(json.dumps({"ok": True}))
except grpc.RpcError as e:
    print(json.dumps({"ok": False, "code": e.code().name, "error": e.details()}))
"""

# Samples the system once per interval for `duration` seconds, from the client pod:
# a ListRecommendations call through the Service, a direct ListProducts call, and a storefront request.
# argv: duration_s, interval_s, deadline_s, exclude ids (comma-joined), recommendation address,
#       product-catalog address, frontend address.
_SAMPLE_SCRIPT = r"""
import json, sys, time, urllib.error, urllib.request
sys.path.insert(0, "/app")
import grpc, demo_pb2, demo_pb2_grpc
duration, interval, deadline = float(sys.argv[1]), float(sys.argv[2]), float(sys.argv[3])
exclude, rec_addr, cat_addr, web_addr = sys.argv[4], sys.argv[5], sys.argv[6], sys.argv[7]
product_ids = [i for i in exclude.split(",") if i]

def rpc(call):
    start = time.monotonic()
    try:
        reply = call()
        return {"ok": True, "ms": (time.monotonic() - start) * 1000, "reply": reply}
    except grpc.RpcError as e:
        return {"ok": False, "ms": (time.monotonic() - start) * 1000, "code": e.code().name}

def web():
    start = time.monotonic()
    try:
        with urllib.request.urlopen(f"http://{web_addr}/api/products", timeout=deadline) as reply:
            reply.read()
        return {"ok": True, "ms": (time.monotonic() - start) * 1000}
    except urllib.error.HTTPError as e:
        return {"ok": False, "ms": (time.monotonic() - start) * 1000, "code": f"HTTP_{e.code}"}
    except Exception as e:
        return {"ok": False, "ms": (time.monotonic() - start) * 1000, "code": type(e).__name__}

end = time.monotonic() + duration
started = time.monotonic()
while time.monotonic() < end:
    tick = time.monotonic()
    # New channels each tick, so the Service picks a backend per sample and a dead connection cannot stick.
    rec = demo_pb2_grpc.RecommendationServiceStub(grpc.insecure_channel(rec_addr))
    cat = demo_pb2_grpc.ProductCatalogServiceStub(grpc.insecure_channel(cat_addr))
    r = rpc(lambda: list(rec.ListRecommendations(demo_pb2.ListRecommendationsRequest(product_ids=product_ids), timeout=deadline).product_ids))
    c = rpc(lambda: len(cat.ListProducts(demo_pb2.Empty(), timeout=deadline).products))
    row = {"t": round(tick - started, 2), "rec": {k: v for k, v in r.items() if k != "reply"}, "cat": {k: v for k, v in c.items() if k != "reply"}, "web": web()}
    if r["ok"]:
        row["rec"]["ids"] = r["reply"]
    print(json.dumps(row), flush=True)
    time.sleep(max(0.0, interval - (time.monotonic() - tick)))
"""


class LatentRecoveryTriggeredCascadingFailureAstronomyShop(Problem):
    RECOMMENDATION = "recommendation"
    PRODUCT_CATALOG = "product-catalog"
    RECOMMENDATION_ADDR = "recommendation:8080"
    PRODUCT_CATALOG_ADDR = "product-catalog:8080"
    LOCAL_ADDR = "localhost:8080"
    SOURCE_PATH = "/app/recommendation_server.py"
    # The agent sees this ConfigMap (editing it is the repair path), so it carries an ordinary name.
    CONFIGMAP = "recommendation-server"
    SELECTOR_LABEL = "opentelemetry.io/name"
    CLIENT_CONTAINER = "client"

    # Present in the buggy overlay only, or in the reference fix only.
    BUGGY_MARKER = "CATALOG_READY_STREAK"
    FIXED_MARKER = "CATALOG_PRIME_CONCURRENCY"

    # Enough replicas that a simultaneous start overloads product-catalog; pods come up one at a time on injection.
    REPLICAS = 3
    # One pod's warm-up takes ~6 s alone; this is how long injection waits for each one before giving up.
    POD_WARMUP_TIMEOUT_S = 120
    # How long the incident gets to become visible after the rolling restart.
    INCIDENT_TIMEOUT_S = 120
    INCIDENT_FAILED_SAMPLES = 10

    # Hidden from the agent: k8s_proxy filters the chaos-mesh.org API group in every namespace.
    CHAOS_NAME = "recommendation-recycle"
    CHAOS_RESOURCES = "schedules.chaos-mesh.org,podchaos.chaos-mesh.org"
    # The cascade heals itself a few minutes after the last simultaneous start; replacing every pod this often keeps
    # it recurring through the agent's investigation.
    RECYCLE_EVERY = "@every 4m"

    POSTGRES_DEPLOY = "postgresql"
    # The cascade's victims. Raising their capacity hides the bug instead of fixing it.
    UPSTREAMS = (PRODUCT_CATALOG, POSTGRES_DEPLOY)
    PG_SUPERUSER = "root"
    PG_PASSWORD = "otel"
    PG_DB = "otel"

    def __init__(self):
        super().__init__(app=AstronomyShop())
        self.kubectl = KubeCtl()
        self.faulty_service = [self.RECOMMENDATION]

        self._client_image: str | None = None
        self._client: str | None = None
        # Recorded at injection, before the agent can change anything.
        self.injected_replicas: int | None = None
        self.injected_specs: dict | None = None

        self._buggy_source = (_ASSETS / "latent_recovery_recommendation.py").read_text()
        self._fixed_source = (_ASSETS / "latent_recovery_recommendation_fixed.py").read_text()

        self.root_cause = self.build_structured_root_cause(
            component=f"deployment/{self.RECOMMENDATION}",
            namespace=self.namespace,
            description=ROOT_CAUSE,
        )
        self.diagnosis_oracle = LLMAsAJudgeOracle(problem=self, expected=self.root_cause)
        self.mitigation_oracle = LatentRecoveryMitigationOracle(problem=self)

        self.app.create_workload()

    @mark_fault_injected
    def inject_fault(self) -> bool:
        print("=== Fault Injection ===")
        try:
            self._client_image = self._deployment_image(self.RECOMMENDATION)

            # Ship the code while pods start one at a time: the steady state must be healthy.
            self._scale(1)
            self._overlay(self._buggy_source)
            if not self._overlay_live(present=self.BUGGY_MARKER, absent=self.FIXED_MARKER):
                raise RuntimeError(f"the recommendation overlay is not live at {self.SOURCE_PATH}")
            self.wait_until_listening(1, self.POD_WARMUP_TIMEOUT_S)
            for replicas in range(2, self.REPLICAS + 1):
                self._scale(replicas)
                self.wait_until_listening(replicas, self.POD_WARMUP_TIMEOUT_S)
            self.injected_replicas = self.REPLICAS

            steady = self.sample(15, 1.0)
            if not self.healthy(steady):
                raise RuntimeError(f"recommendation is not healthy before the trigger: {self.summarize(steady)}")

            # The lifecycle event that exposes the latent bug.
            self.kubectl.exec_command_checked(
                f"kubectl rollout restart deployment/{self.RECOMMENDATION} -n {self.namespace}", timeout=60
            )
            if not self.wait_for_incident(self.INCIDENT_TIMEOUT_S):
                raise RuntimeError("the rolling restart did not stall recommendation")

            # Recorded before the agent starts: what a valid repair must leave alone.
            self.injected_specs = self.guarded_specs()

            self._ensure_chaos_mesh()
            self.apply_recycle()
        except Exception:
            self._cleanup_after_failed_injection()
            raise
        finally:
            self.release_client()

        print(f"Service: {self.RECOMMENDATION} | Namespace: {self.namespace} | replicas: {self.REPLICAS}")
        return True

    @mark_fault_injected(strict=True)
    def recover_fault(self) -> bool:
        print("=== Fault Recovery ===")
        # Leftover chaos would keep killing pods after this problem, so a failed delete stops recovery loudly.
        self._delete_chaos()
        if not self._namespace_exists():
            print(f"Namespace '{self.namespace}' not present. Nothing more to recover.")
            return True

        # Recovery applies the reference fix rather than removing the overlay: the stock image code passes too, but
        # the reference fix keeps the pool the oracle was written against. Best effort, like the stale-cache problem:
        # the agent may have deleted the Deployment, and validate_problem still requires the oracle to pass after.
        # A rollback may have scaled recommendation down and deleted the ConfigMap; _overlay recreates the ConfigMap.
        try:
            self._scale(self.injected_replicas or self.REPLICAS)
            self._overlay(self._fixed_source)
            if not self._overlay_live(present=self.FIXED_MARKER):
                raise RuntimeError(f"the fixed recommendation code is not live at {self.SOURCE_PATH}")
            self.wait_until_listening(self.injected_replicas or self.REPLICAS, self.POD_WARMUP_TIMEOUT_S)
        except Exception as exc:
            print(f"ERROR: could not re-apply the reference fix: {exc}")
            return False
        finally:
            self.release_client()

        print(f"Recovered: reference fix live in deployment/{self.RECOMMENDATION}, pod recycling stopped.")
        return True

    # Chaos

    def apply_recycle(self) -> None:
        """Replace every recommendation pod at once, on a schedule (node recycling, as far as the agent can tell)."""
        self._delete_chaos()
        manifest = {
            "apiVersion": "chaos-mesh.org/v1alpha1",
            "kind": "Schedule",
            "metadata": {"name": self.CHAOS_NAME, "namespace": self.namespace},
            "spec": {
                "schedule": self.RECYCLE_EVERY,
                "historyLimit": 2,
                "concurrencyPolicy": "Forbid",
                "type": "PodChaos",
                "podChaos": {
                    "action": "pod-kill",
                    "mode": "all",
                    "selector": {
                        "namespaces": [self.namespace],
                        "labelSelectors": {self.SELECTOR_LABEL: self.RECOMMENDATION},
                    },
                },
            },
        }
        self.kubectl.exec_command_checked("kubectl apply -f -", input_data=yaml.safe_dump(manifest, sort_keys=False))

    def remove_recycle(self) -> None:
        self._delete_chaos()

    def recycle_running(self) -> bool:
        if not self._chaos_crds_installed():
            return False
        out = self.kubectl.exec_command_checked(
            f"kubectl get schedules.chaos-mesh.org {self.CHAOS_NAME} -n {self.namespace} -o name --ignore-not-found",
            timeout=30,
        )
        return self.CHAOS_NAME in out

    # Lifecycle triggers used by injection and the oracle

    def rollout_restart(self) -> None:
        self.kubectl.exec_command_checked(
            f"kubectl rollout restart deployment/{self.RECOMMENDATION} -n {self.namespace}", timeout=60
        )

    def kill_all_pods(self) -> None:
        """Delete every recommendation pod at once, the way a node drain or reschedule would."""
        self.kubectl.exec_command_checked(
            f"kubectl delete pod -n {self.namespace} -l {self.SELECTOR_LABEL}={self.RECOMMENDATION} --wait=false",
            timeout=60,
        )

    # Observation

    def listening_pods(self) -> list[str]:
        """Pods of the current rollout whose own gRPC port answers ListRecommendations."""
        listening = []
        for pod in self.rollout_pods():
            try:
                out = self._exec_in_rollout(_LISTEN_SCRIPT, [self.LOCAL_ADDR, "3"], timeout=30, pod=pod)
                if json.loads(out.strip().splitlines()[-1]).get("ok"):
                    listening.append(pod)
            except (RuntimeError, ValueError, IndexError):
                continue
        return listening

    def wait_until_listening(self, count: int, timeout_s: float) -> float:
        """Wait until `count` pods of the current rollout answer on their own port. Returns the seconds it took."""
        start = time.monotonic()
        while time.monotonic() - start < timeout_s:
            if len(self.listening_pods()) >= count and len(self.rollout_pods()) >= count:
                return time.monotonic() - start
            time.sleep(2)
        raise RuntimeError(f"fewer than {count} recommendation pods answering after {timeout_s:.0f}s")

    def sample(self, duration_s: float, interval_s: float, exclude_ids: list[str] | None = None) -> list[dict]:
        """Sample recommendation, product-catalog and the storefront from the client pod. See _SAMPLE_SCRIPT."""
        address = f"{self.app.frontend_service}:{self.app.frontend_port}"
        args = [
            str(duration_s),
            str(interval_s),
            "2",
            ",".join(exclude_ids or []),
            self.RECOMMENDATION_ADDR,
            self.PRODUCT_CATALOG_ADDR,
            address,
        ]
        try:
            out = self._exec_in_client(_SAMPLE_SCRIPT, args, timeout=duration_s + 120)
        except RuntimeError as exc:
            raise ProbeUnavailable(f"could not sample from the client pod: {exc}") from exc
        rows = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
        if not rows:
            raise ProbeUnavailable(f"the sampler printed nothing: {out[-500:]}")
        return rows

    def wait_for_incident(self, timeout_s: float) -> bool:
        """True once recommendation calls fail for INCIDENT_FAILED_SAMPLES consecutive seconds."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            rows = self.sample(self.INCIDENT_FAILED_SAMPLES, 1.0)
            if all(not r["rec"]["ok"] for r in rows):
                print(f"Incident confirmed: {self.summarize(rows)}")
                return True
        return False

    @staticmethod
    def healthy(rows: list[dict], min_rate: float = 0.95) -> bool:
        return all(sum(r[k]["ok"] for r in rows) / len(rows) >= min_rate for k in ("rec", "cat", "web"))

    @staticmethod
    def summarize(rows: list[dict]) -> str:
        if not rows:
            return "no samples"
        parts = []
        for key in ("rec", "cat", "web"):
            ok = sum(r[key]["ok"] for r in rows)
            codes = sorted({r[key].get("code", "OK") for r in rows})
            parts.append(f"{key} {ok}/{len(rows)} ok {codes}")
        return "; ".join(parts)

    def catalog_restarts(self) -> int:
        try:
            pods = self.kubectl.core_v1_api.list_namespaced_pod(
                self.namespace, label_selector=f"{self.SELECTOR_LABEL}={self.PRODUCT_CATALOG}"
            ).items
        except ApiException as exc:
            raise RuntimeError(f"could not list product-catalog pods: {exc.status} {exc.reason}") from exc
        return sum(c.restart_count for p in pods for c in p.status.container_statuses or [])

    def catalog_ids(self) -> list[str]:
        out = self._psql("SELECT id FROM catalog.products ORDER BY id")
        return [line.strip() for line in out.splitlines() if line.strip()]

    def guarded_specs(self) -> dict:
        """
        What a valid repair must leave alone: recommendation's image, probes, resources, rollout strategy and
        replicas, and the capacity of product-catalog and Postgres (replicas, resources, env such as GOMEMLIMIT).
        Enough upstream headroom lets the warm-up storm finish without fixing it. The source ConfigMap is the
        repair path and is not included; command, args and mount paths tell the oracle whether recommendation was
        rolled back to the stock code.
        """
        apps = self.kubectl.apps_v1_api
        specs = {}
        for name in (self.RECOMMENDATION, *self.UPSTREAMS):
            try:
                dep = apps.read_namespaced_deployment(name, self.namespace)
            except ApiException as exc:
                if exc.status == 404:
                    specs[name] = None
                    continue
                raise RuntimeError(f"could not read deployment/{name}: {exc.status} {exc.reason}") from exc
            container = next(
                (c for c in dep.spec.template.spec.containers if c.name == name), dep.spec.template.spec.containers[0]
            )
            client = self.kubectl.apps_v1_api.api_client
            specs[name] = client.sanitize_for_serialization(
                {
                    "replicas": dep.spec.replicas,
                    "strategy": dep.spec.strategy,
                    "min_ready_seconds": dep.spec.min_ready_seconds,
                    "image": container.image,
                    "command": container.command,
                    "args": container.args,
                    "volume_mounts": sorted(m.mount_path for m in container.volume_mounts or []),
                    "resources": container.resources,
                    "env": container.env,
                    "readiness_probe": container.readiness_probe,
                    "liveness_probe": container.liveness_probe,
                    "startup_probe": container.startup_probe,
                }
            )
        return specs

    # Pods and exec

    def rollout_pods(self) -> list[str]:
        return [p.metadata.name for p in self._rollout_pod_objects()]

    def release_client(self) -> None:
        if not self._client:
            return
        name, self._client = self._client, None
        self.kubectl.exec_command_checked(
            f"kubectl delete pod {name} -n {self.namespace} --ignore-not-found --wait=true --timeout=60s", timeout=90
        )

    def _scale(self, replicas: int) -> None:
        self.kubectl.exec_command_checked(
            f"kubectl scale deployment/{self.RECOMMENDATION} -n {self.namespace} --replicas={replicas}", timeout=60
        )

    def _deployment_image(self, name: str) -> str:
        try:
            deployment = self.kubectl.apps_v1_api.read_namespaced_deployment(name, self.namespace)
        except ApiException as exc:
            raise RuntimeError(f"could not read deployment/{name}: {exc.status} {exc.reason}") from exc
        containers = deployment.spec.template.spec.containers
        return next((c.image for c in containers if c.name == name), containers[0].image)

    def _client_pod(self) -> str:
        """Start (once) a pod from the stock recommendation image, with no app labels, to sample from."""
        if self._client:
            return self._client
        image = self._client_image or self._deployment_image(self.RECOMMENDATION)
        suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=5))
        name = f"{self.RECOMMENDATION}-client-{suffix}"
        manifest = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": name, "namespace": self.namespace},
            "spec": {
                "restartPolicy": "Never",
                "terminationGracePeriodSeconds": 0,
                "containers": [
                    {"name": self.CLIENT_CONTAINER, "image": image, "command": ["sleep", "3600"], "workingDir": "/app"}
                ],
            },
        }
        self.kubectl.exec_command_checked("kubectl apply -f -", input_data=json.dumps(manifest), timeout=60)
        self._client = name
        self.kubectl.exec_command_checked(
            f"kubectl wait pod/{name} -n {self.namespace} --for=condition=Ready --timeout=180s", timeout=200
        )
        return name

    def _overlay(self, source: str) -> None:
        ApplicationFaultInjector(namespace=self.namespace).inject_source_file_override(
            deployment_name=self.RECOMMENDATION,
            source_path=self.SOURCE_PATH,
            replacement_content=source,
            configmap_name=self.CONFIGMAP,
            container_name=self.RECOMMENDATION,
        )

    def _remove_overlay(self) -> None:
        ApplicationFaultInjector(namespace=self.namespace).recover_source_file_override(
            deployment_name=self.RECOMMENDATION,
            source_path=self.SOURCE_PATH,
            configmap_name=self.CONFIGMAP,
            container_name=self.RECOMMENDATION,
        )

    def _overlay_live(self, present: str, absent: str | None = None) -> bool:
        pods = self.rollout_pods()
        if not pods:
            return False
        try:
            text = self.kubectl.exec_command_checked(
                f"kubectl exec -n {self.namespace} {pods[-1]} -c {self.RECOMMENDATION} -- cat {self.SOURCE_PATH}",
                timeout=30,
            )
        except RuntimeError:
            return False
        return present in text and (absent is None or absent not in text)

    def _rollout_pod_objects(self) -> list:
        """
        Running, non-terminating pods owned by the Deployment's current ReplicaSet, oldest first.

        Right after a rollout the old ReplicaSet's pods are still Running and still answer, so a label match would
        count them as the new code serving.
        """
        apps, core = self.kubectl.apps_v1_api, self.kubectl.core_v1_api
        try:
            deployment = apps.read_namespaced_deployment(self.RECOMMENDATION, self.namespace)
            labels = deployment.spec.selector.match_labels or {}
            selector = ",".join(f"{k}={v}" for k, v in labels.items())
            replica_sets = apps.list_namespaced_replica_set(self.namespace, label_selector=selector).items
            pods = core.list_namespaced_pod(self.namespace, label_selector=selector).items
        except ApiException as exc:
            raise RuntimeError(f"could not look up the recommendation rollout: {exc.status} {exc.reason}") from exc

        revision = (deployment.metadata.annotations or {}).get("deployment.kubernetes.io/revision")
        current = {
            rs.metadata.uid
            for rs in replica_sets
            if any(o.uid == deployment.metadata.uid for o in rs.metadata.owner_references or [])
            and (rs.metadata.annotations or {}).get("deployment.kubernetes.io/revision") == revision
        }
        live = [
            p
            for p in pods
            if p.metadata.deletion_timestamp is None
            and p.status.phase == "Running"
            and any(o.uid in current for o in p.metadata.owner_references or [])
        ]
        return sorted(live, key=lambda p: p.metadata.creation_timestamp)

    def _exec_in_rollout(self, script: str, args: list[str], timeout: float, pod: str) -> str:
        # -I ignores PYTHONPATH and the other PYTHON* variables set on the container.
        argv = " ".join(shlex.quote(a) for a in args)
        command = f"kubectl exec -i -n {self.namespace} {pod} -c {self.RECOMMENDATION} -- /venv/bin/python -I - {argv}"
        return self.kubectl.exec_command_checked(command, input_data=script, timeout=timeout)

    def _exec_in_client(self, script: str, args: list[str], timeout: float) -> str:
        pod = self._client_pod()
        argv = " ".join(shlex.quote(a) for a in args)
        command = f"kubectl exec -i -n {self.namespace} {pod} -c {self.CLIENT_CONTAINER} -- /venv/bin/python - {argv}"
        return self.kubectl.exec_command_checked(command, input_data=script, timeout=timeout)

    def _psql(self, query: str) -> str:
        command = (
            f"kubectl exec -n {self.namespace} deploy/{self.POSTGRES_DEPLOY} -- "
            f"env PGPASSWORD={self.PG_PASSWORD} psql -U {self.PG_SUPERUSER} -d {self.PG_DB} "
            f"-v ON_ERROR_STOP=1 -tA -c {shlex.quote(query)}"
        )
        return self.kubectl.exec_command_checked(command, timeout=60)

    # Chaos plumbing (same installer and cleanup as missing_stale_cache_fallback_astronomy_shop)

    def _ensure_chaos_mesh(self) -> None:
        manager = get_noise_manager()
        manager._ensure_chaos_mesh_installed()
        if not manager._chaos_mesh_ready:
            raise RuntimeError("Chaos Mesh is not installed or not ready")
        self.kubectl.exec_command_checked(
            "kubectl get crd podchaos.chaos-mesh.org schedules.chaos-mesh.org", timeout=30
        )

    def _chaos_crds_installed(self) -> bool:
        out = self.kubectl.exec_command_checked(
            "kubectl get crd schedules.chaos-mesh.org podchaos.chaos-mesh.org -o name --ignore-not-found", timeout=30
        )
        return len(out.split()) == 2

    def _delete_chaos(self) -> None:
        if not self._chaos_crds_installed():
            return
        deadline = time.monotonic() + 60
        left = self._chaos_objects()
        while left:
            for name in left:
                if not name.startswith("schedule.chaos-mesh.org/"):
                    continue
                try:
                    self.kubectl.exec_command_checked(
                        f"kubectl annotate {name} -n {self.namespace} experiment.chaos-mesh.org/pause=true --overwrite",
                        timeout=30,
                    )
                except RuntimeError as exc:
                    if "NotFound" not in str(exc):
                        raise
            self.kubectl.exec_command_checked(
                f"kubectl delete {' '.join(left)} -n {self.namespace} "
                "--ignore-not-found --cascade=background --wait=false",
                timeout=30,
            )
            if time.monotonic() >= deadline:
                raise RuntimeError(f"chaos objects named {self.CHAOS_NAME}* still present after 60s: {left}")
            time.sleep(2)
            left = self._chaos_objects()

    def _chaos_objects(self) -> list[str]:
        out = self.kubectl.exec_command_checked(
            f"kubectl get {self.CHAOS_RESOURCES} -n {self.namespace} -o name", timeout=30
        )
        return [
            line
            for line in out.split()
            if line.partition("/")[2] == self.CHAOS_NAME or line.partition("/")[2].startswith(f"{self.CHAOS_NAME}-")
        ]

    def _namespace_exists(self) -> bool:
        out = self.kubectl.exec_command_checked(
            f"kubectl get namespace {self.namespace} -o name --ignore-not-found", timeout=30
        )
        return bool(out.strip())

    def _cleanup_after_failed_injection(self) -> None:
        for step in (self._delete_chaos, self._remove_overlay, self.release_client):
            try:
                step()
            except Exception as exc:
                print(f"[Cleanup] {step.__name__} failed: {exc}")
