"""Saleor refund queries, worker controls and reference ledger operations."""

import base64
import json
import logging
import shlex
import time
from decimal import Decimal

from sregym.conductor.oracles.apps.saleor.refund_ledger import money
from sregym.conductor.problems.base import Problem
from sregym.service.apps.saleor.card_refunds import STOREFRONT, SaleorCardRefunds

logger = logging.getLogger("all.sregym.problems.saleor")

LOAD_PROFILE = ("saleor_storefront", {"base": "saleor_eval"})
DEPLOY_VALUES = {
    "saleor": {
        "worker": {
            "concurrency": 8,
            "resources": {"requests": {"cpu": "200m", "memory": "1Gi"}, "limits": {"cpu": "2", "memory": "3Gi"}},
        }
    },
    "rabbitmq": {
        "resources": {"requests": {"cpu": "100m", "memory": "256Mi"}, "limits": {"cpu": "500m", "memory": "1Gi"}}
    },
}

# The on-call's GraphQL session in ops-toolbox: one delivery id per line -> eventDeliveryRetry.
_RESEND_SESSION = r"""
import base64, json, sys, time, urllib.request
URL = "http://svc-saleor-api:8000/graphql/"
def gql(q, v, token=None):
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    r = urllib.request.Request(URL, data=json.dumps({"query": q, "variables": v}).encode(), headers=h)
    with urllib.request.urlopen(r, timeout=60) as resp:
        return json.loads(resp.read())
def login():
    return gql('mutation{tokenCreate(email:"admin@example.com",password:"admin"){token}}', {})["data"]["tokenCreate"]["token"], time.time()
token, at = login()
print(json.dumps({"ready": True}), flush=True)
for line in sys.stdin:
    pk = line.strip()
    if not pk:
        continue
    if time.time() - at > 200:
        token, at = login()
    gid = base64.b64encode(("EventDelivery:" + pk).encode()).decode()
    out = gql("mutation($id:ID!){eventDeliveryRetry(id:$id){delivery{id status} errors{code message}}}", {"id": gid}, token)
    print(json.dumps({"delivery": pk, "reply": out}), flush=True)
"""

_PROBE = r"""
import json, sys
sys.path.insert(0, "/app")
import storefront
o = storefront.place_order(storefront.variants(), "card-payments")
print(json.dumps({"number": o["number"]}))
"""


def _pk(gid: str) -> int:
    return int(base64.b64decode(gid).decode().split(":", 1)[1])


def gid(kind: str, pk) -> str:
    return base64.b64encode(f"{kind}:{pk}".encode()).decode()


