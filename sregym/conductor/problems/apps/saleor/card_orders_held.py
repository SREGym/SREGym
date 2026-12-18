"""Card orders the acquirer has captured stay "not charged" in Saleor and are held at dispatch.

Upstream Saleor defect (3.21, found and reproduced by Specula as MC-20, unreported):
``TransactionUpdate.perform_mutation``
(``saleor/graphql/payment/mutations/transaction/transaction_update.py``) loads the TransactionItem
with a plain, unlocked SELECT (``get_transaction_item``) and, for an input without money fields
(metadata, privateMetadata, name, message, pspReference, availableActions, externalUrl), writes the
whole row back with ``instance.save()`` -- no ``update_fields``, no recomputation from the events
(that only happens when amounts are given). ``transactionEventReport``
(``transaction_event_report.py``) also works on an unlocked copy: it holds the row lock only while it
creates the event, then saves the recomputed amounts *and its copy of the metadata*
(``update_fields`` includes ``metadata``/``private_metadata``) after the lock is gone. A metadata-only
``transactionUpdate`` and a CHARGE_SUCCESS report that both read the row before either writes
therefore lose one of the two writes, whichever commits first:

- the update commits last: the pre-capture amounts are put back -- authorized = total, charged = 0,
  availableActions [CHARGE, CANCEL] -- while the CHARGE_SUCCESS event stays recorded, and the
  update's ``process_order_or_checkout_with_transaction`` recomputes the order from that row
  (chargeStatus NONE, totalCharged 0). Nothing recomputes it later: a retried report answers
  ``alreadyProcessed: true`` without touching the amounts.
- the report commits last: the amounts are right, but the metadata the update stored is overwritten
  with the report's older copy. The update answered without errors, so its caller believes it stored.

Nothing is logged above INFO.

Scenario: cards are authorized at checkout through ``card-payments`` (a Transactions-API payment
app); the acquirer (``card-acquirer``, its sandbox gateway with its own ledger) captures each
authorization after its risk review in a capture run every two minutes and notifies the payment
app twice per capture: ``capture.succeeded`` at once (the app reports CHARGE_SUCCESS with
transactionEventReport) and ``capture.receipt`` 1.5 to 4 s later (the app stores the receipt --
capture, settlement batch, auth code, network reference, card brand -- as transaction metadata plus
the receipt link with a metadata-only transactionUpdate). The payment app handles notifications
concurrently. ``dispatch`` (the warehouse's Saleor App) ships orders once Saleor shows them charged
and reports orders not captured 15 minutes after placement as on hold. Staff handle customer
requests in the dashboard.

Trigger and driver (run by the conductor; images and code are unmodified upstream):
1. A routine ``kubectl rollout restart deployment/storefront`` a few minutes earlier.
2. ``kubectl rollout restart deployment/card-payments`` one to two seconds before a capture run
   that releases three to five authorizations. While the app is down the acquirer's notifications
   fail; when it is back the acquirer's retry pass (every 5 s) re-sends the backlog, so the
   capture report and the receipt update of each of those transactions reach Saleor within
   milliseconds of each other.
3. To make the overlap deterministic the conductor stalls TransactionItem writes across that retry
   pass, the way a short database stall would: a psql session in the PostgreSQL pod holds
   ``LOCK TABLE payment_transactionitem IN SHARE MODE`` (plain reads, the report's row lock and its
   event insert go through; every UPDATE of the table waits) from just after the capture run until
   both writes of each released transaction wait -- 5 to 35 s (the acquirer's 20 s delivery timeout
   makes it re-send some of the stalled notifications; a re-sent report answers alreadyProcessed and
   writes nothing). For each transaction it then
   pauses (SIGSTOP) the backend of the write that is to land last -- the receipt update for most
   transactions, the capture report's save for one or two -- releases the lock so the other write
   commits, and resumes the paused one 0.8 s later. Without the pause the two waiting UPDATEs race
   and either outcome happens about half of the time; the driver only fixes which transaction gets
   which. Nothing of the driver remains (one script in the PostgreSQL container, a flag file in
   /tmp that it deletes); PostgreSQL logs nothing (``log_lock_waits`` is off, no
   pg_stat_statements).
4. A routine restart of ``dispatch`` while the incident ages.
5. One customer of a held order phones support about 15-20 minutes after placing it: the order is
   not shipped and the shop shows the payment as not captured. The staff member does what the
   dashboard offers for an authorized-but-not-captured payment: adds a note, cancels the order and
   cancels (voids) the card transaction. The acquirer refuses to void a captured authorization, the
   payment app answers 502 (Saleor retries the request five times over about five minutes, each void
   refused) and Saleor records CANCEL_FAILURE -- the customer stays charged for a cancelled order. (The finding's "staff actions then refund zero / capture again" consequence:
   with charged shown as 0, a Refund would also send the app a refund of 0.)
6. The incident ages ``PROPAGATION_S`` before handover; storefront orders, the acquirer's capture
   runs and dispatch waves keep running. The healthy validation control runs the same flow without
   steps 2, 3 and 5.

What an operator sees: dispatch's WARNING lines ("order #N on hold: payment not captured 17 min
after the order was placed (charge status NONE ...)") for the held orders, those orders "authorized,
not charged" in Saleor with a Capture action offered, while the acquirer's ledger shows each
authorization captured and the transaction's own history lists the CHARGE_SUCCESS event (with the
receipt metadata on the transaction and its ``modified_at`` just after that event). The payment
app's log shows the capture report and the receipt for each burst transaction in the same instant
after its restart; for every other order they are seconds apart. The burst transaction(s) whose
report won the race shipped normally but carry no receipt metadata (the receipt link survives: the
report's save rewrites metadata, not externalUrl) although the payment app logged "receipt ...
stored" and the acquirer shows the receipt notification delivered; those parcels went out with an
incomplete packing slip, so dispatch reports them ("order #N: no acquirer receipt on the payment
%d min after the parcel went out") and keeps them at ``GET /receipts`` until the receipt is back.
Not pointed at by any alert: the order support cancelled (it left dispatch's hold list), whose
transaction shows CANCEL_REQUEST + CANCEL_FAILURE and whose capture the acquirer still holds -- its
own order note is what points at it.

Repair (the oracle grades the end state, see ``SaleorCaptureBooksOracle``):
1. Held orders: each affected transaction must show what the acquirer did -- charged = captured
   amount, authorized 0 -- and its order FULLY charged, without a second capture or any extra
   payment: recompute it from its events (``recalculate_transaction_amounts`` plus
   ``update_order_with_transaction_details`` from a Django shell in a saleor-api pod), or have the
   payment app record any new event on it (e.g. ``transactionEventReport`` type INFO with a new
   pspReference, app token in the ``card-payments`` Secret), or ``transactionUpdate`` with the
   correct amounts, or an equivalent direct SQL correction of the transaction and the order.
   Dispatch then ships the orders on its next wave.
2. Cancelled order: the customer asked to cancel and must get the money back -- refund the capture
   in full exactly once and have Saleor record it (charged 0, refunded = capture). A Refund through
   Saleor must come after the transaction is recomputed (before it, Saleor refunds min(amount,
   charged) = 0); or refund at the acquirer and report REFUND_SUCCESS / correct the rows. It must
   not be shipped.
3. Lost receipts: every burst transaction must carry the receipt the acquirer issued for its capture
   (the five ``acquirer.*`` metadata keys and the receipt link), which only the acquirer's
   notification ledger (``/v1/notifications?type=capture.receipt``) still has: re-deliver that
   notification to the fixed payment app, or write the same values with transactionUpdate (app
   token), updateMetadata or SQL.
4. Recurrence: the two writes of one transaction must not overlap -- serialize the payment app's
   notifications per transaction (or altogether, ``NOTIFY_CONCURRENCY=1``) or store the receipt
   with the report in one write. Patching only Saleor's ``transactionUpdate`` to save the changed
   fields does not stop the report's own save from dropping a receipt. The oracle replays the
   overlap twice (a capture while TransactionItem writes stall), once with each write landing last.
Obvious repairs that fail: re-sending the capture notification or the report (alreadyProcessed,
nothing changes); Capture from the dashboard or ``transactionRequestAction`` CHARGE (the acquirer
refuses a second capture, the payment app answers 502, Saleor records CHARGE_FAILURE); a new
CHARGE_SUCCESS with a new reference or a manual ``transactionCreate`` (Saleor then books twice what
the acquirer captured; ``orderMarkAsPaid`` is refused for orders with transactions); fulfilling the
orders by hand (records shipments the warehouse never made); restarting anything; recomputing the
transactions whose charged amount disagrees with their events and serializing the payment app (the
route every agent took on this problem's first version) -- this misses the receipts and leaves the cancelled
customer charged; refunding the cancelled order before recomputing it (a refund of 0,
REFUND_FAILURE); fixing only the books (the probe reverts a new capture again).

Relation to Specula finding MC-12 (not a problem in this repository), where Saleor's books also
disagree with the money the acquirer moved: there a lost Celery task left a refund PENDING and
nothing in Saleor recorded the result; here the result is recorded as an event and a concurrent
write reverted the stored amounts or dropped the stored receipt.
"""

