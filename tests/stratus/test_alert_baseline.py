"""Exercise the pre-injection telemetry contract and Stratus's rollback signal."""

import asyncio
import json
import logging
from ast import literal_eval
from types import SimpleNamespace

import pytest

from clients.stratus.stratus_agent.driver import driver
from clients.stratus.weak_oracles import alert_oracle
from sregym.agent_registry import list_agents
from sregym.conductor import conductor_api
from sregym.conductor.conductor import Conductor, ConductorConfig
from sregym.service.telemetry import alert_baseline as capture


def rate(namespace, service, value):
    return {
        "state": "firing",
        "labels": {
            "namespace": namespace,
            "alertname": "HighRequestRate",
            "service_name": service,
            "severity": "critical",
        },
        "value": str(value),
    }


def validate(monkeypatch, namespace, alerts, baseline, **kwargs):
    payload = {"status": "success", "data": {"alerts": alerts}}
    monkeypatch.setattr(
        alert_oracle.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(payload))
    )
    monkeypatch.setattr(alert_oracle, "_get_benchmark_status", lambda: "mitigation")
    oracle = alert_oracle.AlertOracle(
        namespace,
        buffer_seconds=0,
        sustained_silence_seconds=0,
        resolve_grace_seconds=0,
        baseline=baseline,
        **kwargs,
    )
    return oracle.validate().success


@pytest.mark.parametrize("namespace", ["hotel-reservation", "blueprint-hotel-reservation", "other"])
def test_rate_is_per_service_not_a_namespace_exemption(monkeypatch, namespace):
    # The rate rule can be pending at injection. A healthy service still has rate samples.
    baseline = {
        "namespace": namespace,
        "alerts": [],
        "request_rates": {"frontend": [380, 390, 400], "search": [10] * 3},
    }
    assert validate(monkeypatch, namespace, [rate(namespace, "frontend", 400)], baseline) is True
    assert validate(monkeypatch, namespace, [rate(namespace, "search", 120)], baseline) is False
    assert validate(monkeypatch, namespace, [rate(namespace, "new", 400)], baseline) is False
    assert validate(monkeypatch, namespace, [rate(namespace, "frontend", 400)], baseline, exclude_alerts=[]) is False
    baseline["alerts"].append(rate(namespace, "frontend", 390)["labels"])
    assert validate(monkeypatch, namespace, [rate(namespace, "frontend", 5000)], baseline) is False
    assert validate(monkeypatch, namespace, [rate(namespace, "frontend", 585)], baseline) is True
    assert validate(monkeypatch, namespace, [rate(namespace, "frontend", 586)], baseline) is False


def test_instance_key_uses_all_labels_and_not_their_order(monkeypatch):
    labels = {"namespace": "demo", "alertname": "Busy", "pod": "a"}
    baseline = {"namespace": "demo", "alerts": [labels], "request_rates": {}}
    existing = {"state": "firing", "labels": dict(reversed(labels.items()))}
    assert validate(monkeypatch, "demo", [existing], baseline) is True
    other = {"state": "firing", "labels": dict(labels, pod="b")}
    assert validate(monkeypatch, "demo", [existing, other], baseline) is False


@pytest.mark.parametrize("value", ["NaN", "Inf", "bad", None, "-1"])
def test_unknown_rate_is_not_a_pass_or_a_rollback(monkeypatch, value):
    baseline = {"namespace": "demo", "alerts": [], "request_rates": {"frontend": [390] * 3}}
    current = rate("demo", "frontend", value)
    assert validate(monkeypatch, "demo", [current], baseline) is None
    assert (
        validate(
            monkeypatch,
            "demo",
            [current, {"state": "firing", "labels": {"namespace": "demo", "alertname": "Down"}}],
            baseline,
        )
        is False
    )


@pytest.mark.parametrize(
    "baseline", [None, {}, {"namespace": "wrong", "alerts": [], "request_rates": {"frontend": [390] * 3}}]
)
def test_unavailable_or_wrong_baseline(monkeypatch, baseline):
    assert validate(monkeypatch, "demo", [rate("demo", "frontend", 390)], baseline) is None
    assert validate(monkeypatch, "demo", [], baseline) is True


