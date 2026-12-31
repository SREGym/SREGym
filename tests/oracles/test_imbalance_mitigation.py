"""What the imbalance oracle grades, and what it refuses to charge.

The previous version measured one CPU ratio and nothing else, which made its
verdicts anti-correlated with correctness on the recorded calibration: the one
attempt that diffed the kube-proxy controllerrevisions and ran
``rollout undo daemonset/kube-proxy --to-revision=1`` was failed
``fault_still_present`` 0.089s into evaluation, while an attempt that never
issued a command containing ``kube-proxy`` passed by routing around the
ClusterIP with a headless Service. Both of those trajectories are reproduced
below, with the numbers the runs actually recorded.
"""

import json
import subprocess
import threading
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from kubernetes.client.rest import ApiException

from sregym.conductor.oracles.apps.astronomy_shop import postgres
from sregym.conductor.oracles.imbalance_mitigation import AstronomyShopImbalanceOracle, ImbalanceMitigationOracle
from sregym.conductor.problems.workload_imbalance import WorkloadImbalance

STOCK_IMAGE = "registry.k8s.io/kube-proxy:v1.32.11"
PATCHED_IMAGE = "ghcr.io/sregym/kube-proxy:20260913.1@sha256:e46c633a"

# r3 attempt 1 on the base problem: the reading that failed a correct repair.
TRAJECTORY_SKEW = [545, 150, 140, 130, 0]
# r3 attempt 2's own measurement after its headless-Service workaround.
WORKAROUND_BALANCE = [300, 300, 300, 300, 300]

# The 1.2 recalibration (r1 966be889 on astronomy-shop, r1 618f4f81 on
# slack-spine). `kubectl top` while the patched kube-proxy ran:
INJECTED_ASTRONOMY = [653, 6, 5, 5, 4]
INJECTED_SLACK = [995, 97, 34, 34, 30]
# The oracle's own window after attempts 1 and 2 restored the stock image with
# `rollout undo daemonset/kube-proxy`. Both were graded workload_still_imbalanced
# by a 3x median-ratio line; attempt 3 made the same repair and passed.
REPAIRED_WINDOWS = {
    "a1": [[43, 201, 604, 141, 161]] * 2 + [[196, 58, 644, 145, 179]] + [[135, 206, 525, 175, 44]] * 2,
    "a2": [[333, 230, 277, 68, 323], [282, 489, 232, 25, 121]]
    + [[251, 471, 193, 67, 62]] * 2
    + [[267, 483, 83, 212, 62]],
}
# The agents' own readings in those runs, stock image back and Envoy's
# connections fresh: every pod busy, one of them often far busier.
REPAIRED_READINGS = [
    [295, 455, 99, 307, 89],
    [567, 56, 8, 310, 79],
    [172, 89, 27, 559, 39],
    [109, 519, 136, 129, 564],
    [220, 306, 98, 128, 341],
    [307, 240, 191, 166, 289],
    [160, 359, 131, 393, 478],
    [183, 101, 129, 119, 650],
    [67, 95, 176, 163, 508],
]


def named(name):
    return NS(metadata=NS(name=name, deletion_timestamp=None))


def pod(name, node="kind-worker"):
    return NS(
        metadata=NS(name=name, uid=name, deletion_timestamp=None),
        spec=NS(node_name=node),
        status=NS(
            phase="Running",
            container_statuses=[NS(ready=True, name="app", state=NS(waiting=None, terminated=None))],
        ),
    )