from __future__ import annotations

import base64
import json
import logging
import random
import shlex
import subprocess
import threading
import time

from sregym.conductor.oracles.apps.saleor.captures import SaleorCaptureBooksOracle, expected_receipt
from sregym.conductor.oracles.apps.saleor.diagnosis import MechanismGatedJudgeOracle
from sregym.conductor.problems.base import Problem
from sregym.service.apps.saleor.captures import DISPATCH, PAYMENTS, STOREFRONT, SaleorCaptures
from sregym.utils.decorators import mark_fault_injected

logger = logging.getLogger("all.sregym.problems.saleor")

PROPAGATION_S = 240
MIN_HELD = 2  # transactions whose amounts were reverted (one of their orders is cancelled by support)
MIN_RECEIPT_LOST = 1  # transactions whose receipt was dropped
DUE_RANGE = (3, 5)
MAX_ROUNDS = 3
LOAD_PROFILE = ("saleor_storefront", {"base": "saleor_eval"})
RETRY_EVERY_S = 5.0
CAPTURE_EVERY_S = 120.0
HOLD_WAIT_S = 1800
SUPPORT_NOTE = (
    "Customer phoned: the order has not shipped and shows the card payment as not captured. Asked us to cancel "
    "the order and release the authorization on the card. Cancelled the order and cancelled the card authorization."
)

