import asyncio
import re
from pathlib import Path

import yaml

from mcp_server import prometheus_server
from sregym.service.agent_visibility_policy import HIDDEN_NAMESPACES, HIDDEN_OBJECT_PATTERN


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
