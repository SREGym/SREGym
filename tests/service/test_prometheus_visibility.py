import asyncio
import re
from base64 import b64decode, b64encode
from pathlib import Path

import yaml

from mcp_server import prometheus_server
from sregym.service.agent_visibility_policy import (
    HIDDEN_LABELS,
    HIDDEN_NAMESPACES,
    HIDDEN_OBJECT_PATTERN,
    is_hidden_resource,
)


class FakeResponse:
    status_code = 200

    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


def test_prometheus_tools_hide_chaos_metrics_and_alerts(monkeypatch):
    class FakeClient:
        def __init__(self, _url):
            pass

        def make_request(self, _method, url, **_kwargs):
            if url.endswith("/query"):
                return FakeResponse(
                    {
                        "data": {
                            "resultType": "vector",
                            "result": [
                                {"metric": {"namespace": "chaos-mesh", "pod": "chaos-daemon-123"}, "value": [1, "1"]},
                                {"metric": {"namespace": "khaos", "pod": "helper"}, "value": [1, "1"]},
                                {"metric": {"namespace": "astronomy-shop", "pod": "checkout"}, "value": [1, "1"]},
                                {
                                    "metric": {"namespace": "team-khaos", "job": "team-khaos/frontend"},
                                    "value": [1, "1"],
                                },
                            ],
                        }
                    }
                )
            return FakeResponse(
                {
                    "data": {
                        "alerts": [
                            {"state": "firing", "labels": {"namespace": "chaos-mesh", "alertname": "PodDown"}},
                            {"state": "firing", "labels": {"namespace": "astronomy-shop", "alertname": "CheckoutDown"}},
                        ]
                    }
                }
            )

    monkeypatch.setattr(prometheus_server, "ObservabilityClient", FakeClient)

    metrics = asyncio.run(prometheus_server.get_metrics.fn("kube_pod_info"))
    alerts = asyncio.run(prometheus_server.get_alerts.fn())

    assert "checkout" in metrics
    assert "chaos-mesh" not in metrics
    assert "'namespace': 'khaos'" not in metrics
    assert "team-khaos/frontend" in metrics
    assert "CheckoutDown" in alerts
    assert "chaos-mesh" not in alerts


def test_observability_collectors_use_the_shared_hidden_namespaces():
    root = Path(__file__).resolve().parents[2]
    prometheus_values = yaml.safe_load((root / "sregym/observer/prometheus/prometheus/values.yaml").read_text())
    jobs = prometheus_values["serverFiles"]["prometheus.yml"]["scrape_configs"]
    for name in ("kube-state-metrics", "kubernetes-cadvisor"):
        job = next(job for job in jobs if job["job_name"] == name)
        namespace_rule = next(
            rule for rule in job["metric_relabel_configs"] if rule.get("source_labels") == ["namespace"]
        )
        assert namespace_rule["action"] == "drop"
        assert set(namespace_rule["regex"].split("|")) == HIDDEN_NAMESPACES

    promtail_values = yaml.safe_load((root / "sregym/observer/loki/promtail-values.yaml").read_text())
    namespace_rule = next(
        rule
        for rule in promtail_values["config"]["snippets"]["extraRelabelConfigs"]
        if rule.get("source_labels") == ["__meta_kubernetes_namespace"]
    )
    assert namespace_rule["action"] == "drop"
    assert set(namespace_rule["regex"].split("|")) == HIDDEN_NAMESPACES

    stages = promtail_values["config"]["snippets"]["pipelineStages"]
    assert {"cri": {}} in stages
    expression = next(stage["drop"]["expression"] for stage in stages if "drop" in stage)
    assert expression == HIDDEN_OBJECT_PATTERN
    assert re.search(expression, 'key="khaos/pg-lock-holder"')
    assert not re.search(expression, 'key="astronomy-shop/checkout"')
    assert not re.search(expression, 'key="team-khaos/frontend"')


