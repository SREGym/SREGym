import logging
import os

import uvicorn
from fastmcp.server.http import create_sse_app
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Mount, Route

from mcp_server.configs.load_all_cfg import mcp_server_cfg, str_to_bool
from mcp_server.jaeger_server import mcp as observability_mcp
from mcp_server.kubectl_mcp_tools import kubectl_mcp
from mcp_server.loki_server import mcp as loki_mcp
from mcp_server.prometheus_server import mcp as prometheus_mcp
from mcp_server.submit_server import mcp as submit_mcp
from sregym.service.k8s_proxy import KubernetesAPIProxy
from sregym.service.kubernetes_access_policy import pod_policy_id

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


async def healthz(_request: Request) -> PlainTextResponse:
    """Liveness route.

    The SSE mounts answer 200 and then stream forever, so a probe cannot
    use them. This route returns at once and ends the response.
    """
    response = PlainTextResponse("ok")
    proxy = getattr(app.state, "proxy", None)
    revision = os.environ.get("MCP_POD_POLICY_REVISION")
    if proxy and revision:
        response.headers["X-Pod-Policy"] = pod_policy_id(
            proxy.restrict_network_access, proxy.kube_proxy_baseline, revision
        )
    return response


routes = [
    Route("/healthz", healthz),
    Mount("/kubectl", app=create_sse_app(kubectl_mcp, "/messages/", "/sse")),
    Mount("/jaeger", app=create_sse_app(observability_mcp, "/messages/", "/sse")),
    Mount("/loki", app=create_sse_app(loki_mcp, "/messages/", "/sse")),
    Mount("/prometheus", app=create_sse_app(prometheus_mcp, "/messages/", "/sse")),
    Mount("/submit", app=create_sse_app(submit_mcp, "/messages/", "/sse")),
]

app = Starlette(
    middleware=[
        Middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_methods=["*"],
            allow_headers=["*"],
        ),
    ],
    routes=routes,
)

if __name__ == "__main__":
    # Start the Kubernetes API filtering proxy so kubectl commands executed by
    # MCP tools go through the proxy and have load-generator / chaos resources
    # filtered out.  The proxy picks up in-cluster ServiceAccount credentials
    # automatically and listens on a local port.
    proxy_port = 16443
    proxy = KubernetesAPIProxy(
        listen_port=proxy_port,
        restrict_network_access=str_to_bool(
            os.environ.get("RESTRICT_NETWORK_ACCESS", os.environ.get("BLOCK_WORKLOAD_CREATION", "false"))
        ),
    )
    proxy.kube_proxy_baseline = os.environ.get("KUBE_PROXY_BASELINE", "")
    proxy.start()
    app.state.proxy = proxy
    kubeconfig_path = proxy.generate_agent_kubeconfig()
    os.environ["KUBECONFIG"] = kubeconfig_path
    logger.info(f"Kubernetes API proxy started on port {proxy_port}, KUBECONFIG={kubeconfig_path}")

    port = mcp_server_cfg.mcp_server_port
    host = "0.0.0.0" if mcp_server_cfg.expose_server else "127.0.0.1"
    logger.info("Starting SREGym MCP Server")
    uvicorn.run(app, host=host, port=port)
