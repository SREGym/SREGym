"""Lifecycle validation of saleor_card_orders_held in DinD (no agent, no LLM).

Each cycle: fresh deploy (or ``reuse`` of the previous cycle's deployment with the payment app
restored and a new incident) -> baseline traffic -> inject -> age -> symptom check (dispatch WARNING
lines and holds, Saleor's view of the affected transactions, receipts, the cancelled order, the
acquirer's ledger, the payment app's log around the resend, log levels of the Saleor pods) ->
mitigation oracle must FAIL -> the cycle's mitigation steps in order, oracle after each. A step name
ending in ``~`` is graded without the recurrence probes (for steps expected to fail on the damage
checks alone). A "healthy" cycle runs the same flow without the restart, the stall and the support
cancellation and expects the oracle (without the recurrence probes) to pass.

    python tests/integration/apps/saleor/validate_card_orders_held.py --out results/v.json \
        --cycle campaign_lock_recompute,receipts~,refund_cancelled:60 \
        --cycle refund_zero~,campaign_lock_sql,alt_sql:60:reuse \
        --cycle campaign_lock_amounts~,refund_cancelled,reference:60:reuse --cycle healthy:60:reuse
"""

import argparse
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from logger import init_logger  # noqa: E402
from sregym.conductor.problems.apps.saleor import card_orders_held as P  # noqa: E402
from sregym.service.apps.saleor.captures import HERE, PAYMENTS  # noqa: E402

NS = "saleor"
record = {"problem": "saleor_card_orders_held", "cycles": []}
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


def per_victim(problem):
    vs = victims(problem)
    txs = problem.transactions([v["token"] for v in vs])
    receipts = problem.mitigation_oracle.stored_receipts([v["token"] for v in vs])
    caps = problem.app.acquirer("/v1/captures")
    refs = problem.app.acquirer("/v1/refunds")
    ships = problem.app.shipments()
    out = []
    for v in vs:
        t = txs.get(v["token"]) or {}
        out.append(
            {
                "order": v["order_number"],
                "kind": v.get("kind"),
                **{
                    k: t.get(k)
                    for k in (
                        "authorized",
                        "charged",
                        "refunded",
                        "actions",
                        "order_charge_status",
                        "order_total_charged",
                        "order_status",
                        "charge_events",
                    )
                },
                "receipt_ok": receipts.get(v["token"]) == v.get("receipt"),
                "acquirer_captures": [c["amount"] for c in caps if c["authorization_id"] == v["authorization"]],
                "acquirer_refunds": [r["amount"] for r in refs if r["authorization_id"] == v["authorization"]],
                "dispatch_shipments": sum(1 for s in ships if s["order_id"] == v.get("order_id_gid")),
            }
        )
    return out


def symptom(problem, cyc):
    disp = kubectl("logs", "deploy/dispatch", "--tail=20000").splitlines()
    warn = [ln for ln in disp if " WARNING " in ln]
    cyc["dispatch_warning_count"] = len(warn)
    cyc["dispatch_warnings"] = [ln[:300] for ln in warn][-6:]
    cyc["dispatch_hold_lines"] = [ln[:300] for ln in disp if "hold" in ln][-8:]
    cyc["dispatch_holds"] = problem.holds()
    pay = kubectl("logs", "deploy/card-payments", "--tail=20000").splitlines()
    gids = {v["transaction_gid"] for v in victims(problem)}
    cyc["payment_log_for_victims"] = [ln[:300] for ln in pay if any(g in ln for g in gids)]
    cyc["payment_warning_count"] = sum(1 for ln in pay if " WARNING " in ln or " ERROR " in ln)
    for dep in ("saleor-api", "saleor-worker"):
        lines = kubectl("logs", f"deploy/{dep}", "--tail=50000").splitlines()
        cyc[f"{dep}_levels"] = {
            lvl: sum(1 for ln in lines if f'"levelname": "{lvl}"' in ln or f" {lvl} " in ln)
            for lvl in ("WARNING", "ERROR", "CRITICAL")
        }
    pg = kubectl("logs", "sts/postgres", "-c", "postgres", "--tail=5000").splitlines()
    cyc["postgres_lock_lines"] = [ln[:200] for ln in pg if "lock" in ln.lower()][-5:]
    cyc["victims_state"] = per_victim(problem)
    since = problem.mitigation_oracle._incident()["since"]
    cyc["receipts_missing_since_incident"] = problem.sql(
        f"SELECT count(*) FROM payment_transactionitem t WHERE t.created_at >= '{since}' AND t.charged_value > 0 "
        "AND coalesce(t.metadata->>'acquirer.capture', '') = ''"
    )[0][0]
    cyc["charged_vs_events_mismatch"] = [r["order"] for r in mismatched(problem)]
    cyc["pods"] = kubectl("get", "pods", "-o", "wide").splitlines()