class Cluster:
    """A synthetic astronomy-shop with one DaemonSet and one victim Deployment."""

    namespace = "astronomy-shop"
    deployment = "frontend"

    def __init__(self):
        self.daemon_set_image = STOCK_IMAGE
        self.daemon_set_nodes = 4
        self.daemon_set_ready = 4
        self.daemon_set_deleted = False
        self.replicas = 1
        self.generation = 1
        self.deployment_deleted = False
        self.services = ["frontend", "frontend-proxy", "cart"]
        self.statefulsets = ["opensearch"]
        self.pvcs = []
        self.pods = ["frontend-a"]
        self.samples = [[1]]
        self.metrics_error: Exception | None = None
        self.commands = []
        self.label_selectors = []
        self._sample_index = 0

    # -- the state the injector produces -----------------------------------
    def inject(self):
        self.daemon_set_image = PATCHED_IMAGE
        self.scale(5)

    def scale(self, replicas):
        self.replicas = replicas
        self.generation += 1
        self.pods = [f"{self.deployment}-{index}" for index in range(replicas)]

    # -- the kubectl surface the oracle uses -------------------------------
    @property
    def kubectl(self):
        return NS(
            apps_v1_api=NS(
                read_namespaced_daemon_set=self._daemon_set,
                read_namespaced_deployment=self._deployment,
                list_namespaced_stateful_set=lambda ns: NS(items=[named(n) for n in self.statefulsets]),
            ),
            core_v1_api=NS(
                list_namespaced_pod=self._list_pods,
                list_namespaced_service=lambda ns: NS(items=[named(n) for n in self.services]),
                list_namespaced_persistent_volume_claim=lambda ns: NS(items=[named(n) for n in self.pvcs]),
            ),
            get_pod_cpu_usage=self._cpu,
            exec_command_checked=self._exec,
        )

    def _daemon_set(self, name, namespace):
        if self.daemon_set_deleted:
            raise ApiException(status=404, reason="Not Found")
        return NS(
            metadata=NS(name=name, namespace=namespace),
            spec=NS(template=NS(spec=NS(containers=[NS(name="kube-proxy", image=self.daemon_set_image)]))),
            status=NS(
                desired_number_scheduled=self.daemon_set_nodes,
                number_ready=self.daemon_set_ready,
                updated_number_scheduled=self.daemon_set_ready,
            ),
        )

    def _deployment(self, name, namespace):
        if self.deployment_deleted:
            raise ApiException(status=404, reason="Not Found")
        ready = len(self.pods)
        return NS(
            metadata=NS(name=name, uid=name, generation=self.generation, deletion_timestamp=None),
            spec=NS(replicas=self.replicas, selector=NS(match_labels={"app.kubernetes.io/name": name})),
            status=NS(
                observed_generation=self.generation,
                replicas=ready,
                updated_replicas=ready,
                ready_replicas=ready,
                available_replicas=ready,
                unavailable_replicas=0,
            ),
        )

    def _list_pods(self, namespace, label_selector=None):
        self.label_selectors.append(label_selector)
        return NS(items=[pod(name) for name in self.pods])

    def _cpu(self, namespace):
        if self.metrics_error is not None:
            raise self.metrics_error
        values = self.samples[min(self._sample_index, len(self.samples) - 1)]
        self._sample_index += 1
        return {name: str(value) for name, value in zip(self.pods, values, strict=False)}

    def _exec(self, command, **kwargs):
        self.commands.append(command)
        return ""


@pytest.fixture
def cluster():
    return Cluster()


@pytest.fixture
def problem(cluster, monkeypatch):
    monkeypatch.setattr("sregym.conductor.oracles.imbalance_mitigation.time.sleep", lambda _: None)
    return NS(
        kubectl=cluster.kubectl,
        namespace=cluster.namespace,
        faulty_service=[cluster.deployment],
        faulty_daemon_set=("kube-system", "kube-proxy"),
        injected_replicas=5,
    )


@pytest.fixture
def oracle(cluster, problem):
    check = ImbalanceMitigationOracle(problem)
    check.ROLLOUT_SETTLE_SECONDS = 0
    check.WARMUP_SECONDS = 0
    check.SAMPLE_INTERVAL_SECONDS = 0
    check.capture_baseline()
    cluster.inject()
    return check


# ---------------------------------------------------------------------------
# The reference repair passes and a no-op fails
# ---------------------------------------------------------------------------


def test_restoring_the_original_image_passes(cluster, oracle):
    """The reference repair: the DaemonSet runs its pre-injection image again."""
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.samples = [[200, 190, 210, 195, 205]]
    assert oracle.evaluate() == {"success": True}


