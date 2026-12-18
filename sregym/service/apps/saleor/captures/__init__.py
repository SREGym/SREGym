"""Saleor with card payments that are authorized at checkout and captured later by the acquirer.

On top of :class:`Saleor`:

- ``card-acquirer`` is the card acquirer's sandbox gateway: authorizations, captures, voids and refunds,
  with its own ledger in SQLite on a PVC (``GET /v1/authorizations``, ``/v1/captures``, ``/v1/refunds``,
  ``/v1/notifications``). After its risk review (45 to 75 s) a capture run every two minutes captures the
  released authorizations; every capture is notified to the merchant twice (``capture.succeeded`` at once,
  ``capture.receipt`` one and a half to four seconds later). Undeliverable notifications are retried
  every five seconds.
- ``card-payments`` is a Saleor payment App (``HANDLE_PAYMENTS``, identifier ``card-payments``): the
  synchronous TRANSACTION_INITIALIZE_SESSION / CHARGE / CANCELATION / REFUND webhooks call the acquirer,
  and its notification endpoint reports captures to Saleor (transactionEventReport CHARGE_SUCCESS) and
  stores the receipt on the transaction (transactionUpdate: metadata and the receipt link).
- ``storefront`` places a card order every 15 to 45 seconds (transactionInitialize AUTHORIZATION, then
  checkoutComplete).
- ``dispatch`` is the warehouse's Saleor App (``MANAGE_ORDERS``, ``MANAGE_PRODUCTS``): every minute it
  ships the captured card orders (orderFulfill) and keeps its shipments in SQLite on a PVC; orders not
  captured fifteen minutes after they were placed are reported on hold. Each packing slip carries the
  acquirer's receipt reference from the order's transaction; a shipment whose payment still has no
  receipt two minutes on is reported and listed at ``GET /receipts`` until it does.

All four run stock ``python:3.12-slim`` with their code in ConfigMaps.
"""

from __future__ import annotations

import json
import secrets
import shlex
import time
from pathlib import Path

from sregym.service.apps.saleor.application import Saleor

HERE = Path(__file__).parent
PYTHON_IMAGE = "python:3.12-slim"
ACQUIRER = "card-acquirer"
PAYMENTS = "card-payments"
DISPATCH = "dispatch"
STOREFRONT = "storefront"
PAYMENT_APP_NAME = "Card payments"
PAYMENT_APP_IDENTIFIER = "card-payments"
DISPATCH_APP_NAME = "Dispatch"
SERVICES = (ACQUIRER, PAYMENTS, DISPATCH, STOREFRONT)

_TX = "transaction { id pspReference }"
WEBHOOKS = (
    (
        "transaction-initialize",
        "TRANSACTION_INITIALIZE_SESSION",
        "/webhooks/transaction-initialize",
        "subscription { event { ... on TransactionInitializeSession { action { amount currency actionType } "
        "transaction { id } sourceObject { ... on Checkout { id } } } } }",
    ),
    (
        "transaction-charge-requested",
        "TRANSACTION_CHARGE_REQUESTED",
        "/webhooks/transaction-charge-requested",
        "subscription { event { ... on TransactionChargeRequested { action { amount currency actionType } "
        + _TX
        + " } } }",
    ),
    (
        "transaction-cancel-requested",
        "TRANSACTION_CANCELATION_REQUESTED",
        "/webhooks/transaction-cancel-requested",
        "subscription { event { ... on TransactionCancelationRequested { action { amount currency actionType } "
        + _TX
        + " } } }",
    ),
    (
        "transaction-refund-requested",
        "TRANSACTION_REFUND_REQUESTED",
        "/webhooks/transaction-refund-requested",
        "subscription { event { ... on TransactionRefundRequested { action { amount currency actionType } "
        + _TX
        + " grantedRefund { id } } } }",
    ),
)