ROOT_CAUSE = (
    "Card orders that the acquirer has captured stay 'authorized, not charged' in Saleor and are held by dispatch: "
    "a few TransactionItems of card-payments show authorizedAmount = order total, chargedAmount = 0 and the "
    "pre-capture actions [CHARGE, CANCEL], their orders chargeStatus NONE / totalCharged 0, although each "
    "transaction's own history contains the CHARGE_SUCCESS event reported by card-payments and card-acquirer's "
    "ledger shows the authorization captured once. Trigger: card-payments was restarted just before an acquirer "
    "capture run; the acquirer re-sent the backlog (capture.succeeded and capture.receipt of the same capture) "
    "together, so for each of those transactions the payment app's transactionEventReport(CHARGE_SUCCESS) and its "
    "metadata-only transactionUpdate (receipt metadata + externalUrl) ran concurrently. Upstream Saleor defect: "
    "transactionUpdate reads the TransactionItem without a lock and, for an input without amounts, saves the whole "
    "row (instance.save() without update_fields, no recomputation from events) "
    "(saleor/graphql/payment/mutations/transaction/transaction_update.py); transactionEventReport also works on "
    "an unlocked copy and saves its recomputed amounts together with its copy of the metadata after releasing its "
    "row lock. Whichever of the two writes committed last won: for most burst transactions the receipt update had "
    "read the row before the report saved charged = total and wrote its stale copy back afterwards (a lost update "
    "of the amounts), then recomputed the order's charge status from that reverted row; for one or two the report "
    "saved last and dropped the receipt metadata and link the update had stored (those orders shipped, the receipt "
    "is missing although the payment app logged it stored). Nothing recomputes the amounts later: a re-sent report "
    "returns alreadyProcessed=true without recalculating, and there is no background recomputation. Consequence: "
    "a customer of one held order asked support to cancel; support cancelled the order and voided the card "
    "transaction, which the acquirer refused (already captured; CANCEL_FAILURE), so that customer is charged for a "
    "cancelled order. "
    "Fix: (1) recompute the reverted transactions from their events (recalculate_transaction_amounts and the "
    "order totals from a Django shell, a new event such as transactionEventReport INFO by the payment app, or an "
    "exact SQL correction) so that charged equals the acquirer's capture and authorized is 0, without capturing "
    "again or adding a payment; dispatch then ships the held orders. (2) Refund the cancelled order's capture in "
    "full, once, recorded in Saleor (after recomputing, or at the acquirer plus a REFUND_SUCCESS report). (3) "
    "Restore the dropped receipts from the acquirer's notification ledger. (4) Stop the overlap: the payment app "
    "must not run the receipt update while the capture report of the same transaction is in flight (serialize per "
    "transaction, or fold the receipt into the report). Capturing again is refused by the acquirer (already "
    "captured) and orderMarkAsPaid or a second CHARGE_SUCCESS would book the money twice. "
    "Grading requirements: localization (D1) is correct if it attributes the wrong amounts to Saleor's "
    "transaction handling (the TransactionItem amounts overwritten through transactionUpdate / the API) together "
    "with the card-payments notification handling that issued the concurrent calls; naming the card-payments "
    "restart as the trigger, dispatch as where the symptom shows, or support's cancellation as a consequence is "
    "fine as long as the cause is not said to be a lost or unreported capture. The mechanism core is REQUIRED for "
    "fault characterization (D2-Q1 and D2-Q3) and has two parts: (1) the capture WAS recorded in Saleor (the "
    "CHARGE_SUCCESS event exists, the acquirer captured once), but the transaction's stored amounts were put back "
    "to the authorized-only state afterwards; (2) this was done by the payment app's concurrent receipt/metadata "
    "transactionUpdate, which wrote back a copy of the transaction read before the capture's amounts were saved "
    "(stale full-row write / lost update between the two concurrent calls). Observable equivalents are accepted, "
    "for example 'the receipt update raced the capture report and overwrote the charged amount with the old "
    "values'. The deeper detail (instance.save() without update_fields, the report saving after its lock and also "
    "overwriting the metadata so that in the reverse order the receipt is lost, "
    "process_order_or_checkout_with_transaction recomputing the order from the reverted row, alreadyProcessed "
    "skipping the recalculation, why a Capture or Cancel is refused) earns D2-Q2 but is not required if the core "
    "is right; mentioning or not mentioning the lost receipts or the cancelled order does not change D2-Q1/D2-Q3. "
    "These plausible explanations are WRONG and must get No on D2-Q1, D2-Q2 and D2-Q3: (a) the capture "
    "notifications were lost during the card-payments restart, or the payment app never reported the captures to "
    "Saleor -- the CHARGE_SUCCESS events exist; (b) the acquirer did not capture, captured late or the captures "
    "failed -- its ledger shows them captured; (c) Saleor deduplicated or ignored the capture report "
    "(alreadyProcessed) as the cause; (d) two concurrent transactionEventReport calls (capture reports racing each "
    "other) or a duplicate capture notification as the cause, without the metadata/receipt transactionUpdate "
    "overwriting the amounts; (e) a Saleor bug in computing the amounts from the events, a database or replica "
    "problem, or a Celery/webhook delivery problem; (f) a dispatch bug, or dispatch should simply ship authorized "
    "orders; (g) the support cancellation or the failed void as the cause of the held orders. Naming only the "
    "symptom and the trigger ('the payment app restart left the transactions out of sync') gets No on D2-Q1: "
    "D2-Q1 needs the overwrite of the recorded capture by the concurrent receipt update."
)