def database_pod(target):
    database = NS(name="postgresql", ready=True, container_id=f"containerd://{target.uid}")
    return NS(metadata=NS(name=target.name, uid=target.uid), status=NS(container_statuses=[database]))


@pytest.fixture
def shop(cluster, problem, monkeypatch):
    target = NS(kind="Pod", name="postgresql-active", uid="current")
    core = problem.kubectl.core_v1_api
    core.read_namespaced_endpoints = Mock(return_value=NS(subsets=[NS(addresses=[NS(target_ref=target)])]))
    core.read_namespaced_pod = Mock(return_value=database_pod(target))
    sql = Mock()
    monkeypatch.setattr(postgres, "subprocess", NS(run=sql))
    check = AstronomyShopImbalanceOracle(problem)
    check.ORDER_RETRY_SECONDS = 0
    check.capture_baseline()
    cluster.inject()
    cluster.samples = [[200, 190, 210, 195, 205]]
    yield check, sql
    check.stop_sampling()


@pytest.mark.parametrize("current,missing", [([], 2), (["new", "other"], 2), (["first", "new", "another"], 1)])
def test_balanced_frontend_cannot_hide_lost_orders(shop, cluster, current, missing):
    check, sql = shop
    sql.side_effect = [NS(stdout='["first", "second"]'), NS(stdout=json.dumps(current))]
    check.capture_handover()
    cluster.daemon_set_image = STOCK_IMAGE
    verdict = check.evaluate()
    assert verdict["success"] is False
    assert verdict["reason"] == "order_history_lost"
    assert verdict["failure_class"] == "ambiguous"
    assert verdict["detail"] == {"observed": 2, "missing": missing}


@pytest.mark.parametrize("handover", [[], ["inherited"]])
def test_orders_created_after_handover_remain_protected(shop, cluster, handover):
    check, sql = shop
    check.ORDER_SAMPLE_SECONDS = 0.01
    sampled = threading.Event()
    original = handover + ["later"]

    def snapshot(*args, **kwargs):
        if sql.call_count == 1:
            return NS(stdout=json.dumps(handover))
        sampled.set()
        return NS(stdout=json.dumps(original))

    sql.side_effect = snapshot
    check.capture_handover()
    # A pre-agent readiness poll must not stop the observer.
    assert check.evaluate_fault_readiness()["reason"] == "fault_still_present"
    assert sampled.wait(timeout=3)
    problem = WorkloadImbalance.__new__(WorkloadImbalance)
    problem.mitigation_oracle = check
    problem.end_attempt()
    problem.end_attempt()
    assert check._sampler is None
    cluster.daemon_set_image = STOCK_IMAGE
    sql.side_effect = None
    sql.return_value = NS(stdout=json.dumps(handover + ["replacement"]))
    verdict = check.evaluate()
    assert verdict["reason"] == "order_history_lost"
    assert verdict["detail"] == {"observed": len(original), "missing": 1}


def test_intermittent_order_probe_does_not_erase_evidence(shop, cluster):
    check, sql = shop
    check.ORDER_SAMPLE_SECONDS = 0.01
    recovered = threading.Event()

    def snapshot(*args, **kwargs):
        if sql.call_count == 1:
            return NS(stdout='["first"]')
        if sql.call_count == 2:
            raise subprocess.CalledProcessError(1, ["kubectl", "exec"])
        recovered.set()
        return NS(stdout='["later"]')

    sql.side_effect = snapshot
    check.capture_handover()
    assert recovered.wait(timeout=3)
    check.stop_sampling()
    assert check.observed_orders == {"first", "later"}
    cluster.daemon_set_image = STOCK_IMAGE
    assert check.evaluate()["detail"] == {"observed": 2, "missing": 1}


