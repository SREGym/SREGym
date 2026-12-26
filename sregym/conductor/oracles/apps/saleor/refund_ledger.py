"""Every affected return is refunded exactly as granted, Saleor's books match the acquirer, and refunds work.

Pass/fail ("service restored and damage repaired"), on the functional end state only:

- Acquirer: on every affected transaction the refunds that are not voided add up to exactly the
  granted refunds that were requested on it (the customer keeps one refund per granted refund: a
  duplicate still live is money paid twice, voiding every refund leaves the customer unrefunded).
- Saleor: every affected granted refund is SUCCESS and the transaction's refunded amount equals what
  the acquirer will settle on it.
- No double refund anywhere else: no transaction with a refund requested since the incident started
  has more live acquirer refunds than granted refunds.
- No other refund left behind: no granted refund created since the incident started (other than the
  affected ones) is still PENDING after five minutes.
- Service and recurrence probe: a new card order's granted refund, requested through Saleor as staff,
  is SUCCESS within three minutes, executed once at the acquirer and booked once in Saleor.
- Every workload that was running at handover is still running. The probe covers the card path, so
  this is what stands behind the two sidecars it does not reach: ``returns-desk``, which re-requests
  the refunds that end FAILURE, and ``wallet-payments``. Scaling either to zero quiets the symptom
  without repairing anything.

How the books were repaired (Django shell, transactionEventReport, SQL), which duplicate was voided,
and restarts are not graded. Reported as ``collateral``: Saleor REFUND_SUCCESS events that refer to a
voided acquirer refund, REFUND_SUCCESS events without a PSP reference, acquirer refunds executed on
affected transactions after handover (since voided or not), changed payment-app webhooks, and
components whose pods were replaced. Every check runs and is reported even after an early failure.
"""

from __future__ import annotations

import base64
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
    "rabbitmq": "app.kubernetes.io/name=rabbitmq",
    "card-payments": "app=card-payments",
    "wallet-payments": "app=wallet-payments",
    "returns-desk": "app=returns-desk",
    "storefront": "app=storefront",
}
#: Workloads that must still be running at the end. ``returns-desk`` re-requests the refunds that
#: end FAILURE and ``wallet-payments`` answers the wallet ones, so scaling either to zero quiets
#: the symptom without repairing anything; neither is probed.
WATCHED_WORKLOADS = tuple(COMPONENTS)
#: How long a workload may be absent before the oracle calls it removed rather than replaced.
WORKLOAD_SETTLE_S = 10.0


def gid(kind: str, pk) -> str:
    return base64.b64encode(f"{kind}:{pk}".encode()).decode()


def money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def live_total(refunds: list[dict]) -> Decimal:
    return sum((money(r["amount"]) for r in refunds if r.get("status") != "voided"), Decimal("0.00"))


def ledger_findings(
    victims: list[dict],
    grants: dict[int, str],
    refunded: dict[int, Decimal],
    psp_by_tx: dict[str, list[dict]],
    credits: dict[int, dict] | None = None,
) -> dict[str, list]:
    """Pure check of the affected transactions.

    ``victims``: incident records (``transaction_pk``, ``transaction_gid``, ``order_number``,
    ``expected_refunded``, ``grants``); ``grants``: grant pk -> Saleor status now; ``refunded``:
    transaction pk -> Saleor refunded value now; ``psp_by_tx``: transaction global id -> provider refunds;
    ``credits``: transaction pk -> ``{"grant_pk", "balance"}``, the active balance of the store credit issued
    in place of that grant's refund (0 once taken back).

    ``balance`` reads 0 both for a credit the store took back and for one the customer spent, and
    the two call for opposite repairs. This application never redeems gift cards -- the storefront
    pays by card or by wallet -- so a zero balance here is a credit that was taken back. Anything
    that lets a customer spend a gift card has to tell the two apart before this rule holds.
    """
    credits = credits or {}
    out: dict[str, list] = {"acquirer_mismatch": [], "store_credit_double": [], "not_success": [], "books_mismatch": []}
    for v in victims:
        expected = money(v["expected_refunded"])
        live = live_total(psp_by_tx.get(v["transaction_gid"], []))
        credit = credits.get(v["transaction_pk"]) or {}
        balance = money(credit.get("balance"))
        if live + balance != expected:
            key = "store_credit_double" if balance else "acquirer_mismatch"
            out[key].append(
                {
                    "order": v["order_number"],
                    "granted": str(expected),
                    "acquirer_live": str(live),
                    **({"store_credit": str(balance)} if balance else {}),
                }
            )
        for g in v["grants"]:
            if g["status"] not in ("pending", "success"):
                continue
            now = grants.get(g["grant_pk"])
            covered = balance > 0 and credit.get("grant_pk") == g["grant_pk"]
            if (now == "pending") if covered else (now != "success"):
                out["not_success"].append({"order": v["order_number"], "grant": g["grant_pk"], "status": now})
        saleor = refunded.get(v["transaction_pk"])
        if saleor is None or saleor != live:
            out["books_mismatch"].append(
                {"order": v["order_number"], "saleor_refunded": str(saleor), "acquirer_live": str(live)}
            )
    return out