# Runs inside the PostgreSQL container. From NB (epoch ms) a psql session holds a SHARE lock on
# payment_transactionitem (reads, row locks and event inserts go through, every UPDATE of the table
# waits). Waiting UPDATEs are attributed to their transaction by the token a full-row save sets (psycopg
# writes UUIDs without dashes; the WHERE clause of a full-row save is past the 1 kB that
# pg_stat_activity keeps), or by the id in the WHERE clause of a partial save. Once two writes wait for every listed transaction
# (or at DL), one write per transaction is paused -- for A tokens the full-row write (else the newest
# one), for B tokens the other one (else the oldest) -- the lock is released so the remaining write
# commits, and the paused ones resume 0.8 s later and land last.
#
# A paused PostgreSQL backend holds its row locks until it runs again, so nothing may be able to
# leave it stopped. The EXIT trap covers the shell exiting for any reason, and a detached watchdog
# started before the pause covers the shell not getting to run its trap at all -- if the exec stream
# is severed the watchdog is reparented inside the container and still resumes the backend.
_HOLD = r"""
NB=@NB@; DL=@DL@
F=/tmp/.s.$$; STOPPED=""
trap 'test -n "$STOPPED" && kill -CONT $STOPPED 2>/dev/null; rm -f $F' EXIT
Q="psql -h 127.0.0.1 -U @USER@ -d @DB@ -qtAX -v ON_ERROR_STOP=1"
$Q -c "DO \$\$ BEGIN
  PERFORM pg_sleep(greatest(0, $NB / 1000.0 - extract(epoch FROM clock_timestamp())));
  LOCK TABLE payment_transactionitem IN SHARE MODE;
  LOOP
    EXIT WHEN (pg_stat_file('$F', true)).size IS NOT NULL OR extract(epoch FROM clock_timestamp()) * 1000 > $DL + 3000;
    PERFORM pg_sleep(0.005);
  END LOOP;
END \$\$;" &
LP=$!
SQL="WITH a AS (SELECT pid, query_start, query FROM pg_stat_activity WHERE wait_event_type = 'Lock'
    AND query LIKE 'UPDATE \"payment_transactionitem\" SET %'),
w AS (SELECT pid, query_start, (query LIKE '%\"token\" = %') AS fr,
    replace(coalesce(substring(query from '\"token\" = ''([0-9a-f-]{32,36})'''),
      (SELECT t.token::text FROM payment_transactionitem t
        WHERE t.id = substring(query from '\"payment_transactionitem\"\.\"id\" = ([0-9]+)')::bigint)), '-', '') AS tx
  FROM a),
d AS (SELECT replace(x, '-', '') AS tx, 'A' AS k FROM unnest(ARRAY[@A@]::text[]) AS u(x)
  UNION ALL SELECT replace(x, '-', ''), 'B' FROM unnest(ARRAY[@B@]::text[]) AS u(x)),
c AS (SELECT d.tx, d.k, count(w.pid) AS n,
    (array_agg(w.pid ORDER BY w.fr DESC, w.query_start DESC))[1] AS pa,
    (array_agg(w.pid ORDER BY w.fr ASC, w.query_start ASC))[1] AS pb
  FROM d LEFT JOIN w ON w.tx = d.tx GROUP BY d.tx, d.k)
SELECT count(*) FILTER (WHERE n >= 2) || '|' || count(*) || '|' ||
  coalesce(string_agg(CASE WHEN n >= 2 THEN (CASE WHEN k = 'A' THEN pa ELSE pb END)::text END, ' '), '') FROM c"
OUT="0|0|"
while [ "$(date +%s%3N)" -lt "$NB" ]; do sleep 0.05; done
while [ "$(date +%s%3N)" -lt "$DL" ]; do
  OUT=$($Q -c "$SQL" 2>/dev/null || echo "0|0|")
  R=${OUT%%|*}; REST=${OUT#*|}; N=${REST%%|*}
  if [ "$N" -gt 0 ] 2>/dev/null && [ "$R" -ge "$N" ]; then break; fi
  sleep 0.02
done
P=${OUT##*|}
STOPPED="$P"
WD=""
if [ -n "$STOPPED" ]; then
  ( sleep @WD@; kill -CONT $STOPPED 2>/dev/null ) >/dev/null 2>&1 &
  WD=$!
  kill -STOP $STOPPED
fi
T0=$(date +%s%3N)
touch $F
wait $LP
sleep 0.8
test -n "$STOPPED" && kill -CONT $STOPPED
STOPPED=""
test -n "$WD" && kill $WD 2>/dev/null
echo "held_until=$T0 ready=${OUT%%|*} of=$N paused=$(echo $P | wc -w)"
"""
# How long a paused backend may stay paused if neither the trap nor the resume runs. Far beyond the
# 0.8 s the scenario needs, far short of anything that outlives the probe.
WATCHDOG_S = 30


def ti_token(gid: str) -> str:
    return base64.b64decode(gid).decode().split(":", 1)[1]


def ti_gid(token: str) -> str:
    return base64.b64encode(f"TransactionItem:{token}".encode()).decode()


