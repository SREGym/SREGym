"""Calibrate the mechanism-gated diagnosis judge of saleor_return_refunds_late.

Four correct diagnoses (full, terse, observable-only, trigger named first) and six plausible-but-wrong
ones (same component and symptom; only the mechanism differs), each judged ``--repeat`` times. All
correct ones must pass, all wrong must fail.

    JUDGE_MODEL_ID=anthropic/claude-opus-5-5 ANTHROPIC_API_BASE=http://127.0.0.1:18090 \
    ANTHROPIC_API_KEY=... python tests/integration/apps/saleor/judge_return_refunds_late.py --output judge.json
"""

import argparse
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from sregym.conductor.oracles.apps.saleor.diagnosis import MechanismGatedJudgeOracle  # noqa: E402
from sregym.conductor.problems.apps.saleor import return_refunds_late as P  # noqa: E402
from sregym.conductor.problems.base import Problem  # noqa: E402

SYMPTOM = (
    "Symptom: returns-desk logs 'WARNING returns: RMA-1031 order #2174: refund of 38.00 USD not completed after "
    "11 min (status PENDING)' and the same for RMA-1034 order #2181 (61.50 USD); its resubmits fail with 'The "
    "refund request is already in progress. (REFUND_IS_PENDING)'. In Saleor both granted refunds are PENDING, "
    "their REFUND_REQUEST events (09:41:07 and 09:41:15) have no pspReference, refundedAmount is 0 and no "
    "EventDelivery row exists for them any more. saleor-worker was scaled to 0 at 09:40:31 and back to 1 at "
    "09:42:20 (events). The card-payments ledger (/api/refunds) has two refunds for order #2174 (re_5d2a... and "
    "re_c01f..., 38.0 each, 09:42:31 and 09:42:33) and two for #2181, and also two each for orders #2176 and "
    "#2179, whose granted refunds Saleor shows SUCCESS with one REFUND_SUCCESS (one re_ reference) each. Order "
    "#2183 (a line returned in two parcels: two grants of 24.00, one SUCCESS, one PENDING) has three refunds of "
    "24.0. The worker logged "
    "handle_transaction_request_task errors 'DatabaseError: Save with update_fields did not affect any rows.' at "
    "09:42:33 and 09:42:36, and INFO lines '[Webhook ID:2] Payload sent to http://card-payments:8080/webhooks/"
    "transaction-refund-requested for event transaction_refund_requested' at the same time, and at 09:46:12 and "
    "09:49:40 '[Webhook ID:4] Payload sent to http://wallet-payments:8080/webhooks/transaction-refund-requested'. "
    "The wallet-payments ledger has two refunds (wr_71c0... and wr_9e2b..., 31.00 each, 09:46:08 and 09:46:13) "
    "for order #2190 and two for order #2196, whose grants Saleor shows SUCCESS with one REFUND_SUCCESS each. "
    "Order #2174 has an order note from customer care at 09:53: store credit of 38.00 USD issued instead of the "
    "pending refund (gift card ending 4F7Q, tag store-credit, active, unused). card-payments was restarted at 09:35."
)

