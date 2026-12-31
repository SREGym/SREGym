"""Larder: an online grocery shop and its on-call alerting.

Namespace ``larder``: the storefront (stock python image, one script in a ConfigMap) serving the
catalogue, delivery slots and checkout and exporting Prometheus metrics; ``oncall-pager``, the
team's paging service (PagerDuty-like: one incident per Alertmanager group key, repeats merge into
the open incident, a resolved notification closes it; SQLite on a volume); ``partner-desk``, the
vendor-management service (one P1 support case per partner outage, opened with the partner's desk
when Alertmanager reports the partner API down and closed when it reports it back, billed per case;
SQLite on a volume); the ``catalog-import``
CronJob, which imports the supplier feed every minute and reports a failed import to Alertmanager
itself; and the synthetic shoppers (hidden from agents like every SREGym load generator).
Namespace ``partners``: sandbox stand-ins for the partner APIs (card gateway, delivery slots,
address lookup, supplier feed).

``deploy`` also onboards the shop to the shared observer with a Helm upgrade of the ``prometheus``
release: a scrape job for the storefront and one for Alertmanager, the ``larder`` rule group, and an
Alertmanager route that sends ``team=larder, severity=page`` alerts to the pager and one that sends the
partner alerts (``partner`` label) to partner-desk. ``cleanup`` rolls
the release back and gives Alertmanager a fresh volume, so later problems start from the stock
observer.
"""

import contextlib
import json
import subprocess
import tempfile
import time
from pathlib import Path

import yaml

from sregym.paths import BASE_DIR
from sregym.service.apps.base import Application
from sregym.service.apps.components.kubernetes import KubernetesCommands
from sregym.service.kubectl import KubeCtl

HERE = Path(__file__).parent
RUNTIME = HERE / "runtime"
PYTHON_IMAGE = "python:3.12-alpine"

PARTNERS_NS = "partners"
OBSERVE_NS = "observe"
RELEASE = "prometheus"
CHART = BASE_DIR / "observer" / "prometheus" / "prometheus"
AM_STATEFULSET = "prometheus-alertmanager"
AM_POD = "prometheus-alertmanager-0"
AM_SERVICE = "prometheus-alertmanager"
AM_PVC = "storage-prometheus-alertmanager-0"
PROM_SERVICE = "prometheus-server"
PAGER_URL = "http://oncall-pager.larder.svc:8080/v1/alertmanager"
DESK_URL = "http://partner-desk.larder.svc:8080/v1/alertmanager"
PARTNERS = ("card-gateway", "delivery-slots", "address-lookup", "supplier-feed")
RECEIVER = "larder-oncall"
DESK_RECEIVER = "partner-desk"

ROUTE = {
    "receiver": RECEIVER,
    "matchers": ['team="larder"', 'severity="page"'],
    "group_by": ["alertname", "service"],
    "group_wait": "30s",
    "group_interval": "5m",
    "repeat_interval": "3h",
    "continue": True,
}

#: Partner outages are escalated to the partner once per outage: a P1 case is billed per case.
DESK_ROUTE = {
    "receiver": DESK_RECEIVER,
    "matchers": ['team="larder"', 'partner=~".+"'],
    "group_by": ["alertname", "partner"],
    "group_wait": "30s",
    "group_interval": "5m",
    "repeat_interval": "24h",
}

ALERTMANAGER_CONFIG = {
    "enabled": True,
    "global": {"resolve_timeout": "5m"},
    "templates": ["/etc/alertmanager/*.tmpl"],
    "receivers": [
        {"name": "default-receiver"},
        {"name": RECEIVER, "webhook_configs": [{"url": PAGER_URL, "send_resolved": True}]},
        {"name": DESK_RECEIVER, "webhook_configs": [{"url": DESK_URL, "send_resolved": True}]},
    ],
    "route": {
        "receiver": "default-receiver",
        "group_wait": "10s",
        "group_interval": "5m",
        "repeat_interval": "3h",
        "routes": [ROUTE, DESK_ROUTE],
    },
}

