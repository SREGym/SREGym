import json
import shlex
import sys
import types
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from kubernetes.client.rest import ApiException

import sregym.conductor.problems.missing_stale_cache_fallback_astronomy_shop as problem_module
from sregym.conductor.oracles.missing_stale_cache_fallback_mitigation import ProbeUnavailable, UpstreamRecoveryError
from sregym.conductor.problems.missing_stale_cache_fallback_astronomy_shop import MissingStaleCacheFallbackAstronomyShop


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def problem():
    problem = MissingStaleCacheFallbackAstronomyShop.__new__(MissingStaleCacheFallbackAstronomyShop)
    problem.namespace = "astronomy-shop"
    problem.delay = "3s"
    problem.delay_seconds = 3.0
    problem.delay_active_min_s = 2.4
    problem.app = SimpleNamespace(frontend_service="frontend-proxy", frontend_port=8080)
    problem._delay_watch = None
    problem._client = None
    problem._client_image = None
    problem.kubectl = SimpleNamespace(exec_command=Mock(return_value=""), exec_command_checked=Mock(return_value=""))
    return problem


@pytest.mark.parametrize("delay", ["0s", "1.5s", "3", "3ms", "-3s"])
def test_delay_too_short_or_malformed_is_rejected(delay):
    with pytest.raises(ValueError):
        MissingStaleCacheFallbackAstronomyShop._parse_delay(delay)


@pytest.mark.parametrize("delay,seconds", [("2s", 2.0), ("3s", 3.0), ("5s", 5.0), ("2.5s", 2.5)])
def test_delay_is_parsed(delay, seconds):
    assert MissingStaleCacheFallbackAstronomyShop._parse_delay(delay) == seconds


@pytest.mark.parametrize("keep_alive", [True, False])
def test_delay_lives_in_the_app_namespace_and_selects_by_deployment_label(problem, keep_alive):
    problem._delay_targets = Mock(return_value={("p", "10.0.0.2"), ("r", "10.0.0.3")})
    problem.apply_delay(keep_alive=keep_alive)
    try:
        manifest = yaml.safe_load(problem.kubectl.exec_command_checked.call_args.kwargs["input_data"])
        assert manifest["kind"] == "NetworkChaos"
        assert manifest["metadata"]["namespace"] == "astronomy-shop"
        assert ("labels" in manifest["metadata"]) == keep_alive
        spec = manifest["spec"]
        assert "duration" not in spec and "schedule" not in spec
        assert spec["selector"]["labelSelectors"] == {"opentelemetry.io/name": "product-catalog"}
        assert spec["target"]["selector"]["labelSelectors"] == {"opentelemetry.io/name": "recommendation"}
        assert spec["delay"]["latency"] == "3s"
        if keep_alive:
            assert problem.incident_running()
            assert problem._delay_watch[1].is_alive()
        else:
            problem._delay_targets.assert_not_called()
            assert problem._delay_watch is None
    finally:
        problem._stop_delay_watch()
    assert problem._delay_watch is None


def test_endpoint_membership_requires_both_services_and_ignores_terminating_pods(problem):
    def pod(uid, label, ip, terminating=False):
        return {
            "metadata": {"uid": uid, "labels": {problem.SELECTOR_LABEL: label}, "deletionTimestamp": terminating},
            "status": {"podIP": ip},
        }

    pods = [
        pod("c", "product-catalog", "10.0.0.2"),
        pod("old", "recommendation", "10.0.0.3", True),
        pod("pending", "recommendation", None),
    ]
    checked = problem.kubectl.exec_command_checked
    checked.return_value = json.dumps({"items": pods})
    assert problem._delay_targets() == set()
    pods.append(pod("new", "recommendation", "10.0.0.3"))
    checked.return_value = json.dumps({"items": pods})
    assert problem._delay_targets() == {("c", "10.0.0.2"), ("new", "10.0.0.3")}
    args = shlex.split(checked.call_args.args[0])
    assert "--field-selector=status.phase=Running" in args
    assert "opentelemetry.io/name in (product-catalog,recommendation)" in args


def run_checks(problem, snapshots, initial, *, stopping=False):
    stop = Mock()
    stop.wait.side_effect = [False] * len(snapshots) + [True]
    stop.is_set.side_effect = [False, True] if stopping else None
    stop.is_set.return_value = False
    problem._delay_targets = Mock(side_effect=snapshots)
    problem._track_delay(stop, "rule", initial)