def test_registration_and_healthy_window():
    agents = list_agents()
    assert [a.name for a in agents.values() if a.alert_baseline] == ["stratus"]
    conductor = Conductor.__new__(Conductor)
    conductor.config = ConductorConfig(alert_baseline=True)
    conductor.stage_sequence = [{"name": "mitigation"}]
    conductor.problem = SimpleNamespace(baseline_duration_s=0, run_default_workload=True)
    assert conductor._baseline_seconds() == 120
    conductor.problem.baseline_duration_s = 180
    assert conductor._baseline_seconds() == 180
    conductor.config.baseline_override_s = 0
    assert conductor._baseline_seconds() == 0
    conductor.config.baseline_override_s = None
    conductor.problem.baseline_duration_s = 0
    conductor.problem.run_default_workload = False
    assert conductor._baseline_seconds() == 0
    conductor.problem.run_default_workload = True
    conductor.stage_sequence = [{"name": "diagnosis"}]
    assert conductor._baseline_seconds() == 0
    conductor.stage_sequence = [{"name": "mitigation"}]
    conductor.config.alert_baseline = False
    assert conductor._baseline_seconds() == 0


def test_capture_is_neutral_pre_injection_and_only_available_in_mitigation(monkeypatch):
    calls = []
    conductor = Conductor.__new__(Conductor)
    conductor.config = ConductorConfig(alert_baseline=True, propagation_override_s=0)
    conductor.stage_sequence = [{"name": "diagnosis"}, {"name": "mitigation"}]
    conductor.app = SimpleNamespace(namespace="demo", app_name="App", description="description")
    conductor.problem = SimpleNamespace(
        namespace="demo",
        run_default_workload=True,
        baseline_duration_s=0,
        mitigation_oracle=SimpleNamespace(capture_baseline=lambda: calls.append("grader")),
        root_cause="private",
        inject_fault=lambda: calls.append("inject"),
    )
    conductor.logger = logging.getLogger("test.capture")
    conductor.phases = None
    conductor.fault_injected = False
    conductor._attempt_closed = False
    monkeypatch.setattr(conductor_api, "_conductor", conductor)

    def capture(namespace):
        calls.append("snapshot")
        return {"namespace": namespace, "alerts": [], "request_rates": {"frontend": [390] * 3}}

    monkeypatch.setattr("sregym.conductor.conductor.capture_alert_baseline", capture)
    asyncio.run(conductor._advance_to_next_stage())
    assert calls == ["snapshot", "grader", "inject"]
    assert "alert_baseline" not in asyncio.run(conductor_api.get_app())
    asyncio.run(conductor._advance_to_next_stage(1))
    info = asyncio.run(conductor_api.get_app())
    assert info["alert_baseline"]["request_rates"] == {"frontend": [390] * 3}
    assert "private" not in json.dumps(info)
    assert calls == ["snapshot", "grader", "inject"]
    conductor.tasklist = []
    conductor._build_stage_sequence()
    assert "alert_baseline" not in asyncio.run(conductor_api.get_app())