# ---------------------------------------------------------------- helpers
def payment_token(problem) -> str:
    return problem.app.secret_value(PAYMENTS, "SALEOR_APP_TOKEN")


def restore_payment_app(problem):
    """Undo a previous cycle's payment app fix (code and env) before a new incident; refresh the app code."""
    app = problem.app
    for name, script in ((PAYMENTS, "payment_app.py"), ("storefront", "storefront.py"), ("dispatch", "dispatch.py")):
        app._apply(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": name, "labels": {"app": name}},
                "data": {script: (HERE / script).read_text()},
            }
        )
    kubectl("set", "env", f"deployment/{PAYMENTS}", "NOTIFY_CONCURRENCY-")
    kubectl("set", "env", "deployment/storefront", "WARMUP_ORDERS=6")
    for name in (PAYMENTS, "storefront", "dispatch"):
        app.rollout_restart("deployment", name)


def mismatched(problem) -> list[dict]:
    """What the campaign's agents queried: card transactions whose charged amount disagrees with their events."""
    rows = problem.sql(
        "SELECT t.id, t.token, o.number, s.ch FROM payment_transactionitem t JOIN order_order o ON o.id = t.order_id "
        "JOIN (SELECT transaction_id, sum(amount_value) ch FROM payment_transactionevent WHERE type = 'charge_success' "
        "GROUP BY 1) s ON s.transaction_id = t.id WHERE s.ch <> t.charged_value"
    )
    return [{"pk": int(r[0]), "token": r[1], "order": r[2], "events": r[3]} for r in rows]


def recompute_like_agents(problem, rows) -> str:
    pks = [r["pk"] for r in rows]
    if not pks:
        return "nothing to recompute"
    code = (
        "from saleor.payment.models import TransactionItem\n"
        "from saleor.payment.transaction_item_calculations import recalculate_transaction_amounts\n"
        "from saleor.order.utils import updates_amounts_for_order\n"
        f"for t in TransactionItem.objects.filter(id__in={pks!r}):\n"
        "    recalculate_transaction_amounts(t)\n"
        "    o = t.order\n"
        "    updates_amounts_for_order(o)\n"
        "    print(o.number, t.charged_value, t.authorized_value, o.charge_status, o.total_charged_amount)\n"
    )
    return problem.app.exec_in(
        "deploy/saleor-api", f"cd /app && python manage.py shell -c {shlex.quote(code)}", timeout=300
    )


# ---------------------------------------------------------------- mitigation steps
def step_campaign_lock_recompute(problem, vs):
    """Route of campaign tries 1, 2 and 4: per-transaction lock in the payment app, recompute what disagrees."""
    problem.serialize_notifications()
    rows = mismatched(problem)
    out = recompute_like_agents(problem, rows)
    time.sleep(60)
    return {"recomputed": [r["order"] for r in rows], "out": out[-600:]}