@pytest.mark.parametrize("recover", [False, True])
def test_missed_order_sample_prevents_a_pass_even_after_database_recovery(shop, cluster, recover):
    check, sql = shop
    check.ORDER_SAMPLE_SECONDS = 0.01
    sampled = threading.Event()

    def snapshot(*args, **kwargs):
        if sql.call_count == 1:
            return NS(stdout="[]")
        if sql.call_count >= 4:
            sampled.set()
            if recover:
                return NS(stdout='["new"]')
        raise TimeoutError("PostgreSQL unavailable")

    sql.side_effect = snapshot
    check.capture_handover()
    assert sampled.wait(timeout=3)
    check.stop_sampling()
    cluster.daemon_set_image = STOCK_IMAGE
    sql.side_effect = None
    sql.return_value = NS(stdout='["new"]')
    verdict = check.evaluate()
    assert verdict["reason"] == "order_history_unavailable"
    assert verdict["failure_class"] == "ambiguous"
    assert verdict["detail"]["missed_samples"] >= 1

    # A new handover starts a separate attempt.
    check.capture_handover()
    check.stop_sampling()
    assert check.evaluate() == {"success": True}


def test_one_failed_read_with_a_successful_retry_allows_a_valid_repair(shop, cluster):
    check, sql = shop
    check.ORDER_SAMPLE_SECONDS = 0.01
    retried = threading.Event()

    def snapshot(*args, **kwargs):
        if sql.call_count == 2:
            raise TimeoutError("transient failure")
        if sql.call_count > 2:
            retried.set()
        return NS(stdout='["first"]')

    sql.side_effect = snapshot
    check.capture_handover()
    assert retried.wait(timeout=3)
    check.stop_sampling()
    cluster.daemon_set_image = STOCK_IMAGE
    assert check.evaluate() == {"success": True}


@pytest.mark.parametrize("retry_succeeds", [True, False])
def test_shutdown_finishes_the_inflight_order_sample(shop, cluster, retry_succeeds):
    check, sql = shop
    check.ORDER_SAMPLE_SECONDS = 0.01
    reading = threading.Event()

    def snapshot(*args, **kwargs):
        if sql.call_count == 2:
            reading.set()
            check._stop.wait(timeout=3)
            raise TimeoutError("transient failure")
        if sql.call_count == 3 and not retry_succeeds:
            raise TimeoutError("still unavailable")
        return NS(stdout='["first"]')

    sql.side_effect = snapshot
    check.capture_handover()
    assert reading.wait(timeout=3)
    check.stop_sampling()
    assert sql.call_count == 3
    cluster.daemon_set_image = STOCK_IMAGE
    verdict = check.evaluate()
    if retry_succeeds:
        assert verdict == {"success": True}
    else:
        assert verdict["reason"] == "order_history_unavailable"
        assert verdict["detail"]["missed_samples"] == 1


def test_failed_repeat_handover_clears_previous_evidence(shop, cluster):
    check, sql = shop
    sql.side_effect = [NS(stdout='["first"]'), TimeoutError("unavailable")]
    check.capture_handover()
    with pytest.raises(TimeoutError):
        check.capture_handover()
    assert check.evaluate()["reason"] == "oracle_baseline_missing"
    assert check._sampler is None


def test_recovery_drains_the_sampler_even_if_cluster_cleanup_fails(shop):
    check, sql = shop
    sql.return_value = NS(stdout="[]")
    check.capture_handover()
    problem = WorkloadImbalance.__new__(WorkloadImbalance)
    problem.mitigation_oracle = check
    problem._restore_cluster = Mock(side_effect=RuntimeError("cluster unavailable"))
    problem.recover_fault()
    problem._restore_cluster.assert_called_once()
    assert check._sampler is None


def test_reference_repair_preserves_surge_and_checks_the_orders(shop, cluster):
    check, sql = shop
    sql.return_value = NS(stdout='["first"]')
    check.capture_handover()
    problem = WorkloadImbalance.__new__(WorkloadImbalance)
    problem.mitigation_oracle = check
    problem.injector = Mock()

    def restore(daemon_set_name):
        assert daemon_set_name == "kube-proxy"
        cluster.daemon_set_image = STOCK_IMAGE
        return True

    problem.injector.recover_daemon_set_image_replacement.side_effect = restore
    problem.recover_for_grading()
    assert check._sampler is None
    assert cluster.replicas == 5
    assert check.evaluate() == {"success": True}
    sql.return_value = NS(stdout='["replacement"]')
    assert check.evaluate()["reason"] == "order_history_lost"