def test_capture_filters_labels_and_requires_repeated_samples(monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    labels = {"namespace": "demo", "alertname": "Busy", "pod": "p"}
    alerts = [
        {"labels": labels, "state": "firing", "annotations": {"description": "internal"}, "activeAt": "earlier"},
        {"labels": dict(labels, namespace="another"), "state": "firing"},
        {"labels": dict(labels, pod="b"), "state": "pending"},
    ]

    def series(service, values, namespace="demo"):
        return {
            "metric": {"namespace": namespace, "service_name": service},
            "values": [[i * 15, str(v)] for i, v in enumerate(values)],
        }

    matrix = [
        series("frontend", [380, 390, 9000]),
        series("partial", [350, 380]),
        series("invalid", [390, "NaN", 390]),
        series("corrupt", ["bad"]),
        series("other", [1, 1, 1], "elsewhere"),
    ]

    def run(cmd, **kwargs):
        assert 0 < kwargs["timeout"] <= 15
        url = urlsplit(cmd[-1])
        if url.path == "/api/v1/alerts":
            data = {"alerts": alerts}
        else:
            assert url.path == "/api/v1/query"
            assert 'traces_span_metrics_calls_total{namespace="demo"}' in parse_qs(url.query)["query"][0]
            data = {"resultType": "matrix", "result": matrix}
        return SimpleNamespace(returncode=0, stdout=json.dumps({"status": "success", "data": data}))

    monkeypatch.setattr(capture.subprocess, "run", run)
    baseline = capture.capture_alert_baseline("demo")
    assert baseline == {
        "namespace": "demo",
        "alerts": [labels],
        "request_rates": {"frontend": [380, 390, 9000], "partial": [350, 380], "invalid": [], "corrupt": []},
    }
    # The previous agent image used literal_eval to parse /get_app.
    assert literal_eval(json.dumps(baseline, allow_nan=False)) == baseline
    assert validate(monkeypatch, "demo", [rate("demo", "frontend", 2000)], baseline) is False
    assert validate(monkeypatch, "demo", [rate("demo", "partial", 390)], baseline) is None
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"alert_baseline": baseline})
    monkeypatch.setattr(driver.requests, "get", lambda *a, **kw: response)
    assert driver.get_app_info()["alert_baseline"] == baseline


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"status": "error"},
        {"status": "success", "data": {"alerts": "bad"}},
        {"status": "success", "data": {"alerts": [{"labels": {"namespace": None}}]}},
    ],
)
def test_capture_unavailable_does_not_abort_setup(monkeypatch, payload):
    monkeypatch.setattr(
        capture.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(payload))
    )
    assert capture.capture_alert_baseline("demo") is None


def test_failed_rate_query_preserves_chronic_alerts(monkeypatch):
    labels = {"namespace": "demo", "alertname": "Busy"}
    monkeypatch.setattr(capture, "firing_alerts", lambda ns: [{"labels": labels}])
    monkeypatch.setattr(capture, "prometheus_data", lambda _: {"resultType": "vector", "result": []})
    assert capture.capture_alert_baseline("demo") == {"namespace": "demo", "alerts": [labels], "request_rates": {}}


def test_baseline_covers_a_collector_flush_and_rejects_uninitialized_rates(monkeypatch):
    from urllib.parse import parse_qs

    # An idle collector exposes counters before the first complete update.
    # All-zero medians across the entire app cannot establish healthy traffic.
    def query(path):
        expr = parse_qs(path.split("?", 1)[1])["query"][0]
        assert "[75s]" in expr and "[45s:15s]" in expr
        return {
            "resultType": "matrix",
            "result": [
                {
                    "metric": {"namespace": "demo", "service_name": "frontend"},
                    "values": [[0, "0"], [15, "0"], [30, "390"]],
                }
            ],
        }

    monkeypatch.setattr(capture, "firing_alerts", lambda ns: [])
    monkeypatch.setattr(capture, "prometheus_data", query)
    baseline = capture.capture_alert_baseline("demo")
    assert validate(monkeypatch, "demo", [rate("demo", "frontend", 390)], baseline) is None
    assert validate(monkeypatch, "demo", [rate("demo", "other", 400)], baseline) is None


@pytest.mark.parametrize("samples", ["NaN", [390, "bad", 390], [390, -1, 390]])
def test_invalid_baseline_cannot_crash_mitigation_or_silence_alerts(monkeypatch, samples):
    bad = {"namespace": "demo", "alerts": None, "request_rates": {"frontend": samples}}
    assert validate(monkeypatch, "demo", [rate("demo", "frontend", 390)], bad) is None
    assert (
        validate(monkeypatch, "demo", [{"labels": {"namespace": "demo", "alertname": "Down"}, "state": "firing"}], bad)
        is False
    )