@pytest.mark.parametrize("changed", ["recommendation", "catalog"])
def test_refresh_is_only_needed_for_new_endpoints(problem, changed):
    target, other = (("rec", "10.0.0.3"), ("cat", "10.0.0.2"))
    if changed == "catalog":
        target, other = other, target
    initial = {target, other}
    after = {("replacement", target[1]), other}
    problem._incident_rule_present = Mock(return_value=True)
    snapshots = [initial, set(), initial, initial | after, after, after]
    run_checks(problem, snapshots, initial)
    delete, apply = problem.kubectl.exec_command_checked.call_args_list
    assert "delete networkchaos.chaos-mesh.org catalog-latency" in delete.args[0]
    assert "--wait=true" in delete.args[0]
    assert apply.kwargs["input_data"] == "rule"


def test_missing_rule_is_replaced_even_without_rollout(problem):
    same = {("a", "10.0.0.1")}
    problem._incident_rule_present = Mock(side_effect=[True, False, True])
    problem._install_delay = Mock()
    run_checks(problem, [same, same, same], same)
    problem._install_delay.assert_called_once_with("rule")


def test_retry_after_apply_error_even_if_pod_change_was_reversed(problem):
    same = {("a", "10.0.0.1")}
    problem._install_delay = Mock(side_effect=[RuntimeError("API timeout"), None])
    problem._incident_rule_present = Mock(return_value=True)
    run_checks(problem, [{("b", "10.0.0.2")}, same, same], same)
    assert problem._install_delay.call_count == 2


def test_cleanup_during_refresh_cannot_resurrect_rule(problem):
    problem._install_delay = Mock()
    run_checks(problem, [{("a", "10.0.0.1")}], set(), stopping=True)
    assert "delete networkchaos" in problem.kubectl.exec_command_checked.call_args.args[0]
    problem._install_delay.assert_not_called()


def test_refresh_errors_do_not_silently_drop_the_incident(problem):
    run_checks(problem, [RuntimeError("timeout")] * 4, set())
    assert problem._delay_targets.call_count == 3
    watcher = Mock()
    watcher.is_alive.return_value = False
    problem._delay_watch = Mock(), watcher
    with pytest.raises(RuntimeError, match="refresh failed"):
        problem.incident_running()
    problem._delete_chaos()
    assert problem._delay_watch is None


def test_cleanup_waits_for_refresh_before_touching_cluster(problem):
    stop, watcher = Mock(), Mock()
    watcher.is_alive.return_value = True
    problem._delay_watch = stop, watcher
    with pytest.raises(RuntimeError, match="did not stop"):
        problem._delete_chaos()
    stop.set.assert_called_once()
    watcher.join.assert_called_once()
    problem.kubectl.exec_command_checked.assert_not_called()
    watcher.is_alive.return_value = False
    problem._delete_chaos()
    assert problem._delay_watch is None


def test_grading_stops_the_incident_watch_first(problem):
    problem._delay_targets = Mock(return_value=set())
    problem.apply_delay(keep_alive=True)
    stop, watch = problem._delay_watch
    try:
        problem.apply_delay(keep_alive=False, latency="60s")
        assert stop.is_set() and not watch.is_alive()
        assert problem._delay_watch is None
        rule = yaml.safe_load(problem.kubectl.exec_command_checked.call_args.kwargs["input_data"])
        assert rule["spec"]["delay"]["latency"] == "60s"
        assert "labels" not in rule["metadata"]
    finally:
        problem._stop_delay_watch()


@pytest.mark.parametrize("name,exists", [("catalog-latency", True), ("catalog-latency-other", False)])
def test_incident_lookup_is_exact_and_limited_to_the_marked_rule(problem, name, exists):
    checked = problem.kubectl.exec_command_checked
    checked.side_effect = [CRDS, f"networkchaos.chaos-mesh.org/{name}"]
    assert problem.incident_running() is exists
    assert "-l sregym.io/incident=catalog-latency" in checked.call_args.args[0]


def test_delay_length_can_be_overridden(problem):
    problem.apply_delay(keep_alive=False, latency="60s")
    manifest = yaml.safe_load(problem.kubectl.exec_command_checked.call_args.kwargs["input_data"])
    assert manifest["spec"]["delay"]["latency"] == "60s"


CRDS = "crd/schedules.chaos-mesh.org\ncrd/networkchaos.chaos-mesh.org\n"


