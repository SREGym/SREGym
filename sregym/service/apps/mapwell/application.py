"""Mapwell: a geocoding API whose customer quotas are metered by a dedicated Prometheus.

``api-gateway`` serves the public API and exports per-customer request counters; ``metrics`` is a
standalone Prometheus v2.47.2 StatefulSet (the upstream image, its TSDB on the ``data-metrics-0`` volume)
that scrapes the gateway pods every second through Kubernetes pod discovery; ``billing`` holds the
customer accounts and API keys and enforces each plan's daily quota from the metering Prometheus;
``audit`` keeps the durable per-second request record; ``traffic`` simulates the customers. The four
services are standard-library scripts in ConfigMaps on the stock python image.

The shared observer Prometheus in ``observe`` is not used: this application brings its own metering
instance, so nothing done to its TSDB leaks into other problems, and the whole namespace is deleted at
cleanup.
"""

import json
import subprocess
import time
import urllib.parse
from copy import copy
from pathlib import Path

import yaml
from urllib3 import exceptions as http_errors

from sregym.service.apps.base import Application
from sregym.service.apps.components.kubernetes import KubernetesCommands
from sregym.service.kubectl import KubeCtl

HERE = Path(__file__).resolve().parent
RUNTIME = HERE / "runtime"
PYTHON_IMAGE = "python:3.12-alpine"
PROMETHEUS_IMAGE = "quay.io/prometheus/prometheus:v2.47.2"
NAMESPACE = "mapwell"
GATEWAY = "api-gateway"
METRICS = "metrics"
METRICS_POD = "metrics-0"
METRICS_PVC = "data-metrics-0"
METRICS_CONFIG = "metrics-config"
JOB = "api-gateway"
SCRAPE_INTERVAL = "1s"
METRIC = "mapwell_gateway_requests_total"
USAGE_QUERY = f'sum by (tenant) (increase({METRIC}{{code="200"}}[24h]))'


def prometheus_config():
    return {
        "global": {"scrape_interval": SCRAPE_INTERVAL, "scrape_timeout": SCRAPE_INTERVAL, "evaluation_interval": "30s"},
        "scrape_configs": [
            {
                "job_name": JOB,
                "kubernetes_sd_configs": [{"role": "pod", "namespaces": {"names": [NAMESPACE]}}],
                "relabel_configs": [
                    {
                        "source_labels": [
                            "__meta_kubernetes_pod_label_app",
                            "__meta_kubernetes_pod_container_port_name",
                        ],
                        "regex": f"{GATEWAY};metrics",
                        "action": "keep",
                    },
                    {"source_labels": ["__meta_kubernetes_pod_ready"], "regex": "true", "action": "keep"},
                    {"source_labels": ["__meta_kubernetes_pod_name"], "target_label": "pod"},
                ],
            }
        ],
    }


class MapwellHTTPError(RuntimeError):
    def __init__(self, status, description):
        super().__init__(description)
        self.status = status


def _transient_history_error(exc):
    if isinstance(exc, MapwellHTTPError):
        return exc.status in (408, 429, 500, 502, 503, 504)
    if isinstance(exc, http_errors.MaxRetryError):
        exc = exc.reason
    return isinstance(exc, (ConnectionError, TimeoutError, http_errors.TimeoutError, http_errors.ProtocolError))


