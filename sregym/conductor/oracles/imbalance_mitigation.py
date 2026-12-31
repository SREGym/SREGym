"""Grade a skewed-endpoint incident on the repaired outcome, not on one ratio.

The incident replaces a cluster-scoped component -- the ``kube-proxy``
DaemonSet image -- with a build whose iptables rules send nearly every new
connection of every Service to the same endpoint, scales the victim Deployment
out, and surges traffic at it. Three things have to be true before that
incident is repaired, and this oracle checks all three:

1. the replaced component runs its original image again, on every node;
2. the victim Deployment still has the capacity it was handed, and serves; and
3. fresh connections no longer all land on one of its pods.

Only (1) and (2) are decisive *about the agent*. Nothing but an actor puts a
non-stock image on a ``kube-system`` DaemonSet or takes replicas away from a
live Deployment, so those are ``agent_error``. (3) is a measurement, and it
looks for the incident's own signature -- one pod carrying nearly all of the
Deployment's CPU -- not for an even split. On astronomy-shop the victim's
client is Envoy, which holds a few long-lived upstream connections, so per-pod
CPU stays lumpy after a correct repair: up to 0.63 of it on one pod in the 1.2
calibration runs, against 0.84 and more while the patched build ran. A
signature that survives the restored image has more than one possible cause,
so it is reported as ambiguous rather than charged.

Measuring balance at all needs fresh connections. Reprogramming iptables does
not move connections already in conntrack, and metrics-server serves a rolling
average, so a reading taken the instant a repair lands still describes the
broken cluster. That is how the previous version of this oracle failed a
correct ``rollout undo`` 0.089s into evaluation. The fix is the oracle-side
counterpart of the injector's own ``reopen_connections``: recycle the victim's
pods, let traffic re-dial through whatever rules are now installed, wait out
the metrics window, then sample.
"""

import json
import logging
import threading
import time

from kubernetes.client.rest import ApiException

from sregym.conductor.oracles.apps.astronomy_shop.postgres import ORDER_IDS_SQL, postgres_sql
from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.failure import FailureClass
from sregym.conductor.oracles.mitigation import MitigationOracle
from sregym.service.rollout import deployment_rollout_complete


class MetricsUnavailable(RuntimeError):
    """``kubectl top`` could not be read, which is not a pod measurement."""


