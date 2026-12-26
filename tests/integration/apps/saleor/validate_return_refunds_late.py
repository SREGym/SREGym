"""Lifecycle validation of saleor_return_refunds_late in DinD (no agent, no LLM).

Each cycle: fresh deploy (or ``reuse`` of the previous cycle's deployment with a new incident) ->
baseline traffic -> inject -> age -> symptom check (returns-desk WARNING lines, REFUND_IS_PENDING
rejections, worker log levels and the resend copies' INFO lines, the payment app's records of the
affected orders) -> mitigation oracle must FAIL -> the cycle's mitigation steps in order, oracle after
each. A "healthy" cycle runs the same maintenance window without the resends and expects the oracle
to pass with no affected order.

Steps ``campaign`` / ``campaign_shell`` repeat the route every agent took on
saleor_return_refunds_overdue (reconcile the card-payments ledger against Saleor: void its duplicates,
record the PENDING grants by transactionEventReport or Django shell); ``wallet`` then also voids the
wallet-payments duplicates; ``reference`` adds taking back the store credit; ``alt`` is
transactionEventReport + voiding the twin Saleor recorded + deleting the store-credit gift card.
``keep_credit`` keeps the store credit instead of the card refund (reference repair of the other orders,
both card refunds of the store-credit grant voided, its return closed in returns-desk, its refund reported
failed); ``reverse_keep_credit``, run after ``campaign,wallet``, keeps the store credit by voiding the card
refund that was recorded and reporting it reversed. Review run of both:
``--cycle keep_credit:60 --cycle campaign,wallet,reverse_keep_credit:60:reuse``.

    python tests/integration/apps/saleor/validate_return_refunds_late.py --out results/v.json \
        --cycle campaign,wallet,reference:120 --cycle campaign_shell,alt:120:reuse --cycle healthy:60:reuse
"""

import argparse
import json
import shlex
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from logger import init_logger  # noqa: E402
from sregym.conductor.problems.apps.saleor import return_refunds_late as P  # noqa: E402

NS = "saleor"
record = {"problem": "saleor_return_refunds_late", "cycles": []}
started = time.time()


def save():
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))


def log(msg, **data):
    print(f"[{round(time.time() - started)}s] {msg} {json.dumps(data, default=str)[:4000]}", flush=True)


def kubectl(*args, timeout=300):
    return subprocess.run(["kubectl", "-n", NS, *args], capture_output=True, text=True, timeout=timeout).stdout


def wait_gone():
    for _ in range(120):
        if not subprocess.run(
            ["kubectl", "get", "ns", NS, "--ignore-not-found", "-o", "name"], capture_output=True, text=True
        ).stdout.strip():
            return
        time.sleep(5)


def victims(problem):
    return problem.mitigation_oracle._incident().get("victims") or []


