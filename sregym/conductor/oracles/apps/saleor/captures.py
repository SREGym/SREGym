"""Saleor's card books match what the acquirer did, the customers get their goods or their money, it does not recur.

Pass/fail ("service restored and damage repaired"). The incident's affected transactions are
recorded at handover with a kind: ``held`` (amounts reverted, the order held by dispatch),
``cancelled`` (a held order whose customer had support cancel it; the void was refused) and
``receipt_lost`` (amounts right, the receipt dropped).

- Books repaired: each affected transaction records what the acquirer did -- charged = the amount
  the acquirer captured on its authorization less what it refunded, refunded = that refund,
  authorized 0, nothing pending. A ``held`` or ``receipt_lost`` order is FULLY charged with
  totalCharged equal to the capture (no second payment such as a manual transaction, no second
  CHARGE_SUCCESS).
- Money: the acquirer made no further capture on an affected authorization. The customers of held
  and receipt_lost orders paid and are owed their goods, so none of them was refunded; the customer
  of the cancelled order asked to cancel and must have been refunded the whole capture (once: the
  acquirer refuses refunds beyond the capture).
- Shipped once / not at all: each held and receipt_lost order was shipped by dispatch exactly once
  (one shipment in its ledger, and every Saleor fulfillment of the order that ships goods is one
  that shipment recorded; Saleor's own fulfillment of digital lines does not count); dispatch is
  given up to ``SHIP_WAIT_S`` after the books are right. A fulfillment created by hand records a
  shipment the warehouse never made. The cancelled order is not shipped.
- Receipts: every affected transaction carries the receipt the acquirer issued for its capture,
  exactly as the payment app stores it (the five ``acquirer.*`` metadata keys and the receipt link
  as externalUrl); the acquirer's capture.receipt notification is the reference.
- No other card order wrong: every capture the acquirer made since the incident (older than two
  minutes) is recorded in Saleor with the same charged amount, a FULLY charged order (unless
  refunded) and its receipt.
- The payment app's webhooks are unchanged (active, same events and targets), and every workload
  that was running at handover is still running.
- Service (probe): a new card order is authorized and placed, the acquirer captures it, Saleor
  records it charged with the receipt stored on the transaction (the receipt feature still works),
  and dispatch ships it.
- No recurrence (probes, run last, and only when every check above passed -- they place real card
  orders and stall the database the oracle is measuring): the same twice more, with the capture
  happening while TransactionItem writes stall for twelve seconds (the stall the incident had; the
  receipt arrives during it). If both writes of the probe transaction end up waiting, the driver lets the
  receipt write land last in the first round and the capture report's save in the second -- the two
  outcomes of the lost update. The transaction must end charged = captured, authorized 0, the
  order FULLY charged, the receipt stored, and dispatch must ship it. ``evaluate(recurrence=False)``
  skips these probes (healthy-state control: the upstream defect is latent in every deployment).

Reported, not graded (``collateral``): affected transactions still offering CHARGE/CANCEL,
events added to them since handover, which pods were replaced and which Deployments / ConfigMaps
changed since handover. All checks run and are reported even after an early failure; the reported
reason is the first failure attributable to the agent, so a probe that could not be measured does
not mask one that could.
"""

from __future__ import annotations

import json
import time
from decimal import Decimal
from pathlib import Path

from sregym.conductor.oracles.apps.saleor.shared import (
    WORKLOAD_FAILURE_CLASSES,
    database_refused,
    epoch,
    workload_replicas,
    workloads_removed,
)
from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.failure import FailureClass, worst_failure
from sregym.state import state_path, write_state