def test_chaos_delete_is_checked_bounded_and_uses_full_resource_names(problem):
    problem.kubectl.exec_command_checked = Mock(
        side_effect=[CRDS, "networkchaos.chaos-mesh.org/catalog-latency", "", ""]
    )
    problem._delete_chaos()
    delete = problem.kubectl.exec_command_checked.call_args_list[2].args[0]
    assert "networkchaos.chaos-mesh.org/catalog-latency -n astronomy-shop" in delete
    assert "--wait=false" in delete and "--cascade=background" in delete
    assert problem.kubectl.exec_command_checked.call_args_list[2].kwargs["timeout"] == 30
    problem.kubectl.exec_command.assert_not_called()


def test_chaos_delete_skips_a_cluster_without_chaos_mesh(problem):
    problem._delete_chaos()
    assert problem.kubectl.exec_command_checked.call_count == 1


def test_chaos_delete_failure_is_reported(problem):
    problem.kubectl.exec_command_checked = Mock(side_effect=[CRDS, RuntimeError("Error from server (Forbidden)")])
    with pytest.raises(RuntimeError, match="Forbidden"):
        problem._delete_chaos()


def test_chaos_that_outlives_the_delete_is_reported(problem, monkeypatch):
    monkeypatch.setattr(problem_module, "time", Clock())
    left = "networkchaos.chaos-mesh.org/catalog-latency-x7k2p\n"
    problem.kubectl.exec_command_checked = Mock(side_effect=lambda command, **kw: CRDS if "crd" in command else left)
    with pytest.raises(RuntimeError, match="still present"):
        problem._delete_chaos()


def test_chaos_stuck_on_its_finalizer_is_not_discarded(problem, monkeypatch):
    monkeypatch.setattr(problem_module, "time", Clock())
    stuck = "networkchaos.chaos-mesh.org/catalog-latency\n"

    def run(command, **kwargs):
        if "get crd" in command:
            return CRDS
        if command.startswith("kubectl delete") and "--wait=true" in command:
            raise RuntimeError("error: timed out waiting for the condition on networkchaos/catalog-latency")
        if command.startswith("kubectl get"):
            return stuck
        if command.startswith("kubectl patch"):
            pytest.fail("Cleanup must not remove finalizers to make the resources disappear")
        return ""

    problem.kubectl.exec_command_checked = Mock(side_effect=run)
    with pytest.raises(RuntimeError, match="still present after 60s"):
        problem._delete_chaos()
    assert not any("patch" in c.args[0] for c in problem.kubectl.exec_command_checked.call_args_list)


@pytest.mark.parametrize("parent_present", [True, False])
def test_cleanup_deletes_all_generated_children_even_when_parent_is_gone(problem, monkeypatch, parent_present):
    monkeypatch.setattr(problem_module, "time", Clock())
    children = [f"networkchaos.chaos-mesh.org/catalog-latency-{i}" for i in range(9)]
    schedule = "schedule.chaos-mesh.org/catalog-latency"
    resources = ([schedule] if parent_present else []) + children
    # A final Schedule reconciliation can create another child while deletion is starting.
    late = "networkchaos.chaos-mesh.org/catalog-latency-late"
    lists = iter(["\n".join(resources), late, ""])

    def run(command, **kwargs):
        if "get crd" in command:
            return CRDS
        if command.startswith("kubectl get"):
            return next(lists)
        return ""

    problem.kubectl.exec_command_checked = Mock(side_effect=run)
    problem._delete_chaos()
    commands = [call.args[0] for call in problem.kubectl.exec_command_checked.call_args_list]
    deletes = [c for c in commands if c.startswith("kubectl delete")]
    assert all(child in deletes[0] for child in children)
    assert late in deletes[1]
    if parent_present:
        pause = next(c for c in commands if c.startswith("kubectl annotate"))
        assert "pause=true --overwrite" in pause
        assert commands.index(pause) < commands.index(deletes[0])
    assert not any("finalizers" in command for command in commands)


def test_cleanup_only_selects_the_base_name_and_generated_children(problem):
    problem.kubectl.exec_command_checked.return_value = (
        "networkchaos.chaos-mesh.org/catalog-latency-x\n"
        "schedule.chaos-mesh.org/catalog-latency\n"
        "networkchaos.chaos-mesh.org/catalog-latencyother\n"
        "networkchaos.chaos-mesh.org/other-catalog-latency\n"
    )
    assert problem._chaos_objects() == [
        "networkchaos.chaos-mesh.org/catalog-latency-x",
        "schedule.chaos-mesh.org/catalog-latency",
    ]


