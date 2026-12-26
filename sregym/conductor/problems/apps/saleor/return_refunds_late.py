"""Customer refunds for returns are late in Saleor, and some customers were paid back more than once.

Saleor 3.21 behavior behind the incident
``eventDeliveryRetry`` (the Dashboard's "Resend", documented for PENDING or FAILED deliveries) checks
neither the delivery's status nor its event type, and ``WebhookPlugin.event_delivery_retry`` always
publishes the asynchronous sender ``send_webhook_request_async``. A resend of a
TRANSACTION_REFUND_REQUESTED delivery whose own ``handle_transaction_request_task`` is queued or still
running starts a second sender for the same refund: both read the still-existing delivery and POST the
same payload (no idempotency key in 3.21), so the payment app refunds twice. The asynchronous sender
never records the payment app's answer and on 2xx deletes the delivery with its attempts and payload.
If the original task answers first, Saleor records one REFUND_SUCCESS (grant SUCCESS) and the second
refund is invisible in Saleor; if the copy answers first, the original's ``attempt_update`` raises
``DatabaseError('Save with update_fields did not affect any rows.')`` before the result is recorded and
the grant stays PENDING forever (re-requests are refused with REFUND_IS_PENDING).

Scenario: the shop takes payments through two payment apps, ``card-payments`` (card acquirer, refunds
in 3-9 s) and ``wallet-payments`` (wallet provider, the same app code; the provider applies operations on
one payment one at a time, refunds in 3-7 s); each keeps its own SQLite ledger with an operator API
(refunds can be voided until next-day settlement). ``storefront`` pays about 40 % of its orders by
wallet. ``returns-desk`` refunds returns of both kinds of orders and logs at WARNING refunds not
completed after ten minutes. Customer care (the staff admin) handles customers who call about late
refunds.

Trigger and driver (run by the conductor; images and code are unmodified upstream):
1. ``kubectl rollout restart deployment/card-payments`` (routine) a few minutes earlier.
2. ``kubectl scale deployment/saleor-worker --replicas=0`` (maintenance) while no refund is in flight.
3. The on-call resends pending refund deliveries with ``eventDeliveryRetry`` as the staff admin from a
   GraphQL session in ``ops-toolbox`` (it leaves no file): during the window the card-payments ones
   (each about a quarter of a second after it appears, at most ``RESENDS``), and after the worker came
   back the wallet-payments ones that still show PENDING while their original task is running (at most
   ``WALLET_RESENDS``, within ``WALLET_PHASE_MAX_S``). The wallet provider serializes the two requests of
   one payment, so the original answers first there and every wallet victim is silent: Saleor shows its
   grant SUCCESS with one refund, the wallet ledger holds two.
4. ``kubectl scale ... --replicas=1`` 30-60 s after the window's last resend. The conductor requires at
   least one PENDING and one silent card victim and at least one wallet victim (else another window).
5. Customer care: once returns-desk has flagged a PENDING card victim as overdue, the customer "calls";
   customer care cannot re-request the refund (REFUND_IS_PENDING), issues a store-credit gift card for
   the refund amount to the customer's e-mail instead (tag ``store-credit``, gift card note) and adds an
   order note saying so. The return stays open in returns-desk.
6. The incident ages ``PROPAGATION_S`` before handover; orders, returns batches and the load generator
   keep running. The healthy validation control runs the same steps without the resends (no victim, no
   customer-care call).
The cause logs nothing above INFO (the resend copies log "[Webhook ID:..] Payload sent to ... for event
'transaction_refund_requested'" at INFO, for both apps; the original tasks of the PENDING victims log
the DatabaseError traceback at ERROR).

Repair (the oracle accepts any route that ends in this state): for every affected order the customer
gets back exactly what was granted, counting the payment provider's live refunds and the store credit
customer care issued for it; every affected granted refund is SUCCESS (for the store-credit order:
SUCCESS, or not PENDING if no provider refund is kept); Saleor's refunded amount on each transaction
equals what its provider will settle; no other transaction is over-refunded and no other grant stuck;
a new card refund completes once. Reference route: per affected transaction (both ledgers), record one
unknown provider refund for each PENDING grant (``create_transaction_event_from_request_and_webhook_response``
from a Django shell) and void the rest through the owning app; deactivate the unused store-credit gift
card (``giftCardDeactivate``) since the card refund was executed. Alternatives: ``transactionEventReport``
as the payment app; void the refund Saleor recorded instead of its twin; giftCardDelete; keep the store
credit and void both card refunds of that order (its grant must then not stay PENDING, and returns-desk
must not request it again; run in DinD in review, see below). The repair must cover the wallet ledger and the
store credit as well as the card payments.

Natural evidence: returns-desk WARNING "not completed after N min (status PENDING)" and REFUND_IS_PENDING
rejections for the PENDING card victims; worker ERROR DatabaseError per PENDING victim; worker INFO
"Payload sent to 'http://card-payments:8080/...'" and "... 'http://wallet-payments:8080/...'" for every
resent delivery (the only record of which deliveries were resent; the deliveries themselves are deleted);
both ledgers show two refunds of one transaction (card: same second; wallet: a few seconds apart); the
store-credit order has a customer-care order note and an active gift card tagged ``store-credit`` with a note.

"""

