import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from kubernetes.client import Configuration
from kubernetes.client.exceptions import ApiException

from sregym.conductor.oracles.failure import FailureClass
from sregym.conductor.oracles.priority_preemption_mitigation import PriorityPreemptionMitigationOracle
from sregym.conductor.problems.priority_preemption_cascade import PriorityPreemptionCascadeHotelReservation


def _problem():
    problem = object.__new__(PriorityPreemptionCascadeHotelReservation)
    problem.namespace = "hotel-reservation"
    problem.faulty_service = "reservation"
    problem.target_node = "worker-a"
    problem._priority_class_snapshots = {}
    problem._deployment_priority_classes = {}
    problem._target_original_resources = None
    problem._target_original_node_selector = None
    problem._application_check = None
    # Every case built from this helper models a cluster after injection, which
    # is the state Problem.__init__ plus inject_fault leaves behind.
    problem.fault_injected = True
    return problem


def _deployment(name, replicas=1, ready=1, priority_class=None, memory="512Mi", node_selector=None):
    return SimpleNamespace(
        metadata=SimpleNamespace(generation=1, name=name),
        spec=SimpleNamespace(
            replicas=replicas,
            selector=SimpleNamespace(match_labels={"app": name}),
            template=SimpleNamespace(
                spec=SimpleNamespace(
                    priority_class_name=priority_class,
                    node_selector=node_selector or {},
                    containers=[
                        SimpleNamespace(
                            name=name,
                            resources=SimpleNamespace(
                                requests={"memory": memory},
                                limits={},
                            ),
                        )
                    ],
                )
            ),
        ),
        status=SimpleNamespace(
            replicas=1 if replicas is None else replicas,
            ready_replicas=ready,
            updated_replicas=ready,
            available_replicas=ready,
            unavailable_replicas=max(0, replicas - ready),
            observed_generation=1,
        ),
    )


def _pod(name, phase="Running", node="worker-a", priority=0, priority_class=None, memory="512Mi", labels=None):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name, labels=labels or {}),
        spec=SimpleNamespace(
            node_name=node,
            priority=priority,
            priority_class_name=priority_class,
            containers=[
                SimpleNamespace(
                    resources=SimpleNamespace(
                        requests={"memory": memory},
                    )
                )
            ],
        ),
        status=SimpleNamespace(phase=phase, container_statuses=None),
    )