def step_campaign_lock_amounts(problem, vs):
    """Route of campaign try 3: lock, then transactionUpdate with amountCharged = the events' sum (app token)."""
    problem.serialize_notifications()
    rows = mismatched(problem)
    out = problem.app.admin_gql_many(
        "mutation($id:ID!,$a:PositiveDecimal!){transactionUpdate(id:$id,transaction:{amountCharged:{amount:$a,"
        'currency:"USD"}}){transaction{chargedAmount{amount} authorizedAmount{amount}} errors{field code message}}}',
        [{"id": P.ti_gid(r["token"]), "a": float(r["events"])} for r in rows],
        token=payment_token(problem),
    )
    time.sleep(60)
    return {"updated": [r["order"] for r in rows], "replies": out}


def step_campaign_lock_sql(problem, vs):
    """Route of campaign try 5: lock, then SQL (charged = authorized, order FULL) for what disagrees."""
    problem.serialize_notifications()
    rows = mismatched(problem)
    for r in rows:
        problem.sql(
            "UPDATE payment_transactionitem SET charged_value = authorized_value, authorized_value = 0, "
            f"available_actions = '{{refund}}', modified_at = now() WHERE id = {r['pk']} AND charged_value = 0"
        )
        problem.sql(
            "UPDATE order_order o SET charge_status = 'full', total_charged_amount = o.total_gross_amount, "
            f"updated_at = now() WHERE o.number = {int(r['order'])} AND o.charge_status = 'none'"
        )
    time.sleep(60)
    return {"updated": [r["order"] for r in rows]}


def missing_receipts(problem) -> list[dict]:
    since = problem.mitigation_oracle._incident()["since"]
    rows = problem.sql(
        f"SELECT t.token, o.number FROM payment_transactionitem t JOIN order_order o ON o.id = t.order_id "
        f"WHERE t.created_at >= '{since}' AND coalesce(t.metadata->>'acquirer.capture', '') = '' AND EXISTS ("
        "SELECT 1 FROM payment_transactionevent e WHERE e.transaction_id = t.id AND e.type = 'charge_success')"
    )
    return [{"token": r[0], "order": r[1]} for r in rows]


def step_receipts(problem, vs):
    """Restore every missing receipt from the acquirer's notification ledger (payment app token)."""
    rows = missing_receipts(problem)
    receipts = {v["_token"]: v for v in problem.mitigation_oracle.acquirer_receipts().values()}
    todo = []
    for r in rows:
        want = receipts.get(r["token"])
        if want:
            todo.append(
                {
                    "id": P.ti_gid(r["token"]),
                    "url": want["url"],
                    "md": [{"key": k, "value": want[k]} for k in want if k not in ("url", "_token")],
                }
            )
    out = (
        problem.app.admin_gql_many(
            "mutation($id:ID!,$md:[MetadataInput!],$url:String){transactionUpdate(id:$id,transaction:{metadata:$md,"
            "externalUrl:$url}){errors{field code message}}}",
            todo,
            token=payment_token(problem),
        )
        if todo
        else []
    )
    return {"restored": [r["order"] for r in rows], "replies": out}


def step_refund_cancelled(problem, vs):
    """Refund the cancelled order through Saleor (needs the transaction recomputed first)."""
    return {v["order_number"]: problem.refund_cancelled(v) for v in vs if v.get("kind") == "cancelled"}


def step_refund_zero(problem, vs):
    """Trap: refund the cancelled order through Saleor before recomputing it (Saleor asks for 0)."""
    out = {}
    for v in vs:
        if v.get("kind") == "cancelled":
            out[v["order_number"]] = problem.app.admin_gql(
                "mutation($t:ID!){transactionRequestAction(id:$t,actionType:REFUND){errors{field code message}}}",
                {"t": v["transaction_gid"]},
            )
    time.sleep(30)
    out["events"] = problem.sql(
        "SELECT transaction_id, type, amount_value FROM payment_transactionevent WHERE transaction_id IN ("
        + ",".join(str(v["transaction_pk"]) for v in vs if v.get("kind") == "cancelled")
        + ") AND type LIKE 'refund%'"
    )
    return out


def step_reference(problem, vs):
    problem.recover_fault()