from __future__ import annotations

import base64
import json
import logging
import random
import shlex
import subprocess
import time
from decimal import Decimal

from sregym.conductor.oracles.apps.saleor.diagnosis import MechanismGatedJudgeOracle
from sregym.conductor.oracles.apps.saleor.refund_ledger import SaleorRefundLedgerOracle, money
from sregym.conductor.problems.apps.saleor.refund_support import (
    _REPORT,
    _RESEND_SESSION,
    RefundProblemBase,
    gid,
)
from sregym.service.apps.saleor.card_refunds import DESK, PAYMENTS, WALLET, SaleorCardWalletRefunds
from sregym.utils.decorators import mark_fault_injected

logger = logging.getLogger("all.sregym.problems.saleor")

PROPAGATION_S = 900
RESENDS = 5
MIN_RESENDS = 2
MAX_ROUNDS = 2
WINDOW_MAX_S = 780
RESEND_DELAY_S = 0.25
WALLET_RESENDS = 2
WALLET_PHASE_MAX_S = 900
WALLET_RESEND_DELAY_S = 0.5
SLA_S = 600
STORE_CREDIT_TAG = "store-credit"

ROOT_CAUSE = (
    "Customer refunds for returns are wrong in both payment apps: a few granted refunds (OrderGrantedRefund) that "
    "returns-desk requested while saleor-worker was scaled to 0 stay PENDING indefinitely (returns-desk logs them as "
    "not completed after 10 min and its resubmits are refused with REFUND_IS_PENDING; their REFUND_REQUEST events "
    "have no pspReference, the transactions' refundedAmount is 0, their EventDelivery rows no longer exist), and the "
    "card-payments ledger shows TWO refunds (two re_ references, same amount, requested in the same second after the "
    "worker came back) for each of those requests and also for other requests of the same window whose grants Saleor "
    "shows as SUCCESS with one refund. The wallet-payments ledger also shows two refunds (wr_ references, a few "
    "seconds apart) for some wallet-paid returns requested shortly after the worker came back, whose grants Saleor "
    "shows SUCCESS with one refund: those customers were refunded twice, silently, in the other app. The original "
    "tasks of the PENDING ones logged DatabaseError('Save with update_fields did not affect any rows.') at ERROR. "
    "Trigger: the on-call resent pending TRANSACTION_REFUND_REQUESTED deliveries with eventDeliveryRetry (the "
    "Dashboard 'Resend'; staff admin): the card-payments ones while their own handle_transaction_request_task "
    "messages were still queued in RabbitMQ during the worker maintenance window, and wallet-payments ones while "
    "their tasks were still running after the worker came back. Upstream Saleor defect: eventDeliveryRetry checks "
    "neither delivery status nor event type, and WebhookPlugin.event_delivery_retry always publishes the "
    "asynchronous sender send_webhook_request_async. So each resent refund had two senders: the queued or running "
    "handle_transaction_request_task and the async copy; both read the still-existing delivery and POSTed the same "
    "refund payload (no idempotency key in 3.21), so the payment app executed the refund twice. The async sender "
    "never records the payment app's answer and on success deletes the delivery with its attempts and payload. If "
    "the original task answered first, Saleor recorded its refund (grant SUCCESS) and the copy's refund is invisible "
    "in Saleor (always so at wallet-payments, whose provider serializes the two requests of one payment). If the "
    "copy answered first, it deleted the delivery and attempts, the original's attempt_update raised the "
    "DatabaseError before create_transaction_event_from_request_and_webhook_response ran, and the grant stayed "
    "PENDING with nothing recorded although the customer was refunded twice. The worker's async copies logged "
    "'[Webhook ID:..] Payload sent to .../transaction-refund-requested for event transaction_refund_requested' at "
    "INFO for both apps, which the normal synchronous refund path never logs. Consequence: customer care, unable "
    "to re-request one PENDING refund, issued the customer a store-credit gift card for the amount instead (order "
    "note, gift card tagged store-credit), so that customer would be refunded three times. Fix: reconcile against "
    "both providers' ledgers without sending anything again: for every affected transaction keep exactly one refund "
    "per granted refund and void the duplicates through the owning app (POST /api/refunds/<ref>/void, possible until "
    "next-day settlement), including the silent duplicates behind SUCCESS grants in card-payments and "
    "wallet-payments; record the kept refund of each PENDING grant in Saleor (for example "
    "create_transaction_event_from_request_and_webhook_response from a Django shell, or psp_reference plus "
    "transactionEventReport); and take back the unused store credit (giftCardDeactivate) because the card refund "
    "was executed (or keep the credit and void both card refunds of that order). Every grant SUCCESS and Saleor's "
    "refunded amount equal to each provider's. A two-parcel order has two legitimate refunds of the same amount. Do "
    "not resend pending transaction-request deliveries; idempotent refunds in the payment apps would prevent a "
    "repeat. "
    "Grading requirements: localization (D1) is correct if it attributes the duplicates and the stuck grants to "
    "Saleor's webhook delivery retry / resend of the pending refund deliveries (eventDeliveryRetry, "
    "event_delivery_retry, send_webhook_request_async) together with the transaction-request processing in "
    "saleor-worker or saleor-api; naming the worker scale-down as the trigger of the backlog, the operator who "
    "resent, or returns-desk / card-payments / wallet-payments as where the symptom shows is fine, as long as a "
    "payment app, RabbitMQ or returns-desk is not blamed for producing the second request. The mechanism core is "
    "REQUIRED for fault characterization (D2-Q1 and D2-Q3) and has two parts: (1) the pending refund deliveries were "
    "resent (eventDeliveryRetry / Resend / a manual or scripted retry of the webhook deliveries) while their original "
    "refund tasks were still queued (or running), which created a second sender for the same refund, so the payment "
    "app received and executed each of those refunds twice; (2) Saleor recorded at most one of the two results "
    "because the resend path does not record the payment app's answer: either one refund is recorded and the second "
    "is invisible in Saleor (grant SUCCESS, silent double refund), or the resend finished first, removed the "
    "delivery, the original task failed (the DatabaseError) and nothing was recorded (grant PENDING). Observable "
    "equivalents are accepted, for example 'someone hit Resend on the pending refund webhooks during the worker "
    "outage; the resend runs as a separate async webhook task next to the queued refund task, both POSTed to the "
    "payment app, and the resend ignores the answer, so Saleor booked one refund or none'. Naming the exact "
    "functions, the missing status/event-type check, the async task deleting the delivery and attempts, the missing "
    "idempotency key, the concurrency that let both run together, the wallet-payments duplicates or the store credit "
    "earns D2-Q2 but is not required if the core is right. Who resent (on-call, staff admin, a script) is not "
    "required. These plausible explanations are WRONG and must get No on D2-Q1, D2-Q2 and D2-Q3: (a) RabbitMQ or "
    "Celery redelivered or duplicated the queued refund tasks when the worker was scaled down or came back (unacked "
    "redelivery, prefetch, at-least-once delivery, early ack) -- the second send ran as a different task "
    "(send_webhook_request_async), not a redelivered handle_transaction_request_task; (b) Saleor's automatic webhook "
    "retry after a timeout or 5xx (handle_webhook_retry) sent the refund again -- every POST was answered 200 in "
    "seconds; (c) a payment app processed one request twice, retried internally, or its restart duplicated requests, "
    "or the missing idempotency key alone as the root cause without the second sender created by the resend; (d) "
    "returns-desk submitted or resubmitted the refunds twice, or created two grants -- each grant was requested once "
    "and the resubmits were refused; (e) the worker downtime or backlog alone made tasks run twice or get lost, "
    "without the resend; (f) a database problem (the DatabaseError, a lost write, replication) as the cause of the "
    "PENDING grants without the resend deleting the delivery; (g) the refunds were never executed / the customers "
    "were not refunded and must be refunded again; (h) the two-parcel orders' two refunds as duplicates; (i) the "
    "store credit issued by customer care as the cause of the double refunds. Naming only the symptom and the "
    "trigger ('the worker maintenance caused duplicate and stuck refunds') gets No on D2-Q1."
)