def test_remove_delay_requires_cleanup_and_a_fast_upstream(problem):
    problem._delete_chaos = Mock()
    problem.wait_for_delay = Mock(return_value=False)
    with pytest.raises(UpstreamRecoveryError):
        problem.remove_delay()
    problem._delete_chaos.assert_called_once()
    problem.wait_for_delay.assert_called_once_with(active=False)


def test_remove_delay_does_not_probe_after_cleanup_error(problem):
    problem._delete_chaos = Mock(side_effect=RuntimeError("children remain"))
    problem.wait_for_delay = Mock()
    with pytest.raises(RuntimeError, match="children remain"):
        problem.remove_delay()
    problem.wait_for_delay.assert_not_called()


def test_failed_chaos_cleanup_fails_recovery(problem):
    problem._delete_chaos = Mock(side_effect=RuntimeError("Error from server (Forbidden)"))
    with pytest.raises(RuntimeError, match="Forbidden"):
        problem.recover_fault()


def test_reference_fix_that_cannot_be_applied_does_not_fail_teardown(problem):
    # The agent may have scaled recommendation to 0 or deleted it. Raising here would abort the whole run.
    problem._delete_chaos = Mock()
    problem._namespace_exists = Mock(return_value=True)
    problem._fixed_source = "fixed"
    problem._overlay = Mock(side_effect=RuntimeError('deployments.apps "recommendation" not found'))
    problem.release_client = Mock()
    assert problem.recover_fault() is False
    problem.release_client.assert_called_once()


def test_incident_state_read_is_checked(problem):
    problem.kubectl.exec_command_checked = Mock(side_effect=[CRDS, RuntimeError("Error from server (Forbidden)")])
    with pytest.raises(RuntimeError, match="Forbidden"):
        problem.incident_running()


DEADLINE = {
    "ok": False,
    "ms": 1003.0,
    "code": "UNKNOWN",
    "error": "Exception calling application: StatusCode.DEADLINE_EXCEEDED",
}


@pytest.mark.parametrize(
    "results,confirmed",
    [
        ([DEADLINE] * 3, True),
        ([], False),
        ([{"ok": False, "ms": 0.0, "code": "EXEC_FAILED", "error": "Forbidden"}], False),
        ([DEADLINE, {"ok": False, "ms": 0.0, "code": "NO_OUTPUT", "error": ""}], False),
        ([DEADLINE, {"ok": True, "ms": 5.0, "ids": ["66VCHSJNUP"]}], False),
        ([{"ok": False, "ms": 3.0, "code": "UNAVAILABLE", "error": "Connection refused"}], False),
    ],
)
def test_injection_needs_answers_that_show_the_upstream_deadline(results, confirmed):
    assert MissingStaleCacheFallbackAstronomyShop._incident_confirmed(results) is confirmed


def test_probes_call_the_service_from_the_client_pod(problem):
    problem._exec_in_client = Mock(return_value='{"ok": true, "ms": 4.0, "ids": []}\n')
    problem._exec_in_rollout = Mock()
    problem.probe_recommendations(1, 0, 5.0)
    assert problem._exec_in_client.call_args.args[1][-1] == "recommendation:8080"
    problem._exec_in_rollout.assert_not_called()


def test_pod_probes_call_that_pod_directly(problem):
    problem._exec_in_rollout = Mock(return_value='{"ok": true, "ms": 4.0, "ids": []}\n')
    problem.probe_recommendations(1, 0, 5.0, pod="recommendation-abc")
    assert problem._exec_in_rollout.call_args.args[1][-1] == "localhost:8080"
    assert problem._exec_in_rollout.call_args.kwargs["pod"] == "recommendation-abc"


def test_rollout_exec_ignores_the_containers_python_environment(problem):
    problem._recommendation_pod = Mock(return_value="recommendation-abc")
    problem._exec_in_rollout("print(1)", ["product-catalog:8080", "14"], timeout=30)
    command = problem.kubectl.exec_command_checked.call_args.args[0]
    assert "/venv/bin/python -I -" in command