RULES = {
    "name": "larder",
    "interval": "30s",
    "rules": [
        {
            "alert": "CheckoutPaymentsFailing",
            "expr": 'sum(rate(larder_partner_requests_total{partner="card-gateway",outcome="error"}[2m]))\n'
            '  / sum(rate(larder_partner_requests_total{partner="card-gateway"}[2m])) > 0.25',
            "for": "2m",
            "labels": {"team": "larder", "severity": "page", "service": "checkout", "partner": "card-gateway"},
            "annotations": {
                "summary": "Card payments are failing at checkout",
                "description": "{{ $value | humanizePercentage }} of card payments failed over the last 2 minutes.",
            },
        },
        {
            "alert": "DeliverySlotsUnavailable",
            "expr": 'max(larder_partner_up{partner="delivery-slots"}) == 0',
            "for": "1m",
            "labels": {"team": "larder", "severity": "page", "service": "delivery", "partner": "delivery-slots"},
            "annotations": {
                "summary": "Delivery slots cannot be loaded",
                "description": "The delivery-slots partner API is not answering the storefront's health checks.",
            },
        },
        {
            "alert": "AddressLookupUnavailable",
            "expr": 'max(larder_partner_up{partner="address-lookup"}) == 0',
            "for": "2m",
            "labels": {"team": "larder", "severity": "page", "service": "address", "partner": "address-lookup"},
            "annotations": {
                "summary": "Address lookup is down at checkout",
                "description": "The address-lookup partner API is not answering; shoppers must type their address.",
            },
        },
        {
            "alert": "StorefrontDown",
            "expr": 'up{job="larder"} == 0',
            "for": "2m",
            "labels": {"team": "larder", "severity": "page", "service": "storefront"},
            "annotations": {"summary": "The storefront is not answering Prometheus scrapes"},
        },
    ],
}

SCRAPE_JOBS = """
# Larder storefront and the Alertmanager that pages its on-call.
- job_name: 'larder'
  scrape_interval: 15s
  kubernetes_sd_configs:
    - role: pod
      namespaces:
        names: [larder]
  relabel_configs:
    - source_labels: [__meta_kubernetes_pod_label_app, __meta_kubernetes_pod_container_port_name]
      separator: ";"
      regex: storefront;http
      action: keep
    - source_labels: [__meta_kubernetes_namespace]
      target_label: namespace
    - source_labels: [__meta_kubernetes_pod_name]
      target_label: pod
- job_name: 'alertmanager'
  scrape_interval: 30s
  static_configs:
    - targets:
        - prometheus-alertmanager.observe.svc:9093
"""

MAINTENANCE_SILENCE = {
    "matchers": [
        {"name": "team", "value": "larder", "isRegex": False, "isEqual": True},
        {"name": "service", "value": "warehouse", "isRegex": False, "isEqual": True},
    ],
    "createdBy": "lena.berg",
    "comment": "Warehouse scanner migration (CHG-2291): warehouse alerts are expected until the cut-over is signed off.",
}


def chart_values():
    with open(CHART / "values.yaml") as file:
        return yaml.safe_load(file)


def onboarding_values():
    """Helm values that add the shop's scrape jobs, rules and Alertmanager route to the observer."""
    base = chart_values()
    groups = list(base["serverFiles"]["alerting_rules.yml"]["groups"]) + [RULES]
    return {
        "extraScrapeConfigs": base["extraScrapeConfigs"].rstrip("\n") + "\n" + SCRAPE_JOBS,
        "serverFiles": {"alerting_rules.yml": {"groups": groups}},
        "alertmanager": {"config": ALERTMANAGER_CONFIG},
    }