def test_verbatim_scrape_config_carries_no_comment_about_the_harness():
    """``extraScrapeConfigs`` is injected as raw text, so its comments reach the agent.

    The chart renders ``serverFiles`` through ``toYaml``, which drops comments,
    but ``extraScrapeConfigs`` goes through ``tpl ... | indent`` verbatim. Every
    comment in it lands in the ``prometheus-server`` ConfigMap, which the agent
    can read with ``kubectl get cm -n observe``.
    """
    from sregym.chaos.artifact import SUSPICIOUS

    root = Path(__file__).resolve().parents[2]
    values = yaml.safe_load((root / "sregym/observer/prometheus/prometheus/values.yaml").read_text())
    comments = [line.strip() for line in values["extraScrapeConfigs"].splitlines() if line.strip().startswith("#")]

    assert comments, "the scrape config has no comments, so this test proves nothing"
    assert not [line for line in comments if SUSPICIOUS.search(line)]
    assert not [line for line in comments if "not a real service" in line]


# Names of the harness and of the benchmark the Incident Arena ports came from.
# A scrape job's name reaches the agent as the ``job`` label on every metric it
# collects, so it is read far more often than the config it is written in.
BENCHMARK_NAMES = ("sregym", "incident-arena", "incident_arena", "benchmark", "harbor")


def _scrape_jobs(values: dict) -> list[dict]:
    jobs = list(values["serverFiles"]["prometheus.yml"]["scrape_configs"])
    jobs += yaml.safe_load(values["extraScrapeConfigs"]) or []
    return jobs


def test_no_scrape_job_is_named_after_the_benchmark():
    root = Path(__file__).resolve().parents[2]
    values = yaml.safe_load((root / "sregym/observer/prometheus/prometheus/values.yaml").read_text())
    jobs = _scrape_jobs(values)

    assert len(jobs) > 10, "the scrape config did not parse, so this test proves nothing"
    named = [job["job_name"] for job in jobs if any(name in job["job_name"].lower() for name in BENCHMARK_NAMES)]
    assert named == []


def test_collector_configuration_is_hidden_from_the_agent():
    """``prometheus-server`` and ``promtail`` hold the rules that hide the noise.

    Both live in ``observe``, which the agent can list. Reading either one tells
    it that a namespace is being dropped from its metrics and logs, and names
    the namespace -- a bigger disclosure than anything those rules remove.
    """
    root = Path(__file__).resolve().parents[2]
    prometheus = yaml.safe_load((root / "sregym/observer/prometheus/prometheus/values.yaml").read_text())
    promtail = yaml.safe_load((root / "sregym/observer/loki/promtail-values.yaml").read_text())

    prometheus_server = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "prometheus-server", "namespace": "observe"},
        "data": {"prometheus.yml": yaml.safe_dump(prometheus["serverFiles"]["prometheus.yml"])},
    }
    promtail_secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "promtail", "namespace": "observe"},
        "data": {"promtail.yaml": b64encode(yaml.safe_dump(promtail["config"]).encode()).decode()},
    }

    assert "chaos-mesh" in prometheus_server["data"]["prometheus.yml"], "fixture lost its drop rules"
    assert "chaos-mesh" in b64decode(promtail_secret["data"]["promtail.yaml"]).decode()

    for collector in (prometheus_server, promtail_secret):
        assert is_hidden_resource(collector, HIDDEN_NAMESPACES, HIDDEN_LABELS)


def test_application_configuration_in_the_same_shape_stays_visible():
    app_config = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "nginx-thrift-config", "namespace": "social-network"},
        "data": {"nginx.conf": "worker_processes 4;\nupstream compose { server compose-post-service:9090; }\n"},
    }
    app_secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "postgres", "namespace": "saleor"},
        "data": {"password": b64encode(b"s3cret").decode()},
    }

    for resource in (app_config, app_secret):
        assert not is_hidden_resource(resource, HIDDEN_NAMESPACES, HIDDEN_LABELS)