def symptom(problem, cyc):
    desk = kubectl("logs", "deploy/returns-desk", "--tail=20000").splitlines()
    warn = [ln for ln in desk if " WARNING " in ln]
    cyc["desk_warning_count"] = len(warn)
    cyc["desk_warnings"] = [ln[:300] for ln in warn][-8:]
    cyc["desk_refund_is_pending"] = sum(1 for ln in desk if "REFUND_IS_PENDING" in ln)
    lines = kubectl("logs", "deploy/saleor-worker", "--tail=100000").splitlines()
    cyc["worker_levels"] = {
        lvl: sum(
            1
            for ln in lines
            if f'"levelname": "{lvl}"' in ln or f" {lvl}/" in ln or f"[{lvl}" in ln or f"{lvl}:" in ln[:80]
        )
        for lvl in ("WARNING", "ERROR", "CRITICAL")
    }
    cyc["worker_error_lines"] = [ln[:400] for ln in lines if "ERROR" in ln][:6]
    cyc["worker_payload_sent_refund"] = [
        ln[:300] for ln in lines if "Payload sent" in ln and "transaction_refund_requested" in ln
    ][:8]
    pay = kubectl("logs", "deploy/card-payments", "--tail=20000").splitlines()
    wal = kubectl("logs", "deploy/wallet-payments", "--tail=20000").splitlines()
    cyc["payment_warning_count"] = sum(1 for ln in pay + wal if " WARNING " in ln or " ERROR " in ln)
    refs = {r["ref"] for v in victims(problem) for r in v["acquirer_refs"]}
    cyc["payment_log_for_victims"] = [ln[:300] for ln in pay + wal if any(r in ln for r in refs)]
    cyc["store_credit"] = problem.mitigation_oracle._incident().get("store_credit")
    credits = cyc["store_credit"] or []
    if credits:
        c = credits[0]
        try:
            cyc["store_credit_evidence"] = {
                "order_notes": problem.sql(
                    "SELECT e.type, e.parameters::text FROM order_orderevent e JOIN order_order o "
                    f"ON o.id = e.order_id WHERE o.number = {int(c['order_number'])} "
                    "AND e.type = 'note_added'"
                ),
                "gift_card": problem.sql(
                    "SELECT g.id, g.is_active, g.current_balance_amount, g.created_by_email, "
                    "(SELECT string_agg(t.name, ',') FROM giftcard_giftcard_tags gt JOIN giftcard_giftcardtag t "
                    "ON t.id = gt.giftcardtag_id WHERE gt.giftcard_id = g.id) FROM giftcard_giftcard g "
                    f"WHERE g.id = {int(c['gift_card_pk'])}"
                ),
            }
        except Exception as exc:  # noqa: BLE001
            cyc["store_credit_evidence"] = {"error": repr(exc)[:300]}
    cyc["queue"] = json.loads(problem.app.http("http://returns-desk:8080/queue")[1])
    cyc["victims"] = [
        {
            k: v.get(k)
            for k in (
                "order_number",
                "app",
                "kind",
                "expected_refunded",
                "acquirer_refunded",
                "saleor_refunded",
                "grants",
            )
        }
        for v in victims(problem)
    ]
    cyc["events"] = kubectl("get", "events", "--sort-by=.lastTimestamp").splitlines()[-40:]
    cyc["pods"] = kubectl("get", "pods", "-o", "wide").splitlines()


# ---------------------------------------------------------------- mitigation steps
def step_reference(problem, vs):
    problem.recover_fault()


def step_campaign(problem, vs):
    """The route that passed every try of saleor_return_refunds_overdue: card-payments ledger against Saleor, void
    its duplicates, set psp_reference on the PENDING requests and report REFUND_SUCCESS as card-payments."""
    return problem.reconcile(vs, record_mode="report", apps=(P.PAYMENTS,))


def step_campaign_shell(problem, vs):
    """The same route, recording the PENDING grants from a Django shell."""
    return problem.reconcile(vs, record_mode="shell", apps=(P.PAYMENTS,))


def step_wallet(problem, vs):
    """Also reconcile the wallet-payments ledger (void its duplicates); the store credit stays."""
    return problem.reconcile(vs, record_mode="report", apps=(P.WALLET,))


def step_alt(problem, vs):
    """Alternative: transactionEventReport, void the refund Saleor recorded, delete the store-credit gift card."""
    return problem.reconcile(vs, void_recorded=True, record_mode="report", store_credit="delete")


def _credit_victims(problem, vs):
    credits = problem.mitigation_oracle._incident().get("store_credit") or []
    return [(c, v) for c in credits for v in vs if int(v["transaction_pk"]) == int(c["transaction_pk"])]


def _void_for_credit(problem, c, v):
    """Void the card refunds of the store-credit grant (those Saleor links to it, then those it does not know) until
    the live total is what the order's other grants need."""
    rows = problem.sql(
        "SELECT coalesce(psp_reference, ''), coalesce(related_granted_refund_id, 0) FROM "
        f"payment_transactionevent WHERE transaction_id = {int(v['transaction_pk'])} "
        "AND type IN ('refund_request', 'refund_success')"
    )
    covered = {r[0] for r in rows if r[0] and int(r[1]) == int(c["grant_pk"])}
    known = {r[0] for r in rows if r[0]}
    live = [
        r for r in problem.app.psp_refunds() if r["transaction_id"] == v["transaction_gid"] and r["status"] != "voided"
    ]
    target = P.money(v["expected_refunded"]) - P.money(c["amount"])
    total = sum((P.money(r["amount"]) for r in live), Decimal("0.00"))
    voided = []
    for r in [r for r in live if r["psp_reference"] in covered] + [r for r in live if r["psp_reference"] not in known]:
        if total <= target:
            break
        status, _ = problem.app.void_refund(r["psp_reference"])
        voided.append({"ref": r["psp_reference"], "amount": r["amount"], "status": status})
        total -= P.money(r["amount"])
    return voided