_ADMIN_GQL = r"""
import json, sys, urllib.request
URL = "http://svc-saleor-api:8000/graphql/"
def gql(q, v, token=None):
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    r = urllib.request.Request(URL, data=json.dumps({"query": q, "variables": v}).encode(), headers=h)
    with urllib.request.urlopen(r, timeout=90) as resp:
        return json.loads(resp.read())
req = json.loads(sys.stdin.read())
token = req.get("token")
if not token:
    login = gql('mutation{tokenCreate(email:"admin@example.com",password:"admin"){token errors{message}}}', {})
    token = login["data"]["tokenCreate"]["token"]
if req.get("many") is not None:
    print(json.dumps([gql(req["query"], v, token) for v in req["many"]]))
else:
    print(json.dumps(gql(req["query"], req.get("variables") or {}, token)))
"""


def _service(name: str) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": name, "labels": {"app": name}},
        "spec": {"selector": {"app": name}, "ports": [{"name": "http", "port": 8080, "targetPort": 8080}]},
    }


def _deployment(name: str, script: str, env: list[dict], volumes: list[dict], mounts: list[dict]) -> dict:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "labels": {"app": name}},
        "spec": {
            "replicas": 1,
            "strategy": {"type": "Recreate"},
            "selector": {"matchLabels": {"app": name}},
            "template": {
                "metadata": {
                    "labels": {"app": name},
                    "annotations": {"prometheus.io/scrape": "true", "prometheus.io/port": "8080"},
                },
                "spec": {
                    "automountServiceAccountToken": False,
                    "terminationGracePeriodSeconds": 30,
                    "containers": [
                        {
                            "name": name,
                            "image": PYTHON_IMAGE,
                            "imagePullPolicy": "IfNotPresent",
                            "command": ["python", "-u", f"/app/{script}"],
                            "env": [{"name": "PORT", "value": "8080"}, *env],
                            "ports": [{"containerPort": 8080, "name": "http"}],
                            "readinessProbe": {
                                "httpGet": {"path": "/healthz", "port": 8080},
                                "initialDelaySeconds": 5,
                                "periodSeconds": 2,
                            },
                            "livenessProbe": {
                                "httpGet": {"path": "/healthz", "port": 8080},
                                "periodSeconds": 10,
                                "failureThreshold": 6,
                            },
                            "resources": {
                                "requests": {"cpu": "50m", "memory": "64Mi"},
                                "limits": {"cpu": "500m", "memory": "256Mi"},
                            },
                            "volumeMounts": [{"name": "app", "mountPath": "/app", "readOnly": True}, *mounts],
                        }
                    ],
                    "volumes": [{"name": "app", "configMap": {"name": name}}, *volumes],
                },
            },
        },
    }


def _pvc(name: str) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": f"{name}-data", "labels": {"app": name}},
        "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "256Mi"}}},
    }


def _secret_env(secret: str, *keys: str) -> list[dict]:
    return [{"name": k, "valueFrom": {"secretKeyRef": {"name": secret, "key": k}}} for k in keys]