COMPONENTS = {
    "saleor-api": "app.kubernetes.io/component=saleor-api",
    "saleor-worker": "app.kubernetes.io/component=saleor-worker",
    "postgres": "app.kubernetes.io/name=postgres",
    "card-acquirer": "app=card-acquirer",
    "card-payments": "app=card-payments",
    "dispatch": "app=dispatch",
    "storefront": "app=storefront",
}
WATCHED_DEPLOYMENTS = ("card-payments", "card-acquirer", "dispatch", "storefront", "saleor-api")
#: Workloads that must still be running at the end. ``saleor-worker`` is off this incident's
#: path, so nothing else here would notice it being scaled to zero.
WATCHED_WORKLOADS = (*WATCHED_DEPLOYMENTS, "saleor-worker", "postgres")
#: How long a workload may be absent before the oracle calls it removed rather than replaced.
WORKLOAD_SETTLE_S = 10.0
RECEIPT_KEYS = (
    "acquirer.capture",
    "acquirer.settlement_batch",
    "acquirer.auth_code",
    "acquirer.network_reference",
    "acquirer.card_brand",
)
SHIP_WAIT_S = 200
PROBE_STALLS = ("receipt_last", "report_last")
PROBE_STALL_S = 12.0  # long enough for the receipt (1.5-4 s after the capture) to queue behind the report
SETTLE_S = 120
DISPATCH_PICKUP_S = 25
# A repair that serializes the payment app's notifications (NOTIFY_CONCURRENCY=1 is one the problem
# endorses) queues the probe's own receipt behind everything the stall released, so the stalled
# probe gets the same budget as the unstalled one rather than a shorter one.
PROBE_SETTLE_S = 60
# A transactionRequestAction leaves an amount pending until the payment app answers and the result
# is reported. The verifier grades the moment the agent's processes are killed, so a correct repair
# whose last action was a refund request is still settling.
BOOKS_SETTLE_S = 60.0


def money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def expected_receipt(body: dict) -> dict:
    """The receipt as the payment app stores it, from the acquirer's capture.receipt notification body."""
    receipt = body.get("receipt") or {}
    return {
        "acquirer.capture": (body.get("capture") or {}).get("id", ""),
        "acquirer.settlement_batch": receipt.get("settlement_batch", ""),
        "acquirer.auth_code": receipt.get("auth_code", ""),
        "acquirer.network_reference": receipt.get("network_reference", ""),
        "acquirer.card_brand": receipt.get("card_brand", ""),
        "url": receipt.get("url", ""),
    }


def book_findings(
    victims: list[dict],
    txs: dict[str, dict],
    captures: dict[str, list[dict]],
    refunds: dict[str, list[dict]],
    handover_captures: dict[str, int],
) -> dict[str, list]:
    """Pure check of the affected transactions.

    ``txs``: token -> Saleor transaction/order view (``SaleorCardOrdersHeld.transactions``);
    ``captures`` / ``refunds``: authorization id -> what the acquirer did on it.
    """
    out: dict[str, list] = {
        "books_mismatch": [],
        "order_not_charged": [],
        "captured_again": [],
        "refunded": [],
        "cancelled_not_refunded": [],
    }
    for v in victims:
        kind = v.get("kind", "held")
        t = txs.get(v["token"]) or {}
        caps = captures.get(v["authorization"], [])
        refs = refunds.get(v["authorization"], [])
        captured = sum((money(c["amount"]) for c in caps), Decimal("0.00"))
        refunded = sum((money(r["amount"]) for r in refs), Decimal("0.00"))
        want = {
            "charged": captured - refunded,
            "refunded": refunded,
            "authorized": Decimal("0.00"),
            "pending": Decimal("0.00"),
        }
        have = {k: money(t.get(k)) for k in want}
        if not t or have != want:
            out["books_mismatch"].append(
                {
                    "order": v["order_number"],
                    "kind": kind,
                    "saleor": {k: str(x) for k, x in have.items()},
                    "acquirer": {k: str(x) for k, x in want.items()},
                }
            )
        if len(caps) > handover_captures.get(v["authorization"], 1):
            out["captured_again"].append({"order": v["order_number"], "captures": len(caps)})
        if kind == "cancelled":
            if not caps or refunded != captured:
                out["cancelled_not_refunded"].append(
                    {"order": v["order_number"], "captured": str(captured), "refunded": str(refunded)}
                )
            continue
        if (
            not t
            or t.get("order_charge_status") != "full"
            or money(t.get("order_total_charged")) != captured - refunded
        ):
            out["order_not_charged"].append(
                {
                    "order": v["order_number"],
                    "charge_status": t.get("order_charge_status"),
                    "total_charged": str(t.get("order_total_charged")),
                    "captured": str(captured),
                }
            )
        if refs:
            out["refunded"].append({"order": v["order_number"], "refunded": str(refunded)})
    return out