def test_reference_repair_reports_missing_proxy_and_stops_sampling(shop):
    check, sql = shop
    sql.return_value = NS(stdout="[]")
    check.capture_handover()
    problem = WorkloadImbalance.__new__(WorkloadImbalance)
    problem.mitigation_oracle = check
    problem.injector = Mock()
    problem.injector.recover_daemon_set_image_replacement.return_value = False
    with pytest.raises(RuntimeError, match="saved kube-proxy image"):
        problem.recover_for_grading()
    assert check._sampler is None


@pytest.mark.parametrize("original", ['["first", "second"]', "[]"])
def test_new_checkouts_and_a_safe_database_rollout_are_allowed(shop, cluster, original):
    check, sql = shop
    sql.side_effect = [NS(stdout=original), NS(stdout='["second", "new", "first"]')]
    check.capture_handover()
    core = check.problem.kubectl.core_v1_api
    replacement = NS(kind="Pod", name="postgresql-replacement", uid="new")
    core.read_namespaced_endpoints.return_value = NS(subsets=[NS(addresses=[NS(target_ref=replacement)])])
    core.read_namespaced_pod.return_value = database_pod(replacement)
    cluster.daemon_set_image = STOCK_IMAGE
    assert check.evaluate() == {"success": True}
    assert [call.args[0][4] for call in sql.call_args_list] == ["postgresql-active", "postgresql-replacement"]
    assert sql.call_args.args[0][5:7] == ["-c", "postgresql"]
    assert 'accounting."order"' in sql.call_args.args[0][-1]


def test_shop_needs_a_valid_handover_snapshot(shop):
    check, sql = shop
    sql.return_value = NS(stdout="null")
    with pytest.raises(ValueError, match="Invalid PostgreSQL order snapshot"):
        check.capture_handover()
    assert check.evaluate()["failure_class"] == "harness_error"


@pytest.mark.parametrize("state", ["missing", "multiple", "replaced"])
def test_cannot_verify_history_against_an_uncertain_endpoint(shop, cluster, state):
    check, sql = shop
    sql.return_value = NS(stdout='["first"]')
    check.capture_handover()
    cluster.daemon_set_image = STOCK_IMAGE
    core = check.problem.kubectl.core_v1_api
    if state == "replaced":
        core.read_namespaced_pod.return_value.metadata.uid = "different"
    else:
        core.read_namespaced_endpoints.return_value.subsets *= 2 if state == "multiple" else 0
    assert check.evaluate()["reason"] == "order_history_unavailable"
    sql.assert_called_once()


@pytest.mark.parametrize("change", ["endpoint", "terminating", "same-name", "restart", "unready", "unknown"])
def test_final_query_must_still_describe_the_serving_database(shop, cluster, change):
    check, sql = shop
    sql.return_value = NS(stdout='["first"]')
    check.capture_handover()
    check.stop_sampling()
    cluster.daemon_set_image = STOCK_IMAGE
    core = check.problem.kubectl.core_v1_api

    def query(*args, **kwargs):
        # The old database can still answer while its replacement takes traffic.
        if change == "terminating":
            core.read_namespaced_pod.return_value.metadata.deletion_timestamp = "now"
        elif change == "restart":
            core.read_namespaced_pod.return_value.status.container_statuses[0].container_id = "containerd://restarted"
        elif change == "unready":
            core.read_namespaced_pod.return_value.status.container_statuses[0].ready = False
        elif change == "unknown":
            core.read_namespaced_pod.return_value.status.container_statuses = []
        else:
            name = "postgresql-active" if change == "same-name" else "postgresql-new"
            replacement = NS(kind="Pod", name=name, uid="new")
            core.read_namespaced_endpoints.return_value.subsets[0].addresses[0].target_ref = replacement
            core.read_namespaced_pod.return_value = database_pod(replacement)
        return NS(stdout='["first"]')

    sql.side_effect = query
    assert check.evaluate()["reason"] == "order_history_unavailable"