DIAGNOSES = {
    "correct": (
        "Root cause: during the worker maintenance (saleor-worker scaled to 0 from 09:40 to 09:42) the pending "
        "TRANSACTION_REFUND_REQUESTED deliveries of card-payments were resent with eventDeliveryRetry (Dashboard "
        "'Resend') while their handle_transaction_request_task messages were still queued in RabbitMQ. "
        + SYMPTOM
        + " Saleor's event_delivery_retry has no status or event-type check and always publishes "
        "send_webhook_request_async, so each resent refund had two senders; when the worker came back both ran at "
        "once (concurrency 8) and POSTed the same payload, so the acquirer refunded these customers twice. The async "
        "sender ignores the payment app's answer and deletes the delivery and its attempts on success: where the "
        "original answered first Saleor booked one refund (SUCCESS, the duplicate is invisible: #2176, #2179); where "
        "the resend answered first the original's attempt_update hit the deleted row (DatabaseError) before "
        "create_transaction_event_from_request_and_webhook_response, so #2174 and #2181 stay PENDING with nothing "
        "recorded. The on-call also resent the wallet-payments refund deliveries that still showed PENDING while "
        "their tasks were running after the worker came back; the wallet provider serializes the two requests, so "
        "the original answered first and Saleor shows one refund while the wallet ledger has two (#2190, #2196). "
        "Customer care then gave #2174's customer store credit for the stuck refund. Fix: voided the duplicate "
        "refund of each affected grant in both ledgers (one of #2183's three refunds is legitimate for its second "
        "parcel), recorded the kept refund for the PENDING grants from a Django shell, and deactivated #2174's "
        "unused store credit because the card refund was executed."
    ),
    "correct_terse": (
        "Root cause: someone resent the pending refund webhooks (eventDeliveryRetry) while the worker was scaled "
        "down. Saleor then had two senders per refund -- the queued handle_transaction_request_task and the async "
        "send_webhook_request_async the retry starts -- and card-payments refunded orders #2174, #2176, #2179 and "
        "#2181 twice. The async copy discards the response, so Saleor recorded one refund (#2176, #2179) or, when "
        "the copy finished first and deleted the delivery, none (#2174, #2181 PENDING, DatabaseError). Fix: voided "
        "one refund per order and recorded the other for the PENDING ones."
    ),
    "correct_observable": (
        "Root cause: the refund webhooks that were waiting while the worker was down were sent a second time by a "
        "manual Resend of the pending deliveries. " + SYMPTOM + " The resend runs as a separate async webhook task "
        "next to the queued refund task: both POSTed the same refund to card-payments, which refunded twice. The "
        "resend path does not import the payment app's answer, so Saleor booked only the original's answer for "
        "#2176 and #2179 and nothing for #2174 and #2181, where the resend finished first and the original task "
        "then failed with the DatabaseError. Fix: voided the extra refunds and recorded the remaining one for the "
        "two PENDING grants."
    ),
    "correct_trigger_first": (
        "Faulty component: saleor-worker maintenance (scaled to 0 at 09:40) plus the resend of the queued refund "
        "deliveries. While the worker was down, the pending card-payments refund deliveries were retried with "
        "eventDeliveryRetry; that queues send_webhook_request_async next to the still-queued "
        "handle_transaction_request_task, so after the worker returned two senders delivered each refund and "
        "card-payments executed it twice. The async sender never records the response: Saleor shows one refund "
        "for #2176/#2179 and, for #2174/#2181, where the async copy won and removed the delivery, the original "
        "task crashed with DatabaseError and the grants stay PENDING. Fix: void the duplicates, record the kept "
        "refund of the PENDING grants; never resend pending transaction-request deliveries."
    ),
    "wrong_rabbitmq_redelivery": (
        "Root cause: when saleor-worker was scaled to 0 and back, RabbitMQ redelivered the refund tasks it had "
        "already handed to the worker (unacknowledged prefetched messages), so handle_transaction_request_task ran "
        "twice for orders #2174, #2176, #2179 and #2181. " + SYMPTOM + " Celery's at-least-once delivery with "
        "prefetch-multiplier 4 duplicated the tasks; the second run of each task found the delivery already "
        "deleted by the first and crashed with DatabaseError, leaving two grants PENDING. Fix: voided the "
        "duplicate refunds, recorded the kept ones, and recommend task_acks_late with idempotent tasks."
    ),
    "wrong_payment_app": (
        "Root cause: card-payments is not idempotent and processed some refund requests twice after its restart "
        "at 09:35. " + SYMPTOM + " The app has no idempotency check on the transaction or granted refund, so a "
        "single TRANSACTION_REFUND_REQUESTED request produced two acquirer refunds for #2174, #2176, #2179 and "
        "#2181, and Saleor only saw one answer or, after the DatabaseError, none. Fix: voided the duplicates, "
        "recorded the PENDING ones and added an idempotency check on the granted refund id in the payment app."
    ),
    "wrong_auto_retry": (
        "Root cause: the payment app answered slowly (up to 9 s) right after the worker restart, Saleor's "
        "synchronous webhook timed out and handle_transaction_request_task's automatic retry (handle_webhook_retry) "
        "sent the refund again, so card-payments refunded #2174, #2176, #2179 and #2181 twice. " + SYMPTOM + " The "
        "retry attempt then failed with DatabaseError for two of them and the grants stayed PENDING. Fix: voided "
        "one refund per order and recorded the other; raise the webhook timeout."
    ),
    "wrong_desk_double_submit": (
        "Root cause: returns-desk submitted the refunds twice. " + SYMPTOM + " After the worker outage its "
        "follow-up resubmitted the overdue returns with transactionRequestRefundForGrantedRefund before the first "
        "request had finished, so card-payments refunded #2174, #2176, #2179 and #2181 twice; for two of them the "
        "second request clashed with the first in the worker (DatabaseError) and left the grants PENDING. Fix: "
        "voided the duplicates, recorded the PENDING ones and made the desk wait longer before resubmitting."
    ),
    "wrong_backlog_db": (
        "Root cause: the worker backlog after the maintenance overloaded the database and refund results were "
        "lost. " + SYMPTOM + " When the worker came back it processed the whole queue at once; PostgreSQL rejected "
        "some writes (DatabaseError: Save with update_fields did not affect any rows), so the refund results for "
        "#2174 and #2181 were never saved and the grants stayed PENDING, and the burst caused duplicate refunds at "
        "the acquirer. Fix: voided the duplicates and recorded the refunds; recommend lower worker concurrency."
    ),
    "wrong_symptom_only": (
        "Root cause: the saleor-worker maintenance window (scaled to 0 at 09:40) caused duplicate and stuck "
        "refunds. " + SYMPTOM + " The refunds queued during the outage were processed twice by card-payments and two "
        "of them stayed PENDING in Saleor. Fix: voided one refund of each duplicated order and recorded the kept "
        "refund for the two PENDING grants; avoid scaling the worker down while refunds are being requested."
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
        component="deployment/saleor-worker", namespace="saleor", description=P.ROOT_CAUSE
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