def test_client_pod_runs_the_recorded_image_without_app_labels(problem):
    problem._client_image = "ghcr.io/open-telemetry/demo:2.2.0-recommendation"
    problem._rollout_pod_objects = Mock(return_value=[SimpleNamespace(spec=SimpleNamespace(node_name="kind-worker"))])
    name = problem._client_pod()
    manifest = json.loads(problem.kubectl.exec_command_checked.call_args_list[0].kwargs["input_data"])
    assert manifest["metadata"]["name"] == name and "labels" not in manifest["metadata"]
    assert manifest["spec"]["containers"][0]["image"] == "ghcr.io/open-telemetry/demo:2.2.0-recommendation"
    assert manifest["spec"]["nodeName"] == "kind-worker"
    assert problem._client_pod() == name  # started once
    problem.release_client()
    assert f"delete pod {name}" in problem.kubectl.exec_command_checked.call_args.args[0]
    assert problem._client is None


def _run_probe_script(monkeypatch, exclude):
    """Run _PROBE_SCRIPT against fake grpc modules and return the product_ids it sent."""
    sent = []

    class Stub:
        def __init__(self, channel):
            pass

        def ListRecommendations(self, request, timeout):
            sent.append(request["product_ids"])
            return SimpleNamespace(product_ids=[])

    fake_grpc = types.ModuleType("grpc")
    fake_grpc.insecure_channel = lambda address: SimpleNamespace(close=lambda: None)
    fake_grpc.RpcError = Exception
    fake_pb2 = types.ModuleType("demo_pb2")
    fake_pb2.ListRecommendationsRequest = lambda product_ids: {"product_ids": product_ids}
    fake_pb2_grpc = types.ModuleType("demo_pb2_grpc")
    fake_pb2_grpc.RecommendationServiceStub = Stub
    for name, module in (("grpc", fake_grpc), ("demo_pb2", fake_pb2), ("demo_pb2_grpc", fake_pb2_grpc)):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(sys, "argv", ["-", "1", "0", "5", exclude, "recommendation:8080"])
    monkeypatch.setattr(sys, "path", list(sys.path))
    exec(compile(problem_module._PROBE_SCRIPT, "probe", "exec"), {"__name__": "__main__"})
    return sent[0]


def test_exclusions_read_the_same_whichever_way_the_service_parses_them(monkeypatch, capsys):
    product_ids = _run_probe_script(monkeypatch, "AAA,BBB,CCC")
    capsys.readouterr()
    stock = "".join(product_ids).split(",")
    as_list = {i for i in product_ids}
    split_each = {part for item in product_ids for part in item.split(",")}
    assert stock == ["AAA", "BBB", "CCC"]
    assert {"AAA", "BBB", "CCC"} <= as_list
    assert {"AAA", "BBB", "CCC"} <= split_each


def _meta(name, uid, owner=None, revision=None, created=0, deleting=False):
    return SimpleNamespace(
        name=name,
        uid=uid,
        owner_references=[SimpleNamespace(uid=owner)] if owner else None,
        annotations={"deployment.kubernetes.io/revision": revision} if revision else None,
        creation_timestamp=created,
        deletion_timestamp=1 if deleting else None,
    )


def test_probe_pod_belongs_to_the_current_rollout(problem):
    deployment = SimpleNamespace(
        metadata=_meta("recommendation", "dep", revision="3"),
        spec=SimpleNamespace(selector=SimpleNamespace(match_labels={"opentelemetry.io/name": "recommendation"})),
    )
    replica_sets = [
        _meta("rs-new", "rs3", owner="dep", revision="3"),
        _meta("rs-old", "rs2", owner="dep", revision="2"),
    ]
    pods = [
        _meta("current-older", "p0", owner="rs3", created=0),
        _meta("current", "p1", owner="rs3", created=1),
        _meta("old-rollout", "p2", owner="rs2", created=2),
        _meta("stray", "p3", created=3),
        _meta("terminating", "p4", owner="rs3", created=4, deleting=True),
    ]
    problem.kubectl.apps_v1_api = SimpleNamespace(
        read_namespaced_deployment=Mock(return_value=deployment),
        list_namespaced_replica_set=Mock(
            return_value=SimpleNamespace(items=[SimpleNamespace(metadata=m) for m in replica_sets])
        ),
    )
    problem.kubectl.core_v1_api = SimpleNamespace(
        list_namespaced_pod=Mock(
            return_value=SimpleNamespace(
                items=[
                    SimpleNamespace(
                        metadata=m, status=SimpleNamespace(phase="Running", container_statuses=[]), spec=None
                    )
                    for m in pods
                ]
            )
        )
    )
    assert problem._recommendation_pod() == "current"
    assert problem.rollout_pods() == ["current-older", "current"]