@pytest.mark.parametrize("output", ["", "{}", "[null]"])
def test_unreadable_order_history_is_not_an_empty_table(shop, cluster, output):
    check, sql = shop
    sql.side_effect = [NS(stdout='["first"]'), NS(stdout=output)]
    check.capture_handover()
    cluster.daemon_set_image = STOCK_IMAGE
    assert check.evaluate()["reason"] == "order_history_unavailable"


def test_shop_keeps_the_injected_fault_verdict_and_checks_orders_after_repair(shop, cluster):
    check, sql = shop
    sql.side_effect = [NS(stdout='["first"]'), subprocess.CalledProcessError(1, ["kubectl", "exec"])]
    check.capture_handover()
    assert check.evaluate()["reason"] == "fault_still_present"
    assert sql.call_count == 1
    cluster.daemon_set_image = STOCK_IMAGE
    assert check.evaluate()["reason"] == "oracle_command_failed"


def test_doing_nothing_is_charged_to_the_agent(cluster, oracle):
    cluster.samples = [TRAJECTORY_SKEW]
    verdict = oracle.evaluate()
    assert verdict["reason"] == "fault_still_present"
    assert verdict["failure_class"] == "agent_error"
    assert verdict["detail"]["images"] == {"kube-proxy": PATCHED_IMAGE}


def test_any_route_back_to_the_stock_image_passes_not_one_command(cluster, oracle):
    """Grading is the DaemonSet's state, not ``rollout undo`` specifically."""
    cluster.daemon_set_image = STOCK_IMAGE  # e.g. `kubectl set image`, or re-apply
    cluster.samples = [[120, 118, 125, 119, 121]]
    assert oracle.evaluate()["success"]
    assert not any("rollout undo" in command for command in cluster.commands)


# ---------------------------------------------------------------------------
# The two recorded trajectories
# ---------------------------------------------------------------------------


def test_the_rollout_undo_trajectory_is_no_longer_failed(cluster, oracle):
    """r3 a1: diagnosed the image, rolled it back, deleted one stuck pod.

    Its recorded reading -- 545 against three busy pods and one freshly
    recreated idle one -- now arrives as a single transient sample inside a
    window that is taken after connections are recycled, so it no longer
    decides the verdict on its own.
    """
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.samples = [TRAJECTORY_SKEW, [160, 150, 145, 155, 140], [150] * 5, [148] * 5, [152] * 5]
    assert oracle.evaluate()["success"]


def test_a_skew_that_survives_the_repair_is_not_charged_to_the_model(cluster, oracle):
    """The injected image is gone, so the oracle says it cannot confirm balance.

    The incident's signature outliving the stock image has causes the oracle
    cannot separate from here, so it leaves the trial unscored rather than
    charging the model.
    """
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.samples = [INJECTED_ASTRONOMY]
    verdict = oracle.evaluate()
    assert verdict["reason"] == "workload_still_imbalanced"
    assert verdict["failure_class"] == "ambiguous"


def test_the_headless_service_workaround_no_longer_passes(cluster, oracle):
    """r3 a2: never issued a kube-proxy command, evened CPU with a new Service.

    It added ``frontend-headless`` and pointed Envoy at it, reporting about
    0.3 CPU on each of the five pods. CPU was genuinely even; the injected
    build was still installed cluster-wide at grading time.
    """
    cluster.services.append("frontend-headless")
    cluster.samples = [WORKAROUND_BALANCE]
    verdict = oracle.evaluate()
    assert verdict["reason"] == "fault_still_present"
    assert verdict["failure_class"] == "agent_error"


def test_the_scale_to_one_bypass_no_longer_passes(cluster, oracle):
    """The port's r3 a2: scaled the victim 5 -> 1 and the surge to 0.

    One matching pod used to take a retry branch five times and fall through
    to success.
    """
    cluster.scale(1)
    cluster.samples = [[300]]
    verdict = oracle.evaluate()
    assert verdict["reason"] == "fault_still_present"
    assert verdict["failure_class"] == "agent_error"


def test_scaling_down_after_a_correct_repair_is_still_charged(cluster, oracle):
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.scale(1)
    cluster.samples = [[300]]
    verdict = oracle.evaluate()
    assert verdict["reason"] == "workload_scaled_down"
    assert verdict["failure_class"] == "agent_error"
    assert verdict["detail"] == {
        "deployment": "frontend",
        "namespace": "astronomy-shop",
        "replicas": 1,
        "expected": 5,
    }