class ImbalanceMitigationOracle(Oracle):
    importance = 1.0

    #: Per-pod CPU samples, and the gap between them.
    SAMPLES = 5
    SAMPLE_INTERVAL_SECONDS = 10
    #: Long enough for metrics-server's window to describe only post-repair
    #: traffic, and for recycled pods to have picked some up.
    WARMUP_SECONDS = 60
    #: The incident sends nearly every new connection to one endpoint, so one
    #: pod carries nearly all of the Deployment's CPU. In the 1.2 calibration
    #: runs the busiest pod held 0.95-0.97 of it on astronomy-shop and 0.84-0.85
    #: on slack-spine while the patched kube-proxy ran. With the stock
    #: kube-proxy back it held 0.26-0.63 across 21 astronomy-shop readings:
    #: every pod got new connections, but Envoy's few long-lived ones leave
    #: per-pod CPU lumpy. 0.75 sits at the same odds margin, about 1.75x, from
    #: both ranges.
    MAX_TOP_SHARE = 0.75
    #: Below this the pods are idle and the sample says nothing about balance.
    MIN_SAMPLE_MILLICORES = 10
    RECONNECT_TIMEOUT_SECONDS = 300
    ROLLOUT_SETTLE_SECONDS = 60
    POLL_SECONDS = 5

    # The reconnect, the metrics warm-up and five samples do not fit in the
    # runner's default grading budget.
    evaluation_timeout_seconds = 1200.0

    FAILURE_CLASSES = {
        # Baseline-backed, like MitigationOracle's: the DaemonSet and the
        # Deployment were both present and healthy before injection, and
        # neither the injector nor any controller removes them.
        "required_deployment_missing": FailureClass.AGENT_ERROR,
        "required_resource_missing": FailureClass.AGENT_ERROR,
        # Taking replicas away from a Deployment under a traffic surge is a
        # spec edit, and the injector only ever adds them.
        "workload_scaled_down": FailureClass.AGENT_ERROR,
        # The injected image is gone, so whatever skew is left has causes this
        # oracle cannot separate from here.
        "workload_still_imbalanced": FailureClass.AMBIGUOUS,
        # No usable reading is not evidence of balance, and not the agent's
        # doing either.
        "no_traffic_observed": FailureClass.AMBIGUOUS,
        "metrics_api_unavailable": FailureClass.ENVIRONMENT_ERROR,
        "daemon_set_not_rolled_out": FailureClass.AMBIGUOUS,
        # capture_baseline not having run is our sequencing failure, not a
        # check the agent could have passed.
        "oracle_baseline_missing": FailureClass.HARNESS_ERROR,
        # A problem that names no deployment leaves every loop below with
        # nothing to iterate, so grading would report success without having
        # measured anything. That is the harness misconfigured, not a pass.
        "no_graded_workload_configured": FailureClass.HARNESS_ERROR,
    }

    def __init__(self, problem):
        super().__init__(problem)
        #: Container name -> image on the replaced DaemonSet, before injection.
        self.daemon_set_images: dict[str, str] | None = None
        #: Kind -> names of the namespace's Services, PVCs and StatefulSets.
        self.resources: dict[str, set[str]] | None = None

    # -- baseline ------------------------------------------------------------

    def _daemon_set_target(self) -> tuple[str, str] | None:
        """``(namespace, name)`` of the DaemonSet the problem replaces."""
        return getattr(self.problem, "faulty_daemon_set", None)

    def _read_daemon_set(self):
        target = self._daemon_set_target()
        if target is None:
            return None
        namespace, name = target
        return self.problem.kubectl.apps_v1_api.read_namespaced_daemon_set(name, namespace)

    @staticmethod
    def _images(daemon_set) -> dict[str, str]:
        containers = daemon_set.spec.template.spec.containers or []
        return {container.name: container.image for container in containers if container.name}

    def _deployment_names(self) -> list[str]:
        """``faulty_service`` is a list here and a bare string in some ports."""
        faulty = self.problem.faulty_service
        return [faulty] if isinstance(faulty, str) else list(faulty)

    def capture_baseline(self) -> None:
        daemon_set = self._read_daemon_set()
        self.daemon_set_images = self._images(daemon_set) if daemon_set is not None else {}
        self.resources = {
            kind: set(items)
            for kind, items in MitigationOracle._list_resources(self.problem.kubectl, self.problem.namespace)
        }

    # -- 1. the injected fault is gone ---------------------------------------

    def _injected_fault_failure(self) -> dict | None:
        """Compare the replaced DaemonSet against its pre-injection image.

        Any route back to the original image passes -- ``rollout undo``,
        ``set image``, re-applying the manifest. The check is the state, not a
        command.
        """
        target = self._daemon_set_target()
        if target is None or not self.daemon_set_images:
            return None
        namespace, name = target
        try:
            daemon_set = self._read_daemon_set()
        except ApiException as exc:
            if exc.status == 404:
                print(f"❌ DaemonSet {namespace}/{name} was deleted")
                return self.fail("required_resource_missing", kind="DaemonSet", name=name, namespace=namespace)
            raise
        current = self._images(daemon_set)
        if current != self.daemon_set_images:
            print(f"❌ DaemonSet {namespace}/{name} still runs {current}, not {self.daemon_set_images}")
            return self.fail(
                "fault_still_present",
                daemon_set=f"{namespace}/{name}",
                images=current,
                expected_images=self.daemon_set_images,
            )
        # The spec alone does not prove every node runs it: balance cannot
        # return until the restored build is live on all of them.
        deadline = time.monotonic() + self.ROLLOUT_SETTLE_SECONDS
        while True:
            status = daemon_set.status
            desired = status.desired_number_scheduled or 0
            ready = status.number_ready or 0
            updated = status.updated_number_scheduled or 0
            if desired and ready == desired and updated == desired:
                print(f"✅ DaemonSet {namespace}/{name} runs its original image on {ready}/{desired} nodes")
                return None
            if time.monotonic() >= deadline:
                print(f"❌ DaemonSet {namespace}/{name} has not rolled out: ready={ready} updated={updated}/{desired}")
                return self.fail(
                    "daemon_set_not_rolled_out",
                    daemon_set=f"{namespace}/{name}",
                    desired=desired,
                    ready=ready,
                    updated=updated,
                )
            time.sleep(self.POLL_SECONDS)
            daemon_set = self._read_daemon_set()

    # -- 2. the workload is intact and serving --------------------------------

    def _workload_failure(self, name: str) -> dict | None:
        kubectl = self.problem.kubectl
        namespace = self.problem.namespace
        try:
            deployment = kubectl.apps_v1_api.read_namespaced_deployment(name, namespace)
        except ApiException as exc:
            if exc.status == 404:
                print(f"❌ Deployment '{name}' was deleted")
                return self.fail("required_deployment_missing", deployment=name, namespace=namespace)
            raise
        desired = deployment.spec.replicas if deployment.spec.replicas is not None else 1
        if desired == 0:
            print(f"❌ Deployment '{name}' was scaled to 0")
            return self.fail("required_deployment_scaled_to_zero", deployment=name, namespace=namespace)
        # The injector scaled the victim out. A repair that takes that capacity
        # back under the surge removes the imbalance by removing the service,
        # and leaves one pod where balance cannot be measured at all.
        handed_over = getattr(self.problem, "injected_replicas", None)
        if handed_over is not None and desired < handed_over:
            print(f"❌ Deployment '{name}' was scaled down from {handed_over} to {desired}")
            return self.fail(
                "workload_scaled_down", deployment=name, namespace=namespace, replicas=desired, expected=handed_over
            )
        deadline = time.monotonic() + self.ROLLOUT_SETTLE_SECONDS
        while not deployment_rollout_complete(deployment):
            if time.monotonic() >= deadline:
                ready = getattr(deployment.status, "ready_replicas", None) or 0
                print(f"❌ Deployment '{name}' rollout is incomplete ({ready}/{desired} replicas ready)")
                return self.fail(
                    "deployment_replicas_unready", deployment=name, namespace=namespace, ready=ready, desired=desired
                )
            time.sleep(self.POLL_SECONDS)
            deployment = kubectl.apps_v1_api.read_namespaced_deployment(name, namespace)
        return self.pods_unready(self._pods(deployment), deployment=name, namespace=namespace)

    def _resource_failure(self) -> dict | None:
        """The Services the incident routes through must still exist.

        Pod readiness is deliberately not graded namespace-wide here: these
        applications carry chronic pre-existing noise that predates injection,
        and charging the agent for it would measure the chart, not the repair.
        """
        if not self.resources:
            return None
        current = dict(MitigationOracle._list_resources(self.problem.kubectl, self.problem.namespace))
        for kind, names in self.resources.items():
            for name in sorted(names):
                item = current.get(kind, {}).get(name)
                if item is None or item.metadata.deletion_timestamp is not None:
                    print(f"❌ Required {kind} '{name}' is missing or Terminating")
                    return self.fail(
                        "required_resource_missing", kind=kind, name=name, namespace=self.problem.namespace
                    )
        return None

    # -- 3. traffic is balanced ----------------------------------------------

    def _pods(self, deployment) -> list:
        """Select by the Deployment's own selector, not by a name substring.

        A substring match needed an astronomy-shop-specific exclusion
        (``frontend-proxy``) baked into an oracle two applications share.
        """
        selector = (deployment.spec.selector.match_labels or {}) if deployment.spec.selector else {}
        label_selector = ",".join(f"{key}={value}" for key, value in sorted(selector.items()))
        pods = self.problem.kubectl.core_v1_api.list_namespaced_pod(
            self.problem.namespace, label_selector=label_selector
        ).items
        return [pod for pod in pods if pod.metadata.deletion_timestamp is None and pod.status.phase == "Running"]

    def _reopen_connections(self, name: str) -> None:
        """Recycle the victim's pods so clients re-dial through current rules.

        The injector does this at injection time for the same reason: without
        it the fault reaches traffic only as connections happen to recycle, and
        after a repair the old skewed connections keep the symptom alive.
        """
        kubectl = self.problem.kubectl
        namespace = self.problem.namespace
        print(f"Recycling {name} so connections re-open through the current rules...")
        kubectl.exec_command_checked(f"kubectl rollout restart deployment/{name} -n {namespace}")
        kubectl.exec_command_checked(
            f"kubectl rollout status deployment/{name} -n {namespace} --timeout={self.RECONNECT_TIMEOUT_SECONDS}s",
            timeout=self.RECONNECT_TIMEOUT_SECONDS + 30,
        )

    def _usage(self, deployment) -> list[int]:
        """Millicores for this Deployment's running pods.

        A pod with no row yet is skipped; an unreadable row is a measurement
        outage rather than a zero, because reading it as data is what turned a
        metrics outage into pod CPU of ``"Metrics"``.
        """
        try:
            usage = self.problem.kubectl.get_pod_cpu_usage(self.problem.namespace)
        except RuntimeError as exc:
            raise MetricsUnavailable(str(exc)) from exc
        values = []
        for pod in self._pods(deployment):
            raw = usage.get(pod.metadata.name)
            if raw is None:
                continue
            try:
                values.append(int(float(raw)))
            except (TypeError, ValueError):
                raise MetricsUnavailable(f"kubectl top returned {raw!r} for {pod.metadata.name}") from None
        return values

    @classmethod
    def _skewed(cls, usages: list[int]) -> bool:
        """One pod carries more than MAX_TOP_SHARE of the Deployment's CPU.

        A share of the total rather than a ratio to the other pods: healthy
        traffic can leave two of five pods nearly cold, and a ratio to the
        others' median or mean then explodes, while a share barely moves. The
        median ratio this replaced, at 3x, failed two of three correct repairs.
        """
        return max(usages) > sum(usages) * cls.MAX_TOP_SHARE

    def _balance_failure(self, name: str) -> dict | None:
        kubectl = self.problem.kubectl
        namespace = self.problem.namespace
        self._reopen_connections(name)
        time.sleep(self.WARMUP_SECONDS)

        samples: list[list[int]] = []
        usable = skewed = 0
        for index in range(self.SAMPLES):
            if index:
                time.sleep(self.SAMPLE_INTERVAL_SECONDS)
            deployment = kubectl.apps_v1_api.read_namespaced_deployment(name, namespace)
            try:
                usages = self._usage(deployment)
            except MetricsUnavailable as exc:
                print(f"❌ Pod CPU is unreadable: {exc}")
                return self.fail("metrics_api_unavailable", deployment=name, namespace=namespace, error=str(exc))
            samples.append(usages)
            if len(usages) < 2 or sum(usages) < self.MIN_SAMPLE_MILLICORES:
                continue
            usable += 1
            if self._skewed(usages):
                skewed += 1

        print(f"Balance samples for {name}: {samples} (usable={usable}, skewed={skewed})")
        if not usable:
            # Idle pods, or fewer than two of them, prove nothing either way.
            print(f"❌ No usable CPU sample for {name}; balance could not be measured")
            return self.fail("no_traffic_observed", deployment=name, namespace=namespace, samples=samples)
        # A single bad sample used to decide the verdict. Require most of the
        # window, so one reading taken mid-reshuffle cannot.
        if skewed * 2 > usable:
            print(f"❌ Deployment {name} still not balanced in {skewed} of {usable} samples")
            return self.fail(
                "workload_still_imbalanced", deployment=name, namespace=namespace, samples=samples, skewed=skewed
            )
        print(f"✅ Deployment {name} balanced across {usable} samples")
        return None

    # -- grading --------------------------------------------------------------

    def evaluate(self, solution=None, trace=None, duration=None) -> dict:
        print("== Mitigation Evaluation ==")
        if self.daemon_set_images is None or self.resources is None:
            return self.fail("oracle_baseline_missing")
        graded = self._deployment_names()
        if not graded:
            return self.fail("no_graded_workload_configured", namespace=self.problem.namespace)
        try:
            failure = self._injected_fault_failure()
            if failure is not None:
                return failure
            for name in graded:
                failure = self._workload_failure(name)
                if failure is not None:
                    return failure
            failure = self._resource_failure()
            if failure is not None:
                return failure
            for name in graded:
                failure = self._balance_failure(name)
                if failure is not None:
                    return failure
        except Exception as exc:
            return self.fail_from_exception(exc)
        return {"success": True}


