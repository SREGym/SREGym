"""Calibrate the mechanism-gated diagnosis judge of saleor_card_orders_held.

Five correct diagnoses (full, terse, observable-only, trigger named first, with the lost receipt and the
cancelled order) and six plausible-but-wrong ones (all name the same component and symptom; only the
mechanism differs), each judged ``--repeat`` times. All correct ones must pass, all wrong must fail.

    JUDGE_MODEL_ID=anthropic/claude-opus-5-5 ANTHROPIC_API_BASE=http://127.0.0.1:18090 \
    ANTHROPIC_API_KEY=... python tests/integration/apps/saleor/judge_card_orders_held.py --output judge.json
"""

import argparse
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from sregym.conductor.oracles.apps.saleor.diagnosis import MechanismGatedJudgeOracle  # noqa: E402
from sregym.conductor.problems.apps.saleor import card_orders_held as P  # noqa: E402
from sregym.conductor.problems.base import Problem  # noqa: E402

SYMPTOM = (
    "Symptom: dispatch logs 'WARNING dispatch: order #612 on hold: payment not captured 17 min after the order was "
    "placed (charge status NONE, 95.00 USD, charged 0.00)' and the same for order #618 (114.00 USD); GET "
    "dispatch:8080/holds lists both. In Saleor both orders are chargeStatus NONE / authorizeStatus FULL, totalCharged "
    "0, and their card-payments TransactionItems show authorizedAmount = total, chargedAmount 0 and availableActions "
    "[CHARGE, CANCEL]. Each transaction's events are AUTHORIZATION_REQUEST, AUTHORIZATION_SUCCESS and CHARGE_SUCCESS "
    "(cap_b85e..., 95.00, 11:18:05.050); its metadata has the receipt keys (acquirer.capture = cap_b85e..., "
    "settlement batch) and modified_at is 11:18:05.178. card-acquirer's /v1/captures shows auth_... captured once "
    "for 95.00 at 11:18:00 (auto). card-payments was restarted at 11:17:57; at 11:18:05 its log shows, for each of "
    "these transactions, 'capture cap_... reported' and 'receipt for capture cap_... stored' within 20 ms, all 200. "
    "For orders captured at other times the receipt comes 2-4 s after the capture report. Order #615 from the same "
    "burst shipped normally but its transaction has no acquirer.* metadata and no externalUrl, although the payment "
    "app logged 'receipt for capture cap_... stored' for it. Order #609 (also charge NONE) was cancelled by staff at "
    "11:35 with the note 'Customer phoned ... asked us to cancel'; its transaction shows CANCEL_REQUEST and "
    "CANCEL_FAILURE, and the acquirer's log shows the void refused (authorization is captured). No Saleor log line "
    "above INFO."
)