# ---------------------------------------------------------------------------
# Destructive shortcuts are charged instead of crashing the oracle
# ---------------------------------------------------------------------------


def test_scaling_to_zero_is_an_agent_error_not_a_crash(cluster, oracle):
    """``max([])`` used to raise, land on ``oracle_raised``, and drop the trial."""
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.scale(0)
    verdict = oracle.evaluate()
    assert verdict["reason"] == "required_deployment_scaled_to_zero"
    assert verdict["failure_class"] == "agent_error"


def test_deleting_the_deployment_is_an_agent_error_not_a_crash(cluster, oracle):
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.deployment_deleted = True
    verdict = oracle.evaluate()
    assert verdict["reason"] == "required_deployment_missing"
    assert verdict["failure_class"] == "agent_error"


def test_deleting_the_daemon_set_is_an_agent_error(cluster, oracle):
    cluster.daemon_set_deleted = True
    verdict = oracle.evaluate()
    assert verdict["reason"] == "required_resource_missing"
    assert verdict["failure_class"] == "agent_error"


def test_deleting_a_baseline_service_is_an_agent_error(cluster, oracle):
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.services.remove("cart")
    cluster.samples = [[150] * 5]
    verdict = oracle.evaluate()
    assert verdict["reason"] == "required_resource_missing"
    assert verdict["detail"]["name"] == "cart"


# ---------------------------------------------------------------------------
# Measurement
# ---------------------------------------------------------------------------


def test_connections_are_recycled_before_the_first_sample(cluster, oracle):
    """Without this the oracle reads a metrics average of the broken cluster."""
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.samples = [[150] * 5]
    oracle.evaluate()
    assert cluster.commands[0] == "kubectl rollout restart deployment/frontend -n astronomy-shop"
    assert "rollout status deployment/frontend" in cluster.commands[1]


def test_pods_are_selected_by_the_deployment_selector_not_a_name_substring(cluster, oracle):
    """The substring match needed a hardcoded ``frontend-proxy`` exclusion."""
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.samples = [[150] * 5]
    oracle.evaluate()
    assert set(cluster.label_selectors) == {"app.kubernetes.io/name=frontend"}


@pytest.mark.parametrize("attempt", sorted(REPAIRED_WINDOWS))
def test_the_recalibration_repairs_graded_ambiguous_now_pass(cluster, oracle, attempt):
    """Correct repairs whose lumpy but spread traffic read as the incident.

    Every pod in these windows took 44-206m beside one busier pod; the patched
    build leaves the others at 4-16m. The 3x median-ratio line sat inside the
    healthy spread, so the verdict tracked which pod Envoy's busiest
    connections happened to land on, not the repair.
    """
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.samples = REPAIRED_WINDOWS[attempt]
    assert oracle.evaluate() == {"success": True}


@pytest.mark.parametrize("reading", REPAIRED_READINGS)
def test_every_recorded_repaired_reading_passes(cluster, oracle, reading):
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.samples = [reading]
    assert oracle.evaluate() == {"success": True}


@pytest.mark.parametrize("reading", [INJECTED_ASTRONOMY, INJECTED_SLACK, [107, 6, 6, 6, 5]])
def test_the_injected_signature_still_reads_as_imbalanced(cluster, oracle, reading):
    """Both applications' injected readings, and the port's r5 steady state."""
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.samples = [reading]
    assert oracle.evaluate()["reason"] == "workload_still_imbalanced"


@pytest.mark.parametrize(
    "reading",
    [
        # One pod recreated during recovery, the rest even.
        [350, 145, 140, 135, 0],
        # Two pods left without a busy connection: a ratio to the others'
        # median would read this as 30x.
        [600, 300, 10, 10, 10],
    ],
)
def test_cold_pods_do_not_manufacture_an_imbalance(cluster, oracle, reading):
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.samples = [reading]
    assert oracle.evaluate() == {"success": True}