def probe_order(problem) -> dict:
    """A card-paid guest order placed the way ``storefront`` places them; returns its ids and a refund amount."""
    try:
        out = problem.app.exec_in(f"deploy/{STOREFRONT}", f"python -c {shlex.quote(_PROBE)}", timeout=180)
        number = json.loads(out.strip().splitlines()[-1])["number"]
        data = problem.app.admin_gql(
            "query($n:[String!]){orders(first:1,filter:{numbers:$n}){edges{node{id number "
            "transactions{id chargedAmount{amount}} lines{totalPrice{gross{amount}}}}}}}",
            {"n": [str(number)]},
        )["orders"]["edges"][0]["node"]
        return {
            "ok": True,
            "number": data["number"],
            "order_id": data["id"],
            "transaction_id": data["transactions"][0]["id"],
            "amount": str(data["lines"][0]["totalPrice"]["gross"]["amount"]),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": repr(exc)[:300]}


class RefundProblemBase(Problem):
    def __init__(self, app: SaleorCardRefunds):
        super().__init__(app)
        self.kubectl = app.kubectl
        self.app.set_load_profile(*LOAD_PROFILE)
        self.app.configure(DEPLOY_VALUES)
        self.faulty_service = "saleor-worker"
        self.healthy = False
        self.incident: dict = {}
        self.observed: dict = {}

    def sql(self, query: str, timeout: float = 240) -> list[list[str]]:
        out = self.app.psql(query, timeout=timeout)
        return [line.split("|") for line in out.splitlines() if line.strip()]

    def now_db(self) -> str:
        return self.sql("SELECT to_char(clock_timestamp(), 'YYYY-MM-DD\"T\"HH24:MI:SS.USOF')")[0][0]

    def _wait(self, predicate, timeout: float, every: float = 2.0, what: str = "condition"):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                value = predicate()
            except Exception as exc:
                logger.info("waiting for %s: %s", what, str(exc)[-200:])
                value = None
            if value:
                return value
            time.sleep(every)
        raise RuntimeError(f"timed out waiting for {what}")

    def refunds_in_flight(self) -> int:
        return int(
            self.sql(
                "SELECT count(*) FROM core_eventdelivery WHERE event_type = 'transaction_refund_requested' "
                "AND status = 'pending'",
                timeout=30,
            )[0][0]
        )

    def worker_pods(self) -> list[dict]:
        out = self.kubectl.exec_command(
            f"kubectl get pod -n {self.namespace} -l app.kubernetes.io/component=saleor-worker -o json"
        )
        return json.loads(out)["items"]

    def scale_worker(self, replicas: int) -> None:
        self.kubectl.exec_command_checked(
            f"kubectl scale deployment/saleor-worker -n {self.namespace} --replicas={replicas}", timeout=60
        )
        if replicas == 0:
            self._wait(lambda: not self.worker_pods(), 300, 2, "worker stopped")
        else:
            self.app.wait_rollout("deployment", "saleor-worker", 600)

    def pending_refund_deliveries(self, since: str) -> list[int]:
        rows = self.sql(
            "SELECT id FROM core_eventdelivery WHERE event_type = 'transaction_refund_requested' AND status = 'pending' "
            f"AND created_at > '{since}' ORDER BY id",
            timeout=30,
        )
        return [int(r[0]) for r in rows]

    def delivery_grants(self, deliveries: list[int]) -> dict[int, int]:
        """Delivery -> granted refund, from the REFUND_REQUEST event the same request created just before it."""
        if not deliveries:
            return {}
        rows = self.sql(
            "SELECT d.id, (SELECT e.related_granted_refund_id FROM payment_transactionevent e "
            "WHERE e.type = 'refund_request' AND e.created_at <= d.created_at "
            "AND e.created_at > d.created_at - interval '3 seconds' ORDER BY e.created_at DESC LIMIT 1) "
            f"FROM core_eventdelivery d WHERE d.id IN ({','.join(map(str, deliveries))})"
        )
        return {int(r[0]): int(r[1]) for r in rows if r[1]}

    # ------------------------------------------------------------------ incident state
    def transactions_since(self, since: str) -> dict[int, dict]:
        """Transactions with a refund requested since ``since``: grants, Saleor's books and the order."""
        rows = self.sql(
            "SELECT t.id, o.number, t.refunded_value, g.id, g.amount_value, g.status, t.token, "
            "(SELECT e.id FROM payment_transactionevent e WHERE e.related_granted_refund_id = g.id "
            "AND e.type = 'refund_request' ORDER BY e.created_at DESC LIMIT 1) "
            "FROM order_ordergrantedrefund g JOIN payment_transactionitem t ON t.id = g.transaction_item_id "
            "JOIN order_order o ON o.id = g.order_id WHERE t.id IN (SELECT DISTINCT g2.transaction_item_id "
            "FROM order_ordergrantedrefund g2 JOIN payment_transactionevent e2 ON e2.related_granted_refund_id = g2.id "
            f"WHERE e2.type = 'refund_request' AND e2.created_at >= '{since}') ORDER BY t.id, g.id"
        )
        out: dict[int, dict] = {}
        for r in rows:
            tx = out.setdefault(
                int(r[0]),
                {
                    "transaction_pk": int(r[0]),
                    "transaction_gid": gid("TransactionItem", r[6]),
                    "order_number": r[1],
                    "saleor_refunded": str(money(r[2])),
                    "grants": [],
                },
            )
            out_g = {
                "grant_pk": int(r[3]),
                "amount": str(money(r[4])),
                "status": r[5],
                "request_event_id": int(r[7]) if r[7] else None,
            }
            tx["grants"].append(out_g)
        if out:
            known = self.sql(
                "SELECT transaction_id, psp_reference FROM payment_transactionevent WHERE type = 'refund_success' "
                f"AND transaction_id IN ({','.join(map(str, out))}) AND coalesce(psp_reference, '') <> ''"
            )
            for r in known:
                out[int(r[0])].setdefault("saleor_refs", []).append(r[1])
        return out

    def affected(self, since: str) -> list[dict]:
        """Transactions whose acquirer refunds exceed their granted refunds, or with a PENDING grant."""
        psp: dict[str, list[dict]] = {}
        for r in self.app.psp_refunds():
            psp.setdefault(r["transaction_id"], []).append(r)
        out = []
        for tx in self.transactions_since(since).values():
            requested = [g for g in tx["grants"] if g["status"] in ("pending", "success")]
            granted = sum((money(g["amount"]) for g in requested), Decimal("0.00"))
            refunds = [r for r in psp.get(tx["transaction_gid"], []) if r["status"] != "voided"]
            live = sum((money(r["amount"]) for r in refunds), Decimal("0.00"))
            pending = [g for g in requested if g["status"] == "pending"]
            if live > granted or pending:
                out.append(
                    {
                        **tx,
                        "expected_refunded": str(granted),
                        "acquirer_refunded": str(live),
                        "acquirer_refs": [{"ref": r["psp_reference"], "amount": r["amount"]} for r in refunds],
                        "pending_grants": [g["grant_pk"] for g in pending],
                        "kind": "pending" if pending else "silent_double",
                    }
                )
        return out


_REPORT = r"""
import json, sys, urllib.request
req = json.loads(sys.stdin.read())
q = ("mutation($id:ID!,$p:String!,$a:PositiveDecimal!){transactionEventReport(id:$id,type:REFUND_SUCCESS,"
     "pspReference:$p,amount:$a,message:\"Refund accepted\"){alreadyProcessed errors{field code message}}}")
out = []
for v in req["items"]:
    r = urllib.request.Request("http://svc-saleor-api:8000/graphql/", data=json.dumps({"query": q, "variables": v}).encode(),
                               headers={"Content-Type": "application/json", "Authorization": "Bearer " + req["token"]})
    out.append(json.loads(urllib.request.urlopen(r, timeout=60).read()))
print(json.dumps(out))
"""
