import io
import json
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from kubernetes.client.exceptions import ApiException

from sregym.generators.workload import locust
from sregym.generators.workload.locust import LocustWorkloadManager
from sregym.service import kubectl


def run_collection(monkeypatch, capsys, responses, rounds=1):
    template = Path(__file__).resolve().parents[2] / "sregym/generators/workload/locust-fetcher-template.yaml"
    container = yaml.safe_load(template.read_text())["spec"]["containers"][0]
    assert container["command"] == ["python", "-u", "-c"]
    source = container["args"][0]
    assert "apt-get" not in source and "curl" not in source
    monkeypatch.setenv("LOCUST_URL", "http://load-generator:8089")
    monkeypatch.setenv("INTERVAL_SECONDS", "10")
    requests = []

    def request(url, timeout):
        requests.append((url, timeout))
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return io.BytesIO(response)

    def end_round(seconds):
        nonlocal rounds
        assert seconds == 10
        rounds -= 1
        if rounds == 0:
            raise KeyboardInterrupt

    monkeypatch.setattr("urllib.request.urlopen", request)
    monkeypatch.setattr("time.sleep", end_round)
    with pytest.raises(KeyboardInterrupt):
        exec(compile(source, str(template), "exec"), {})
    return requests, capsys.readouterr()


def test_collector_keeps_existing_record_format_and_reset(monkeypatch, capsys):
    stats = {"stats": [{"safe_name": "Aggregated", "num_requests": 20}], "errors": []}
    requests, output = run_collection(monkeypatch, capsys, [json.dumps(stats).encode(), b"OK"])
    assert requests == [("http://load-generator:8089/stats/requests", 5), ("http://load-generator:8089/stats/reset", 5)]
    lines = output.out.splitlines()
    assert len(lines) == 2 and not output.err
    parsed = LocustWorkloadManager.__new__(LocustWorkloadManager)._parse_log(
        [{"content": line, "time": "2026-09-05T19:00:00.123456Z"} for line in lines]
    )
    assert parsed.number == 20 and parsed.ok


@pytest.mark.parametrize("responses", [[TimeoutError("timeout")], [b"not json"], [b"{}", TimeoutError("reset failed")]])
def test_collection_errors_do_not_emit_a_successful_sample(monkeypatch, capsys, responses):
    _, output = run_collection(monkeypatch, capsys, responses)
    assert output.out == "Running Locust on round #0\n"
    assert "Locust collection failed:" in output.err


def test_failed_round_preserves_adjacent_successful_samples(monkeypatch, capsys):
    # Kubernetes merges stdout and stderr in the pod log stream.
    monkeypatch.setattr(sys, "stderr", sys.stdout)
    stats = json.dumps({"stats": [{"safe_name": "Aggregated", "num_requests": 20}], "errors": []}).encode()
    _, output = run_collection(
        monkeypatch, capsys, [stats, b"OK", TimeoutError("timeout"), stats, b"OK", TimeoutError("timeout")], rounds=4
    )
    logs = "\n".join(f"2026-09-05T19:00:00.{index:09d}Z {line}" for index, line in enumerate(output.out.splitlines()))
    manager = LocustWorkloadManager.__new__(LocustWorkloadManager)
    manager.namespace = "shop"
    manager.log_pool = []
    manager.last_log_line_time = None
    manager.core_v1_api = SimpleNamespace(
        list_namespaced_pod=lambda *_args, **_kwargs: SimpleNamespace(
            items=[SimpleNamespace(metadata=SimpleNamespace(name="collector"))]
        ),
        read_namespaced_pod_log=lambda *_args, **_kwargs: logs,
    )
    samples = manager.retrievelog()
    assert len(samples) == 2
    assert all(sample.number == 20 and sample.ok for sample in samples)


def test_default_fetcher_does_not_pin_a_node():
    manager = LocustWorkloadManager.__new__(LocustWorkloadManager)
    manager.namespace = "shop"
    manager.locust_url = "load-generator:8089"
    created = []
    ready = SimpleNamespace(status=SimpleNamespace(conditions=[SimpleNamespace(type="Ready", status="True")]))
    manager.core_v1_api = SimpleNamespace(
        list_namespaced_pod=lambda **_kwargs: SimpleNamespace(items=[]),
        create_namespaced_pod=lambda namespace, body: created.append(body),
        read_namespaced_pod_status=lambda **_kwargs: ready,
    )

    manager.start()

    assert "nodeName" not in created[0]["spec"]