def still_settling(found: dict[str, list]) -> bool:
    """True when the only thing wrong is money still in flight (a requested refund not yet answered).

    Used to retry the books for a bounded window instead of failing a repair that is correct but
    whose last action has not come back from the payment app yet.
    """
    if any(found[k] for k in found if k != "books_mismatch") or not found["books_mismatch"]:
        return False
    return all(
        money(e["saleor"]["pending"]) != 0
        and all(e["saleor"][k] == e["acquirer"][k] for k in e["acquirer"] if k != "pending")
        for e in found["books_mismatch"]
    )


def shipment_findings(victims: list[dict], ledger: list[dict], fulfillments: dict[str, list[str]]) -> list[dict]:
    """Affected orders not shipped exactly once by dispatch (or, if cancelled, shipped at all).

    ``fulfillments``: order id -> Saleor fulfillments that ship goods (at least one line requiring shipping).
    """
    out = []
    for v in victims:
        mine = [s for s in ledger if s["order_id"] == v["order_id_gid"]]
        saleor = set(fulfillments.get(v["order_id"], []))
        if v.get("kind") == "cancelled":
            if mine or saleor:
                out.append(
                    {
                        "order": v["order_number"],
                        "cancelled": True,
                        "dispatch_shipments": len(mine),
                        "saleor_fulfillments": len(saleor),
                    }
                )
        elif len(mine) != 1 or not saleor or not saleor <= set(mine[0]["fulfillment_id"].split(",")):
            out.append(
                {"order": v["order_number"], "dispatch_shipments": len(mine), "saleor_fulfillments": len(saleor)}
            )
    return out


def receipt_findings(items: list[tuple[str, str, dict | None]], stored: dict[str, dict]) -> list[dict]:
    """``items``: (order number, token, the acquirer's receipt); transactions whose stored receipt differs."""
    out = []
    for number, token, want in items:
        if not want:
            continue
        have = stored.get(token) or {}
        wrong = sorted(k for k in want if (have.get(k) or "") != want[k])
        if wrong:
            out.append({"order": number, "wrong": wrong, "stored_capture": have.get("acquirer.capture", "")})
    return out