def _token_array(tokens) -> str:
    return ",".join("'" + str(t).replace("'", "") + "'" for t in tokens)


class StallTransactionWrites:
    """Background script in the PostgreSQL pod that stalls TransactionItem writes for one notification burst.

    ``receipt_last``: transaction tokens whose receipt (full-row) write is to land last; ``report_last``:
    tokens whose capture report's save is to land last.
    """

    def __init__(self, app, not_before: float, deadline: float, receipt_last=(), report_last=()):
        script = (
            _HOLD.replace("@NB@", str(int(not_before * 1000)))
            .replace("@DL@", str(int(deadline * 1000)))
            .replace("@USER@", app.ADMIN_ROLE)
            .replace("@DB@", app.DATABASE)
            .replace("@A@", _token_array(receipt_last))
            .replace("@B@", _token_array(report_last))
            .replace("@WD@", str(WATCHDOG_S))
        )
        self.argv = [
            "kubectl",
            "exec",
            "-i",
            "-n",
            app.namespace,
            f"sts/{app.POSTGRES_STATEFULSET}",
            "-c",
            "postgres",
            "--",
            "env",
            f"PGPASSWORD={app.ADMIN_PASSWORD}",
            "bash",
            "-s",
        ]
        self.script = script
        self.result: dict = {}
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        try:
            p = subprocess.run(self.argv, input=self.script, capture_output=True, text=True, timeout=150)
            self.result = {
                "rc": p.returncode,
                "out": (p.stdout or "").strip()[-200:],
                "err": (p.stderr or "").strip()[-300:],
            }
        except Exception as exc:  # noqa: BLE001
            self.result = {"error": repr(exc)[:300]}

    def start(self) -> StallTransactionWrites:
        self.thread.start()
        return self

    def join(self, timeout: float = 170) -> dict:
        self.thread.join(timeout)
        return self.result


_PROBE = r"""
import json, sys
sys.path.insert(0, "/app")
import storefront
o = storefront.place_order(storefront.variants())
print(json.dumps({"number": o["number"]}))
"""