def fetcher_pod(*, uid="new", node="worker-b", ready=True):
    return SimpleNamespace(
        metadata=SimpleNamespace(uid=uid, deletion_timestamp=None),
        spec=SimpleNamespace(node_name=node),
        status=SimpleNamespace(conditions=[SimpleNamespace(type="Ready", status=str(ready))]),
    )


@pytest.fixture
def fetcher_move(monkeypatch):
    manager = LocustWorkloadManager.__new__(LocustWorkloadManager)
    manager.namespace = "shop"
    manager.locust_url = "load-generator:8089"
    api = Mock()
    api.create_namespaced_pod.return_value = fetcher_pod()
    manager.kubectl = Mock()
    manager.kubectl._polling_core_v1_api.return_value = nullcontext(api)
    elapsed = 0.0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds
        assert seconds > 0 and elapsed <= 12

    clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=advance)
    monkeypatch.setattr(locust, "time", clock)
    monkeypatch.setattr(kubectl, "time", clock)
    monkeypatch.setattr(locust, "_FETCHER_MOVE_TIMEOUT_SECONDS", 12)
    return manager, api, clock


def test_move_waits_until_the_new_fetcher_is_ready(fetcher_move):
    manager, api, clock = fetcher_move
    api.read_namespaced_pod_status.side_effect = [
        fetcher_pod(uid="old", node="worker-a"),
        ApiException(status=404),
        fetcher_pod(ready=False),
        fetcher_pod(),
    ]

    manager.create_fetcher(node_name="worker-b")

    assert [call[0] for call in api.mock_calls] == [
        "delete_namespaced_pod",
        "read_namespaced_pod_status",
        "read_namespaced_pod_status",
        "create_namespaced_pod",
        "read_namespaced_pod_status",
        "read_namespaced_pod_status",
    ]
    create = api.create_namespaced_pod.call_args.kwargs
    assert create["body"]["spec"]["nodeName"] == "worker-b"
    assert clock.monotonic() == 10
    assert all(0 < sum(call.kwargs["_request_timeout"]) <= 12 for call in api.mock_calls)


@pytest.mark.parametrize("step", ["delete", "create", "status"])
def test_move_reports_api_errors(fetcher_move, step):
    manager, api, _ = fetcher_move
    api.delete_namespaced_pod.side_effect = ApiException(status=404)
    call = {
        "delete": api.delete_namespaced_pod,
        "create": api.create_namespaced_pod,
        "status": api.read_namespaced_pod_status,
    }[step]
    call.side_effect = ApiException(status=503, reason="API unavailable")

    with pytest.raises(RuntimeError, match=r"Cannot move shop/locust-fetcher to worker-b: .*503"):
        manager.create_fetcher(node_name="worker-b")

    if step == "delete":
        api.create_namespaced_pod.assert_not_called()


@pytest.mark.parametrize("stuck", ["deleting", "starting"])
def test_move_has_one_deadline_for_deletion_and_readiness(fetcher_move, stuck):
    manager, api, clock = fetcher_move
    old = fetcher_pod(uid="old", node="worker-a")
    pending = fetcher_pod(ready=False)
    if stuck == "deleting":
        api.read_namespaced_pod_status.return_value = old
    else:
        api.read_namespaced_pod_status.side_effect = [old, ApiException(status=404), pending, pending]

    operation = "old pod to disappear" if stuck == "deleting" else "replacement pod to become Ready"
    with pytest.raises(RuntimeError, match=rf"{operation}: .*deadline reached"):
        manager.create_fetcher(node_name="worker-b")

    assert clock.monotonic() == 12
    assert api.create_namespaced_pod.call_count == (0 if stuck == "deleting" else 1)


@pytest.mark.parametrize("uid,node", [("old", "worker-b"), ("new", "worker-a")])
def test_move_rejects_a_ready_pod_with_the_wrong_identity_or_node(fetcher_move, uid, node):
    manager, api, _ = fetcher_move
    api.delete_namespaced_pod.side_effect = ApiException(status=404)
    api.read_namespaced_pod_status.return_value = fetcher_pod(uid=uid, node=node)

    with pytest.raises(RuntimeError, match="wait for the replacement pod to become Ready"):
        manager.create_fetcher(node_name="worker-b")