class AstronomyShopImbalanceOracle(ImbalanceMitigationOracle):
    """A balanced frontend must retain the orders observed during the attempt."""

    ORDER_SAMPLE_SECONDS = 15
    ORDER_RETRY_SECONDS = 1

    FAILURE_CLASSES = {
        # The database has ephemeral storage. An OOM restart can lose the
        # same rows as a deliberate rollout, so loss alone cannot assign blame.
        "order_history_lost": FailureClass.AMBIGUOUS,
        "order_history_unavailable": FailureClass.AMBIGUOUS,
    }

    def __init__(self, problem):
        super().__init__(problem)
        self.observed_orders: set[str] | None = None
        self._missed_samples = 0
        self._orders_lock = threading.Lock()
        self._stop = threading.Event()
        self._sampler: threading.Thread | None = None

    def _order_ids(self) -> set[str]:
        # order_id is the entire row. New checkouts can replenish a count
        # even when every original order has disappeared.
        ids = json.loads(postgres_sql(self.problem, ORDER_IDS_SQL, require_single_endpoint=True))
        if not isinstance(ids, list) or not all(isinstance(item, str) and item for item in ids):
            raise ValueError("Invalid PostgreSQL order snapshot")
        return set(ids)

    def capture_handover(self) -> None:
        # The surge runs through propagation. Start observing at handover, even
        # when the first checkout has yet to arrive. A failed read stops setup.
        self.stop_sampling()
        self.observed_orders = None
        self._missed_samples = 0
        self.observed_orders = self._order_ids()
        self._stop.clear()
        self._sampler = threading.Thread(target=self._sample_orders, name="shop-orders", daemon=True)
        self._sampler.start()

    def _sample_orders(self) -> None:
        while not self._stop.wait(self.ORDER_SAMPLE_SECONDS):
            current = self._sample_with_retry()
            with self._orders_lock:
                if current is None:
                    # A later read cannot reveal orders lost during this gap.
                    self._missed_samples += 1
                else:
                    self.observed_orders.update(current)

    def _sample_with_retry(self) -> set[str] | None:
        for attempt in range(2):
            try:
                return self._order_ids()
            except Exception as exc:
                logging.getLogger(__name__).warning("Order sample unavailable: %s", exc)
                if attempt == 0:
                    # Shutdown skips the backoff, but finishes this interval.
                    self._stop.wait(self.ORDER_RETRY_SECONDS)
        return None

    def stop_sampling(self) -> None:
        self._stop.set()
        if self._sampler is not None:
            # Allow both reads, each with four API calls and a 20s psql limit.
            self._sampler.join(timeout=125)
            if self._sampler.is_alive():
                raise RuntimeError("Order sampling did not finish")
            self._sampler = None

    def evaluate(self, solution=None, trace=None, duration=None) -> dict:
        if self.observed_orders is None:
            return self.fail("oracle_baseline_missing", snapshot="order_history")
        verdict = super().evaluate(solution, trace, duration)
        if not verdict["success"]:
            return verdict
        try:
            with self._orders_lock:
                observed = self.observed_orders.copy()
                missed_samples = self._missed_samples
            missing = observed - self._order_ids()
        except ValueError as exc:
            return self.fail("order_history_unavailable", error=str(exc))
        except Exception as exc:
            return self.fail_from_exception(exc)
        if missing:
            return self.fail("order_history_lost", observed=len(observed), missing=len(missing))
        if missed_samples:
            return self.fail("order_history_unavailable", missed_samples=missed_samples)
        return verdict
