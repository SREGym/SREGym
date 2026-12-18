"""Shared helpers of the n8n workload: the vendors and AP approvers, and a small HTTP client.

The workload runs in the conductor process and reaches n8n, payables-portal and
payments-gateway from outside the cluster, like the ERP and users would. It
addresses a Service as ``http://<service>.<namespace>.svc:<port>`` and the
request goes through the API server's service proxy: under Harbor the conductor
shares no network with the nodes, so their NodePorts are out of its reach.
Nothing here is shipped into the cluster.
"""

from __future__ import annotations

import json
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request

APPROVERS_AP = ("h.weber", "a.costa", "m.dubois", "s.patel", "o.lindgren")
VENDORS = (
    ("Nordwind Logistik GmbH", "DE44500105175407324931"),
    ("Atlas Packaging BV", "NL91ABNA0417164300"),
    ("Brightline Freight Ltd", "GB29NWBK60161331926819"),
    ("Cobalt Steelworks SA", "FR1420041010050500013M02606"),
    ("Delta Cold Chain AB", "SE4550000000058398257466"),
    ("Evergreen Pallets Oy", "FI2112345600000785"),
    ("Fjord Marine Supply AS", "NO9386011117947"),
    ("Granite Machining SpA", "IT60X0542811101000000123456"),
    ("Harbor Customs Brokers", "BE68539007547034"),
    ("Iberia Fasteners SL", "ES9121000418450200051332"),
    ("Juniper Electrical Kft", "HU42117730161111101800000000"),
    ("Kestrel Plastics sro", "CZ6508000000192000145399"),
    ("Lumen Industrial Lighting", "AT611904300234573201"),
    ("Meridian Tooling Ltd", "IE29AIBK93115212345678"),
    ("Northgate Chemicals A/S", "DK5000400440116243"),
    ("Orbit Conveyor Systems", "LU280019400644750000"),
    ("Pioneer Labels sp. z o.o.", "PL61109010140000071219812874"),
    ("Quayside Fuel Services", "PT50000201231234567890154"),
)
ERP = "Apache-HttpClient/4.5.14 (Java/17.0.12)"


def service_url(service: str, namespace: str, port: int | str) -> str:
    """The base URL of a Service; :func:`build_opener` sends it through the API server."""
    return f"http://{service}.{namespace}.svc:{port}"


class _ApiServer:
    """The API server's address, TLS context and credentials, from the conductor's kubeconfig (loaded once)."""

    _lock = threading.Lock()
    _loaded: tuple[str, ssl.SSLContext, dict[str, str]] | None = None

    @classmethod
    def get(cls) -> tuple[str, ssl.SSLContext, dict[str, str]]:
        with cls._lock:
            if cls._loaded is None:
                from kubernetes import client, config

                cfg = client.Configuration()
                config.load_kube_config(client_configuration=cfg)
                context = ssl.create_default_context(cafile=cfg.ssl_ca_cert) if cfg.verify_ssl else None
                if context is None:
                    context = ssl.create_default_context()
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE
                if cfg.cert_file:
                    context.load_cert_chain(cfg.cert_file, cfg.key_file)
                headers = {}
                token = (cfg.api_key or {}).get("authorization") or (cfg.api_key or {}).get("BearerToken")
                if token:
                    prefix = (cfg.api_key_prefix or {}).get("authorization", "")
                    headers["Authorization"] = f"{prefix} {token}".strip()
                cls._loaded = (cfg.host.rstrip("/"), context, headers)
            return cls._loaded


class _ServiceProxyHandler(urllib.request.BaseHandler):
    """Rewrites ``http://<service>.<namespace>.svc:<port>/...`` to the API server's service proxy.

    It runs before every other processor (the cookie jar among them), so cookies belong to the rewritten URL.
    """

    handler_order = 100

    def http_request(self, request):
        parts = urllib.parse.urlsplit(request.full_url)
        labels = (parts.hostname or "").split(".")
        if len(labels) != 3 or labels[2] != "svc":
            return request
        host, _, headers = _ApiServer.get()
        service, namespace = labels[0], labels[1]
        path = parts.path or "/"
        query = f"?{parts.query}" if parts.query else ""
        request.full_url = f"{host}/api/v1/namespaces/{namespace}/services/{service}:{parts.port}/proxy{path}{query}"
        for key, value in headers.items():
            request.add_unredirected_header(key, value)
        return request


def build_opener(*handlers) -> urllib.request.OpenerDirector:
    """A urllib opener that reaches cluster Services (see :func:`service_url`); ``handlers`` are added."""
    _, context, _ = _ApiServer.get()
    return urllib.request.build_opener(_ServiceProxyHandler(), urllib.request.HTTPSHandler(context=context), *handlers)


_opener: urllib.request.OpenerDirector | None = None


def urlopen(request, timeout=60):
    global _opener
    if _opener is None:
        _opener = build_opener()
    return _opener.open(request, timeout=timeout)


def http(method, url, body=None, *, form=False, agent=ERP, timeout=60):
    data, headers = None, {"User-Agent": agent, "Accept": "application/json"}
    if body is not None:
        if form:
            data = urllib.parse.urlencode(body).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as error:
        raw, status = error.read(), error.code
    try:
        payload = json.loads(raw) if raw else None
    except ValueError:
        payload = raw.decode(errors="replace")
    return status, payload