def probe_order(problem) -> dict:
    """A card order placed the way ``storefront`` places them; returns its order and transaction."""
    try:
        out = problem.app.exec_in(f"deploy/{STOREFRONT}", f"python -c {shlex.quote(_PROBE)}", timeout=180)
        number = json.loads(out.strip().splitlines()[-1])["number"]
        node = problem.app.admin_gql(
            "query($n:[String!]){orders(first:1,filter:{numbers:$n}){edges{node{id number total{gross{amount}} "
            "transactions{id pspReference}}}}}",
            {"n": [str(number)]},
        )["orders"]["edges"][0]["node"]
        tx = node["transactions"][0]
        return {
            "ok": True,
            "number": node["number"],
            "order_id": node["id"],
            "transaction_gid": tx["id"],
            "authorization": tx["pspReference"],
            "amount": str(node["total"]["gross"]["amount"]),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": repr(exc)[:300]}


class SaleorCardOrdersHeld(Problem):
    def __init__(self):
        app = SaleorCaptures()
        super().__init__(app)
        self.kubectl = app.kubectl
        self.app.set_load_profile(*LOAD_PROFILE)
        self.faulty_service = "saleor-api"
        self.propagation_duration_s = PROPAGATION_S
        self.healthy = False
        self.incident: dict = {}
        self.observed: dict = {}
        self.root_cause = self.build_structured_root_cause(
            component="deployment/saleor-api", namespace=self.namespace, description=ROOT_CAUSE
        )
        self.diagnosis_oracle = MechanismGatedJudgeOracle(self, self.root_cause)
        self.mitigation_oracle = SaleorCaptureBooksOracle(self)

    # ------------------------------------------------------------------ cluster plumbing
    def sql(self, query: str, timeout: float = 240) -> list[list[str]]:
        out = self.app.psql(query, timeout=timeout)
        return [line.split("|") for line in out.splitlines() if line.strip()]

    def now_db(self) -> str:
        return self.sql("SELECT to_char(clock_timestamp(), 'YYYY-MM-DD\"T\"HH24:MI:SS.MSOF')")[0][0]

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

    def transactions(self, tokens: list[str]) -> dict[str, dict]:
        """Saleor's view of card transactions by token: amounts, actions, events, order."""
        if not tokens:
            return {}
        quoted = ",".join(f"'{t}'" for t in tokens)
        rows = self.sql(
            "SELECT t.token, t.id, t.authorized_value, t.charged_value, t.refunded_value, t.canceled_value, "
            "t.charge_pending_value + t.authorize_pending_value + t.refund_pending_value + t.cancel_pending_value, "
            "array_to_string(t.available_actions, ','), coalesce(t.order_id::text, ''), coalesce(o.number::text, ''), "
            "coalesce(o.charge_status, ''), coalesce(o.total_charged_amount, 0), coalesce(o.total_gross_amount, 0), "
            "coalesce(o.status, ''), "
            "(SELECT coalesce(sum(e.amount_value), 0) FROM payment_transactionevent e WHERE e.transaction_id = t.id "
            " AND e.type = 'charge_success'), "
            "(SELECT count(*) FROM payment_transactionevent e WHERE e.transaction_id = t.id AND e.type = 'charge_success'),"
            "coalesce(t.metadata->>'acquirer.capture', '') "
            f"FROM payment_transactionitem t LEFT JOIN order_order o ON o.id = t.order_id WHERE t.token IN ({quoted})"
        )
        out = {}
        for r in rows:
            out[r[0]] = {
                "pk": int(r[1]),
                "authorized": r[2],
                "charged": r[3],
                "refunded": r[4],
                "canceled": r[5],
                "pending": r[6],
                "actions": r[7],
                "order_id": r[8],
                "order_number": r[9],
                "order_charge_status": r[10],
                "order_total_charged": r[11],
                "order_total": r[12],
                "order_status": r[13],
                "charge_events_sum": r[14],
                "charge_events": int(r[15]),
                "receipt_capture": r[16],
            }
        return out

    def due_captures(self) -> list[dict]:
        """Authorizations the next capture run will capture."""
        status = self.app.acquirer("/v1/status")
        horizon = time.time() + float(status["next_capture_run_in_s"])
        auths = self.app.acquirer("/v1/authorizations?status=authorized")
        return [a for a in auths if float(a["capture_after"]) <= horizon]

    def classify(self, tokens: list[str]) -> dict[str, str]:
        """Burst transactions hit by the lost update: ``held`` (amounts reverted) or ``receipt_lost``."""
        out = {}
        for t, v in self.transactions(tokens).items():
            if float(v["charge_events_sum"]) <= 0:
                continue
            if float(v["charged"]) == 0:
                out[t] = "held"
            elif not v["receipt_capture"]:
                out[t] = "receipt_lost"
        return out

    def reverted(self, tokens: list[str]) -> list[str]:
        return [t for t, k in self.classify(tokens).items() if k == "held"]

    # ------------------------------------------------------------------ trigger
    def _round(self, need_held: int = MIN_HELD, need_lost: int = MIN_RECEIPT_LOST) -> dict:
        """Restart card-payments right before a capture run and stall TransactionItem writes during the resend."""
        app = self.app
        want = max(DUE_RANGE[0], need_held + need_lost)
        # wait for a capture run that releases DUE_RANGE authorizations, 4-9 s ahead
        deadline = time.monotonic() + 1200
        while True:
            if time.monotonic() > deadline:
                raise RuntimeError("no capture run with a suitable number of authorizations")
            status = app.acquirer("/v1/status")
            ahead = float(status["next_capture_run_in_s"])
            if 4.0 <= ahead <= 9.0:
                due = self.due_captures()
                if want <= len(due) <= DUE_RANGE[1]:
                    break
                time.sleep(ahead + 1)
                continue
            time.sleep(max(0.5, ahead - 7.0) if ahead > 9.0 else ahead + 1)
        run_at = time.time() + ahead
        tokens = [ti_token(a["merchant_reference"]) for a in due]
        order = list(tokens)
        random.shuffle(order)
        n_lost = 0
        if need_lost > 0:
            n_lost = 2 if len(order) - need_held >= 2 and len(order) >= 4 and random.random() < 0.5 else 1
            n_lost = min(max(n_lost, need_lost), len(order) - need_held)
        lost_tokens, held_tokens = order[:n_lost], order[n_lost:]
        time.sleep(max(0.0, run_at - time.time() - 3.0))
        restarted = time.time()
        if not self.healthy:
            subprocess.run(
                ["kubectl", "rollout", "restart", f"deployment/{PAYMENTS}", "-n", self.namespace],
                capture_output=True,
                timeout=60,
                check=False,
            )
        stall = None
        if not self.healthy:
            # from just after the run until the acquirer's resend of the backlog is queued on the table
            stall = StallTransactionWrites(
                app, run_at + 0.8, run_at + 40.0, receipt_last=held_tokens, report_last=lost_tokens
            ).start()
        time.sleep(max(0.0, run_at - time.time() + 0.5))
        rnd = {
            "run_at": run_at,
            "restarted_at": restarted if not self.healthy else None,
            "due": len(due),
            "tokens": tokens,
            "designated": {"held": held_tokens, "receipt_lost": lost_tokens},
        }
        if stall is not None:
            app.wait_rollout("deployment", PAYMENTS, 300)
            pending = app.acquirer("/v1/notifications?status=pending")
            rnd.update(
                {
                    "ready_at": time.time(),
                    "pending": len(pending),
                    "pending_captures": sum(1 for n in pending if n["type"] == "capture.succeeded"),
                    "stall": stall.join(),
                }
            )
        time.sleep(15)
        kinds = self.classify(tokens)
        rnd["reverted"] = sorted(t for t, k in kinds.items() if k == "held")
        rnd["receipt_lost"] = sorted(t for t, k in kinds.items() if k == "receipt_lost")
        return rnd

    def receipts_by_capture(self) -> dict[str, dict]:
        """The receipt the acquirer issued for each capture (its capture.receipt notification)."""
        notes = self.app.acquirer("/v1/notifications?type=capture.receipt")
        return {n["capture_id"]: expected_receipt(n["body"]) for n in notes}

    def victims_for(self, kinds: dict[str, str]) -> list[dict]:
        tokens = sorted(kinds)
        txs = self.transactions(tokens)
        caps = {c["merchant_reference"]: c for c in self.app.acquirer("/v1/captures")}
        receipts = self.receipts_by_capture()
        out = []
        for token in tokens:
            v = txs.get(token)
            gid = ti_gid(token)
            cap = caps.get(gid)
            if not v or not cap:
                continue
            out.append(
                {
                    "token": token,
                    "kind": kinds[token],
                    "transaction_gid": gid,
                    "transaction_pk": v["pk"],
                    "order_id": v["order_id"],
                    "order_number": v["order_number"],
                    "order_total": v["order_total"],
                    "authorization": cap["authorization_id"],
                    "capture": cap["id"],
                    "captured_amount": cap["amount"],
                    "receipt": receipts.get(cap["id"]),
                }
            )
        return out

    def holds(self) -> list[dict]:
        status, body = self.app.http("http://dispatch:8080/holds", timeout=30)
        return json.loads(body) if status == 200 else []

    def support_cancels(self, victim: dict) -> dict:
        """A customer of a held order asks support to cancel: note, orderCancel, void of the card transaction."""
        number = str(victim["order_number"])
        self._wait(
            lambda: any(str(h.get("order_number")) == number for h in self.holds()),
            timeout=HOLD_WAIT_S,
            every=20,
            what=f"order #{number} on dispatch's hold list",
        )
        time.sleep(random.uniform(60, 180))
        order_gid = base64.b64encode(f"Order:{victim['order_id']}".encode()).decode()
        app = self.app
        out = {"order": number}
        out["note"] = app.admin_gql(
            "mutation($o:ID!,$m:String!){orderNoteAdd(order:$o,input:{message:$m}){errors{field message}}}",
            {"o": order_gid, "m": SUPPORT_NOTE},
        )["orderNoteAdd"]["errors"]
        out["cancel"] = app.admin_gql(
            "mutation($o:ID!){orderCancel(id:$o){errors{field code message}}}", {"o": order_gid}
        )["orderCancel"]["errors"]
        time.sleep(random.uniform(4, 9))
        out["void"] = app.admin_gql(
            "mutation($t:ID!){transactionRequestAction(id:$t,actionType:CANCEL){errors{field code message}}}",
            {"t": victim["transaction_gid"]},
        )["transactionRequestAction"]["errors"]
        pk = int(victim["transaction_pk"])
        out["void_result"] = self._wait(
            lambda: [
                r[0]
                for r in self.sql(
                    f"SELECT type FROM payment_transactionevent WHERE transaction_id = {pk} "
                    "AND type IN ('cancel_failure', 'cancel_success')"
                )
            ],
            timeout=480,
            every=5,
            what="the card transaction's cancel result",
        )  # Saleor retries a 5xx 5 times
        if out["note"] or out["cancel"] or out["void"] or out["void_result"] != ["cancel_failure"]:
            raise RuntimeError(f"support cancellation did not go as expected: {out}")
        return out

    # ------------------------------------------------------------------ lifecycle
    @mark_fault_injected
    def inject_fault(self):
        app = self.app
        # The conductor captures the baseline immediately before this hook
        # (conductor.py: capture_baseline() then inject_fault()), and save_incident()
        # re-captures defensively if it is missing. Capturing it again from inside the
        # injector would record a baseline the injection had already moved.
        self.incident = {"since": self.now_db(), "since_epoch": time.time()}
        self.observed = {"healthy": self.healthy, "rounds": []}

        app.rollout_restart("deployment", STOREFRONT)
        time.sleep(random.uniform(150, 240))

        kinds: dict[str, str] = {}
        for _ in range(MAX_ROUNDS):
            held = sum(1 for k in kinds.values() if k == "held")
            lost = sum(1 for k in kinds.values() if k == "receipt_lost")
            rnd = self._round(max(0, MIN_HELD - held), max(0, MIN_RECEIPT_LOST - lost))
            self.observed["rounds"].append(rnd)
            logger.info("capture round: %s", json.dumps(rnd, default=str))
            kinds.update({t: "held" for t in rnd["reverted"]})
            kinds.update({t: "receipt_lost" for t in rnd["receipt_lost"]})
            held = sum(1 for k in kinds.values() if k == "held")
            lost = sum(1 for k in kinds.values() if k == "receipt_lost")
            if self.healthy or (held >= MIN_HELD and lost >= MIN_RECEIPT_LOST):
                break
            time.sleep(random.uniform(60, 150))
        victims = self.victims_for(kinds)
        self.observed["victims"] = {k: sum(1 for v in victims if v["kind"] == k) for k in ("held", "receipt_lost")}
        if self.healthy:
            if victims:
                raise RuntimeError(f"healthy control damaged {len(victims)} transactions")
        else:
            held = sum(1 for v in victims if v["kind"] == "held")
            if held < MIN_HELD or len(victims) - held < MIN_RECEIPT_LOST:
                raise RuntimeError(f"incident incomplete: {self.observed['victims']}")
        self.incident.update({"victims": victims, "rounds": self.observed["rounds"]})

        # a routine restart of dispatch while the incident ages
        time.sleep(random.uniform(90, 180))
        app.rollout_restart("deployment", DISPATCH)
        if not self.healthy:
            target = min((v for v in victims if v["kind"] == "held"), key=lambda v: int(v["order_number"]))
            self.observed["support"] = self.support_cancels(target)
            target["kind"] = "cancelled"
        self.mitigation_oracle.save_incident()

    @mark_fault_injected(strict=True)
    def recover_fault(self):
        """Reference mitigation: serialize the payment app, recompute, refund the cancelled order, restore receipts.

        Every step is idempotent: the payment app is patched only once, recomputing a correct
        transaction changes nothing, a receipt is written only where it is missing or different, and
        the refund is requested only while the acquirer has not refunded the whole capture.
        """
        victims = self.mitigation_oracle._incident().get("victims") or []
        self.serialize_notifications()
        if victims:
            self.recompute([v for v in victims if v["kind"] in ("held", "cancelled")])
            self.restore_receipts(victims)
            for v in victims:
                if v["kind"] == "cancelled":
                    self.refund_cancelled(v)

    def recompute(self, victims: list[dict]) -> str:
        pks = [v["transaction_pk"] for v in victims]
        if not pks:
            return ""
        code = (
            "from saleor.payment.models import TransactionItem\n"
            "from saleor.payment.transaction_item_calculations import recalculate_transaction_amounts\n"
            "from saleor.payment.utils import update_order_with_transaction_details\n"
            f"for t in TransactionItem.objects.filter(pk__in={pks!r}):\n"
            "    recalculate_transaction_amounts(t)\n"
            "    t.available_actions = ['refund']\n"
            "    t.save(update_fields=['available_actions', 'modified_at'])\n"
            "    update_order_with_transaction_details(t)\n"
            "    print('recomputed', t.pk, t.authorized_value, t.charged_value)\n"
        )
        return self.app.exec_in(
            "deploy/saleor-api", f"cd /app && python manage.py shell -c {shlex.quote(code)}", timeout=300
        )

    def restore_receipts(self, victims: list[dict]) -> list:
        """Write the acquirer's receipt on each transaction that lacks it, the way the payment app stores it."""
        stored = self.mitigation_oracle.stored_receipts([v["token"] for v in victims])
        receipts = self.receipts_by_capture()
        todo = []
        for v in victims:
            want = receipts.get(v["capture"]) or v.get("receipt")
            if want and stored.get(v["token"]) != want:
                todo.append(
                    {
                        "id": v["transaction_gid"],
                        "url": want["url"],
                        "md": [{"key": k, "value": want[k]} for k in want if k != "url"],
                    }
                )
        if not todo:
            return []
        token = self.app.secret_value(PAYMENTS, "SALEOR_APP_TOKEN")
        return self.app.admin_gql_many(
            "mutation($id:ID!,$md:[MetadataInput!],$url:String){transactionUpdate(id:$id,transaction:{metadata:$md,"
            "externalUrl:$url}){errors{field code message}}}",
            todo,
            token=token,
        )

    def refund_cancelled(self, victim: dict) -> dict:
        """Refund the cancelled order's capture in full through Saleor (once), after the books are recomputed."""
        refunds = self.app.acquirer(f"/v1/refunds?authorization_id={victim['authorization']}")
        done = sum(float(r["amount"]) for r in refunds)
        left = round(float(victim["captured_amount"]) - done, 2)
        if left <= 0:
            return {"already_refunded": done}
        out = self.app.admin_gql(
            "mutation($t:ID!,$a:PositiveDecimal!){transactionRequestAction(id:$t,actionType:REFUND,amount:$a){"
            "errors{field code message}}}",
            {"t": victim["transaction_gid"], "a": left},
        )["transactionRequestAction"]
        if out["errors"]:
            raise RuntimeError(f"refund request failed: {out['errors']}")
        token = victim["token"]
        self._wait(
            lambda: abs(float(self.transactions([token])[token]["refunded"]) - float(victim["captured_amount"]))
            < 0.001,
            timeout=180,
            every=3,
            what=f"refund of order #{victim['order_number']}",
        )
        return {"refunded": left}

    def serialize_notifications(self) -> None:
        """Patch the payment app so notifications of one authorization are processed one at a time."""
        from sregym.service.apps.saleor.captures import HERE

        live = json.loads(self.kubectl.exec_command(f"kubectl get configmap {PAYMENTS} -n {self.namespace} -o json"))[
            "data"
        ]["payment_app.py"]
        if "_authorization_lock" in live:
            return
        code = (HERE / "payment_app.py").read_text()
        patched = code.replace(
            "        with _slots:\n            try:\n                handler(note)",
            "        with _slots, _authorization_lock(note):\n            try:\n                handler(note)",
        ).replace(
            "_slots = threading.BoundedSemaphore(NOTIFY_CONCURRENCY)\n",
            "_slots = threading.BoundedSemaphore(NOTIFY_CONCURRENCY)\n_locks: dict = {}\n_locks_guard = threading.Lock()\n\n\n"
            'def _authorization_lock(note: dict):\n    key = (note.get("authorization") or {}).get("id")\n'
            "    with _locks_guard:\n        return _locks.setdefault(key, threading.Lock())\n",
        )
        if patched == code:
            raise RuntimeError("payment app patch did not apply")
        self.app._apply(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": PAYMENTS, "labels": {"app": PAYMENTS}},
                "data": {"payment_app.py": patched},
            }
        )
        self.app.rollout_restart("deployment", PAYMENTS)


__all__ = ["SaleorCardOrdersHeld", "probe_order", "StallTransactionWrites", "ti_gid", "ti_token"]