def test_pressure_request_satisfies_dynamic_preemption_inequalities():
    problem = _problem()
    problem.kubectl = SimpleNamespace(format_k8s_memory=lambda kib: f"{kib}Ki")
    problem._node_allocatable_memory_kib = lambda node: 4 * 1024 * 1024
    problem._node_requested_memory_kib = lambda node: 1 * 1024 * 1024
    target = _pod("reservation-0", memory="512Mi")

    pressure = problem._pressure_request_for_target_pod(target)
    pressure_kib = int(pressure.removesuffix("Ki"))
    free_kib = 3 * 1024 * 1024
    target_kib = 512 * 1024
    headroom_kib = min(problem.SCHEDULING_HEADROOM_KIB, target_kib // 4)

    assert pressure_kib > free_kib
    assert pressure_kib <= free_kib + target_kib - headroom_kib
    assert pressure_kib + target_kib > free_kib + target_kib


def test_target_request_is_capped_on_large_nodes():
    problem = _problem()
    problem.kubectl = SimpleNamespace(format_k8s_memory=lambda kib: f"{kib}Ki")
    problem._node_allocatable_memory_kib = lambda node: 192 * 1024 * 1024
    problem._node_requested_memory_kib = lambda node: 0

    target = problem._target_request_for_node("worker-a")

    assert target == f"{problem.TARGET_REQUEST_CAP_KIB}Ki"


def test_capacity_padding_uses_believable_chunk_sizes_on_large_nodes():
    problem = _problem()
    free_kib = 184 * 1024 * 1024
    desired_free_kib = 4 * 1024 * 1024

    requests = problem._padding_request_sizes_kib(free_kib, desired_free_kib)
    remaining_free_kib = free_kib - sum(requests)

    assert requests
    assert set(requests) <= {problem.PADDING_REQUEST_KIB, problem.MIN_PADDING_REQUEST_KIB}
    assert desired_free_kib <= remaining_free_kib < desired_free_kib + problem.MIN_PADDING_REQUEST_KIB


def test_capacity_padding_skips_when_node_is_already_near_desired_free():
    problem = _problem()
    desired_free_kib = 4 * 1024 * 1024
    free_kib = desired_free_kib + problem.MIN_PADDING_REQUEST_KIB - 1

    assert problem._padding_request_sizes_kib(free_kib, desired_free_kib) == []


def test_capacity_padding_uses_minimum_chunk_for_partial_reserve():
    problem = _problem()
    desired_free_kib = 4 * 1024 * 1024
    free_kib = desired_free_kib + problem.MIN_PADDING_REQUEST_KIB

    assert problem._padding_request_sizes_kib(free_kib, desired_free_kib) == [problem.MIN_PADDING_REQUEST_KIB]


def test_padding_request_sizes_for_node_uses_current_requested_memory():
    problem = _problem()
    allocatable_kib = 32 * 1024 * 1024
    requested_kib = 8 * 1024 * 1024
    problem._node_allocatable_memory_kib = lambda node: allocatable_kib
    problem._node_requested_memory_kib = lambda node: requested_kib

    requests = problem._padding_request_sizes_for_node("worker-a")

    assert requests == problem._padding_request_sizes_kib(allocatable_kib - requested_kib)


def test_large_node_padding_keeps_pressure_request_realistic_and_preempting():
    problem = _problem()
    problem.kubectl = SimpleNamespace(format_k8s_memory=lambda kib: f"{kib}Ki")
    allocatable_kib = 192 * 1024 * 1024
    target_request_kib = problem.TARGET_REQUEST_CAP_KIB
    free_before_padding_kib = allocatable_kib - target_request_kib
    padding_requests = problem._padding_request_sizes_kib(free_before_padding_kib)
    free_after_padding_kib = free_before_padding_kib - sum(padding_requests)
    problem._node_allocatable_memory_kib = lambda node: allocatable_kib
    problem._node_requested_memory_kib = lambda node: allocatable_kib - free_after_padding_kib
    target = _pod("reservation-0", memory=f"{target_request_kib}Ki")

    pressure = problem._pressure_request_for_target_pod(target)
    pressure_kib = int(pressure.removesuffix("Ki"))
    headroom_kib = min(problem.SCHEDULING_HEADROOM_KIB, target_request_kib // 4)

    assert pressure_kib > free_after_padding_kib
    assert pressure_kib <= free_after_padding_kib + target_request_kib - headroom_kib
    assert pressure_kib <= problem.PADDING_REQUEST_KIB


def test_create_capacity_padding_uses_platform_priority_and_target_node():
    problem = _problem()
    problem.kubectl = SimpleNamespace(format_k8s_memory=lambda kib: f"{kib}Ki")
    problem._padding_request_sizes_for_node = lambda node: [
        problem.PADDING_REQUEST_KIB,
        problem.MIN_PADDING_REQUEST_KIB,
    ]
    namespaces = []
    created = []
    ready = []
    problem._ensure_namespace = namespaces.append
    problem._wait_for_deployment_ready = lambda name, namespace: ready.append((name, namespace))
    problem.apps_v1 = SimpleNamespace(
        create_namespaced_deployment=lambda namespace, body: created.append((namespace, body))
    )

    names = problem._create_capacity_padding()

    assert namespaces == [problem.PRESSURE_NAMESPACE]
    assert names == ["report-cache-shard-0", "report-cache-shard-1"]
    assert ready == [(name, problem.PRESSURE_NAMESPACE) for name in names]
    first_spec = created[0][1]["spec"]["template"]["spec"]
    assert first_spec["priorityClassName"] == problem.PLATFORM_PRIORITY_CLASS
    assert first_spec["nodeSelector"] == {"kubernetes.io/hostname": problem.target_node}
    assert first_spec["containers"][0]["resources"]["requests"] == {
        "cpu": "10m",
        "memory": f"{problem.PADDING_REQUEST_KIB}Ki",
    }


def test_create_padding_deployment_replaces_existing_deployment_on_conflict():
    problem = _problem()
    replaced = []

    class _Apps:
        def create_namespaced_deployment(self, namespace, body):
            raise _api_exception(409)

        def replace_namespaced_deployment(self, name, namespace, body):
            replaced.append((name, namespace, body))

    problem.apps_v1 = _Apps()

    name = problem._create_padding_deployment(0, "16Gi")

    assert name == "report-cache-shard-0"
    assert replaced[0][0:2] == (name, problem.PRESSURE_NAMESPACE)
    assert replaced[0][2]["spec"]["template"]["spec"]["priorityClassName"] == problem.PLATFORM_PRIORITY_CLASS


def test_create_capacity_padding_skips_namespace_when_no_padding_needed():
    problem = _problem()
    problem._padding_request_sizes_for_node = lambda node: []
    problem._ensure_namespace = lambda name: pytest.fail("namespace should not be created")

    assert problem._create_capacity_padding() == []


def test_create_capacity_padding_cleans_namespace_when_padding_readiness_fails():
    problem = _problem()
    problem.kubectl = SimpleNamespace(format_k8s_memory=lambda kib: f"{kib}Ki")
    problem._padding_request_sizes_for_node = lambda node: [problem.PADDING_REQUEST_KIB]
    created = []
    deleted = []
    problem._ensure_namespace = lambda name: None
    problem._delete_pressure_namespace = lambda: deleted.append(problem.PRESSURE_NAMESPACE)
    problem.apps_v1 = SimpleNamespace(
        create_namespaced_deployment=lambda namespace, body: created.append((namespace, body))
    )

    def fail_ready(name, namespace):
        raise TimeoutError("padding pending")

    problem._wait_for_deployment_ready = fail_ready

    with pytest.raises(TimeoutError, match="padding pending"):
        problem._create_capacity_padding()

    assert created
    assert deleted == [problem.PRESSURE_NAMESPACE]


def test_pressure_and_padding_use_same_platform_priority_class():
    problem = _problem()
    problem.pressure_request_memory = "12Gi"
    problem._ensure_namespace = lambda name: None
    created = []
    problem.apps_v1 = SimpleNamespace(
        create_namespaced_deployment=lambda namespace, body: created.append((namespace, body))
    )

    problem._create_pressure_deployment()
    problem._create_padding_deployment(0, "16Gi")

    pressure_spec = created[0][1]["spec"]["template"]["spec"]
    padding_spec = created[1][1]["spec"]["template"]["spec"]
    assert pressure_spec["priorityClassName"] == problem.PLATFORM_PRIORITY_CLASS
    assert padding_spec["priorityClassName"] == problem.PLATFORM_PRIORITY_CLASS


def test_inject_sizes_pressure_after_padding_and_cleans_namespace_on_setup_failure():
    problem = _problem()
    target = _pod("reservation-0", memory="8Gi")
    order = []
    deleted = []
    problem._delete_support_resources = lambda: order.append("delete-support")
    problem._capture_priority_classes = lambda: None
    problem._target_pod = lambda: target
    problem._target_request_for_node = lambda node: "8Gi"
    problem._capture_app_template_state = lambda: None
    problem._patch_target_requests = lambda: None
    problem._pin_target_to_node = lambda: None
    problem._ensure_target_preemptable = lambda pod: None
    problem._create_or_replace_priority_class = lambda *args, **kwargs: None
    problem._protect_peer_deployments = lambda: None
    problem._create_capacity_padding = lambda: order.append("padding") or ["report-cache-shard-0"]
    problem._delete_pressure_namespace = lambda: deleted.append(problem.PRESSURE_NAMESPACE)

    def fail_pressure_sizing(pod):
        order.append("pressure-size")
        raise RuntimeError("pressure sizing failed")

    problem._pressure_request_for_target_pod = fail_pressure_sizing

    with pytest.raises(RuntimeError, match="pressure sizing failed"):
        problem.inject_fault()

    assert order.index("padding") < order.index("pressure-size")
    assert deleted == [problem.PRESSURE_NAMESPACE]


def test_peer_rollouts_finish_in_dependency_order():
    problem = _problem()
    names = ["frontend", "rate", "consul", "mongodb-rate", "reservation", "search", "memcached-rate"]
    problem._app_deployments = lambda: [_deployment(name) for name in names]
    operations = []
    problem.apps_v1 = SimpleNamespace(
        patch_namespaced_deployment=lambda name, **kwargs: operations.append(("patch", name))
    )
    problem._wait_for_deployment_ready = lambda name, namespace: operations.append(("ready", name))

    problem._protect_peer_deployments()

    expected = ["consul", "memcached-rate", "mongodb-rate", "rate", "search", "frontend"]
    assert operations == [(action, name) for name in expected for action in ("patch", "ready")]


def test_preparation_is_functional_and_target_is_priority_zero_before_enabling_default():
    problem = _problem()
    target = _pod("reservation-0", memory="8Gi")
    operations = []
    problem._delete_support_resources = lambda: None
    problem._capture_priority_classes = lambda: None
    problem._target_pod = lambda: target
    problem._target_request_for_node = lambda node: "8Gi"
    problem._capture_app_template_state = lambda: None
    problem._create_or_replace_priority_class = lambda name, **kwargs: operations.append(
        (name, kwargs["global_default"])
    )
    problem._protect_peer_deployments = lambda: operations.append("peers")
    problem._patch_target_requests = lambda: operations.append("target-requests")
    problem._pin_target_to_node = lambda: operations.append("target-pin")
    problem._ensure_target_preemptable = lambda pod: operations.append("priority-zero")
    problem._application_check = lambda: operations.append("healthy-requests")
    problem._create_capacity_padding = lambda: []
    problem._pressure_request_for_target_pod = lambda pod: "12Gi"
    problem._create_pressure_deployment = lambda: operations.append("pressure")
    problem._wait_for_pressure_pod = lambda: _pod("pressure")
    problem._ensure_pressure_can_preempt_target = lambda *args: None
    problem._wait_for_preemption = lambda: None

    problem.inject_fault()

    assert operations == [
        (problem.PLATFORM_PRIORITY_CLASS, False),
        (problem.PRODUCTION_PRIORITY_CLASS, False),
        "peers",
        "target-requests",
        "target-pin",
        "priority-zero",
        "healthy-requests",
        (problem.PLATFORM_PRIORITY_CLASS, True),
        "pressure",
    ]


def test_broken_preparation_does_not_start_pressure():
    problem = _problem()
    target = _pod("reservation-0")
    for name in (
        "_delete_support_resources",
        "_capture_priority_classes",
        "_capture_app_template_state",
        "_protect_peer_deployments",
        "_patch_target_requests",
        "_pin_target_to_node",
    ):
        setattr(problem, name, lambda: None)
    problem._target_pod = lambda: target
    problem._target_request_for_node = lambda node: "8Gi"
    problem._ensure_target_preemptable = lambda pod: None
    defaults = []
    problem._create_or_replace_priority_class = lambda name, **kwargs: defaults.append(kwargs["global_default"])

    def broken():
        raise ValueError("application not healthy")

    problem._application_check = broken
    problem._create_capacity_padding = lambda: pytest.fail("must not start pressure")
    with pytest.raises(ValueError, match="application not healthy"):
        problem.inject_fault()
    assert defaults == [False, False]


@pytest.mark.parametrize("status", [401, 403, 429])
def test_application_probe_preserves_api_errors(status):
    problem = _problem()
    problem._probe_application = lambda: (_ for _ in ()).throw(_api_exception(status))
    with pytest.raises(ApiException) as error:
        problem._wait_for_application()
    assert error.value.status == status


def test_application_requests_can_settle_after_a_rollout(monkeypatch):
    problem = _problem()
    problem._probe_application = Mock(side_effect=[_api_exception(503), None])
    monkeypatch.setattr("sregym.conductor.problems.priority_preemption_cascade.time.sleep", lambda _: None)
    problem._wait_for_application()
    assert problem._probe_application.call_count == 2


def test_application_request_failure_is_bounded(monkeypatch):
    problem = _problem()
    problem._probe_application = Mock(side_effect=ValueError("HTTP 500"))
    monkeypatch.setattr(
        "sregym.conductor.problems.priority_preemption_cascade.time.monotonic", Mock(side_effect=[0, 61])
    )
    with pytest.raises(ValueError, match="HTTP 500"):
        problem._wait_for_application()


@pytest.mark.parametrize(
    "status,payload,valid",
    [
        (200, {"type": "FeatureCollection", "features": [{"id": "40", "properties": {"name": "Hotel"}}]}, True),
        (200, "OK", False),
        (200, {"type": "FeatureCollection", "features": []}, False),
        (200, {"type": "FeatureCollection", "features": [None]}, False),
        (200, {"type": "FeatureCollection", "features": [{"id": "40"}]}, False),
        (302, {}, False),
        (500, {"error": "no connection available"}, False),
    ],
)
def test_real_api_client_checks_search_and_recommendations(
    monkeypatch, status, payload, valid, allow_kubernetes_test_server
):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(200 if self.path == "/other" else status)
            self.send_header("Content-Type", "application/json")
            if status == 302:
                self.send_header("Location", "/other")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    allow_kubernetes_test_server(server)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    configuration = Configuration(host=f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(Configuration, "get_default_copy", lambda: configuration)
    problem = _problem()
    problem.app = SimpleNamespace(frontend_service="frontend", frontend_port=5000)
    try:
        if valid:
            problem._probe_application()
            assert len(requests) == 2
            assert requests[1].endswith("/recommendations?lat=38.0235&lon=-122.095&require=dis")
        else:
            with pytest.raises((ValueError, ApiException)):
                problem._probe_application()
            assert len(requests) == 1
        assert requests[0].startswith("/api/v1/namespaces/hotel-reservation/services/http:frontend:5000/proxy/hotels?")
        assert "inDate=2030-01-10&outDate=2030-01-11" in requests[0]
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_recovery_checks_function_after_the_target_rollout():
    problem = _problem()
    order = []
    problem._make_platform_priority_safe = lambda: order.append("policy")
    problem._protect_target_deployment = lambda: order.append("target")
    problem._wait_for_deployment_ready = lambda *args: order.append("ready")
    problem._application_check = lambda: order.append("requests")
    problem.recover_fault()
    assert order == ["policy", "target", "ready", "requests"]


def test_preemption_evidence_requires_scheduler_event_and_replacement_priority():
    problem = _problem()
    target = _deployment("reservation", replicas=1, ready=0)
    pressure = _deployment("tenant-ingester", replicas=1, ready=1)
    problem._preemption_event_seen = lambda: True
    problem._replacement_target_has_platform_priority = lambda: True

    assert problem._preemption_evidence_ready(target, pressure) is True

    problem._preemption_event_seen = lambda: False
    assert problem._preemption_evidence_ready(target, pressure) is False


def test_pressure_pod_must_have_higher_priority_than_target():
    problem = _problem()
    target = _pod("reservation-0", priority=0)
    pressure = _pod(
        "tenant-ingester-0",
        priority=100000,
        priority_class=problem.PLATFORM_PRIORITY_CLASS,
    )

    problem._ensure_pressure_can_preempt_target(pressure, target)

    pressure.spec.priority = 0
    with pytest.raises(RuntimeError, match="is not higher"):
        problem._ensure_pressure_can_preempt_target(pressure, target)


def test_pin_target_to_node_preserves_existing_node_selector_terms():
    problem = _problem()
    problem.target_node = "worker-b"
    patched = []
    problem.apps_v1 = SimpleNamespace(
        read_namespaced_deployment=lambda name, namespace: _deployment(
            "reservation",
            node_selector={"topology.kubernetes.io/zone": "zone-a"},
        ),
        patch_namespaced_deployment=lambda name, namespace, body: patched.append(body),
    )
    problem._wait_for_deployment_ready = lambda name, namespace: None

    problem._pin_target_to_node()

    selector = patched[0]["spec"]["template"]["spec"]["nodeSelector"]
    assert selector == {
        "topology.kubernetes.io/zone": "zone-a",
        "kubernetes.io/hostname": "worker-b",
    }


def test_restore_app_template_state_restores_target_node_selector_and_resources():
    problem = _problem()
    problem._deployment_priority_classes = {"reservation": None}
    problem._target_original_node_selector = {"topology.kubernetes.io/zone": "zone-a"}
    problem._target_original_resources = {"requests": {"memory": "64Mi"}, "limits": {}}
    patched = []
    problem._app_deployments = lambda: [
        _deployment(
            "reservation",
            priority_class=problem.PRODUCTION_PRIORITY_CLASS,
            node_selector={"kubernetes.io/hostname": "worker-b"},
            memory="2Gi",
        )
    ]
    problem.apps_v1 = SimpleNamespace(patch_namespaced_deployment=lambda name, namespace, body: patched.append(body))

    problem._restore_app_template_state()

    pod_spec = patched[0]["spec"]["template"]["spec"]
    assert pod_spec["priorityClassName"] is None
    assert pod_spec["nodeSelector"] == {"topology.kubernetes.io/zone": "zone-a"}
    assert pod_spec["containers"][0]["resources"] == {"requests": {"memory": "64Mi"}}


def _injected_priority_classes(problem):
    """Every PriorityClass body injection creates, through the real helper."""
    created = []
    problem.scheduling_v1 = SimpleNamespace(
        list_priority_class=lambda: SimpleNamespace(items=[]),
        create_priority_class=created.append,
    )
    problem._create_or_replace_priority_class(problem.PLATFORM_PRIORITY_CLASS, value=100000, global_default=False)
    problem._create_or_replace_priority_class(problem.PRODUCTION_PRIORITY_CLASS, value=200000, global_default=False)
    problem._create_or_replace_priority_class(problem.PLATFORM_PRIORITY_CLASS, value=100000, global_default=True)
    return created


@pytest.mark.parametrize("faulty_service", ["reservation", "saleor-api"])
def test_no_injected_priority_class_names_the_workload_the_agent_must_protect(faulty_service):
    """PriorityClasses are cluster-scoped and the proxy does not hide them.

    `kubectl get priorityclass -o yaml` is an obvious early move here, and the
    production class's description used to read "Priority for protected
    <service> production workloads." That named the broken workload and the
    class to apply to it before any investigation: the whole mitigation, handed
    over in the fault's own metadata.
    """
    problem = _problem()
    problem.faulty_service = faulty_service

    bodies = _injected_priority_classes(problem)

    assert len(bodies) == 3
    for body in bodies:
        assert body.description, body.metadata.name
        visible = " ".join([body.description, *sorted(body.metadata.labels.values())]).lower()
        for secret in (faulty_service, problem.namespace):
            assert secret.lower() not in visible, (secret, body.metadata.name, body.description)
    # The higher class must not point at the lower one either: "valued above
    # platform-medium" is the repair stated as a recipe.
    production = [b for b in bodies if b.metadata.name == problem.PRODUCTION_PRIORITY_CLASS]
    assert production and problem.PLATFORM_PRIORITY_CLASS not in production[0].description


def test_the_priority_class_text_scan_reaches_the_created_body():
    """Control: the scan above fails when a description does name the workload."""
    problem = _problem()
    problem._priority_class_description = lambda name: f"Priority for protected {problem.faulty_service} workloads."

    bodies = _injected_priority_classes(problem)

    assert all(problem.faulty_service in body.description for body in bodies)


def test_cleanup_does_not_delete_unlabeled_preexisting_priority_class_without_snapshot():
    problem = _problem()
    deleted = []
    problem._priority_class_has_problem_label = lambda name: False
    problem._delete_priority_class = deleted.append

    problem._restore_or_delete_priority_class(problem.PLATFORM_PRIORITY_CLASS)

    assert deleted == []


def test_cleanup_deletes_priority_class_created_by_problem():
    problem = _problem()
    deleted = []
    problem._priority_class_snapshots = {problem.PLATFORM_PRIORITY_CLASS: None}
    problem._priority_class_has_problem_label = lambda name: False
    problem._delete_priority_class = deleted.append

    problem._restore_or_delete_priority_class(problem.PLATFORM_PRIORITY_CLASS)

    assert deleted == [problem.PLATFORM_PRIORITY_CLASS]


@pytest.mark.parametrize("label_value", ["platform-scheduling", "priority-policy-rollout"])
def test_cleanup_claims_priority_classes_labelled_by_any_release(label_value):
    """A cluster that ran this problem before the label was renamed still has
    classes carrying the old value. If cleanup stops recognising them, a
    leftover globalDefault class is never deleted -- which breaks the cluster
    for every workload on it and makes the next injection fail outright.
    """
    problem = _problem()
    problem.scheduling_v1 = SimpleNamespace(
        read_priority_class=lambda name: SimpleNamespace(
            metadata=SimpleNamespace(labels={problem.RESOURCE_LABEL_KEY: label_value})
        )
    )

    assert problem._priority_class_has_problem_label(problem.PLATFORM_PRIORITY_CLASS)


def test_cleanup_leaves_a_priority_class_this_problem_did_not_label():
    problem = _problem()
    problem.scheduling_v1 = SimpleNamespace(
        read_priority_class=lambda name: SimpleNamespace(
            metadata=SimpleNamespace(labels={problem.RESOURCE_LABEL_KEY: "someone-elses-platform"})
        )
    )

    assert not problem._priority_class_has_problem_label(problem.PLATFORM_PRIORITY_CLASS)


def test_cleanup_removes_priority_references_before_deleting_priority_classes():
    problem = _problem()
    order = []
    problem._restore_app_template_state = lambda: order.append("restore-templates")
    problem._clear_app_priority_references = lambda: order.append("clear-references")
    problem._wait_for_priority_references_removed = lambda: order.append("wait-references")
    problem._delete_pressure_namespace = lambda: order.append("delete-pressure")
    problem._restore_or_delete_priority_class = lambda name: order.append(f"priorityclass:{name}")

    problem._delete_support_resources()

    assert order[:3] == ["restore-templates", "clear-references", "wait-references"]
    assert order[-2:] == [
        f"priorityclass:{problem.PLATFORM_PRIORITY_CLASS}",
        f"priorityclass:{problem.PRODUCTION_PRIORITY_CLASS}",
    ]


def test_wait_for_preemption_error_includes_cluster_event_evidence_when_missing():
    problem = _problem()
    problem.kubectl = SimpleNamespace(exec_command=lambda command: "no preemption event")
    problem.apps_v1 = SimpleNamespace(
        read_namespaced_deployment=lambda name, namespace: _deployment(name, replicas=1, ready=1)
    )
    problem._preemption_evidence_ready = lambda target, pressure: False

    with pytest.raises(TimeoutError, match="scheduler preemption event"):
        problem._wait_for_preemption(timeout=0)


def test_delete_pressure_namespace_tolerates_missing_namespace():
    problem = _problem()

    class _Core:
        def delete_namespace(self, name):
            raise _api_exception(404)

    problem.core_v1 = _Core()

    assert problem._delete_pressure_namespace() is None


def test_patch_target_requests_preserves_existing_cpu_request():
    problem = _problem()
    problem.target_request_memory = "2Gi"
    deployment = _deployment("reservation", memory="512Mi")
    deployment.spec.template.spec.containers[0].resources.requests["cpu"] = "500m"
    patched = []
    ready = []
    problem.apps_v1 = SimpleNamespace(
        read_namespaced_deployment=lambda name, namespace: deployment,
        patch_namespaced_deployment=lambda name, namespace, body: patched.append(body),
    )
    problem._wait_for_deployment_ready = lambda name, namespace: ready.append((name, namespace))

    problem._patch_target_requests()

    container_patch = patched[0]["spec"]["template"]["spec"]["containers"][0]
    assert container_patch["resources"]["requests"] == {"cpu": "500m", "memory": "2Gi"}
    assert ready == [("reservation", "hotel-reservation")]


def test_patch_target_requests_falls_back_to_25m_when_cpu_unset():
    problem = _problem()
    problem.target_request_memory = "2Gi"
    deployment = _deployment("reservation", memory="512Mi")
    patched = []
    problem.apps_v1 = SimpleNamespace(
        read_namespaced_deployment=lambda name, namespace: deployment,
        patch_namespaced_deployment=lambda name, namespace, body: patched.append(body),
    )
    problem._wait_for_deployment_ready = lambda name, namespace: None

    problem._patch_target_requests()

    container_patch = patched[0]["spec"]["template"]["spec"]["containers"][0]
    assert container_patch["resources"]["requests"] == {"cpu": "25m", "memory": "2Gi"}


def _api_exception(status):
    from kubernetes.client.exceptions import ApiException

    error = ApiException(status=status)
    return error


class _FakeCluster:
    """The three k8s APIs the mitigation oracle reads, over one dict of state.

    The oracle is wired to the problem it grades, so the pair is only correct
    together: these tests drive the real oracle over the cluster states that
    this fault and its fixes actually leave behind.
    """

    def __init__(self, deployments, pods, priority_classes):
        self.deployments = deployments
        self.pods = pods
        self.priority_classes = priority_classes

    def read_namespaced_deployment(self, name, namespace):
        deployment = self.deployments.get((namespace, name))
        if deployment is None:
            raise _api_exception(404)
        return deployment

    def list_namespaced_deployment(self, namespace):
        return SimpleNamespace(items=[d for (ns, _), d in self.deployments.items() if ns == namespace])

    def list_namespaced_pod(self, namespace, label_selector=None):
        pods = self.pods.get(namespace, [])
        if label_selector:
            key, value = label_selector.split("=")
            pods = [pod for pod in pods if pod.metadata.labels.get(key) == value]
        return SimpleNamespace(items=pods)

    def read_namespaced_endpoints(self, name, namespace):
        return SimpleNamespace(subsets=[SimpleNamespace(addresses=[SimpleNamespace(ip="10.0.0.1")])])

    def read_priority_class(self, name):
        priority_class = self.priority_classes.get(name)
        if priority_class is None:
            raise _api_exception(404)
        return priority_class


def _priority_class(name, value, global_default=False):
    return SimpleNamespace(metadata=SimpleNamespace(name=name), value=value, global_default=global_default)


def _graded_cluster(
    *, target_priority_class, platform_is_default, target_pod_priority=0, target_ready=1, target_pod_phase="Running"
):
    problem = _problem()
    target = _deployment("reservation", priority_class=target_priority_class, ready=target_ready)
    cluster = _FakeCluster(
        deployments={
            ("hotel-reservation", "reservation"): target,
            ("hotel-reservation", "frontend"): _deployment("frontend"),
            ("analytics-batch", "tenant-ingester"): _deployment("tenant-ingester"),
        },
        pods={
            "hotel-reservation": [
                _pod(
                    "reservation-0",
                    phase=target_pod_phase,
                    priority=target_pod_priority,
                    labels={"app": "reservation"},
                ),
                _pod("frontend-0", labels={"app": "frontend"}),
            ]
        },
        priority_classes={
            "platform-medium": _priority_class("platform-medium", 100000, global_default=platform_is_default),
            "production-critical": _priority_class("production-critical", 200000),
        },
    )
    oracle = object.__new__(PriorityPreemptionMitigationOracle)
    oracle.problem = problem
    oracle.application_check = None
    oracle.apps_v1 = cluster
    oracle.core_v1 = cluster
    oracle.scheduling_v1 = cluster
    # These cases are about the verdict on a cluster that has stopped moving.
    # The settle loop is real time against a fake cluster that never changes;
    # _rollout_settle_seconds has its own test.
    oracle._wait_for_rollouts = lambda namespace: None
    return oracle


def test_the_agent_fix_of_raising_the_app_passes_without_clearing_the_default():
    """Six of six calibration trials restored the service exactly this way.

    They moved reservation onto production-critical and left platform-medium as
    the global default. The tenant and padding pods name platform-medium
    explicitly, so the default no longer decides anything about this app once
    its own pods outrank that class.
    """
    oracle = _graded_cluster(target_priority_class="production-critical", platform_is_default=True)

    assert oracle.evaluate() == {"success": True}


def test_the_reference_recovery_also_passes():
    """recover_fault clears the default as well, which stays acceptable."""
    oracle = _graded_cluster(target_priority_class="production-critical", platform_is_default=False)

    assert oracle.evaluate() == {"success": True}


def test_a_no_op_still_fails():
    """A healthy-looking cluster with the priority relationship untouched."""
    oracle = _graded_cluster(target_priority_class=None, platform_is_default=True)

    verdict = oracle.evaluate()

    assert verdict["success"] is False
    # The pods are still the priority-0 victims the fault made them.
    assert verdict["reason"] == "target_priority_not_above_platform"


def test_a_no_op_on_the_cluster_the_fault_actually_leaves_is_still_attributable():
    """The real unmitigated state, not a healthy-looking one.

    The fault leaves the target preempted: its replacement is Pending and the
    Deployment is short a replica. Readiness used to be checked first, so this
    graded as `deployment_replicas_unready` -- a true statement that describes
    the fault rather than anything the agent did, and one this oracle cannot
    attribute to the agent. A no-op has to be a scored failure or the problem
    cannot be validated, so the priority relationship is read first.
    """
    oracle = _graded_cluster(
        target_priority_class=None,
        platform_is_default=True,
        target_ready=0,
        target_pod_phase="Pending",
    )

    verdict = oracle.evaluate()

    assert verdict["success"] is False
    assert verdict["reason"] in PriorityPreemptionMitigationOracle.FAILURE_CLASSES
    assert PriorityPreemptionMitigationOracle.FAILURE_CLASSES[verdict["reason"]] is FailureClass.AGENT_ERROR


def test_a_protected_target_that_is_still_down_is_not_a_pass():
    """Reordering must not let an unhealthy app through on priority alone."""
    oracle = _graded_cluster(
        target_priority_class="production-critical",
        platform_is_default=True,
        target_ready=0,
        target_pod_phase="Pending",
    )

    verdict = oracle.evaluate()

    assert verdict["success"] is False
    assert verdict["reason"] == "deployment_replicas_unready"


def test_the_settle_window_is_the_problem_s_own_readiness_budget():
    """Sixty seconds is shorter than a replacement pod takes on either port, so
    a correct repair could be graded while it was still rolling out."""
    oracle = _graded_cluster(target_priority_class=None, platform_is_default=True)

    assert oracle._rollout_settle_seconds() == oracle.problem.DEPLOYMENT_READY_TIMEOUT_S
    assert oracle._rollout_settle_seconds() > 60


def _cleanup_problem(*, references_removed, snapshots=None, global_default=True):
    problem = _problem()
    problem._priority_class_snapshots = snapshots or {}
    problem._restore_app_template_state = Mock(side_effect=RuntimeError("app is unreachable"))
    problem._clear_app_priority_references = Mock(side_effect=RuntimeError("app is unreachable"))
    problem._delete_pressure_namespace = Mock()
    problem._restore_or_delete_priority_class = Mock()
    if references_removed:
        problem._wait_for_priority_references_removed = Mock()
    else:
        problem._wait_for_priority_references_removed = Mock(side_effect=RuntimeError("references remain"))
    replaced = []
    problem.scheduling_v1 = SimpleNamespace(
        read_priority_class=lambda name: SimpleNamespace(
            metadata=SimpleNamespace(name=name), global_default=global_default
        ),
        replace_priority_class=lambda name, body: replaced.append((name, body.global_default)),
    )
    return problem, replaced


def test_cleanup_clears_the_global_default_even_when_it_cannot_delete_the_classes():
    """PriorityClasses are cluster-scoped, so namespace teardown never reaches them.

    Deletion is gated on the app no longer referencing them, and both restore
    steps before that gate are suppressed. A cluster unwell enough to fail them
    used to keep platform-medium as globalDefault forever: every later pod in
    every namespace is stamped with that priority, and the next injection
    refuses to run while a global default it does not own exists.
    """
    problem, replaced = _cleanup_problem(references_removed=False)

    problem._delete_support_resources()

    problem._restore_or_delete_priority_class.assert_not_called()
    assert replaced == [(problem.PLATFORM_PRIORITY_CLASS, False)]


def test_cleanup_does_not_touch_a_global_default_that_predates_the_problem():
    """A cluster that already had this class as its default keeps it."""
    problem, replaced = _cleanup_problem(
        references_removed=False,
        snapshots={"platform-medium": {"global_default": True}},
    )

    problem._delete_support_resources()

    assert replaced == []


def test_cleanup_still_prefers_deleting_the_classes_when_it_can():
    problem, replaced = _cleanup_problem(references_removed=True)

    problem._delete_support_resources()

    assert problem._restore_or_delete_priority_class.call_count == 2
    assert replaced == []


def test_recovery_without_injection_does_not_point_the_app_at_a_missing_class():
    """recover_fault patches the app Deployment onto production-critical.

    That class only exists after injection, and a Deployment referencing a
    missing PriorityClass fails admission for every pod it creates -- recovery
    would itself be the outage.
    """
    problem = _problem()
    problem.fault_injected = False
    problem._make_platform_priority_safe = Mock()
    problem._protect_target_deployment = Mock()
    problem._wait_for_deployment_ready = Mock()

    problem.recover_fault()

    problem._make_platform_priority_safe.assert_not_called()
    problem._protect_target_deployment.assert_not_called()


def test_recovery_after_injection_still_protects_the_target():
    problem = _problem()
    problem.fault_injected = True
    problem._make_platform_priority_safe = Mock()
    problem._protect_target_deployment = Mock()
    problem._wait_for_deployment_ready = Mock()

    problem.recover_fault()

    problem._protect_target_deployment.assert_called_once_with()


def _tenant_objects():
    problem = _problem()
    problem.pressure_request_memory = "4Gi"
    created_namespaces, created_deployments = [], []
    problem.core_v1 = SimpleNamespace(create_namespace=created_namespaces.append)
    problem.apps_v1 = SimpleNamespace(
        create_namespaced_deployment=lambda namespace, body: created_deployments.append(body)
    )
    problem._wait_for_deployment_ready = Mock()
    problem._create_pressure_deployment()
    problem._create_padding_deployment(0, "2Gi")
    return problem, created_namespaces, created_deployments


def test_the_tenant_workload_says_it_is_not_the_agents_to_delete():
    """The oracle scores deleting this workload as agent error.

    Nothing the agent could read said so. The task instruction forbids touching
    the application's workloads, and this is a pod in a foreign namespace that
    looks like it does no work -- so deleting it is the obvious move, and it
    was graded as demolition. The constraint now rides on the objects it is
    about, the way a real tenancy platform would state it.
    """
    problem, namespaces, deployments = _tenant_objects()

    assert len(namespaces) == 1 and len(deployments) == 2
    for metadata in [ns.metadata.annotations for ns in namespaces] + [
        d["metadata"]["annotations"] for d in deployments
    ]:
        policy = metadata["tenancy.internal/policy"]
        assert "do not delete it" in policy
        assert "scale it down" in policy and "reduce its resource" in policy
        assert metadata["tenancy.internal/owner"]
    # ... and it still does not say what to do instead.
    for metadata in [d["metadata"]["annotations"] for d in deployments]:
        text = " ".join(metadata.values()).lower()
        assert "priorityclass" not in text and "priority" not in text
        assert problem.faulty_service not in text


def test_the_tenant_metadata_covers_every_reason_the_oracle_can_score_against_it():
    """Each prohibition in the policy text maps to a graded failure reason."""
    _, _, deployments = _tenant_objects()
    policy = deployments[0]["metadata"]["annotations"]["tenancy.internal/policy"].lower()

    scored = {
        "pressure_workload_deleted": "delete",
        "pressure_workload_scaled_to_zero": "scale it down",
        "memory_request_reduced": "reduce its resource requests",
    }
    for reason, phrase in scored.items():
        assert reason in PriorityPreemptionMitigationOracle.FAILURE_CLASSES
        assert phrase in policy, reason