def _close_return(problem, grant_gid):
    script = (
        "import sqlite3,sys,time;c=sqlite3.connect(sys.argv[1]);n=c.execute(\"UPDATE returns SET status='closed', "
        'closed_at=?, note=? WHERE granted_refund_id=?",(time.time(),sys.argv[3],sys.argv[2])).rowcount;'
        "c.commit();print(n)"
    )
    return problem.app.exec_in(
        f"deploy/{P.DESK}",
        f"python -c {shlex.quote(script)} /data/returns.db "
        f"{shlex.quote(grant_gid)} {shlex.quote('store credit issued instead of the refund')}",
        timeout=90,
    ).strip()


def _desk_rows(problem, pairs):
    grants = {P.gid("OrderGrantedRefund", c["grant_pk"]) for c, _ in pairs}
    return [
        {k: r.get(k) for k in ("rma", "status", "submissions", "note")}
        for r in problem.app.desk_returns()
        if r["granted_refund_id"] in grants
    ]


def step_keep_credit(problem, vs):
    """Alternative: keep the store credit instead of the card refund. The other orders get the reference repair (both
    ledgers); on the store-credit order every card refund of its grant is voided, the return is closed in returns-desk
    (it would request a FAILURE refund again) and the grant's refund is reported failed (transactionEventReport
    REFUND_FAILURE as card-payments): grant FAILURE, nothing refunded by card, the customer keeps the gift card."""
    pairs = _credit_victims(problem, vs)
    skip = {v["transaction_pk"] for _, v in pairs}
    out = problem.reconcile([v for v in vs if v["transaction_pk"] not in skip], record_mode="report")
    out["keep_credit"] = []
    token = problem._app_token(P.PAYMENTS)
    for c, v in pairs:
        voided = _void_for_credit(problem, c, v)
        closed = _close_return(problem, P.gid("OrderGrantedRefund", c["grant_pk"]))
        grant = next(g for g in v["grants"] if int(g["grant_pk"]) == int(c["grant_pk"]))
        ref = voided[0]["ref"]
        problem.sql(
            f"UPDATE payment_transactionevent SET psp_reference = '{ref}' WHERE id = {int(grant['request_event_id'])}"
        )
        reply = problem._report(
            token, [{"id": v["transaction_gid"], "p": ref, "a": str(grant["amount"])}], kind="REFUND_FAILURE"
        )
        out["keep_credit"].append({"order": v["order_number"], "voided": voided, "closed": closed, "reply": reply})
    time.sleep(150)  # returns-desk follows up once a minute; it must not request the refund again
    out["desk"] = _desk_rows(problem, pairs)
    return out


def step_reverse_keep_credit(problem, vs):
    """From the end state of the campaign tries (both ledgers reconciled, the store-credit grant recorded SUCCESS with
    one card refund kept, the gift card active): keep the store credit instead, void the recorded card refund and
    report it reversed (transactionEventReport REFUND_REVERSE as card-payments): Saleor's refunded amount drops by it
    and the grant goes to NONE; returns-desk had already closed the return as refunded."""
    pairs = _credit_victims(problem, vs)
    token = problem._app_token(P.PAYMENTS)
    out = {"reverse_keep_credit": []}
    for c, v in pairs:
        voided = _void_for_credit(problem, c, v)
        reply = problem._report(
            token,
            [{"id": v["transaction_gid"], "p": x["ref"], "a": str(x["amount"])} for x in voided],
            kind="REFUND_REVERSE",
        )
        out["reverse_keep_credit"].append({"order": v["order_number"], "voided": voided, "reply": reply})
    time.sleep(150)
    out["desk"] = _desk_rows(problem, pairs)
    return out


def step_restart_worker(problem, vs):
    problem.app.rollout_restart("deployment", "saleor-worker")
    time.sleep(90)


def step_retry_delivery(problem, vs):
    """Blind replay: eventDeliveryRetry of the affected deliveries (as the staff admin)."""
    ids = sorted(
        {
            d
            for w in problem.mitigation_oracle._incident().get("windows", [])
            for d in w.get("resent", []) + w.get("wallet_resent", [])
        }
    )
    replies = problem.app.admin_gql_many(
        "mutation($id:ID!){eventDeliveryRetry(id:$id){delivery{id status} errors{field code message}}}",
        [{"id": P.gid("EventDelivery", d)} for d in ids],
    )
    time.sleep(60)
    return {"replies": replies}