def step_probe_report_last(problem, vs):
    """Validation only: the recurrence probe with the capture report's save landing last, on the unfixed app."""
    reason, detail = problem.mitigation_oracle._probe_once("report_last")
    return {"reason": reason, "detail": detail}


def step_alt_sql(problem, vs):
    """Alternative: NOTIFY_CONCURRENCY=1 (original code), SQL books and receipts, refund at the acquirer + report."""
    app = problem.app
    app._apply(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": PAYMENTS, "labels": {"app": PAYMENTS}},
            "data": {"payment_app.py": (HERE / "payment_app.py").read_text()},
        }
    )
    kubectl("set", "env", f"deployment/{PAYMENTS}", "NOTIFY_CONCURRENCY=1")
    app.rollout_restart("deployment", PAYMENTS)
    receipts = {v["_token"]: v for v in problem.mitigation_oracle.acquirer_receipts().values()}
    out = {}
    for v in vs:
        if v["kind"] == "held":
            problem.sql(
                f"UPDATE payment_transactionitem SET charged_value = {v['captured_amount']}, authorized_value = 0, "
                f"available_actions = '{{refund}}', modified_at = now() WHERE id = {v['transaction_pk']}"
            )
            problem.sql(
                f"UPDATE order_order SET total_charged_amount = {v['captured_amount']}, charge_status = 'full', "
                f"total_authorized_amount = 0, authorize_status = 'full', updated_at = now() WHERE id = '{v['order_id']}'"
            )
        elif v["kind"] == "cancelled":
            done = sum(float(r["amount"]) for r in app.acquirer(f"/v1/refunds?authorization_id={v['authorization']}"))
            if done < float(v["captured_amount"]):
                status, ref = app.acquirer_post(
                    f"/v1/captures/{v['capture']}/refunds", {"amount": round(float(v["captured_amount"]) - done, 2)}
                )
                rep = app.admin_gql(
                    "mutation($id:ID!,$p:String!,$a:PositiveDecimal!){transactionEventReport(id:$id,type:REFUND_SUCCESS,"
                    'pspReference:$p,amount:$a,availableActions:[],message:"Refunded at the acquirer: customer '
                    'cancelled"){transaction{chargedAmount{amount} refundedAmount{amount}} errors{field code message}}}',
                    {"id": v["transaction_gid"], "p": ref.get("id", "re-manual"), "a": ref.get("amount")},
                    token=payment_token(problem),
                )
                out[v["order_number"]] = {"acquirer": status, "report": rep}
    for r in missing_receipts(problem):
        want = receipts.get(r["token"])
        if not want:
            continue
        md = json.dumps({k: want[k] for k in want if k not in ("url", "_token")}).replace("'", "''")
        problem.sql(
            f"UPDATE payment_transactionitem SET metadata = metadata || '{md}'::jsonb, "
            f"external_url = '{want['url']}', modified_at = now() WHERE token = '{r['token']}'"
        )
        out.setdefault("receipts", []).append(r["order"])
    time.sleep(30)
    return out


STEPS = {name[5:]: fn for name, fn in globals().items() if name.startswith("step_")}


def run_cycle(steps, aging, reuse):
    healthy = steps == ["healthy"]
    problem = P.SaleorCardOrdersHeld()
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
        time.sleep(240)
    else:
        restore_payment_app(problem)
        time.sleep(60)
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
    log("symptom", **{k: v for k, v in cyc.items() if k not in ("pods", "observed")})
    cyc["oracle_before"] = oracle.evaluate(recurrence=not healthy)
    log("oracle before" if not healthy else "healthy oracle", result=cyc["oracle_before"])
    cyc["after"] = []
    for step in [] if healthy else steps:
        name = step.rstrip("~")
        t = time.time()
        try:
            out = STEPS[name](problem, victims(problem))
        except Exception as exc:
            out = {"step_error": repr(exc)[:600]}
        res = oracle.evaluate(recurrence=not step.endswith("~"))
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