class SaleorCaptures(Saleor):
    """Saleor plus ``card-acquirer``, ``card-payments`` (payment app), ``storefront`` and ``dispatch``."""

    metadata_file = HERE / "metadata.json"

    def __init__(self):
        super().__init__()
        self.payment_app_id: str | None = None
        self.dispatch_app_id: str | None = None

    # ------------------------------------------------------------------ GraphQL
    def _gql(self, payload: dict, timeout: float) -> str:
        out = self.toolbox_exec(
            "python3 -c " + shlex.quote(_ADMIN_GQL), input_data=json.dumps(payload), timeout=timeout
        )
        return out.strip().splitlines()[-1]

    def admin_gql(self, query: str, variables: dict | None = None, token: str | None = None) -> dict:
        """GraphQL as the staff admin (or with ``token``, e.g. an app token); raises on top-level errors."""
        reply = json.loads(self._gql({"query": query, "variables": variables or {}, "token": token}, 180))
        if reply.get("errors"):
            raise RuntimeError(f"GraphQL errors: {reply['errors']}")
        return reply["data"]

    def admin_gql_many(self, query: str, variables: list[dict], token: str | None = None) -> list[dict]:
        if not variables:
            return []
        return json.loads(self._gql({"query": query, "many": variables, "token": token}, 180 + 10 * len(variables)))

    def secret_value(self, name: str, key: str) -> str:
        import base64

        out = self.kubectl.exec_command_checked(
            f"kubectl get secret {name} -n {self.namespace} -o jsonpath={{.data.{key}}}", timeout=60
        )
        return base64.b64decode(out.strip()).decode()

    # ------------------------------------------------------------------ deploy
    def deploy(self):
        super().deploy()
        self.install_card_payments()

    def _apply(self, manifest: dict) -> None:
        self.kubectl.exec_command_checked(
            f"kubectl apply -n {self.namespace} -f -", input_data=json.dumps(manifest), timeout=120
        )

    def _create_app(self, name: str, permissions: list[str], identifier: str | None = None) -> tuple[str, str]:
        ident = ",identifier:$i" if identifier else ""
        decl = ",$i:String" if identifier else ""
        result = self.admin_gql(
            f"mutation($n:String!,$p:[PermissionEnum!]{decl}){{appCreate(input:{{name:$n,permissions:$p{ident}}})"
            "{authToken app{id} errors{field code message}}}",
            {"n": name, "p": permissions, **({"i": identifier} if identifier else {})},
        )["appCreate"]
        if result["errors"]:
            raise RuntimeError(f"appCreate {name} failed: {result['errors']}")
        return result["app"]["id"], result["authToken"]

    def _create_sync_webhook(self, app_id: str, name: str, event: str, path: str, query: str) -> str:
        hook = self.admin_gql(
            "mutation($a:ID!,$n:String!,$u:String!,$e:[WebhookEventTypeSyncEnum!],$q:String!){webhookCreate(input:{"
            "app:$a,name:$n,targetUrl:$u,syncEvents:$e,isActive:true,query:$q}){webhook{id} errors{field code message}}}",
            {"a": app_id, "n": name, "u": f"http://{PAYMENTS}:8080{path}", "e": [event], "q": query},
        )["webhookCreate"]
        if hook["errors"]:
            raise RuntimeError(f"webhookCreate {name} failed: {hook['errors']}")
        return hook["webhook"]["id"]

    def authorize_at_checkout(self, channel: str = "default-channel") -> None:
        """Card checkouts authorize only; the acquirer captures later."""
        cid = self.admin_gql("query($s:String!){channel(slug:$s){id}}", {"s": channel})["channel"]["id"]
        out = self.admin_gql(
            "mutation($id:ID!){channelUpdate(id:$id,input:{paymentSettings:{defaultTransactionFlowStrategy:"
            "AUTHORIZATION}}){errors{field code message}}}",
            {"id": cid},
        )["channelUpdate"]
        if out["errors"]:
            raise RuntimeError(f"channelUpdate failed: {out['errors']}")

    def install_card_payments(self) -> None:
        self.authorize_at_checkout()
        self.payment_app_id, payment_token = self._create_app(
            PAYMENT_APP_NAME, ["HANDLE_PAYMENTS"], PAYMENT_APP_IDENTIFIER
        )
        for name, event, path, query in WEBHOOKS:
            self._create_sync_webhook(self.payment_app_id, name, event, path, query)
        self.dispatch_app_id, dispatch_token = self._create_app(DISPATCH_APP_NAME, ["MANAGE_ORDERS", "MANAGE_PRODUCTS"])
        notify_secret = secrets.token_hex(24)

        scripts = {
            ACQUIRER: "acquirer.py",
            PAYMENTS: "payment_app.py",
            DISPATCH: "dispatch.py",
            STOREFRONT: "storefront.py",
        }
        for name, script in scripts.items():
            self._apply(
                {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {"name": name, "labels": {"app": name}},
                    "data": {script: (HERE / script).read_text()},
                }
            )
        secret_data = {
            ACQUIRER: {"NOTIFY_SECRET": notify_secret},
            PAYMENTS: {"SALEOR_APP_TOKEN": payment_token, "ACQUIRER_NOTIFY_SECRET": notify_secret},
            DISPATCH: {"SALEOR_APP_TOKEN": dispatch_token},
        }
        for name, data in secret_data.items():
            self._apply(
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": name, "labels": {"app": name}},
                    "type": "Opaque",
                    "stringData": data,
                }
            )
        for name in (ACQUIRER, DISPATCH):
            self._apply(_pvc(name))
        for name in SERVICES:
            self._apply(_service(name))

        api = {"name": "SALEOR_API_URL", "value": "http://svc-saleor-api:8000/graphql/"}
        data_volume = lambda name: [{"name": "data", "persistentVolumeClaim": {"claimName": f"{name}-data"}}]  # noqa: E731
        data_mount = [{"name": "data", "mountPath": "/data"}]
        self._apply(
            _deployment(
                ACQUIRER,
                "acquirer.py",
                [
                    {"name": "DB_PATH", "value": "/data/acquirer.db"},
                    {"name": "NOTIFY_URL", "value": f"http://{PAYMENTS}:8080/acquirer/notifications"},
                    *_secret_env(ACQUIRER, "NOTIFY_SECRET"),
                ],
                data_volume(ACQUIRER),
                data_mount,
            )
        )
        self._apply(
            _deployment(
                PAYMENTS,
                "payment_app.py",
                [
                    api,
                    {"name": "ACQUIRER_URL", "value": f"http://{ACQUIRER}:8080"},
                    *_secret_env(PAYMENTS, "SALEOR_APP_TOKEN", "ACQUIRER_NOTIFY_SECRET"),
                ],
                [],
                [],
            )
        )
        for name in (ACQUIRER, PAYMENTS):
            self.wait_rollout("deployment", name, 600)
        self._apply(
            _deployment(
                STOREFRONT,
                "storefront.py",
                [
                    api,
                    {"name": "PAYMENT_GATEWAY", "value": PAYMENT_APP_IDENTIFIER},
                    {"name": "WARMUP_ORDERS", "value": "6"},
                ],
                [],
                [],
            )
        )
        self._apply(
            _deployment(
                DISPATCH,
                "dispatch.py",
                [api, {"name": "DB_PATH", "value": "/data/dispatch.db"}, *_secret_env(DISPATCH, "SALEOR_APP_TOKEN")],
                data_volume(DISPATCH),
                data_mount,
            )
        )
        for name in (STOREFRONT, DISPATCH):
            self.wait_rollout("deployment", name, 600)

    # ------------------------------------------------------------------ state readers (conductor side)
    def _get_json(self, url: str, attempts: int = 8) -> list | dict:
        """GET with retries: a component may be restarting (rollout) when the grader reads it."""
        status, body = 0, ""
        for attempt in range(attempts):
            status, body = self.http(url, timeout=60)
            if status == 200:
                return json.loads(body)
            time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"GET {url}: HTTP {status} {body[:200]}")

    def acquirer(self, path: str) -> list | dict:
        return self._get_json(f"http://{ACQUIRER}:8080{path}")

    def acquirer_post(self, path: str, body: dict | None = None) -> tuple[int, dict]:
        status, text = self.http(f"http://{ACQUIRER}:8080{path}", method="POST", body=body or {}, timeout=60)
        try:
            return status, json.loads(text)
        except ValueError:
            return status, {"raw": text[:300]}

    def shipments(self) -> list[dict]:
        return self._get_json(f"http://{DISPATCH}:8080/shipments")

    def wait_ready(self, timeout_s: int = 300) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if all(self.http(f"http://{name}:8080/healthz", timeout=10)[0] == 200 for name in SERVICES):
                return
            time.sleep(3)
        raise RuntimeError("card payment services not ready")