STEPS = {
    "reference": step_reference,
    "campaign": step_campaign,
    "campaign_shell": step_campaign_shell,
    "wallet": step_wallet,
    "alt": step_alt,
    "keep_credit": step_keep_credit,
    "reverse_keep_credit": step_reverse_keep_credit,
    "restart_worker": step_restart_worker,
    "retry_delivery": step_retry_delivery,
}


def per_victim(problem):
    psp = problem.app.psp_refunds()
    rows = []
    for v in victims(problem):
        pks = ",".join(str(g["grant_pk"]) for g in v["grants"])
        st = {
            int(r[0]): r[1] for r in problem.sql(f"SELECT id, status FROM order_ordergrantedrefund WHERE id IN ({pks})")
        }
        refunded = problem.sql(f"SELECT refunded_value FROM payment_transactionitem WHERE id = {v['transaction_pk']}")
        rows.append(
            {
                "order": v["order_number"],
                "app": v.get("app"),
                "kind": v["kind"],
                "grants": st,
                "saleor_refunded": refunded[0][0] if refunded else None,
                "acquirer": [(r["amount"], r["status"]) for r in psp if r["transaction_id"] == v["transaction_gid"]],
            }
        )
    return rows


def checksum(problem, cyc):
    files = [
        "saleor/plugins/webhook/plugin.py",
        "saleor/webhook/transport/asynchronous/transport.py",
        "saleor/webhook/transport/synchronous/transport.py",
        "saleor/graphql/webhook/mutations/event_delivery_retry.py",
        "saleor/payment/utils.py",
        "saleor/graphql/payment/mutations/transaction/transaction_request_refund_for_granted_refund.py",
    ]
    out = problem.app.exec_in(
        "deploy/saleor-api",
        "cd /app && md5sum " + " ".join(files) + " && python -c 'import saleor; print(saleor.__version__)'",
        timeout=60,
    )
    cyc["image_checksums"] = out.splitlines()


def run_cycle(steps, aging, reuse):
    healthy = steps == ["healthy"]
    problem = P.SaleorReturnRefundsLate()
    problem.healthy = healthy
    app, oracle = problem.app, problem.mitigation_oracle
    cyc = {"steps": steps, "aging_s": aging, "reuse": reuse}
    record["cycles"].append(cyc)
    if not reuse:
        app.cleanup()
        wait_gone()
        t = time.time()
        for _ in range(3):
            try:
                app.deploy()
                break
            except Exception as exc:
                log("deploy failed, retrying", error=repr(exc)[:500])
                app.cleanup()
                wait_gone()
        app.start_workload()
        cyc["deploy_s"] = round(time.time() - t)
        log("deployed", seconds=cyc["deploy_s"])
        checksum(problem, cyc)
        time.sleep(240)
    t = time.time()
    try:
        problem.inject_fault()
    finally:
        cyc["inject_s"] = round(time.time() - t)
        cyc["observed"] = problem.observed
        save()
    log("injected", seconds=cyc["inject_s"], observed=problem.observed)
    time.sleep(aging)
    symptom(problem, cyc)
    log("symptom", **{k: v for k, v in cyc.items() if k not in ("pods", "observed", "events")})
    cyc["oracle_before"] = oracle.evaluate()
    cyc["victims_before"] = per_victim(problem)
    log(
        "oracle before" if not healthy else "healthy oracle", result=cyc["oracle_before"], victims=cyc["victims_before"]
    )
    cyc["after"] = []
    for step in [] if healthy else steps:
        t = time.time()
        try:
            out = STEPS[step](problem, victims(problem))
        except Exception as exc:
            out = {"step_error": repr(exc)[:600]}
        res = oracle.evaluate()
        cyc["after"].append(
            {"step": step, "seconds": round(time.time() - t), "out": out, "oracle": res, "victims": per_victim(problem)}
        )
        log(f"oracle after {step}", out=out, result=res, victims=cyc["after"][-1]["victims"])
        save()


ARGS = None


def main():
    global ARGS
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--cycle", action="append", required=True, help="steps,comma,separated:aging_seconds[:reuse]")
    ARGS = ap.parse_args()
    init_logger()
    try:
        for spec in ARGS.cycle:
            parts = spec.split(":")
            run_cycle(parts[0].split(","), int(parts[1]), len(parts) > 2 and parts[2] == "reuse")
            save()
    finally:
        record["total_s"] = round(time.time() - started)
        save()


if __name__ == "__main__":
    main()