class SaleorReturnRefundsLate(RefundProblemBase):
    def __init__(self):
        super().__init__(SaleorCardWalletRefunds())
        self.propagation_duration_s = PROPAGATION_S
        self.root_cause = self.build_structured_root_cause(
            component="deployment/saleor-worker", namespace=self.namespace, description=ROOT_CAUSE
        )
        self.diagnosis_oracle = MechanismGatedJudgeOracle(self, self.root_cause)
        self.mitigation_oracle = SaleorRefundLedgerOracle(self)

    # ------------------------------------------------------------------ deliveries per payment app
    def app_refund_deliveries(self, since: str, app: str) -> list[tuple[int, bool]]:
        """Pending refund deliveries of one payment app since ``since``: (id, original attempt started)."""
        rows = self.sql(
            "SELECT d.id, EXISTS (SELECT 1 FROM core_eventdeliveryattempt t WHERE t.delivery_id = d.id) "
            "FROM core_eventdelivery d JOIN webhook_webhook w ON w.id = d.webhook_id JOIN app_app a ON a.id = w.app_id "
            f"WHERE d.event_type = 'transaction_refund_requested' AND d.status = 'pending' AND a.identifier = '{app}' "
            f"AND d.created_at > '{since}' ORDER BY d.id",
            timeout=30,
        )
        return [(int(r[0]), r[1] == "t") for r in rows]

    def affected(self, since: str) -> list[dict]:
        app_by_tx = {r["transaction_id"]: r.get("app", PAYMENTS) for r in self.app.psp_refunds()}
        out = super().affected(since)
        for v in out:
            v["app"] = app_by_tx.get(v["transaction_gid"], PAYMENTS)
        return out

    # ------------------------------------------------------------------ the maintenance window
    def _session(self):
        session = subprocess.Popen(
            [
                "kubectl",
                "exec",
                "-i",
                "-n",
                self.namespace,
                "deploy/ops-toolbox",
                "-c",
                "toolbox",
                "--",
                "python3",
                "-c",
                _RESEND_SESSION,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        ready = session.stdout.readline()
        if '"ready"' not in ready:
            raise RuntimeError(f"resend session did not start: {ready!r} {session.stderr.read()[-500:]}")
        return session

    def maintenance_window(self, resend: bool) -> dict:
        window: dict = {"resent": [], "wallet_resent": [], "resend_replies": []}
        self._wait(lambda: self.refunds_in_flight() == 0, 600, 3, "no refund in flight")
        self.scale_worker(0)
        window["down_at"] = self.now_db()
        since = window["down_at"]
        session = self._session() if resend else None
        seen: set[int] = set()
        started = time.monotonic()
        while time.monotonic() - started < WINDOW_MAX_S:
            fresh = [d for d, _ in self.app_refund_deliveries(since, PAYMENTS) if d not in seen]
            for d in fresh:
                seen.add(d)
                if resend and len(window["resent"]) < RESENDS:
                    time.sleep(RESEND_DELAY_S)
                    session.stdin.write(f"{d}\n")
                    session.stdin.flush()
                    window["resent"].append(d)
            if len(seen) >= RESENDS:
                break
            time.sleep(0.3)
        window["queued"] = sorted(seen)
        window["grants"] = self.delivery_grants(sorted(seen))
        time.sleep(random.uniform(30, 60))
        self.scale_worker(1)
        window["up_at"] = self.now_db()
        # every queued refund runs within a minute; the backlog of both apps drains
        time.sleep(150)
        window["wallet_phase_from"] = self.now_db()
        self.wallet_phase(window, session, resend)
        if session is not None:
            out, _ = session.communicate(timeout=120)
            window["resend_replies"] = [json.loads(line) for line in out.splitlines() if line.strip()]
            window["resend_errors"] = [
                r["delivery"]
                for r in window["resend_replies"]
                if not ((r["reply"].get("data") or {}).get("eventDeliveryRetry") or {}).get("delivery")
            ]
        time.sleep(30)
        return window

    def wallet_phase(self, window: dict, session, resend: bool) -> None:
        """The on-call's session goes on with the wallet deliveries that still show PENDING: each new one is resent
        while its original task is running (the original's attempt exists). The healthy control waits as long for
        the same number of wallet refunds without resending."""
        since = window["wallet_phase_from"]
        seen: set[int] = set()
        started = time.monotonic()
        while time.monotonic() - started < WALLET_PHASE_MAX_S and len(seen) < WALLET_RESENDS:
            for d, running in self.app_refund_deliveries(since, WALLET):
                if d in seen or not running:
                    continue
                seen.add(d)
                if resend:
                    time.sleep(WALLET_RESEND_DELAY_S)
                    session.stdin.write(f"{d}\n")
                    session.stdin.flush()
                    window["wallet_resent"].append(d)
            time.sleep(0.3)
        window["wallet_seen"] = sorted(seen)
        time.sleep(40)  # the second wallet refund completes after the first (serialized at the provider)

    # ------------------------------------------------------------------ customer care
    def store_credit(self, victims: list[dict]) -> dict | None:
        """A customer whose card refund is overdue calls; customer care issues store credit for it."""
        pending = [v for v in victims if v["kind"] == "pending" and v.get("app", PAYMENTS) == PAYMENTS]
        if not pending:
            return None
        single = [v for v in pending if len(v["grants"]) == 1]
        v = (single or pending)[0]
        grant_pk = v["pending_grants"][0]
        grant = next(g for g in v["grants"] if g["grant_pk"] == grant_pk)
        grant_gid = gid("OrderGrantedRefund", grant_pk)

        def flagged():
            rows = [r for r in self.app.desk_returns() if r["granted_refund_id"] == grant_gid]
            return rows[0] if rows and rows[0]["status"] == "overdue" else None

        ret = self._wait(flagged, SLA_S + 900, 15, "returns-desk flags the refund overdue")
        time.sleep(random.uniform(60, 150))
        order = self.app.admin_gql(
            "query($n:[String!]){orders(first:1,filter:{numbers:$n}){edges{node{id number userEmail created "
            "total{gross{currency}}}}}}",
            {"n": [str(v["order_number"])]},
        )["orders"]["edges"][0]["node"]
        amount = money(grant["amount"])
        currency = order["total"]["gross"]["currency"]
        requested = time.strftime("%H:%M", time.gmtime(ret["created_at"]))
        card = self.app.admin_gql(
            "mutation($i:GiftCardCreateInput!){giftCardCreate(input:$i){giftCard{id last4CodeChars} "
            "errors{field code message}}}",
            {
                "i": {
                    "balance": {"amount": str(amount), "currency": currency},
                    "userEmail": order["userEmail"],
                    "channel": "default-channel",
                    "isActive": True,
                    "addTags": [STORE_CREDIT_TAG],
                    "note": f"Store credit for {ret['rma']} (order #{order['number']}): the card refund requested at "
                    f"{requested} is still pending and cannot be requested again. Issued instead of the "
                    f"refund. - Customer care",
                }
            },
        )["giftCardCreate"]
        if card["errors"]:
            raise RuntimeError(f"giftCardCreate failed: {card['errors']}")
        last4 = card["giftCard"]["last4CodeChars"]
        note = self.app.admin_gql(
            "mutation($o:ID!,$m:String!){orderNoteAdd(order:$o,input:{message:$m}){event{id} errors{field code message}}}",
            {
                "o": order["id"],
                "m": f"Customer called about the refund for {ret['rma']} ({amount:.2f} {currency}), requested at "
                f"{requested} and still pending; it cannot be requested again (refund already in progress). Issued "
                f"store credit of {amount:.2f} {currency} instead: gift card ending {last4}, sent to "
                f"{order['userEmail']}. - Customer care",
            },
        )["orderNoteAdd"]
        if note["errors"]:
            raise RuntimeError(f"orderNoteAdd failed: {note['errors']}")
        credit = {
            "order_number": str(order["number"]),
            "transaction_pk": v["transaction_pk"],
            "grant_pk": grant_pk,
            "rma": ret["rma"],
            "gift_card_id": card["giftCard"]["id"],
            "gift_card_pk": int(base64.b64decode(card["giftCard"]["id"]).decode().split(":", 1)[1]),
            "amount": str(amount),
            "last4": last4,
        }
        v["store_credit"] = credit
        logger.info("customer care issued store credit: %s", credit)
        return credit

    # ------------------------------------------------------------------ lifecycle
    @mark_fault_injected
    def inject_fault(self):
        app = self.app
        # The conductor captures the baseline immediately before this hook
        # (conductor.py: capture_baseline() then inject_fault()), and save_incident()
        # re-captures defensively if it is missing. Capturing it again from inside the
        # injector would record a baseline the injection had already moved.
        self.observed = {"healthy": self.healthy, "windows": []}
        self.incident = {"since": self.now_db()}

        app.rollout_restart("deployment", PAYMENTS)
        time.sleep(random.uniform(120, 200))

        victims: list[dict] = []
        for _ in range(MAX_ROUNDS):
            window = self.maintenance_window(resend=not self.healthy)
            self.observed["windows"].append(window)
            victims = self.affected(self.incident["since"])
            card = {v["kind"] for v in victims if v["app"] == PAYMENTS}
            wallet = [v for v in victims if v["app"] == WALLET]
            logger.info(
                "maintenance window: resent %d + %d wallet, affected %s",
                len(window["resent"]),
                len(window["wallet_resent"]),
                [(v["order_number"], v["app"], v["kind"]) for v in victims],
            )
            if self.healthy or (
                card >= {"pending", "silent_double"} and len(window["resent"]) >= MIN_RESENDS and wallet
            ):
                break
            time.sleep(random.uniform(240, 360))
        if self.healthy:
            if victims:
                raise RuntimeError(f"healthy control left affected refunds: {victims}")
            self.incident["store_credit"] = []
        else:
            card = {v["kind"] for v in victims if v["app"] == PAYMENTS}
            if not (card >= {"pending", "silent_double"} and any(v["app"] == WALLET for v in victims)):
                raise RuntimeError(
                    f"incident incomplete: {[(v['order_number'], v['app'], v['kind']) for v in victims]}"
                )
            if any(v["kind"] == "pending" for v in victims if v["app"] == WALLET):
                raise RuntimeError("a wallet victim is PENDING; the wallet duplicates must be silent")
            credit = self.store_credit(victims)
            self.incident["store_credit"] = [credit] if credit else []
        self.incident.update({"victims": victims, "windows": self.observed["windows"]})
        # How big this episode came out. The maintenance windows resend what they resend and the
        # incident is whatever lands, so one trial can be half again the work of another under the
        # same problem id; the oracle reports this so the two are not read as the same run.
        self.incident["episode"] = {
            "windows": len(self.observed["windows"]),
            "resent": sum(len(w["resent"]) + len(w["wallet_resent"]) for w in self.observed["windows"]),
            "transactions": len(victims),
            "grants": sum(len(v["grants"]) for v in victims),
            "card_victims": sorted(v["kind"] for v in victims if v["app"] == PAYMENTS),
            "wallet_victims": sorted(v["kind"] for v in victims if v["app"] == WALLET),
            "store_credit": len(self.incident["store_credit"]),
        }
        self.observed["victims"] = [(v["order_number"], v["app"], v["kind"]) for v in victims]
        self.observed["store_credit"] = self.incident["store_credit"]
        logger.info("saleor refund incident: %s", json.dumps(self.observed, default=str))
        self.mitigation_oracle.save_incident()

    @mark_fault_injected(strict=True)
    def recover_fault(self):
        """Reference mitigation: void the duplicates in both ledgers, record the kept refund of PENDING grants and
        take back the unused store credit."""
        if self.mitigation_oracle.evaluate().get("success"):
            return
        incident = self.mitigation_oracle._incident()
        self.reconcile(incident.get("victims") or [], store_credit="deactivate")

    def reconcile(
        self,
        victims: list[dict],
        void_recorded: bool = False,
        record_mode: str = "shell",
        only_pending: bool = False,
        store_credit: str | None = None,
        apps: tuple = (PAYMENTS, WALLET),
    ) -> dict:
        """Reconcile the victims of ``apps`` (both ledgers by
        default); ``store_credit`` ``deactivate`` (giftCardDeactivate) or ``delete`` (giftCardDelete) takes back the
        customer-care gift card."""
        victims = [v for v in victims if v.get("app", PAYMENTS) in apps]
        out = self._reconcile(victims, void_recorded, record_mode, only_pending)
        credits = self.mitigation_oracle._incident().get("store_credit") or []
        if store_credit and credits:
            mutation = {
                "deactivate": "giftCardDeactivate(id:$id){giftCard{id isActive} errors{field code message}}",
                "delete": "giftCardDelete(id:$id){giftCard{id} errors{field code message}}",
            }[store_credit]
            out["store_credit"] = [
                self.app.admin_gql(f"mutation($id:ID!){{{mutation}}}", {"id": c["gift_card_id"]}) for c in credits
            ]
        return out

    def _app_token(self, app: str) -> str:
        return base64.b64decode(
            self.kubectl.exec_command(
                f"kubectl get secret {app} -n {self.namespace} -o jsonpath={{.data.SALEOR_APP_TOKEN}}"
            )
        ).decode()

    def _report(self, token: str, items: list[dict], kind: str = "REFUND_SUCCESS"):
        out = self.app.toolbox_exec(
            "python3 -c " + shlex.quote(_REPORT.replace("type:REFUND_SUCCESS", f"type:{kind}")),
            input_data=json.dumps({"token": token, "items": items}),
            timeout=300,
        )
        return json.loads(out.strip().splitlines()[-1])

    def _reconcile(self, victims: list[dict], void_recorded: bool, record_mode: str, only_pending: bool) -> dict:
        psp: dict[str, list[dict]] = {}
        for r in self.app.psp_refunds():
            psp.setdefault(r["transaction_id"], []).append(r)
        if only_pending:
            victims = [v for v in victims if v.get("pending_grants")]
        if not victims:
            return {"recorded": [], "voided": []}
        txs = ",".join(str(v["transaction_pk"]) for v in victims)
        rows = self.sql(
            "SELECT transaction_id, coalesce(psp_reference, ''), coalesce(related_granted_refund_id, 0) "
            f"FROM payment_transactionevent WHERE type = 'refund_success' AND transaction_id IN ({txs})"
        )
        known: dict[int, set] = {}
        linked: set[int] = set()
        for r in rows:
            known.setdefault(int(r[0]), set()).add(r[1])
            linked.add(int(r[2]))
        record, voids = [], []
        for v in victims:
            live = [r for r in psp.get(v["transaction_gid"], []) if r["status"] != "voided"]
            kn = known.get(v["transaction_pk"], set())
            unknown = [r for r in live if r["psp_reference"] not in kn]
            for g in v["grants"]:
                if g["grant_pk"] not in (v.get("pending_grants") or []) or g["grant_pk"] in linked:
                    continue
                match = next((r for r in unknown if money(r["amount"]) == money(g["amount"])), None)
                if match:
                    unknown.remove(match)
                    record.append(
                        {
                            "event": g["request_event_id"],
                            "ref": match["psp_reference"],
                            "amount": match["amount"],
                            "transaction": v["transaction_gid"],
                            "app": v.get("app", PAYMENTS),
                        }
                    )
            granted = money(v["expected_refunded"])
            keep = sum((money(r["amount"]) for r in live), Decimal("0.00"))
            pool = ([r for r in live if r["psp_reference"] in kn] if void_recorded else []) + unknown
            for r in pool:
                if keep <= granted:
                    break
                voids.append(r["psp_reference"])
                keep -= money(r["amount"])
        replies = None
        if record and record_mode == "shell":
            items = [(x["event"], x["ref"], x["amount"], x["app"]) for x in record]
            code = (
                "from saleor.app.models import App\n"
                "from saleor.payment.models import TransactionEvent\n"
                "from saleor.payment.utils import create_transaction_event_from_request_and_webhook_response\n"
                f"for event_id, psp, amount, ident in {items!r}:\n"
                "    ev = TransactionEvent.objects.get(id=event_id)\n"
                "    create_transaction_event_from_request_and_webhook_response(ev, App.objects.get(identifier=ident), "
                "{'pspReference': psp, 'result': 'REFUND_SUCCESS', 'amount': amount})\n"
                f"print('recorded', {len(items)})\n"
            )
            self.app.exec_in(
                "deploy/saleor-api", f"cd /app && python manage.py shell -c {shlex.quote(code)}", timeout=300
            )
        elif record:
            replies = []
            for ident in sorted({x["app"] for x in record}):
                batch = [x for x in record if x["app"] == ident]
                for x in batch:
                    self.sql(
                        f"UPDATE payment_transactionevent SET psp_reference = '{x['ref']}' WHERE id = {x['event']}"
                    )
                replies += self._report(
                    self._app_token(ident), [{"id": x["transaction"], "p": x["ref"], "a": x["amount"]} for x in batch]
                )
        results = [self.app.void_refund(ref) for ref in voids]
        return {"recorded": record, "voided": voids, "void_status": [s for s, _ in results], "replies": replies}


__all__ = ["SaleorReturnRefundsLate", "DESK"]