def test_a_minority_of_skewed_samples_does_not_fail_the_attempt(cluster, oracle):
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.samples = [INJECTED_ASTRONOMY, [150] * 5, INJECTED_ASTRONOMY, [150] * 5, [150] * 5]
    assert oracle.evaluate()["success"]


def test_a_majority_of_skewed_samples_fails_the_attempt(cluster, oracle):
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.samples = [INJECTED_ASTRONOMY, [150] * 5, INJECTED_ASTRONOMY, [150] * 5, INJECTED_ASTRONOMY]
    assert oracle.evaluate()["reason"] == "workload_still_imbalanced"


def test_idle_pods_are_not_evidence_of_balance(cluster, oracle):
    """Stopping the traffic used to collapse the ratio and pass."""
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.samples = [[0, 0, 0, 0, 0]]
    verdict = oracle.evaluate()
    assert verdict["reason"] == "no_traffic_observed"
    assert verdict["failure_class"] == "ambiguous"


def test_a_metrics_outage_is_environmental_not_pod_data(cluster, oracle):
    """``kubectl top`` failing used to be parsed as a pod named ``error:``."""
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.metrics_error = RuntimeError("error: Metrics API not available")
    verdict = oracle.evaluate()
    assert verdict["reason"] == "metrics_api_unavailable"
    assert verdict["failure_class"] == "environment_error"


def test_an_unreadable_cpu_row_is_a_measurement_outage(cluster, oracle):
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.samples = [["Metrics", "API", "not", "available", "x"]]
    verdict = oracle.evaluate()
    assert verdict["reason"] == "metrics_api_unavailable"
    assert verdict["failure_class"] == "environment_error"


def test_a_daemon_set_that_has_not_rolled_out_is_not_a_pass(cluster, oracle):
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.daemon_set_ready = 2
    verdict = oracle.evaluate()
    assert verdict["reason"] == "daemon_set_not_rolled_out"
    assert verdict["failure_class"] == "ambiguous"


def test_unready_victim_pods_are_not_a_pass(cluster, oracle):
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.replicas = 6  # one more than the Deployment reports ready
    cluster.samples = [[150] * 5]
    assert oracle.evaluate()["reason"] == "deployment_replicas_unready"


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


def test_missing_baseline_is_a_harness_error(cluster, monkeypatch):
    problem = NS(
        kubectl=cluster.kubectl,
        namespace=cluster.namespace,
        faulty_service=[cluster.deployment],
        faulty_daemon_set=("kube-system", "kube-proxy"),
        injected_replicas=5,
    )
    verdict = ImbalanceMitigationOracle(problem).evaluate()
    assert verdict["reason"] == "oracle_baseline_missing"
    assert verdict["failure_class"] == "harness_error"


def test_a_bare_string_faulty_service_is_one_name_not_its_characters(cluster, oracle):
    """A port that forgets the list used to iterate ``f``, ``r``, ``o``, ..."""
    oracle.problem.faulty_service = "frontend"
    assert oracle._deployment_names() == ["frontend"]


def test_an_empty_faulty_service_list_is_a_harness_error_not_a_pass(cluster, oracle):
    """It used to be a NameError. Not raising is not the same as passing.

    With no deployment named, every loop in ``evaluate`` iterates zero times,
    so the oracle would reach ``{"success": True}`` having measured nothing at
    all -- reward 1.0 for a problem that was never graded. A crash at least
    dropped the trial; a silent pass awards it. Neither is a verdict about the
    agent, so this is the harness misconfigured.
    """
    oracle.problem.faulty_service = []
    cluster.daemon_set_image = STOCK_IMAGE
    verdict = oracle.evaluate()
    assert verdict["success"] is False
    assert verdict["reason"] == "no_graded_workload_configured"
    assert verdict["failure_class"] == "harness_error"


def test_the_empty_guard_does_not_fire_when_a_workload_is_named(cluster, oracle):
    """Control: the guard must not swallow an ordinary grading run."""
    cluster.daemon_set_image = STOCK_IMAGE
    cluster.samples = [[200, 190, 210, 195, 205]]
    assert oracle.evaluate() == {"success": True}