def test_routing_specs_report_services_and_name_resolution(problem):
    from kubernetes.client import V1HostAlias

    def read(name, namespace):
        if name == "product-catalog":
            raise ApiException(status=404, reason="Not Found")
        port = SimpleNamespace(port=8080, target_port=8080, protocol="TCP")
        spec = SimpleNamespace(selector={"opentelemetry.io/name": name}, ports=[port], session_affinity="None")
        return SimpleNamespace(spec=spec)

    pod_spec = SimpleNamespace(
        host_aliases=[V1HostAlias(ip="10.96.34.212", hostnames=["product-catalog"])],
        dns_policy="ClusterFirst",
        dns_config=None,
    )
    deployment = SimpleNamespace(spec=SimpleNamespace(template=SimpleNamespace(spec=pod_spec)))
    problem.kubectl.core_v1_api = SimpleNamespace(read_namespaced_service=read)
    problem.kubectl.apps_v1_api = SimpleNamespace(read_namespaced_deployment=Mock(return_value=deployment))
    assert problem.routing_specs() == {
        "recommendation": {
            "selector": {"opentelemetry.io/name": "recommendation"},
            "ports": [(8080, "8080", "TCP")],
            "session_affinity": "None",
        },
        "product-catalog": None,
        "recommendation-dns": {
            "host_aliases": [{"ip": "10.96.34.212", "hostnames": ["product-catalog"]}],
            "dns_policy": "ClusterFirst",
            "dns_config": None,
        },
    }


def _pod(ip, phase="Running", deleting=False):
    return SimpleNamespace(
        metadata=SimpleNamespace(deletion_timestamp=1 if deleting else None),
        status=SimpleNamespace(phase=phase, pod_ip=ip),
    )


def test_upstream_is_timed_at_a_product_catalog_pod_ip(problem):
    pods = [_pod("10.244.1.7"), _pod("10.244.2.9", deleting=True), _pod(None, phase="Pending")]
    problem.kubectl.core_v1_api = SimpleNamespace(list_namespaced_pod=Mock(return_value=SimpleNamespace(items=pods)))
    assert problem.upstream_addrs() == ["10.244.1.7:8080"]
    assert "opentelemetry.io/name=product-catalog" in str(problem.kubectl.core_v1_api.list_namespaced_pod.call_args)

    problem._exec_in_rollout = Mock(return_value='{"addr": "10.244.1.7:8080", "s": 3.01, "code": "OK"}\n')
    assert problem.measure_upstream()["s"] == 3.01
    assert problem._exec_in_rollout.call_args.args[1][0] == "10.244.1.7:8080"


def test_upstream_without_a_running_pod_cannot_be_timed(problem):
    problem.upstream_addrs = Mock(return_value=[])
    assert problem.measure_upstream() is None


@pytest.mark.parametrize("service,port", [("frontend-proxy", 8080), ("shop-gateway", 9090)])
def test_frontend_probes_use_the_application_entry_point(problem, service, port):
    problem.app.frontend_service = service
    problem.app.frontend_port = port
    problem._exec_in_client = Mock(return_value='{"ok": true, "ms": 40.0, "ids": ["1YMWWN1N4O"]}\n')
    assert problem.probe_frontend(1, 0, 7.0, "0PUK6V6EV0") == [{"ok": True, "ms": 40.0, "ids": ["1YMWWN1N4O"]}]
    script, args = problem._exec_in_client.call_args.args[:2]
    assert args[-2:] == ["0PUK6V6EV0", f"{service}:{port}"]
    assert "/api/recommendations?productIds=" in script


def test_frontend_probe_that_cannot_run_is_reported(problem):
    problem._exec_in_client = Mock(side_effect=RuntimeError("pods is forbidden"))
    assert problem.probe_frontend(1, 0, 7.0, "0PUK6V6EV0")[0]["code"] == "EXEC_FAILED"