class LarderApplication(KubernetesCommands, Application):
    app_id = "larder"
    metadata_file = HERE / "metadata.json"

    def __init__(self):
        super().__init__(self.metadata_file)
        self.load_app_json()
        self.kubectl = KubeCtl()
        self.frontend_service = "storefront"
        self.frontend_port = 8080
        self.helm_deploy = False
        self.onboarded_from_revision = None
        # The namespaces the agent's work spans, for the task description: the shop, the partner
        # APIs whose outages it is about, and the shared observability stack the alerting runs on.
        # Separate from ``namespaces``, which the conductor reads before deploy to put a Jaeger
        # ExternalName service in each -- one in observe would replace that namespace's real
        # Jaeger -- and which is therefore set only at the end of ``deploy()``, long after Harbor
        # has inspected this application to write the ticket.
        self.agent_namespaces = [self.namespace, PARTNERS_NS, OBSERVE_NS]

    def load_app_json(self):
        super().load_app_json()
        metadata = self.get_app_json()
        self.app_name = metadata["Name"]
        self.description = metadata["Desc"]

    # ------------------------------------------------------------------ manifests
    @staticmethod
    def _container(name, script, env=None, port=8080, probe=True, mount="/opt/larder", **extra):
        container = {
            "name": name,
            "image": PYTHON_IMAGE,
            "imagePullPolicy": "IfNotPresent",
            "command": ["python", "-u", f"{mount}/{script}"],
            "env": [{"name": k, "value": str(v)} for k, v in (env or {}).items()],
            "volumeMounts": [{"name": "runtime", "mountPath": mount, "readOnly": True}],
            "resources": {"requests": {"cpu": "20m", "memory": "48Mi"}, "limits": {"memory": "256Mi"}},
            **extra,
        }
        if port:
            container["ports"] = [{"name": "http", "containerPort": port}]
        if probe:
            container["readinessProbe"] = {"httpGet": {"path": "/healthz", "port": port}, "periodSeconds": 5}
        return container

    @staticmethod
    def _deployment(name, container, configmap, volumes=(), labels=None, namespace=None):
        labels = labels or {"app": name}
        return {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": name, "labels": labels, **({"namespace": namespace} if namespace else {})},
            "spec": {
                "replicas": 1,
                "selector": {"matchLabels": labels},
                "template": {
                    "metadata": {"labels": labels},
                    "spec": {
                        "containers": [container],
                        "volumes": [{"name": "runtime", "configMap": {"name": configmap}}, *volumes],
                    },
                },
            },
        }

    @staticmethod
    def _service(name, port=8080, namespace=None):
        return {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": name, **({"namespace": namespace} if namespace else {})},
            "spec": {"selector": {"app": name}, "ports": [{"name": "http", "port": port, "targetPort": port}]},
        }

    def partner_documents(self):
        docs = [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "sandbox-runtime", "namespace": PARTNERS_NS},
                "data": {"partner.py": (RUNTIME / "partner.py").read_text()},
            }
        ]
        for partner in PARTNERS:
            container = self._container("sandbox", "partner.py", {"PARTNER": partner}, mount="/opt/sandbox")
            docs.append(self._deployment(partner, container, "sandbox-runtime", namespace=PARTNERS_NS))
            docs.append(self._service(partner, namespace=PARTNERS_NS))
        return docs

    def shop_documents(self):
        runtime = {
            name: (RUNTIME / name).read_text()
            for name in ("storefront.py", "pager.py", "partner_desk.py", "catalog_import.py", "shopper.py")
        }
        pager = self._container("oncall-pager", "pager.py", {"PAGER_DB": "/data/pager.db", "ONCALL": "ana.ortiz"})
        pager["volumeMounts"].append({"name": "data", "mountPath": "/data"})
        desk = self._container("partner-desk", "partner_desk.py", {"DESK_DB": "/data/desk.db"})
        desk["volumeMounts"].append({"name": "data", "mountPath": "/data"})
        importer = self._container("catalog-import", "catalog_import.py", port=None, probe=False)
        shopper = self._container("shopper", "shopper.py", port=None, probe=False)
        return [
            {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "larder-runtime"}, "data": runtime},
            {
                "apiVersion": "v1",
                "kind": "PersistentVolumeClaim",
                "metadata": {"name": "oncall-pager-data"},
                "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}},
            },
            self._deployment("storefront", self._container("storefront", "storefront.py"), "larder-runtime"),
            self._service("storefront"),
            self._deployment(
                "oncall-pager",
                pager,
                "larder-runtime",
                [{"name": "data", "persistentVolumeClaim": {"claimName": "oncall-pager-data"}}],
            ),
            self._service("oncall-pager"),
            {
                "apiVersion": "v1",
                "kind": "PersistentVolumeClaim",
                "metadata": {"name": "partner-desk-data"},
                "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}},
            },
            self._deployment(
                "partner-desk",
                desk,
                "larder-runtime",
                [{"name": "data", "persistentVolumeClaim": {"claimName": "partner-desk-data"}}],
            ),
            self._service("partner-desk"),
            self._deployment(
                "shopper", shopper, "larder-runtime", labels={"app": "load-generator", "component": "shopper"}
            ),
            {
                "apiVersion": "batch/v1",
                "kind": "CronJob",
                "metadata": {"name": "catalog-import"},
                "spec": {
                    "schedule": "* * * * *",
                    "concurrencyPolicy": "Forbid",
                    "successfulJobsHistoryLimit": 3,
                    "failedJobsHistoryLimit": 3,
                    "jobTemplate": {
                        "spec": {
                            "backoffLimit": 0,
                            "activeDeadlineSeconds": 50,
                            "template": {
                                "metadata": {"labels": {"app": "catalog-import"}},
                                "spec": {
                                    "restartPolicy": "Never",
                                    "containers": [importer],
                                    "volumes": [{"name": "runtime", "configMap": {"name": "larder-runtime"}}],
                                },
                            },
                        }
                    },
                },
            },
        ]

    # ------------------------------------------------------------------ kubectl helpers
    def kube(self, namespace, *args, input_text=None, timeout=120, check=True):
        result = subprocess.run(
            ["kubectl", "-n", namespace, *args], input=input_text, capture_output=True, text=True, timeout=timeout
        )
        if check and result.returncode != 0:
            raise RuntimeError(f"kubectl -n {namespace} {' '.join(args)[:200]} failed: {result.stderr[-800:]}")
        return result.stdout

    def apply_documents(self, documents, namespace):
        self.kube(namespace, "apply", "-f", "-", input_text=yaml.safe_dump_all(documents, sort_keys=False))

    def raw_get(self, path, timeout=60):
        result = subprocess.run(["kubectl", "get", "--raw", path], capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            raise RuntimeError(f"GET {path} failed: {result.stderr[-500:]}")
        return json.loads(result.stdout or "null")

    def service_get(self, namespace, service, port, path):
        return self.raw_get(f"/api/v1/namespaces/{namespace}/services/{service}:{port}/proxy{path}")

    def http(self, url, method="GET", body=None, timeout=60):
        """One HTTP request from inside the pager pod (the API server's service proxy only does GET well)."""
        script = (
            "import json,sys,urllib.request,urllib.error\n"
            "a=json.load(sys.stdin)\n"
            "d=None if a['body'] is None else json.dumps(a['body']).encode()\n"
            "r=urllib.request.Request(a['url'],data=d,method=a['method'],headers={'Content-Type':'application/json'})\n"
            "try:\n"
            " with urllib.request.urlopen(r,timeout=a['timeout']) as x: c,t=x.status,x.read().decode()\n"
            "except urllib.error.HTTPError as e: c,t=e.code,e.read().decode()\n"
            "print(json.dumps({'code':c,'text':t}))\n"
        )
        out = self.kube(
            self.namespace,
            "exec",
            "-i",
            "deploy/oncall-pager",
            "-c",
            "oncall-pager",
            "--",
            "python",
            "-c",
            script,
            input_text=json.dumps({"url": url, "method": method, "body": body, "timeout": timeout}),
            timeout=timeout + 30,
        )
        reply = json.loads(out.strip().splitlines()[-1])
        try:
            reply["json"] = json.loads(reply["text"]) if reply["text"] else None
        except ValueError:
            reply["json"] = None
        return reply

    # ------------------------------------------------------------------ service APIs
    def pager(self, path):
        return self.service_get(self.namespace, "oncall-pager", 8080, path)

    def incidents(self, status="all"):
        return self.pager(f"/v1/incidents?status={status}")["incidents"]

    def incident(self, number):
        return self.pager(f"/v1/incidents/{number}")

    def notifications(self, limit=500):
        return self.pager(f"/v1/notifications?limit={limit}")["notifications"]

    def pages(self):
        return self.pager("/v1/pages")["pages"]

    def pager_post(self, path, body):
        return self.http(f"http://oncall-pager:8080{path}", "POST", body)

    def desk(self, path):
        return self.service_get(self.namespace, "partner-desk", 8080, path)

    def cases(self, status="all"):
        return self.desk(f"/v1/cases?status={status}")["cases"]

    def case(self, number):
        return self.desk(f"/v1/cases/{number}")

    def desk_post(self, path, body):
        return self.http(f"http://partner-desk:8080{path}", "POST", body)

    def alertmanager(self, path):
        return self.service_get(OBSERVE_NS, AM_SERVICE, 9093, path)

    def am_alerts(self):
        return self.alertmanager("/api/v2/alerts?silenced=true&inhibited=true&active=true&unprocessed=true")

    def am_silences(self):
        return self.alertmanager("/api/v2/silences")

    def am_post_alerts(self, alerts):
        return self.http(f"http://{AM_SERVICE}.{OBSERVE_NS}.svc:9093/api/v2/alerts", "POST", alerts)

    def am_post_silence(self, silence):
        return self.http(f"http://{AM_SERVICE}.{OBSERVE_NS}.svc:9093/api/v2/silences", "POST", silence)

    def am_metrics(self):
        result = subprocess.run(
            ["kubectl", "get", "--raw", f"/api/v1/namespaces/{OBSERVE_NS}/services/{AM_SERVICE}:9093/proxy/metrics"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        out = {}
        for line in result.stdout.splitlines():
            if line.startswith("alertmanager_") or line.startswith("process_start_time_seconds"):
                name, _, value = line.rpartition(" ")
                with contextlib.suppress(ValueError):
                    out[name] = float(value)
        return out

    def prometheus(self, path):
        return self.service_get(OBSERVE_NS, PROM_SERVICE, 80, path)

    def prom_alerts(self):
        """Pending and firing alerts of the shop's rules, as Prometheus reports them."""
        return [a for a in self.prometheus("/api/v1/alerts")["data"]["alerts"] if a["labels"].get("team") == "larder"]

    def am_pod(self):
        return json.loads(self.kube(OBSERVE_NS, "get", "pod", AM_POD, "-o", "json"))

    def am_container(self):
        statuses = self.am_pod().get("status", {}).get("containerStatuses") or []
        return next((s for s in statuses if s["name"] == "alertmanager"), {})

    def scale_partner(self, name, replicas, wait=True):
        self.kube(PARTNERS_NS, "scale", f"deployment/{name}", f"--replicas={replicas}")
        if wait and replicas:
            self.kube(PARTNERS_NS, "rollout", "status", f"deployment/{name}", "--timeout=180s", timeout=200)

    # ------------------------------------------------------------------ observer
    def helm(self, *args, timeout=600):
        result = subprocess.run(["helm", *args], capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0:
            raise RuntimeError(f"helm {' '.join(args[:3])} failed: {result.stderr[-1500:]}")
        return result.stdout

    def helm_revision(self):
        history = json.loads(self.helm("history", RELEASE, "-n", OBSERVE_NS, "-o", "json", "--max", "1"))
        return history[-1]["revision"] if history else None

    def upgrade_observer(self, values):
        # The values file lives only as long as the upgrade: it is written in the task container,
        # which the agent also runs in, and nothing should outlive the call that needs it.
        with tempfile.TemporaryDirectory() as workspace:
            path = Path(workspace) / "values.yaml"
            path.write_text(yaml.safe_dump(values, sort_keys=False))
            for attempt in range(3):
                try:
                    # an agent may have patched the StatefulSet with kubectl: take its fields back
                    self.helm(
                        "upgrade",
                        RELEASE,
                        str(CHART),
                        "-n",
                        OBSERVE_NS,
                        "--reuse-values",
                        "-f",
                        str(path),
                        "--force-conflicts",
                    )
                    break
                except RuntimeError:
                    if attempt == 2:
                        raise
                    time.sleep(20)
        self.wait_alertmanager()

    def wait_alertmanager(self, timeout=420):
        self.kube(
            OBSERVE_NS,
            "rollout",
            "status",
            f"statefulset/{AM_STATEFULSET}",
            f"--timeout={timeout}s",
            timeout=timeout + 20,
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self.alertmanager("/api/v2/status")["cluster"]["status"] == "ready":
                    return
            except Exception:
                pass
            time.sleep(5)
        raise RuntimeError("Alertmanager did not become ready")

    def wait_rules(self, timeout=300):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                groups = self.prometheus("/api/v1/rules")["data"]["groups"]
                targets = self.prometheus("/api/v1/targets?state=active")["data"]["activeTargets"]
                if any(g["name"] == "larder" for g in groups) and any(
                    t["labels"].get("job") == "larder" and t["health"] == "up" for t in targets
                ):
                    return
            except Exception:
                pass
            time.sleep(10)
        raise RuntimeError("Prometheus did not load the larder rules and target")

    def onboard_alerting(self):
        self.onboarded_from_revision = self.helm_revision()
        self.upgrade_observer(onboarding_values())

    def restore_observer(self):
        """Roll the observer back to the release before onboarding and give Alertmanager fresh storage."""
        try:
            if self.onboarded_from_revision:
                self.helm("rollback", RELEASE, str(self.onboarded_from_revision), "-n", OBSERVE_NS, "--force-conflicts")
            else:
                self.helm("upgrade", RELEASE, str(CHART), "-n", OBSERVE_NS, "--reset-values", "--force-conflicts")
        except RuntimeError as exc:
            self.logger.warning(f"[larder] could not restore the observer release: {exc}")
        try:
            # Helm does not own fields the chart leaves empty, so undo resources set by hand
            self.kube(
                OBSERVE_NS,
                "patch",
                "statefulset",
                AM_STATEFULSET,
                "--type=json",
                "-p",
                json.dumps([{"op": "replace", "path": "/spec/template/spec/containers/0/resources", "value": {}}]),
                check=False,
            )
            self.kube(OBSERVE_NS, "scale", f"statefulset/{AM_STATEFULSET}", "--replicas=0")
            self.kube(OBSERVE_NS, "wait", "--for=delete", f"pod/{AM_POD}", "--timeout=120s", timeout=140, check=False)
            self.kube(
                OBSERVE_NS,
                "delete",
                "pvc",
                AM_PVC,
                "--ignore-not-found",
                "--wait=true",
                "--timeout=120s",
                timeout=140,
                check=False,
            )
            self.kube(OBSERVE_NS, "scale", f"statefulset/{AM_STATEFULSET}", "--replicas=1")
            self.wait_alertmanager()
        except Exception as exc:
            self.logger.warning(f"[larder] could not reset Alertmanager storage: {exc}")

    # ------------------------------------------------------------------ lifecycle
    def deploy(self):
        for namespace in (self.namespace, PARTNERS_NS):
            if not self.kube(namespace, "get", "namespace", namespace, "--ignore-not-found", "-o", "name").strip():
                self.kube(namespace, "create", "namespace", namespace)
        self.apply_documents(self.partner_documents(), PARTNERS_NS)
        self.apply_documents(self.shop_documents(), self.namespace)
        for partner in PARTNERS:
            self.kube(PARTNERS_NS, "rollout", "status", f"deployment/{partner}", "--timeout=300s", timeout=320)
        for name in ("storefront", "oncall-pager", "partner-desk", "shopper"):
            self.kube(self.namespace, "rollout", "status", f"deployment/{name}", "--timeout=300s", timeout=320)
        self.onboard_alerting()
        self.wait_rules()
        self.am_post_silence(
            {**MAINTENANCE_SILENCE, "startsAt": _iso(time.time() - 60), "endsAt": _iso(time.time() + 8 * 3600)}
        )
        # The agent works in both namespaces. Set only now: the conductor computes the namespaces for its
        # Jaeger ExternalName services before deploy(), and those must not replace observe's real Jaeger.
        self.namespaces = [self.namespace, OBSERVE_NS]

    def start_workload(self):
        """The shoppers are deployed with the shop."""

    def stop_workload(self):
        self.kube(self.namespace, "scale", "deployment/shopper", "--replicas=0", check=False)

    def cleanup(self):
        self.restore_observer()
        for namespace in (self.namespace, PARTNERS_NS):
            subprocess.run(
                ["kubectl", "delete", "namespace", namespace, "--ignore-not-found", "--wait=true", "--timeout=300s"],
                capture_output=True,
                text=True,
                timeout=320,
            )
        if hasattr(self, "namespaces"):
            del self.namespaces


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))
