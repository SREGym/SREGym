"""Jaeger served whatever the collector had received.

Prometheus and Loki have filtered their answers since they were written. The
trace tools did not, so a span emitted by a pod in a hidden namespace, or a
dependency edge naming one, reached the agent through this tool alone.
"""

import asyncio

from mcp_server import jaeger_server


class FakeResponse:
    status_code = 200

    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


def _client(payload):
    class FakeClient:
        def __init__(self, _url):
            pass

        def make_request(self, _method, _url, **_kwargs):
            return FakeResponse(payload)

    return FakeClient


def test_service_list_drops_noise_infrastructure(monkeypatch):
    monkeypatch.setattr(
        jaeger_server,
        "ObservabilityClient",
        _client({"data": ["frontend", "chaos-daemon", "compose-post-service", "khaos/pg-lock-holder"]}),
    )

    services = asyncio.run(jaeger_server.get_services.fn())

    assert "frontend" in services
    assert "compose-post-service" in services
    assert "chaos-daemon" not in services
    assert "pg-lock-holder" not in services


def test_operations_drop_noise_infrastructure(monkeypatch):
    monkeypatch.setattr(jaeger_server, "ObservabilityClient", _client({"data": ["ComposePost", "chaos-mesh/inject"]}))

    operations = asyncio.run(jaeger_server.get_operations.fn("compose-post-service"))

    assert "ComposePost" in operations
    assert "chaos-mesh" not in operations


def test_traces_drop_spans_from_hidden_namespaces(monkeypatch):
    monkeypatch.setattr(
        jaeger_server,
        "ObservabilityClient",
        _client(
            {
                "data": [
                    {"traceID": "a1", "processes": {"p1": {"serviceName": "compose-post-service"}}},
                    {"traceID": "b2", "processes": {"p1": {"serviceName": "chaos-daemon"}}},
                ]
            }
        ),
    )

    traces = asyncio.run(jaeger_server.get_traces.fn("compose-post-service", 30))

    assert "a1" in traces
    assert "b2" not in traces
    assert "chaos-daemon" not in traces


def test_dependency_graph_drops_edges_touching_hidden_namespaces(monkeypatch):
    monkeypatch.setattr(
        jaeger_server,
        "ObservabilityClient",
        _client(
            {
                "data": [
                    {"parent": "nginx-thrift", "child": "compose-post-service", "callCount": 42},
                    {"parent": "chaos-controller-manager", "child": "home-timeline-redis", "callCount": 3},
                ]
            }
        ),
    )

    graph = asyncio.run(jaeger_server.get_dependency_graph.fn(30))

    assert "nginx-thrift" in graph
    assert "chaos-controller-manager" not in graph