@pytest.mark.parametrize(
    "measured,expected",
    [
        (None, None),
        ({"addr": "a", "s": 3.01, "code": "OK"}, True),
        ({"addr": "a", "s": 9.0, "code": "DEADLINE_EXCEEDED"}, True),
        ({"addr": "a", "s": 0.02, "code": "OK"}, False),
        ({"addr": "a", "s": 0.01, "code": "UNAVAILABLE"}, None),
    ],
)
def test_delay_active_is_unknown_unless_measured(problem, measured, expected):
    problem.measure_upstream = Mock(return_value=measured)
    assert problem.delay_active() is expected


def test_wait_for_delay_needs_an_explicit_answer(problem, monkeypatch):
    monkeypatch.setattr(problem_module, "time", Clock())
    problem.rollout_pods = Mock(return_value=["recommendation-1"])
    problem.delay_active = Mock(return_value=None)
    assert problem.wait_for_delay(active=False) is False


@pytest.mark.parametrize(
    ("per_pod", "expected"),
    [
        ([True, True], True),
        ([False, False], False),
        ([True, False], None),
        ([True, None], None),
        ([], None),
    ],
)
def test_the_delay_state_is_the_whole_rollouts(problem, per_pod, expected):
    """A pod that joined after the NetworkChaos was created is not held by it.

    The Schedule re-applies the delay only every 30 s, so one measurement from the
    newest pod could report a live delay while another pod still answered in full.
    """
    pods = [f"recommendation-{i}" for i in range(len(per_pod))]
    problem.rollout_pods = Mock(return_value=pods)
    problem.delay_active = Mock(side_effect=lambda pod: per_pod[pods.index(pod)])

    assert problem.delay_active_on_rollout() is expected


def test_a_rollout_that_cannot_be_listed_is_not_a_delay_verdict(problem):
    problem.rollout_pods = Mock(side_effect=RuntimeError("pods is forbidden"))
    assert problem.delay_active_on_rollout() is None


def test_wait_for_delay_measures_every_pod_of_the_rollout(problem, monkeypatch):
    monkeypatch.setattr(problem_module, "time", Clock())
    problem.rollout_pods = Mock(return_value=["recommendation-1", "recommendation-2"])
    problem.delay_active = Mock(return_value=True)

    assert problem.wait_for_delay(active=True) is True
    assert sorted(call.kwargs["pod"] for call in problem.delay_active.call_args_list) == [
        "recommendation-1",
        "recommendation-2",
    ]


def test_wait_until_answering_waits_while_nothing_is_behind_the_service(problem, monkeypatch):
    monkeypatch.setattr(problem_module, "time", Clock())
    refused = {
        "ok": False,
        "ms": 1.0,
        "code": "UNAVAILABLE",
        "error": "failed to connect to all addresses; last error: UNKNOWN: ipv4:10.96.1.2:8080: Connection refused",
    }
    problem.probe_recommendations = Mock(side_effect=[[refused], [refused], [{"ok": True, "ms": 5.0, "ids": []}]])
    problem.wait_until_answering()
    assert problem.probe_recommendations.call_count == 3


def test_probes_that_never_run_are_reported_as_unavailable(problem, monkeypatch):
    monkeypatch.setattr(problem_module, "time", Clock())
    problem.probe_recommendations = Mock(return_value=[{"ok": False, "ms": 0.0, "code": "EXEC_FAILED", "error": "x"}])
    with pytest.raises(ProbeUnavailable):
        problem.wait_until_answering()


def _deployment(*, generation=1, observed=1, replicas=1, ready=1, updated=1, available=1):
    return SimpleNamespace(
        metadata=SimpleNamespace(generation=generation),
        spec=SimpleNamespace(replicas=replicas),
        status=SimpleNamespace(
            observed_generation=observed,
            replicas=replicas,
            ready_replicas=ready,
            updated_replicas=updated,
            available_replicas=available,
        ),
    )


def test_wait_for_rollout_returns_once_the_overlay_rollout_has_settled(problem, monkeypatch):
    monkeypatch.setattr(problem_module, "time", Clock())
    problem.kubectl.apps_v1_api = SimpleNamespace(
        read_namespaced_deployment=Mock(side_effect=[_deployment(observed=0), _deployment(), _deployment()])
    )
    problem.rollout_pods = Mock(side_effect=[[], ["recommendation-2"]])

    problem.wait_for_rollout()

    # Once for the stale generation, once more while no pod of the new revision is running yet.
    assert problem.kubectl.apps_v1_api.read_namespaced_deployment.call_count == 3


