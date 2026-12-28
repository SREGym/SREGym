"""/healthz is a plain route on the MCP server, not one of the SSE mounts.

A GET on an SSE mount answers 200 and streams forever, so it cannot serve
as a liveness check. These tests pin /healthz as an immediate,
non-streaming response.
"""

from types import SimpleNamespace

from starlette.routing import Route
from starlette.testclient import TestClient

from mcp_server.sregym_mcp_server import app
from sregym.service.kubernetes_access_policy import pod_policy_id


def test_healthz_returns_200():
    client = TestClient(app)

    resp = client.get("/healthz")

    assert resp.status_code == 200
    assert resp.text == "ok"
    assert "X-Pod-Policy" not in resp.headers


def test_healthz_reports_the_active_proxy_policy(monkeypatch):
    client = TestClient(app)
    proxy = SimpleNamespace(restrict_network_access=False, kube_proxy_baseline="")
    monkeypatch.setattr(app.state, "proxy", proxy, raising=False)
    monkeypatch.delenv("MCP_POD_POLICY_REVISION", raising=False)
    assert "X-Pod-Policy" not in client.get("/healthz").headers
    revision = "1" * 20
    monkeypatch.setenv("MCP_POD_POLICY_REVISION", revision)
    assert client.get("/healthz").headers["X-Pod-Policy"] == pod_policy_id(False, "", revision)
    proxy.restrict_network_access = True
    proxy.kube_proxy_baseline = "a" * 64
    signal = client.get("/healthz").headers["X-Pod-Policy"]
    assert signal == pod_policy_id(True, proxy.kube_proxy_baseline, revision)
    assert proxy.kube_proxy_baseline not in signal
    assert revision not in signal
    monkeypatch.setenv("MCP_POD_POLICY_REVISION", "2" * 20)
    assert client.get("/healthz").headers["X-Pod-Policy"] != signal


def test_healthz_is_a_route_not_a_mount():
    """A Mount declared before /healthz would swallow it as a prefix match.
    Check that the exact path is registered as its own Route."""
    healthz_routes = [r for r in app.routes if isinstance(r, Route) and r.path == "/healthz"]

    assert len(healthz_routes) == 1


def test_healthz_content_type_is_not_event_stream():
    """Routing /healthz through one of the create_sse_app mounts would answer
    with text/event-stream and hold the connection open."""
    client = TestClient(app)

    resp = client.get("/healthz")

    assert resp.status_code == 200
    assert "text/event-stream" not in resp.headers.get("content-type", "")