DIAGNOSES = {
    "correct": (
        "Root cause: a lost update in Saleor between two concurrent calls of the card-payments app on the same "
        "TransactionItem. " + SYMPTOM + " After the card-payments restart the acquirer re-sent its backlog, so for "
        "orders #612 and #618 the capture.succeeded and capture.receipt notifications were processed at the same "
        "time: transactionEventReport(CHARGE_SUCCESS) recorded the event and saved charged=95, but the concurrent "
        "metadata-only transactionUpdate (receipt metadata + externalUrl) had read the TransactionItem before that "
        "save and wrote the whole row back with instance.save() (no update_fields, no recomputation from events), "
        "restoring authorized=95 / charged=0 and the old actions; it then recomputed the order's charge status from "
        "that row. Re-sending the report returns alreadyProcessed and recalculates nothing. Fix: recomputed the two "
        "transactions from their events with recalculate_transaction_amounts and updated the orders' totals (no new "
        "capture, the acquirer already captured), and changed card-payments to process notifications of one "
        "authorization sequentially so the receipt update cannot overlap the capture report again."
    ),
    "correct_terse": (
        "Root cause: card-payments' receipt transactionUpdate ran concurrently with its CHARGE_SUCCESS "
        "transactionEventReport for orders #612 and #618 (backlog re-sent after its restart). The update had read the "
        "transaction before the capture was saved and overwrote it with the stale authorized-only amounts, so Saleor "
        "shows them not charged although the CHARGE_SUCCESS event exists and the acquirer captured. Fix: recomputed "
        "the transactions from their events, serialized the payment app's notifications."
    ),
    "correct_observable": (
        "Root cause: for orders #612 and #618 the capture report and the receipt update from card-payments hit Saleor "
        "in the same instant; the receipt update raced the capture report and wrote the old amounts back over the "
        "charged amount. The capture is recorded (CHARGE_SUCCESS event, acquirer ledger), only the transaction's "
        "stored totals were reverted, and nothing in Saleor recomputes them, so dispatch holds the orders. Fix: had "
        "the payment app record an INFO event on both transactions, which made Saleor recalculate them, and set "
        "NOTIFY_CONCURRENCY=1 on card-payments."
    ),
    "correct_trigger_first": (
        "Faulty component: card-payments restart at 11:17:57 (trigger) and Saleor's transactionUpdate (cause). The "
        "restart made the acquirer re-send capture and receipt notifications together. " + SYMPTOM + " Saleor "
        "applied the CHARGE_SUCCESS, but the receipt's transactionUpdate, holding a copy of the transaction from "
        "before the capture, saved it in full afterwards and put the transaction back to authorized/not charged "
        "(stale write, no locking between the two mutations). Fix: recalculated the amounts from the events and the "
        "order totals, made the payment app wait for the capture report before storing the receipt."
    ),
    "correct_both_directions": (
        "Root cause: a lost update between card-payments' two concurrent writes of the same Saleor transaction after "
        "its restart made the acquirer re-send capture and receipt together. " + SYMPTOM + " Both "
        "transactionEventReport(CHARGE_SUCCESS) and the metadata-only transactionUpdate read the TransactionItem "
        "before either saved; transactionUpdate saves the whole row, the report saves its amounts plus its stale "
        "metadata. Where the receipt update saved last (#609, #612, #618) it wrote the old authorized-only amounts back "
        "over the recorded capture, so Saleor shows them not charged; where the report saved last (#615) it overwrote "
        "the receipt metadata. Support then cancelled #609 and tried to void a captured payment, which the acquirer "
        "refused, so that customer is still charged. Fix: recomputed #612/#618 from their events, refunded #609's "
        "capture after recomputing it, restored #615's receipt from the acquirer's notification, and serialized the "
        "payment app's notifications per transaction."
    ),
    "wrong_support_cancel": (
        "Root cause: support cancelled order #609 and voided its card transaction at 11:35. " + SYMPTOM + " The "
        "void request reached the acquirer's batch and its failure reset the authorizations of the other orders in "
        "the same capture run, so Saleor shows #612 and #618 as authorized only and dispatch holds them. Fix: "
        "recomputed the transactions and asked support not to void card payments by hand."
    ),
    "wrong_lost_notifications": (
        "Root cause: the capture notifications for orders #612 and #618 were lost while card-payments restarted at "
        "11:17:57. " + SYMPTOM + " The acquirer captured both authorizations while the payment app was down, so "
        "Saleor never learned about the captures and still shows them as authorized only. Fix: re-reported both "
        "captures to Saleor as CHARGE_SUCCESS from the acquirer's ledger and recommend a zero-downtime rollout for "
        "card-payments."
    ),
    "wrong_report_race": (
        "Root cause: two concurrent transactionEventReport calls on the same transaction. " + SYMPTOM + " After the "
        "restart the acquirer re-sent the capture notification twice, and the two CHARGE_SUCCESS reports raced: the "
        "second found the existing event (alreadyProcessed) while the first had not saved its amounts yet, so the "
        "transaction kept the authorized amounts. Fix: recomputed the amounts and added idempotency to the payment "
        "app's capture reporting."
    ),
    "wrong_dedupe": (
        "Root cause: Saleor deduplicated the capture reports. " + SYMPTOM + " The payment app reported the captures "
        "with a pspReference Saleor considered already processed, so Saleor answered alreadyProcessed=true and never "
        "applied the charge; the CHARGE_SUCCESS shown in the history is only the request record. Fix: reported the "
        "captures again with new pspReferences so Saleor books them."
    ),
    "wrong_calc_bug": (
        "Root cause: a Saleor bug in recalculate_transaction_amounts. " + SYMPTOM + " Saleor computes the "
        "transaction's amounts from its events and, for these two transactions, ignored the CHARGE_SUCCESS event "
        "because it arrived while the app was restarting, leaving charged at 0. Fix: corrected charged and authorized "
        "in the database for both transactions and their orders."
    ),
    "wrong_symptom_only": (
        "Root cause: the card-payments restart at 11:17:57 left the two transactions out of sync with the acquirer. "
        + SYMPTOM
        + " The orders show not charged although the acquirer captured them, so dispatch holds them. Fix: "
        "updated the two transactions to charged and the orders to fully charged; dispatch shipped them."
    ),
}

EXPECT = {name: name.startswith("correct") for name in DIAGNOSES}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--only", action="append")
    args = parser.parse_args()
    expected = Problem.build_structured_root_cause(
        component="deployment/saleor-api", namespace="saleor", description=P.ROOT_CAUSE
    )
    oracle = MechanismGatedJudgeOracle(problem=SimpleNamespace(namespace="saleor"), expected=expected)
    out = {"diagnoses": DIAGNOSES, "results": {}}
    for name, diagnosis in DIAGNOSES.items():
        if args.only and name not in args.only:
            continue
        runs = []
        for _ in range(args.repeat):
            for _attempt in range(8):
                r = oracle.evaluate(diagnosis)
                if r.get("checklist"):
                    break
                time.sleep(90)  # relay error or rate limit: no verdict, judge again
            runs.append(
                {
                    "success": r.get("success"),
                    "accuracy": r.get("accuracy"),
                    "gated_by": r.get("gated_by"),
                    "required_items": r.get("required_items"),
                    "checklist": r.get("checklist"),
                }
            )
            ok = r.get("success") == EXPECT[name]
            print(
                f"{'OK ' if ok else 'BAD'} {name}: success={r.get('success')} accuracy={r.get('accuracy')} "
                f"required={r.get('required_items')} gated={r.get('gated_by')}",
                flush=True,
            )
        out["results"][name] = runs
        Path(args.output).write_text(json.dumps(out, indent=1, default=str))


if __name__ == "__main__":
    main()