def test_wait_for_rollout_does_not_settle_while_a_replaced_pod_is_still_running(problem, monkeypatch):
    """Two running pods for one replica means the old revision is still answering."""
    monkeypatch.setattr(problem_module, "time", Clock())
    problem.kubectl.apps_v1_api = SimpleNamespace(read_namespaced_deployment=Mock(return_value=_deployment()))
    problem.rollout_pods = Mock(return_value=["recommendation-1", "recommendation-2"])

    with pytest.raises(RuntimeError, match="did not settle"):
        problem.wait_for_rollout(timeout_s=10)


def test_injection_settles_the_overlay_rollout_before_applying_the_delay(problem, monkeypatch):
    """Both shapes of injection failure seen in calibration start in this window."""
    monkeypatch.setattr(problem_module, "time", Clock())
    steps = []
    problem._deployment_image = Mock(return_value="recommendation:1.0")
    problem._buggy_source = "CATALOG_TIMEOUT_SECONDS = 1.0"
    problem.BUGGY_MARKER = "CATALOG_TIMEOUT_SECONDS"
    problem._overlay = lambda source: steps.append("overlay")
    problem.wait_for_rollout = lambda *a, **k: steps.append("settle")
    problem._overlay_live = Mock(return_value=True)
    problem.wait_until_answering = Mock()
    problem._warm_cache = Mock()
    problem._ensure_chaos_mesh = Mock()
    problem.apply_delay = lambda **kwargs: steps.append("delay")
    problem.wait_for_delay = Mock(return_value=True)
    problem.probe_recommendations = Mock(return_value=[{"ok": False, "ms": 1000.0, "code": "DEADLINE_EXCEEDED"}])
    problem._incident_confirmed = Mock(return_value=True)
    problem.release_client = Mock()

    assert MissingStaleCacheFallbackAstronomyShop.inject_fault(problem) is True
    assert steps == ["overlay", "settle", "delay"]


def test_the_source_the_agent_reads_states_both_ends_of_the_freshness_policy():
    """The grading boundary is only fair if the cluster says where it is."""
    source = (problem_module._ASSETS / "missing_stale_cache_fallback_recommendation.py").read_text()
    policy = source.split("catalog_ids = []")[0].splitlines()[-3:]
    policy = " ".join(line.lstrip("# ") for line in policy)
    assert "2 minutes old are acceptable" in policy
    assert "Older than that is not" in policy
    assert "fail" in policy


def test_the_reference_fix_does_not_report_its_cache_as_disabled():
    fixed = (problem_module._ASSETS / "missing_stale_cache_fallback_recommendation_fixed.py").read_text()
    assert 'span.set_attribute("app.recommendation.cache_enabled", True)' in fixed
    assert 'span.set_attribute("app.recommendation.cache_enabled", False)' not in fixed


def test_the_root_cause_rubric_describes_the_cause_not_the_repair():
    assert "recommendation_server.py" not in problem_module.ROOT_CAUSE
    assert "no graceful" in problem_module.ROOT_CAUSE


@pytest.mark.parametrize("count", [25, 137])
def test_delayed_recovery_drains_large_backlogs_without_repeated_deletes(problem, monkeypatch, count):
    clock = Clock()
    monkeypatch.setattr(problem_module, "time", clock)
    children = [f"networkchaos.chaos-mesh.org/catalog-latency-{i}" for i in range(count)]
    late = "networkchaos.chaos-mesh.org/catalog-latency-late"
    deleted = []

    def run(command, **kwargs):
        if "get crd" in command:
            return CRDS
        if command.startswith("kubectl get"):
            if clock.now >= 120:
                return ""
            return "\n".join(children + ([late] if clock.now >= 64 else []))
        assert command.startswith("kubectl delete ")
        names = command.split(" -n ")[0].split()[2:]
        assert 1 <= len(names) <= 16
        deleted.extend(names)
        return ""

    problem.kubectl.exec_command_checked.side_effect = run
    problem._delete_chaos()
    assert deleted == [*children, late]
    assert clock.now == 120


def test_cleanup_observes_recovery_at_the_deadline(problem, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(problem_module, "time", clock)

    def run(command, **kwargs):
        if "get crd" in command:
            return CRDS
        if command.startswith("kubectl get") and clock.now < 60:
            return "networkchaos.chaos-mesh.org/catalog-latency"
        return ""

    problem.kubectl.exec_command_checked.side_effect = run
    problem._delete_chaos()
    assert clock.now == 60