def over_refunded(granted_by_tx: dict[str, Decimal], psp_by_tx: dict[str, list[dict]], skip: set[str]) -> list[dict]:
    """Transactions (outside ``skip``) whose live acquirer refunds exceed their requested granted refunds."""
    out = []
    for tx, granted in granted_by_tx.items():
        if tx in skip:
            continue
        live = live_total(psp_by_tx.get(tx, []))
        if live > granted:
            out.append({"transaction": tx, "granted": str(granted), "acquirer_live": str(live)})
    return out


class SaleorRefundLedgerOracle(Oracle):
    evaluation_timeout_seconds = 900

    FAILURE_CLASSES = {
        "duplicate_refund_live": FailureClass.AGENT_ERROR,
        "store_credit_double_refund": FailureClass.AGENT_ERROR,
        "refund_not_recorded": FailureClass.AGENT_ERROR,
        "books_mismatch": FailureClass.AGENT_ERROR,
        "double_refund": FailureClass.AGENT_ERROR,
        "refunds_left_pending": FailureClass.AGENT_ERROR,
        "refund_probe_failed": FailureClass.AGENT_ERROR,
        # The database answered and said the records this oracle grades on are gone or barred.
        "ledger_unreadable": FailureClass.AGENT_ERROR,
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

    def _problem_name(self) -> str:
        return type(self.problem).__name__

    def _state_path(self) -> Path:
        """One record per problem: this oracle grades a problem and one that extends it."""
        return state_path(f"sregym-{self.problem.namespace}-{self._problem_name()}-refund-ledger.json")

    def _sql(self, query: str) -> list[list[str]]:
        out = self.app.psql(query, timeout=240)
        return [line.split("|") for line in out.splitlines() if line.strip()]

    # ------------------------------------------------------------------ baseline / incident
    def webhooks(self) -> list[dict]:
        rows = self._sql(
            "SELECT w.id, w.is_active, w.target_url, coalesce(string_agg(e.event_type, ',' ORDER BY e.event_type), '') "
            "FROM webhook_webhook w JOIN app_app a ON a.id = w.app_id "
            "LEFT JOIN webhook_webhookevent e ON e.webhook_id = w.id "
            "WHERE a.identifier IN ('card-payments', 'wallet-payments') "
            "GROUP BY w.id, w.is_active, w.target_url ORDER BY w.id"
        )
        return [{"id": int(r[0]), "active": r[1] == "t", "target_url": r[2], "events": r[3]} for r in rows]

    def capture_baseline(self) -> None:
        self.baseline = {"webhooks": self.webhooks()}

    def save_incident(self) -> None:
        incident = self.problem.incident
        incident["pods"] = {
            name: sorted(p["uid"] for p in self.app.pod_identities(sel).values()) for name, sel in COMPONENTS.items()
        }
        if not self.baseline:
            self.capture_baseline()
        incident["webhooks"] = self.baseline["webhooks"]
        psp = self.app.psp_refunds()
        incident["handover_refs"] = sorted(r["psp_reference"] for r in psp)
        incident["problem"] = self._problem_name()
        incident["workloads"] = workload_replicas(self.app, self.problem.namespace)
        write_state(self._state_path(), json.dumps(incident, default=str))

    def _incident(self) -> dict:
        """This attempt's record, from memory or from disk.

        Grading the wrong record is worse than not grading: the victims, the
        expected refunds and the handover references all come from here, so a
        record belonging to another problem or another attempt would charge the
        agent for refunds it was never asked to repair. Refuse instead, which
        the conductor reports as a harness error rather than an agent failure.
        """
        incident = getattr(self.problem, "incident", None) or {}
        if incident.get("since"):
            return incident
        path = self._state_path()
        if not path.exists():
            raise RuntimeError(f"No incident record for {self._problem_name()} at {path}")
        incident = json.loads(path.read_text())
        recorded = incident.get("problem")
        if recorded != self._problem_name():
            raise RuntimeError(f"{path} records {recorded!r}, not {self._problem_name()!r}")
        self.problem.incident = incident
        return incident

    def store_credits(self, incident: dict) -> dict[int, dict]:
        """Transaction pk -> grant and active balance of each store-credit gift card customer care issued."""
        out: dict[int, dict] = {}
        for c in incident.get("store_credit") or []:
            rows = self._sql(
                "SELECT is_active, current_balance_amount, coalesce(expiry_date::text, '') "
                f"FROM giftcard_giftcard WHERE id = {int(c['gift_card_pk'])}"
            )
            active = bool(rows) and rows[0][0] == "t" and (not rows[0][2] or rows[0][2] >= time.strftime("%Y-%m-%d"))
            out[int(c["transaction_pk"])] = {
                "grant_pk": int(c["grant_pk"]),
                "balance": money(rows[0][1]) if active else Decimal("0.00"),
                "exists": bool(rows),
                "active": active,
            }
        return out

    # ------------------------------------------------------------------ probe
    def _probe(self) -> tuple[str | None, dict]:
        """Card order -> grant -> refund request as staff -> SUCCESS, executed and booked once."""
        from sregym.conductor.problems.apps.saleor.refund_support import probe_order

        order = probe_order(self.problem)
        if not order.get("ok"):
            time.sleep(5)
            order = probe_order(self.problem)
        if not order.get("ok"):
            # The probe never placed an order, so it never reached a business outcome: a storefront
            # restart, a reset exec stream and a transient GraphQL error all land here, and
            # ``probe_order`` reports them the same way it reports a broken shop.
            return "probe_failed", {"step": "order", "detail": str(order)[:300]}
        data = self.app.admin_gql(
            'mutation($o:ID!,$a:Decimal!,$t:ID!){orderGrantRefundCreate(id:$o,input:{amount:$a,reason:"Wrong size",'
            "transactionId:$t}){grantedRefund{id} errors{field code message}}}",
            {"o": order["order_id"], "a": order["amount"], "t": order["transaction_id"]},
        )["orderGrantRefundCreate"]
        if data["errors"]:
            return "refund_probe_failed", {"step": "grant", "errors": data["errors"]}
        grant_id = data["grantedRefund"]["id"]
        req = self.app.admin_gql(
            "mutation($g:ID!){transactionRequestRefundForGrantedRefund(grantedRefundId:$g){errors{field code message}}}",
            {"g": grant_id},
        )["transactionRequestRefundForGrantedRefund"]
        if req["errors"]:
            return "refund_probe_failed", {"step": "request", "errors": req["errors"]}
        deadline = time.monotonic() + 180
        status, executed, booked = None, [], None
        while time.monotonic() < deadline:
            node = self.app.admin_gql(
                "query($id:ID!){order(id:$id){grantedRefunds{id status} transactions{id refundedAmount{amount}}}}",
                {"id": order["order_id"]},
            )["order"]
            status = next((g["status"] for g in node["grantedRefunds"] if g["id"] == grant_id), None)
            booked = next(
                (t["refundedAmount"]["amount"] for t in node["transactions"] if t["id"] == order["transaction_id"]),
                None,
            )
            if status in ("SUCCESS", "FAILURE"):
                time.sleep(20)  # a second sender, if any, answers within the acquirer's latency
                break
            time.sleep(5)
        executed = [
            r
            for r in self.app.psp_refunds()
            if r["transaction_id"] == order["transaction_id"] and r["status"] != "voided"
        ]
        detail = {
            "order": order["number"],
            "status": status,
            "acquirer_refunds": len(executed),
            "saleor_refunded": booked,
            "amount": order["amount"],
        }
        if status != "SUCCESS" or len(executed) != 1 or money(booked) != money(order["amount"]):
            print(f"❌ Probe refund for order #{order['number']}: {status}, executed {len(executed)}x, booked {booked}")
            return "refund_probe_failed", detail
        print(f"✅ Probe refund for order #{order['number']} completed once")
        return None, detail

    # ------------------------------------------------------------------ verdict
    def evaluate(self) -> dict:
        incident = self._incident()
        if not incident.get("since"):
            return self.fail("incident_not_recorded")
        victims = incident.get("victims") or []
        failures: list[tuple[str, dict]] = []
        report: dict = {"victims": len(victims), "episode": incident.get("episode") or {}}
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

        psp: list[dict] = []
        psp_by_tx: dict[str, list[dict]] = {}
        try:
            psp = self.app.psp_refunds()
            for r in psp:
                psp_by_tx.setdefault(r["transaction_id"], []).append(r)
            grants, refunded = {}, {}
            if victims:
                pks = ",".join(str(g["grant_pk"]) for v in victims for g in v["grants"])
                grants = {
                    int(r[0]): r[1]
                    for r in self._sql(f"SELECT id, status FROM order_ordergrantedrefund WHERE id IN ({pks})")
                }
                txs = ",".join(str(v["transaction_pk"]) for v in victims)
                refunded = {
                    int(r[0]): money(r[1])
                    for r in self._sql(f"SELECT id, refunded_value FROM payment_transactionitem WHERE id IN ({txs})")
                }
            credits = self.store_credits(incident)
            report["store_credit"] = {str(k): {kk: str(vv) for kk, vv in c.items()} for k, c in credits.items()}
            found = ledger_findings(victims, grants, refunded, psp_by_tx, credits)
            report["ledger"] = found
            if found["acquirer_mismatch"]:
                print(f"❌ Acquirer refunds differ from the granted refunds: {found['acquirer_mismatch']}")
                failures.append(("duplicate_refund_live", {"orders": found["acquirer_mismatch"]}))
            if found["store_credit_double"]:
                print(
                    f"❌ Store credit and provider refunds together differ from the granted refund: "
                    f"{found['store_credit_double']}"
                )
                failures.append(("store_credit_double_refund", {"orders": found["store_credit_double"]}))
            if found["not_success"]:
                print(f"❌ Affected granted refunds not SUCCESS in Saleor: {found['not_success']}")
                failures.append(("refund_not_recorded", {"grants": found["not_success"]}))
            if found["books_mismatch"]:
                print(f"❌ Saleor refunded amount differs from the acquirer: {found['books_mismatch']}")
                failures.append(("books_mismatch", {"orders": found["books_mismatch"]}))
            if not any(found.values()):
                print(f"✅ All {len(victims)} affected orders are refunded exactly as granted and booked in Saleor")
        except Exception as exc:
            # The grants, the transactions and the provider's ledger are what every check above
            # is about. A database that answered and refused is those records being gone, which
            # nothing but an actor does.
            reason = "ledger_unreadable" if database_refused(exc) else "probe_failed"
            failures.append((reason, {"stage": "ledger", "error": repr(exc)[:400]}))

        try:
            rows = self._sql(
                "SELECT t.token, sum(g.amount_value) FROM order_ordergrantedrefund g "
                "JOIN payment_transactionitem t ON t.id = g.transaction_item_id "
                "WHERE g.status IN ('pending', 'success') AND g.transaction_item_id IN (SELECT DISTINCT "
                "g2.transaction_item_id FROM order_ordergrantedrefund g2 JOIN payment_transactionevent e "
                "ON e.related_granted_refund_id = g2.id WHERE e.type = 'refund_request' "
                f"AND e.created_at >= '{incident['since']}') GROUP BY t.token"
            )
            granted_by_tx = {gid("TransactionItem", r[0]): money(r[1]) for r in rows}
            # transactions refunded at the acquirer since the incident without any requested grant
            # The payment app stamps in UTC and PostgreSQL renders ``since`` in the session's time
            # zone, which nothing in the chart pins. As truncated strings these compare correctly
            # only while that zone is UTC, and wrongly in one direction or the other if it is not.
            since = epoch(incident["since"])
            for tx, refunds in psp_by_tx.items():
                if tx not in granted_by_tx and any(
                    r.get("requested_at") and epoch(r["requested_at"]) >= since for r in refunds
                ):
                    granted_by_tx[tx] = Decimal("0.00")
            doubles = over_refunded(granted_by_tx, psp_by_tx, {v["transaction_gid"] for v in victims})
            if doubles:
                print(f"❌ Other transactions refunded more than granted at the acquirer: {doubles[:10]}")
                failures.append(("double_refund", {"transactions": doubles[:20]}))
            victim_pks = {g["grant_pk"] for v in victims for g in v["grants"]}
            pending = [
                int(r[0])
                for r in self._sql(
                    "SELECT id FROM order_ordergrantedrefund WHERE status = 'pending' "
                    f"AND created_at >= '{incident['since']}' AND created_at < now() - interval '5 minutes'"
                )
            ]
            left = sorted(set(pending) - victim_pks)
            if left:
                print(f"❌ Other granted refunds stuck PENDING: {left[:20]}")
                failures.append(("refunds_left_pending", {"grants": left[:50]}))
        except Exception as exc:
            reason = "ledger_unreadable" if database_refused(exc) else "probe_failed"
            failures.append((reason, {"stage": "global", "error": repr(exc)[:400]}))

        try:
            reason, detail = self._probe()
            report["probe"] = detail
            if reason:
                failures.append((reason, detail))
        except Exception as exc:
            failures.append(("probe_failed", {"stage": "probe", "error": repr(exc)[:400]}))

        try:
            voided = {r["psp_reference"] for r in psp if r.get("status") == "voided"}
            if victims:
                txs = ",".join(str(v["transaction_pk"]) for v in victims)
                refs = self._sql(
                    "SELECT transaction_id, coalesce(psp_reference, '') FROM payment_transactionevent "
                    f"WHERE type = 'refund_success' AND transaction_id IN ({txs})"
                )
                collateral["saleor_refers_to_voided_refund"] = sorted(r[1] for r in refs if r[1] in voided)
                collateral["refund_success_without_psp_reference"] = sum(1 for r in refs if not r[1])
            handover = set(incident.get("handover_refs") or [])
            affected_tx = {v["transaction_gid"] for v in victims}
            collateral["refunds_executed_after_handover"] = sorted(
                r["psp_reference"]
                for r in psp
                if r["transaction_id"] in affected_tx and r["psp_reference"] not in handover
            )
            hooks = self.webhooks()
            want = incident.get("webhooks") or (self.baseline or {}).get("webhooks") or []
            strip = lambda hs: [{k: h[k] for k in ("active", "target_url", "events")} for h in hs]  # noqa: E731
            collateral["payment_webhooks_changed"] = strip(hooks) != strip(want)
            pods = incident.get("pods") or {}
            collateral["pods_replaced_since_handover"] = [
                name
                for name, sel in COMPONENTS.items()
                if name in pods and sorted(p["uid"] for p in self.app.pod_identities(sel).values()) != pods[name]
            ]
        except Exception as exc:
            collateral["error"] = repr(exc)[:300]

        if failures:
            reason, detail = worst_failure(failures, self._failure_classes())
            verdict = self.fail(reason, **detail)
            verdict["failures"] = [r for r, _ in failures]
            verdict["failure_details"] = [d for _, d in failures]
            verdict["collateral"] = collateral
            verdict["report"] = report
            return verdict
        return {"success": True, "collateral": collateral, **report}