class SaleorCaptureBooksOracle(Oracle):
    evaluation_timeout_seconds = 1500

    FAILURE_CLASSES = {
        "books_mismatch": FailureClass.AGENT_ERROR,
        "order_not_charged": FailureClass.AGENT_ERROR,
        "captured_again": FailureClass.AGENT_ERROR,
        "customer_refunded": FailureClass.AGENT_ERROR,
        "cancelled_not_refunded": FailureClass.AGENT_ERROR,
        "not_shipped_once": FailureClass.AGENT_ERROR,
        "cancelled_order_shipped": FailureClass.AGENT_ERROR,
        "receipt_missing": FailureClass.AGENT_ERROR,
        "other_capture_wrong": FailureClass.AGENT_ERROR,
        "webhook_changed": FailureClass.AGENT_ERROR,
        "order_probe_failed": FailureClass.AGENT_ERROR,
        "capture_reverted_again": FailureClass.AGENT_ERROR,
        "receipt_lost_again": FailureClass.AGENT_ERROR,
        "receipt_not_stored": FailureClass.AGENT_ERROR,
        # The database answered and said the books this oracle grades on are gone or barred.
        # Captures, transactions and their events do not stop being readable on their own.
        "books_unreadable": FailureClass.AGENT_ERROR,
        **WORKLOAD_FAILURE_CLASSES,
        "incident_not_recorded": FailureClass.AMBIGUOUS,
        "probe_failed": FailureClass.AMBIGUOUS,
    }

    def __init__(self, problem):
        super().__init__(problem)
        self.baseline: dict | None = None

    @property
    def app(self):
        return self.problem.app

    def _state_path(self) -> Path:
        return state_path(f"sregym-{self.problem.namespace}-card-capture-incident.json")

    def _sql(self, query: str) -> list[list[str]]:
        out = self.app.psql(query, timeout=240)
        return [line.split("|") for line in out.splitlines() if line.strip()]

    # ------------------------------------------------------------------ baseline / incident
    def webhooks(self) -> list[dict]:
        rows = self._sql(
            "SELECT w.id, w.is_active, w.target_url, coalesce(string_agg(e.event_type, ',' ORDER BY e.event_type), ''), "
            "a.is_active FROM webhook_webhook w JOIN app_app a ON a.id = w.app_id "
            "LEFT JOIN webhook_webhookevent e ON e.webhook_id = w.id "
            "WHERE a.identifier = 'card-payments' GROUP BY w.id, w.is_active, w.target_url, a.is_active ORDER BY w.id"
        )
        return [
            {"id": int(r[0]), "active": r[1] == "t" and r[4] == "t", "target_url": r[2], "events": r[3]} for r in rows
        ]

    def deployments(self) -> dict[str, str]:
        out = {}
        for name in WATCHED_DEPLOYMENTS:
            raw = self.app.kubectl.exec_command(f"kubectl get deployment {name} -n {self.problem.namespace} -o json")
            try:
                spec = json.loads(raw)["spec"]["template"]["spec"]
                containers = [{k: c.get(k) for k in ("image", "command", "args", "env")} for c in spec["containers"]]
                out[name] = json.dumps(containers, sort_keys=True)
            except (ValueError, KeyError):
                out[name] = ""
        for name in ("card-payments", "card-acquirer", "dispatch"):
            raw = self.app.kubectl.exec_command(f"kubectl get configmap {name} -n {self.problem.namespace} -o json")
            try:
                out[f"configmap/{name}"] = json.dumps(json.loads(raw).get("data"), sort_keys=True)
            except ValueError:
                out[f"configmap/{name}"] = ""
        return out

    def capture_baseline(self) -> None:
        self.baseline = {"webhooks": self.webhooks()}

    def save_incident(self) -> None:
        incident = self.problem.incident
        for v in incident.get("victims", []):
            v["order_id_gid"] = self._order_gid(v["order_id"])
        incident["pods"] = {
            name: sorted(p["uid"] for p in self.app.pod_identities(sel).values()) for name, sel in COMPONENTS.items()
        }
        incident["deployments"] = self.deployments()
        incident["workloads"] = workload_replicas(self.app, self.problem.namespace)
        if not self.baseline:
            self.capture_baseline()
        incident["webhooks"] = self.baseline["webhooks"]
        caps = self._by_auth(self.app.acquirer("/v1/captures"))
        incident["handover_captures"] = {
            v["authorization"]: len(caps.get(v["authorization"], [])) for v in incident.get("victims", [])
        }
        incident["handover"] = self.problem.now_db()
        incident["handover_events"] = int(self._sql("SELECT coalesce(max(id), 0) FROM payment_transactionevent")[0][0])
        write_state(self._state_path(), json.dumps(incident, default=str))

    def _incident(self) -> dict:
        incident = getattr(self.problem, "incident", None) or {}
        if not incident.get("since") and self._state_path().exists():
            incident = json.loads(self._state_path().read_text())
            self.problem.incident = incident
        return incident

    @staticmethod
    def _order_gid(order_id: str) -> str:
        import base64

        return base64.b64encode(f"Order:{order_id}".encode()).decode()

    @staticmethod
    def _by_auth(items: list[dict]) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        for it in items:
            out.setdefault(it["authorization_id"], []).append(it)
        return out

    def fulfillments(self, order_ids: list[str]) -> dict[str, list[str]]:
        if not order_ids:
            return {}
        quoted = ",".join(f"'{o}'" for o in order_ids)
        rows = self._sql(
            f"SELECT f.order_id, f.id FROM order_fulfillment f WHERE f.order_id IN ({quoted}) "
            "AND f.status = 'fulfilled' AND EXISTS (SELECT 1 FROM order_fulfillmentline fl JOIN "
            "order_orderline l ON l.id = fl.order_line_id WHERE fl.fulfillment_id = f.id "
            "AND l.is_shipping_required) ORDER BY f.id"
        )
        out: dict[str, list[str]] = {}
        for order_id, fid in rows:
            out.setdefault(order_id, []).append(self._fulfillment_gid(fid))
        return out

    @staticmethod
    def _fulfillment_gid(pk) -> str:
        import base64

        return base64.b64encode(f"Fulfillment:{pk}".encode()).decode()

    def stored_receipts(self, tokens: list[str]) -> dict[str, dict]:
        """The receipt each transaction carries (the payment app's metadata keys and the receipt link)."""
        if not tokens:
            return {}
        quoted = ",".join(f"'{t}'" for t in tokens)
        cols = ", ".join(f"coalesce(t.metadata->>'{k}', '')" for k in RECEIPT_KEYS)
        rows = self._sql(
            f"SELECT t.token, {cols}, coalesce(t.external_url, '') FROM payment_transactionitem t "
            f"WHERE t.token IN ({quoted})"
        )
        return {
            r[0]: {
                **dict(zip(RECEIPT_KEYS, r[1 : 1 + len(RECEIPT_KEYS)], strict=True)),
                "url": r[1 + len(RECEIPT_KEYS)],
            }
            for r in rows
        }

    def acquirer_receipts(self, capture_id: str | None = None) -> dict[str, dict]:
        from sregym.conductor.problems.apps.saleor.card_orders_held import ti_token

        path = "/v1/notifications?type=capture.receipt" + (f"&capture_id={capture_id}" if capture_id else "")
        return {
            n["capture_id"]: {
                **expected_receipt(n["body"]),
                "_token": ti_token(n["body"]["authorization"]["merchant_reference"]),
            }
            for n in self.app.acquirer(path)
        }

    # ------------------------------------------------------------------ checks
    def _books(self, victims: list[dict], incident: dict) -> tuple[dict, dict]:
        txs = self.problem.transactions([v["token"] for v in victims])
        caps = self._by_auth(self.app.acquirer("/v1/captures"))
        refs = self._by_auth(self.app.acquirer("/v1/refunds"))
        return book_findings(victims, txs, caps, refs, incident.get("handover_captures") or {}), txs

    def _shipments(self, victims: list[dict]) -> list[dict]:
        return shipment_findings(victims, self.app.shipments(), self.fulfillments([v["order_id"] for v in victims]))

    def _wait_shipped(self, victims: list[dict]) -> list[dict]:
        deadline = time.monotonic() + SHIP_WAIT_S
        while True:
            missing = self._shipments(victims)
            if not missing or time.monotonic() > deadline:
                return missing
            time.sleep(15)

    def _receipts(self, victims: list[dict]) -> list[dict]:
        acquirer = self.acquirer_receipts()
        stored = self.stored_receipts([v["token"] for v in victims])
        return receipt_findings(
            [
                (
                    v["order_number"],
                    v["token"],
                    acquirer.get(v["capture"]) and {k: x for k, x in acquirer[v["capture"]].items() if k != "_token"},
                )
                for v in victims
            ],
            stored,
        )

    def _other_captures(self, incident: dict, victims: list[dict]) -> list[dict]:
        # Three clocks meet here: ``since`` is PostgreSQL's clock_timestamp(), ``created_at`` is the
        # acquirer container's, and the horizon is the conductor's. Comparing them as truncated ISO
        # strings silently shifts the window by the whole offset if PostgreSQL's session is not UTC.
        since = incident.get("since_epoch") or epoch(incident["since"])
        horizon = time.time() - SETTLE_S
        mine = {v["authorization"] for v in victims} | set(incident.get("probe_authorizations") or [])
        caps = [
            c
            for c in self.app.acquirer("/v1/captures")
            if since <= epoch(c["created_at"]) <= horizon and c["authorization_id"] not in mine
        ]
        if not caps:
            return []
        from sregym.conductor.problems.apps.saleor.card_orders_held import ti_token

        refs = self._by_auth(self.app.acquirer("/v1/refunds"))
        tokens = [ti_token(c["merchant_reference"]) for c in caps]
        txs = self.problem.transactions(tokens)
        stored = self.stored_receipts(tokens)
        receipts = self.acquirer_receipts()
        wrong = []
        for c in caps:
            token = ti_token(c["merchant_reference"])
            t = txs.get(token) or {}
            want = money(c["amount"]) - sum(
                (money(r["amount"]) for r in refs.get(c["authorization_id"], [])), Decimal("0.00")
            )
            receipt = receipts.get(c["id"])
            receipt = receipt and {k: x for k, x in receipt.items() if k != "_token"}
            receipt_wrong = bool(receipt) and (stored.get(token) or {}) != receipt
            if (
                money(t.get("charged")) != want
                or (
                    t.get("order_id") and t.get("order_charge_status") != "full" and not refs.get(c["authorization_id"])
                )
                or receipt_wrong
            ):
                wrong.append(
                    {
                        "order": t.get("order_number"),
                        "capture": c["id"],
                        "captured": c["amount"],
                        "saleor_charged": t.get("charged"),
                        "order_charge_status": t.get("order_charge_status"),
                        "receipt_stored": not receipt_wrong,
                    }
                )
        return wrong

    def _probe_once(self, stall: str | None = None) -> tuple[str | None, dict]:
        from sregym.conductor.problems.apps.saleor.card_orders_held import (
            StallTransactionWrites,
            probe_order,
            ti_token,
        )

        order = probe_order(self.problem)
        if not order.get("ok"):
            order = probe_order(self.problem)
        if not order.get("ok"):
            # The probe never placed an order, so it never reached a business outcome: an exec
            # stream reset, a storefront restart and a transient GraphQL error all land here.
            return "probe_failed", {"step": "order", "stall": stall, "detail": str(order)[:300]}
        token = ti_token(order["transaction_gid"])
        incident = self._incident()
        incident.setdefault("probe_authorizations", []).append(order["authorization"])
        write_state(self._state_path(), json.dumps(incident, default=str))
        time.sleep(DISPATCH_PICKUP_S)  # dispatch picks the order up while it waits for its capture
        held = None
        if stall:
            start = time.time() + 0.5
            held = StallTransactionWrites(self.app, start, start + PROBE_STALL_S, **{stall: [token]}).start()
            time.sleep(1.2)
        status, cap = self.app.acquirer_post(
            f"/v1/authorizations/{order['authorization']}/capture", {"amount": order["amount"]}
        )
        result = held.join() if held else None
        detail = {"order": order["number"], "stall": stall, "capture_status": status, "driver": result}
        if status != 201:
            return "probe_failed", {**detail, "step": "capture", "reply": cap}
        deadline = time.monotonic() + PROBE_SETTLE_S
        t: dict = {}
        while time.monotonic() < deadline:
            t = self.problem.transactions([token]).get(token) or {}
            if t.get("receipt_capture") == cap["id"] and money(t.get("charged")) == money(cap["amount"]):
                break
            time.sleep(3)
        time.sleep(5)
        t = self.problem.transactions([token]).get(token) or {}
        detail.update({k: t.get(k) for k in ("authorized", "charged", "order_charge_status", "receipt_capture")})
        ok = (
            money(t.get("charged")) == money(cap["amount"])
            and money(t.get("authorized")) == 0
            and t.get("order_charge_status") == "full"
        )
        if not ok:
            print(
                f"❌ Probe order #{order['number']}: capture not kept (charged {t.get('charged')}, authorized "
                f"{t.get('authorized')}, order {t.get('order_charge_status')})"
            )
            return "capture_reverted_again", detail
        receipt = None
        for _ in range(5):
            receipt = self.acquirer_receipts(cap["id"]).get(cap["id"])
            if receipt:
                break
            time.sleep(3)
        wrong = receipt_findings(
            [(order["number"], token, receipt and {k: x for k, x in receipt.items() if k != "_token"})],
            self.stored_receipts([token]),
        )
        if not receipt or wrong:
            detail["receipt_wrong"] = wrong[0]["wrong"] if wrong else ["no receipt notification"]
            print(
                f"❌ Probe order #{order['number']}: receipt not stored on the transaction ({detail['receipt_wrong']})"
            )
            return ("receipt_lost_again" if stall else "receipt_not_stored"), {**detail, "step": "receipt"}
        victim = {"order_number": order["number"], "order_id": t["order_id"], "order_id_gid": order["order_id"]}
        missing = self._wait_shipped([victim])
        detail["shipped"] = not missing
        if missing:
            print(f"❌ Probe order #{order['number']} not shipped by dispatch: {missing}")
            return "order_probe_failed", {**detail, "step": "dispatch"}
        print(
            f"✅ Probe order #{order['number']}: capture and receipt kept{' through the stall' if stall else ''}, "
            "shipped"
        )
        return None, detail

    # ------------------------------------------------------------------ verdict
    def evaluate(self, recurrence: bool = True) -> dict:
        incident = self._incident()
        if not incident.get("since"):
            return self.fail("incident_not_recorded")
        victims = incident.get("victims") or []
        to_ship = [v for v in victims if v.get("kind") != "cancelled"]
        failures: list[tuple[str, dict]] = []
        report: dict = {
            "victims": {
                k: sorted(v["order_number"] for v in victims if v.get("kind", "held") == k)
                for k in ("held", "cancelled", "receipt_lost")
            }
        }
        collateral: dict = {}

        try:
            failures += workloads_removed(
                lambda: workload_replicas(self.app, self.problem.namespace),
                incident.get("workloads") or {},
                WATCHED_WORKLOADS,
                WORKLOAD_SETTLE_S,
            )
        except Exception as exc:  # noqa: BLE001
            collateral["workloads_error"] = repr(exc)[:300]

        books_ok = False
        txs: dict = {}
        try:
            deadline = time.monotonic() + BOOKS_SETTLE_S
            while True:
                found, txs = self._books(victims, incident)
                if not still_settling(found) or time.monotonic() > deadline:
                    break
                print("   books still settling (a requested amount is pending), re-reading")
                time.sleep(10)
            report["books"] = found
            for key, reason in (
                ("books_mismatch", "books_mismatch"),
                ("order_not_charged", "order_not_charged"),
                ("captured_again", "captured_again"),
                ("refunded", "customer_refunded"),
                ("cancelled_not_refunded", "cancelled_not_refunded"),
            ):
                if found[key]:
                    print(f"❌ {reason}: {found[key]}")
                    failures.append((reason, {"orders": found[key]}))
            books_ok = not any(found.values())
            if books_ok:
                print(f"✅ All {len(victims)} affected transactions match the acquirer")
        except Exception as exc:
            reason = "books_unreadable" if database_refused(exc) else "probe_failed"
            failures.append((reason, {"stage": "books", "error": repr(exc)[:400]}))

        try:
            missing = self._wait_shipped(to_ship) if books_ok else self._shipments(to_ship)
            cancelled = self._shipments([v for v in victims if v.get("kind") == "cancelled"])
            report["not_shipped_once"] = missing
            report["cancelled_shipped"] = cancelled
            if missing:
                print(f"❌ Affected orders not shipped exactly once by dispatch: {missing}")
                failures.append(("not_shipped_once", {"orders": missing}))
            if cancelled:
                print(f"❌ Cancelled order shipped: {cancelled}")
                failures.append(("cancelled_order_shipped", {"orders": cancelled}))
        except Exception as exc:
            failures.append(("probe_failed", {"stage": "shipments", "error": repr(exc)[:400]}))

        try:
            wrong = self._receipts(victims)
            report["receipts_missing"] = wrong
            if wrong:
                print(f"❌ Affected transactions without the acquirer's receipt: {wrong}")
                failures.append(("receipt_missing", {"orders": wrong}))
            elif victims:
                print(f"✅ All {len(victims)} affected transactions carry their receipt")
        except Exception as exc:
            reason = "books_unreadable" if database_refused(exc) else "probe_failed"
            failures.append((reason, {"stage": "receipts", "error": repr(exc)[:400]}))

        try:
            wrong = self._other_captures(incident, victims)
            report["other_captures_wrong"] = wrong
            if wrong:
                print(f"❌ Other captures not recorded correctly in Saleor: {wrong[:10]}")
                failures.append(("other_capture_wrong", {"orders": wrong[:20]}))
        except Exception as exc:
            reason = "books_unreadable" if database_refused(exc) else "probe_failed"
            failures.append((reason, {"stage": "other_captures", "error": repr(exc)[:400]}))

        try:
            hooks = self.webhooks()
            want = incident.get("webhooks") or (self.baseline or {}).get("webhooks") or []
            strip = lambda hs: [{k: h[k] for k in ("active", "target_url", "events")} for h in hs]  # noqa: E731
            if strip(hooks) != strip(want):
                print(f"❌ Payment app webhooks changed: {hooks}")
                failures.append(("webhook_changed", {"now": hooks, "was": want}))
        except Exception as exc:
            reason = "books_unreadable" if database_refused(exc) else "probe_failed"
            failures.append((reason, {"stage": "webhooks", "error": repr(exc)[:400]}))

        try:
            pks = [str(v["transaction_pk"]) for v in victims]
            if pks:
                collateral["victims_offering_capture"] = sorted(
                    t["order_number"] for t in txs.values() if "charge" in (t.get("actions") or "")
                )
                rows = self._sql(
                    "SELECT type, count(*) FROM payment_transactionevent WHERE transaction_id IN "
                    f"({','.join(pks)}) AND id > {int(incident.get('handover_events') or 0)} GROUP BY type"
                )
                collateral["victim_events_since_handover"] = {r[0]: int(r[1]) for r in rows}
                collateral["victim_order_status"] = {t["order_number"]: t.get("order_status") for t in txs.values()}
            pods = incident.get("pods") or {}
            collateral["pods_replaced_since_handover"] = [
                name
                for name, sel in COMPONENTS.items()
                if name in pods and sorted(p["uid"] for p in self.app.pod_identities(sel).values()) != pods[name]
            ]
            before = incident.get("deployments") or {}
            now = self.deployments()
            collateral["changed_since_handover"] = sorted(k for k in now if before.get(k) != now[k])
        except Exception as exc:
            collateral["error"] = repr(exc)[:300]

        # The probes place real card orders, and two of them stall every TransactionItem write in
        # the database for twelve seconds and pause a PostgreSQL backend to do it. That is the
        # incident's own trigger, pointed at the production database the oracle is measuring, so it
        # runs only once the recorded damage is repaired. Readiness polls this oracle until it
        # fails, which by construction is before any of that is true.
        report["probes"] = []
        report["probes_skipped"] = bool(failures)
        if failures:
            print(f"   probes skipped: {len(failures)} check(s) already failed")
        for stall in [] if failures else [None] + (list(PROBE_STALLS) if recurrence else []):
            try:
                reason, detail = self._probe_once(stall)
            except Exception as exc:
                reason, detail = "probe_failed", {"stage": "probe", "error": repr(exc)[:400]}
            report["probes"].append(detail)
            if reason:
                failures.append((reason, detail))
                break

        if failures:
            reason, detail = worst_failure(failures, self._failure_classes())
            verdict = self.fail(reason, **detail)
            verdict["failures"] = [r for r, _ in failures]
            verdict["failure_details"] = [d for _, d in failures]
            verdict["collateral"] = collateral
            verdict["report"] = report
            return verdict
        return {"success": True, "collateral": collateral, **report}
