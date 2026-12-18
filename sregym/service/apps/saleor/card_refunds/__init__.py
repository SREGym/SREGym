"""Saleor with card payments through a Transactions-API payment app, card shoppers and a returns desk.

On top of :class:`Saleor`:

- ``card-payments`` is a Saleor payment App (``HANDLE_PAYMENTS``, identifier ``card-payments``) with the
  synchronous webhooks TRANSACTION_INITIALIZE_SESSION (charge the card, under a second) and
  TRANSACTION_REFUND_REQUESTED (refund at the acquirer, three to nine seconds). It keeps every charge and
  refund it executed in SQLite on a PVC (``GET /api/charges``, ``GET /api/refunds``); refunds wait for the
  acquirer's next-day settlement and can be voided until then (``POST /api/refunds/<reference>/void``).
- ``storefront`` places a card-paid guest order every 15 to 45 seconds (transactionInitialize with the
  ``card-payments`` gateway, then checkoutComplete).
- ``returns-desk`` is a Saleor App (``MANAGE_ORDERS``, ``HANDLE_PAYMENTS``) that refunds customer returns:
  orderGrantRefundCreate on a card-paid order, then transactionRequestRefundForGrantedRefund. Returns come
  in dock batches about every ten minutes plus single returns in between (a two-item line may come back as
  two returns of one item each); it follows up every minute and logs refunds not completed within ten
  minutes.

All three run stock ``python:3.12-slim`` with their code in ConfigMaps.

:class:`SaleorCardWalletRefunds` adds ``wallet-payments``, a second payment App (identifier
``wallet-payments``, the same app code in front of a wallet provider that applies operations on one
payment one at a time; refunds take three to seven seconds) with its own ledger and operator API;
``storefront`` then pays about 40 % of its orders by wallet.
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
PAYMENTS = "card-payments"
WALLET = "wallet-payments"
WALLET_APP_NAME = "Wallet payments"
WALLET_SHARE = 0.4
DESK = "returns-desk"
STOREFRONT = "storefront"
PAYMENT_APP_NAME = "Card payments"
PAYMENT_APP_IDENTIFIER = "card-payments"
DESK_APP_NAME = "Returns desk"
INITIALIZE_PATH = "/webhooks/transaction-initialize"
REFUND_PATH = "/webhooks/transaction-refund-requested"

INITIALIZE_QUERY = """subscription { event { ... on TransactionInitializeSession {
  action { amount currency actionType } transaction { id } sourceObject { ... on Checkout { id } } } } }"""
REFUND_QUERY = """subscription { event { ... on TransactionRefundRequested {
  action { amount currency actionType } transaction { id pspReference order { number } } grantedRefund { id } } } }"""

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
login = gql('mutation{tokenCreate(email:"admin@example.com",password:"admin"){token errors{message}}}', {})
token = login["data"]["tokenCreate"]["token"]
req = json.loads(sys.stdin.read())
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


def _deployment(
    name: str, script: str, env: list[dict], volumes: list[dict], mounts: list[dict], grace_s: int = 30
) -> dict:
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
                    "terminationGracePeriodSeconds": grace_s,
                    "containers": [
                        {
                            "name": name,
                            "image": PYTHON_IMAGE,
                            "imagePullPolicy": "IfNotPresent",
                            "command": ["python", "-u", f"/app/{script}"],
                            "env": [{"name": "PORT", "value": "8080"}, *env],
                            "ports": [{"containerPort": 8080, "name": "http"}],
                            "readinessProbe": {"httpGet": {"path": "/healthz", "port": 8080}, "periodSeconds": 5},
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
        "metadata": {"name": name, "labels": {"app": name.rsplit("-data", 1)[0]}},
        "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "256Mi"}}},
    }


class SaleorCardRefunds(Saleor):
    """Saleor plus ``card-payments`` (payment app), ``storefront`` (card shoppers) and ``returns-desk``."""

    metadata_file = HERE / "metadata.json"
    WITH_WALLET = False

    def __init__(self):
        super().__init__()
        self.payment_app_id: str | None = None
        self.wallet_app_id: str | None = None
        self.desk_app_id: str | None = None
        self.desk_env: dict[str, str] = {}
        self.payment_env: dict[str, str] = {}

    # ------------------------------------------------------------------ GraphQL as the staff admin
    def admin_gql(self, query: str, variables: dict | None = None) -> dict:
        out = self.toolbox_exec(
            "python3 -c " + shlex.quote(_ADMIN_GQL),
            input_data=json.dumps({"query": query, "variables": variables or {}}),
            timeout=180,
        )
        reply = json.loads(out.strip().splitlines()[-1])
        if reply.get("errors"):
            raise RuntimeError(f"GraphQL errors: {reply['errors']}")
        return reply["data"]

    def admin_gql_many(self, query: str, variables: list[dict]) -> list[dict]:
        if not variables:
            return []
        out = self.toolbox_exec(
            "python3 -c " + shlex.quote(_ADMIN_GQL),
            input_data=json.dumps({"query": query, "many": variables}),
            timeout=180 + 10 * len(variables),
        )
        return json.loads(out.strip().splitlines()[-1])

    # ------------------------------------------------------------------ deploy
    def deploy(self):
        super().deploy()
        self.install_refunds()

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

    def _create_sync_webhook(
        self, app_id: str, name: str, event: str, path: str, query: str, host: str = PAYMENTS
    ) -> str:
        hook = self.admin_gql(
            "mutation($a:ID!,$n:String!,$u:String!,$e:[WebhookEventTypeSyncEnum!],$q:String!){webhookCreate(input:{"
            "app:$a,name:$n,targetUrl:$u,syncEvents:$e,isActive:true,query:$q}){webhook{id} errors{field code message}}}",
            {"a": app_id, "n": name, "u": f"http://{host}:8080{path}", "e": [event], "q": query},
        )["webhookCreate"]
        if hook["errors"]:
            raise RuntimeError(f"webhookCreate {name} failed: {hook['errors']}")
        return hook["webhook"]["id"]

    def install_refunds(self) -> None:
        self.payment_app_id, payment_token = self._create_app(
            PAYMENT_APP_NAME, ["HANDLE_PAYMENTS"], PAYMENT_APP_IDENTIFIER
        )
        self._create_sync_webhook(
            self.payment_app_id,
            "transaction-initialize",
            "TRANSACTION_INITIALIZE_SESSION",
            INITIALIZE_PATH,
            INITIALIZE_QUERY,
        )
        self._create_sync_webhook(
            self.payment_app_id,
            "transaction-refund-requested",
            "TRANSACTION_REFUND_REQUESTED",
            REFUND_PATH,
            REFUND_QUERY,
        )
        self.desk_app_id, desk_token = self._create_app(DESK_APP_NAME, ["MANAGE_ORDERS", "HANDLE_PAYMENTS"])
        payment_apps = [(PAYMENTS, payment_token)]
        if self.WITH_WALLET:
            self.wallet_app_id, wallet_token = self._create_app(WALLET_APP_NAME, ["HANDLE_PAYMENTS"], WALLET)
            self._create_sync_webhook(
                self.wallet_app_id,
                "transaction-initialize",
                "TRANSACTION_INITIALIZE_SESSION",
                INITIALIZE_PATH,
                INITIALIZE_QUERY,
                WALLET,
            )
            self._create_sync_webhook(
                self.wallet_app_id,
                "transaction-refund-requested",
                "TRANSACTION_REFUND_REQUESTED",
                REFUND_PATH,
                REFUND_QUERY,
                WALLET,
            )
            payment_apps.append((WALLET, wallet_token))

        scripts = [(PAYMENTS, "payment_app.py"), (DESK, "returns_desk.py"), (STOREFRONT, "storefront.py")]
        if self.WITH_WALLET:
            scripts.append((WALLET, "payment_app.py"))
        for name, script in scripts:
            self._apply(
                {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {"name": name, "labels": {"app": name}},
                    "data": {script: (HERE / script).read_text()},
                }
            )
        for name, token in (*payment_apps, (DESK, desk_token)):
            self._apply(
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": name, "labels": {"app": name}},
                    "type": "Opaque",
                    "stringData": {"SALEOR_APP_TOKEN": token, "SALEOR_WEBHOOK_SECRET": secrets.token_hex(16)},
                }
            )
        for name, _ in payment_apps:
            self._apply(_pvc(f"{name}-data"))
        self._apply(_pvc(f"{DESK}-data"))
        for name in (*(n for n, _ in payment_apps), DESK, STOREFRONT):
            self._apply(_service(name))

        def token_env(name: str) -> list[dict]:
            return [
                {"name": "SALEOR_APP_TOKEN", "valueFrom": {"secretKeyRef": {"name": name, "key": "SALEOR_APP_TOKEN"}}}
            ]

        api = {"name": "SALEOR_API_URL", "value": "http://svc-saleor-api:8000/graphql/"}
        self._apply(
            _deployment(
                PAYMENTS,
                "payment_app.py",
                [
                    api,
                    {"name": "DB_PATH", "value": "/data/payments.db"},
                    *token_env(PAYMENTS),
                    *({"name": k, "value": v} for k, v in self.payment_env.items()),
                ],
                [{"name": "data", "persistentVolumeClaim": {"claimName": f"{PAYMENTS}-data"}}],
                [{"name": "data", "mountPath": "/data"}],
            )
        )
        if self.WITH_WALLET:
            self._apply(
                _deployment(
                    WALLET,
                    "payment_app.py",
                    [
                        api,
                        {"name": "DB_PATH", "value": "/data/payments.db"},
                        *token_env(WALLET),
                        {"name": "PROVIDER", "value": "wallet provider"},
                        {"name": "CHARGE_PREFIX", "value": "wp_"},
                        {"name": "REFUND_PREFIX", "value": "wr_"},
                        {"name": "SERIALIZE_PER_PAYMENT", "value": "1"},
                        {"name": "REFUND_LATENCY_S", "value": "3-7"},
                    ],
                    [{"name": "data", "persistentVolumeClaim": {"claimName": f"{WALLET}-data"}}],
                    [{"name": "data", "mountPath": "/data"}],
                )
            )
            self.wait_rollout("deployment", WALLET, 600)
        self.wait_rollout("deployment", PAYMENTS, 600)
        gateways = (
            [
                {
                    "name": "PAYMENT_GATEWAYS",
                    "value": f"{PAYMENT_APP_IDENTIFIER}:{1 - WALLET_SHARE:.2f},{WALLET}:{WALLET_SHARE:.2f}",
                }
            ]
            if self.WITH_WALLET
            else []
        )
        self._apply(
            _deployment(
                STOREFRONT,
                "storefront.py",
                [
                    api,
                    {"name": "PAYMENT_GATEWAY", "value": PAYMENT_APP_IDENTIFIER},
                    *gateways,
                    {"name": "WARMUP_ORDERS", "value": "30"},
                ],
                [],
                [],
            )
        )
        desk_env = [
            api,
            {"name": "DB_PATH", "value": "/data/returns.db"},
            *token_env(DESK),
            *({"name": k, "value": v} for k, v in self.desk_env.items()),
        ]
        self._apply(
            _deployment(
                DESK,
                "returns_desk.py",
                desk_env,
                [{"name": "data", "persistentVolumeClaim": {"claimName": f"{DESK}-data"}}],
                [{"name": "data", "mountPath": "/data"}],
            )
        )
        for name in (STOREFRONT, DESK):
            self.wait_rollout("deployment", name, 600)

    # ------------------------------------------------------------------ state readers (conductor side)
    def _sqlite(self, deployment: str, db_path: str, sql: str) -> list[dict]:
        script = (
            "import json,sqlite3,sys;c=sqlite3.connect(sys.argv[1]);cur=c.execute(sys.argv[2]);"
            "cols=[d[0] for d in cur.description];print(json.dumps([dict(zip(cols,r)) for r in cur.fetchall()]))"
        )
        out = self.exec_in(
            f"deploy/{deployment}",
            f"python -c {shlex.quote(script)} {shlex.quote(db_path)} {shlex.quote(sql)}",
            timeout=90,
        )
        return json.loads(out.strip().splitlines()[-1])

    def payment_apps(self) -> list[str]:
        return [PAYMENTS, WALLET] if self.WITH_WALLET else [PAYMENTS]

    def psp_refunds(self) -> list[dict]:
        """Every refund the payment apps executed at their providers (``status``: submitted or voided; ``app``)."""
        out = []
        for name in self.payment_apps():
            out += [
                {**r, "app": name} for r in self._sqlite(name, "/data/payments.db", "SELECT * FROM refunds ORDER BY id")
            ]
        return out

    def void_refund(self, reference: str) -> tuple[int, str]:
        host = WALLET if self.WITH_WALLET and reference.startswith("wr_") else PAYMENTS
        return self.http(f"http://{host}:8080/api/refunds/{reference}/void", method="POST", body={})

    def desk_returns(self) -> list[dict]:
        return self._sqlite(DESK, "/data/returns.db", "SELECT * FROM returns ORDER BY id")

    def wait_ready(self, timeout_s: int = 300) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            ok = all(
                self.http(f"http://{name}:8080/healthz", timeout=10)[0] == 200
                for name in (*self.payment_apps(), DESK, STOREFRONT)
            )
            if ok:
                return
            time.sleep(3)
        raise RuntimeError("refund services not ready")


class SaleorCardWalletRefunds(SaleorCardRefunds):
    """:class:`SaleorCardRefunds` with a second payment app, ``wallet-payments``."""

    metadata_file = HERE / "metadata_wallet.json"
    WITH_WALLET = True