class MapwellApplication(KubernetesCommands, Application):
    app_id = "mapwell"
    metadata_file = HERE / "metadata.json"

    def __init__(self):
        super().__init__(self.metadata_file)
        self.load_app_json()
        self.kubectl = KubeCtl()
        self.helm_deploy = False
        self.app_name = self.name
        self.description = self.get_app_json()["Desc"]

    # ------------------------------------------------------------------ manifests
    def deployment(
        self,
        name,
        script,
        env,
        replicas=1,
        volumes=(),
        mounts=(),
        ports=(("http", 8080),),
        strategy=None,
        resources=None,
        extra_labels=None,
    ):
        labels = {"app": name}
        container = {
            "name": name,
            "image": PYTHON_IMAGE,
            "imagePullPolicy": "IfNotPresent",
            "command": ["python", "-u", f"/opt/mapwell/{script}"],
            "env": [{"name": k, "value": str(v)} for k, v in env.items()],
            "ports": [{"name": port_name, "containerPort": port} for port_name, port in ports],
            "resources": resources or {"requests": {"cpu": "50m", "memory": "48Mi"}, "limits": {"memory": "192Mi"}},
            "volumeMounts": [{"name": "app", "mountPath": "/opt/mapwell", "readOnly": True}, *mounts],
        }
        if ports:
            container["readinessProbe"] = {"httpGet": {"path": "/healthz", "port": ports[0][1]}, "periodSeconds": 3}
        spec = {
            "replicas": replicas,
            "selector": {"matchLabels": labels},
            "template": {
                "metadata": {"labels": {**labels, **(extra_labels or {})}},
                "spec": {
                    "automountServiceAccountToken": False,
                    "enableServiceLinks": False,
                    "terminationGracePeriodSeconds": 10,
                    "containers": [container],
                    "volumes": [{"name": "app", "configMap": {"name": "mapwell-app"}}, *volumes],
                },
            },
        }
        if strategy:
            spec["strategy"] = {"type": strategy}
        return {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": name, "labels": labels},
            "spec": spec,
        }

    @staticmethod
    def service(name, port=8080, target=None, selector=None, headless=False):
        spec = {
            "selector": selector or {"app": name},
            "ports": [{"name": "http", "port": port, "targetPort": target or port}],
        }
        if headless:
            spec["clusterIP"] = "None"
        return {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": name, "labels": {"app": (selector or {"app": name})["app"]}},
            "spec": spec,
        }

    @staticmethod
    def pvc(name, size="512Mi"):
        return {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {"name": name},
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "storageClassName": "openebs-hostpath",
                "resources": {"requests": {"storage": size}},
            },
        }

    def gateway(self):
        return self.deployment(
            GATEWAY,
            "gateway.py",
            {"GATEWAY_VERSION": "5.12.0", "BILLING_URL": "http://billing:8080", "AUDIT_URL": "http://audit:8080"},
            volumes=[{"name": "outbox", "persistentVolumeClaim": {"claimName": "gateway-outbox"}}],
            mounts=[{"name": "outbox", "mountPath": "/data"}],
            ports=(("http", 8080), ("metrics", 9102)),
            resources={"requests": {"cpu": "200m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}},
        )

    def metrics_statefulset(self, memory_request="256Mi", memory_limit="512Mi"):
        labels = {"app": METRICS}
        return {
            "apiVersion": "apps/v1",
            "kind": "StatefulSet",
            "metadata": {"name": METRICS, "labels": labels},
            "spec": {
                "serviceName": f"{METRICS}-headless",
                "replicas": 1,
                "selector": {"matchLabels": labels},
                "template": {
                    "metadata": {"labels": labels},
                    "spec": {
                        "serviceAccountName": METRICS,
                        "securityContext": {
                            "runAsUser": 65534,
                            "runAsGroup": 65534,
                            "runAsNonRoot": True,
                            "fsGroup": 65534,
                        },
                        "terminationGracePeriodSeconds": 60,
                        "containers": [
                            {
                                "name": "prometheus",
                                "image": PROMETHEUS_IMAGE,
                                "imagePullPolicy": "IfNotPresent",
                                "args": [
                                    "--config.file=/etc/prometheus/prometheus.yml",
                                    "--storage.tsdb.path=/prometheus",
                                    "--storage.tsdb.retention.time=15d",
                                    "--web.enable-lifecycle",
                                ],
                                "ports": [{"name": "http", "containerPort": 9090}],
                                "readinessProbe": {"httpGet": {"path": "/-/ready", "port": 9090}, "periodSeconds": 5},
                                "livenessProbe": {
                                    "httpGet": {"path": "/-/healthy", "port": 9090},
                                    "periodSeconds": 15,
                                    "failureThreshold": 10,
                                },
                                "resources": {
                                    "requests": {"cpu": "100m", "memory": memory_request},
                                    "limits": {"memory": memory_limit},
                                },
                                "volumeMounts": [
                                    {"name": "config", "mountPath": "/etc/prometheus"},
                                    {"name": "data", "mountPath": "/prometheus"},
                                ],
                            }
                        ],
                        "volumes": [{"name": "config", "configMap": {"name": METRICS_CONFIG}}],
                    },
                },
                "volumeClaimTemplates": [
                    {
                        "metadata": {"name": "data"},
                        "spec": {
                            "accessModes": ["ReadWriteOnce"],
                            "storageClassName": "openebs-hostpath",
                            "resources": {"requests": {"storage": "2Gi"}},
                        },
                    }
                ],
            },
        }

    def metrics_rbac(self):
        return [
            {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": METRICS}},
            {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "Role",
                "metadata": {"name": f"{METRICS}-discovery"},
                "rules": [
                    {
                        "apiGroups": [""],
                        "resources": ["pods", "endpoints", "services"],
                        "verbs": ["get", "list", "watch"],
                    }
                ],
            },
            {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "RoleBinding",
                "metadata": {"name": f"{METRICS}-discovery"},
                "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": f"{METRICS}-discovery"},
                "subjects": [{"kind": "ServiceAccount", "name": METRICS, "namespace": NAMESPACE}],
            },
        ]

    def app_configmap(self):
        data = {
            name: (RUNTIME / name).read_text()
            for name in ("gateway.py", "billing.py", "audit.py", "traffic.py", "seed.json")
        }
        return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "mapwell-app"}, "data": data}

    def metrics_configmap(self):
        return {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": METRICS_CONFIG},
            "data": {"prometheus.yml": yaml.safe_dump(prometheus_config(), sort_keys=False)},
        }

    def billing(self):
        return self.deployment(
            "billing",
            "billing.py",
            {"BILLING_VERSION": "3.4.1", "PROMETHEUS_URL": f"http://{METRICS}:9090"},
            strategy="Recreate",
            volumes=[{"name": "data", "persistentVolumeClaim": {"claimName": "billing-data"}}],
            mounts=[{"name": "data", "mountPath": "/data"}],
        )

    def audit(self):
        return self.deployment(
            "audit",
            "audit.py",
            {"AUDIT_VERSION": "2.0.7"},
            strategy="Recreate",
            volumes=[{"name": "data", "persistentVolumeClaim": {"claimName": "audit-data"}}],
            mounts=[{"name": "data", "mountPath": "/data"}],
            resources={"requests": {"cpu": "100m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}},
        )

    def traffic(self):
        return self.deployment(
            "traffic",
            "traffic.py",
            {"BILLING_URL": "http://billing:8080", "GATEWAY_HOST": GATEWAY, "SIGNUP_INTERVAL": "480"},
            ports=(),
            resources={"requests": {"cpu": "200m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}},
        )

    # ------------------------------------------------------------------ cluster access
    @staticmethod
    def kubectl_run(*args, input_text=None, timeout=120, check=True):
        result = subprocess.run(["kubectl", *args], input=input_text, capture_output=True, text=True, timeout=timeout)
        if check and result.returncode != 0:
            raise RuntimeError(f"kubectl {' '.join(args[:5])}: {result.stderr.strip()[-400:]}")
        return result.stdout

    _api_client = None
    _history_api_client = None

    def proxy(
        self, service, port, path, method="GET", body=None, timeout=60, raw=False, headers=None, single_attempt=False
    ):
        """An HTTP request to a Service in the namespace through the API server's service proxy."""
        from kubernetes import client, config

        if MapwellApplication._api_client is None:
            config.load_kube_config()
            MapwellApplication._api_client = client.ApiClient()
        api = MapwellApplication._api_client
        if single_attempt:
            # History queries own their retry budget. Do not multiply it by
            # urllib3's default retries or change the pool for other services.
            if MapwellApplication._history_api_client is None:
                settings = copy(api.configuration)
                settings.retries = 0
                MapwellApplication._history_api_client = client.ApiClient(settings)
            api = MapwellApplication._history_api_client
        resource = f"/api/v1/namespaces/{NAMESPACE}/services/{service}:{port}/proxy{path}"
        headers = {"Accept": "application/json, text/plain, */*", **(headers or {})}
        if method in ("POST", "PUT"):
            headers["Content-Type"] = "application/json"
        try:
            response = api.call_api(
                resource,
                method,
                header_params=headers,
                body=body if method in ("POST", "PUT") else None,
                auth_settings=["BearerToken"],
                _preload_content=False,
                _request_timeout=timeout,
            )
        except client.exceptions.ApiException as exc:
            raise MapwellHTTPError(
                exc.status, f"{method} {service}{path[:120]}: HTTP {exc.status} {str(exc.body)[:300]}"
            ) from exc
        data = response[0].data if isinstance(response, tuple) else response.data
        text = data.decode("utf-8", "replace").strip()
        if raw:
            return text
        if not text:
            return None
        try:
            return json.loads(text)
        except ValueError:
            return text

    def billing_api(self, path, method="GET", body=None):
        return self.proxy("billing", 8080, path, method=method, body=body)

    def audit_api(self, path):
        return self.proxy("audit", 8080, path)

    def prometheus(self, path, **params):
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        historical = path == "/api/v1/query" and "time" in params
        timeout = 120
        deadline = time.monotonic() + timeout
        for delay in (2, 5, None):
            try:
                data = self.proxy(METRICS, 9090, path + query, timeout=timeout, single_attempt=historical)
                break
            except Exception as exc:
                if not historical or delay is None or not _transient_history_error(exc):
                    raise
                if deadline - time.monotonic() < delay + 1:
                    raise
                time.sleep(delay)
                # The Kubernetes client accepts whole seconds for the total request timeout.
                timeout = int(deadline - time.monotonic())
                if timeout < 1:
                    raise
        if not isinstance(data, dict) or data.get("status") != "success":
            raise RuntimeError(f"prometheus {path}: {str(data)[:300]}")
        return data["data"]

    def query(self, promql, at=None):
        params = {"query": promql}
        if at is not None:
            params["time"] = f"{at:.3f}"
        return self.prometheus("/api/v1/query", **params)["result"]

    def raw_samples(self, selector, at, window_s):
        """Every sample of every series matching ``selector`` in (at - window_s, at]: {labels-json: [(t, v)]}."""
        out = {}
        for series in self.query(f"{selector}[{int(window_s)}s]", at=at):
            key = json.dumps(dict(sorted(series["metric"].items())))
            out[key] = [(float(t), v) for t, v in series["values"]]
        return out

    def prometheus_metric(self, name):
        text = self.proxy(METRICS, 9090, "/metrics", raw=True)
        for line in text.splitlines():
            if line.startswith(name + " "):
                return float(line.split()[1])
        return None

    def customers(self):
        return {c["name"]: c for c in self.billing_api("/api/v1/customers")["customers"]}

    def plans(self):
        return {p["name"]: p["daily_quota"] for p in self.billing_api("/api/v1/plans")["plans"]}

    def billing_events(self, since=0):
        return self.billing_api(f"/api/v1/events?since={since}")["events"]

    def audit_usage(self, since, until=None):
        """Recorded requests per customer and status: {customer: {code: n}}."""
        params = {"since": f"{since:.0f}"}
        if until is not None:
            params["until"] = f"{until:.0f}"
        return self.audit_api("/api/v1/usage/summary?" + urllib.parse.urlencode(params))["customers"]

    def audit_records(self, since, until):
        params = urllib.parse.urlencode({"since": since, "until": until})
        return self.audit_api("/api/v1/usage/records?" + params)["records"]

    def wait_audit_delivery(self, until, timeout=60):
        deadline = time.monotonic() + timeout
        while True:
            pending = self.proxy(GATEWAY, 8080, f"/internal/v1/audit-status?before={until}")["pending"]
            if not pending:
                return
            if time.monotonic() >= deadline:
                raise RuntimeError("audit delivery did not drain before the measurement boundary")
            time.sleep(1)

    def pod(self, name):
        return json.loads(self.command("get", "pod", name, "-o", "json"))

    def pods(self, app):
        data = json.loads(self.command("get", "pods", "-l", f"app={app}", "-o", "json"))
        return [p for p in data["items"] if not p["metadata"].get("deletionTimestamp")]

    def ready(self, pod):
        return any(c["type"] == "Ready" and c["status"] == "True" for c in pod.get("status", {}).get("conditions", []))

    def wait_metrics_ready(self, timeout=300, after=None):
        """The metering Prometheus answers queries (and its pod was created after ``after``)."""
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                pod = self.pod(METRICS_POD)
                created = parse_k8s_time(pod["metadata"]["creationTimestamp"])
                if (
                    self.ready(pod)
                    and not pod["metadata"].get("deletionTimestamp")
                    and (after is None or created >= after - 1)
                ):
                    self.prometheus("/api/v1/query", query="up")
                    return created
                last = "pod not ready"
            except Exception as exc:  # noqa: BLE001
                last = repr(exc)[-200:]
            time.sleep(3)
        raise RuntimeError(f"metering Prometheus not ready: {last}")

    def gateway_targets(self):
        return {r["metric"]["pod"]: r["value"][1] for r in self.query("max by (pod) (up)") if "pod" in r["metric"]}

    def metrics_files(self):
        return self.command(
            "exec",
            METRICS_POD,
            "-c",
            "prometheus",
            "--",
            "sh",
            "-c",
            "cd /prometheus && ls -la --full-time . wal chunks_head 2>&1 | head -80",
            timeout=60,
        )

    # ------------------------------------------------------------------ life cycle
    def deploy(self):
        self.create_namespace()
        self.apply(
            [
                self.app_configmap(),
                self.metrics_configmap(),
                self.pvc("billing-data"),
                self.pvc("audit-data", "1Gi"),
                self.pvc("gateway-outbox", "1Gi"),
                *self.metrics_rbac(),
                self.billing(),
                self.service("billing"),
                self.audit(),
                self.service("audit"),
            ]
        )
        for name in ("billing", "audit"):
            self.command("rollout", "status", f"deployment/{name}", "--timeout=600s", timeout=620)
        self.apply([self.gateway(), self.service(GATEWAY, selector={"app": GATEWAY})])
        self.command("rollout", "status", f"deployment/{GATEWAY}", "--timeout=600s", timeout=620)
        self.apply(
            [
                self.metrics_statefulset(),
                self.service(METRICS, port=9090),
                self.service(f"{METRICS}-headless", port=9090, selector={"app": METRICS}, headless=True),
            ]
        )
        self.command("rollout", "status", f"statefulset/{METRICS}", "--timeout=600s", timeout=620)
        self.wait_metrics_ready()
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and not self.gateway_targets():
            time.sleep(2)
        if not self.gateway_targets():
            raise RuntimeError("the metering Prometheus does not scrape the gateway")
        self.apply([self.traffic()])
        self.command("rollout", "status", "deployment/traffic", "--timeout=600s", timeout=620)

    def create_workload(self, **kwargs):
        return None

    def start_workload(self):
        return None

    def stop_workload(self):
        return None

    def cleanup(self):
        self.kubectl_run(
            "delete",
            "namespace",
            self.namespace,
            "--ignore-not-found",
            "--wait=true",
            "--timeout=600s",
            timeout=620,
            check=False,
        )

    def delete(self):
        self.cleanup()


def parse_k8s_time(text):
    from datetime import datetime

    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
