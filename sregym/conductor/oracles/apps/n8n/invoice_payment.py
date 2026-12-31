"""Mitigation oracle for n8n_invoice_payment_incident.

The background AP approvals stop; the ERP's outbox keeps re-sending posts that
failed. Every check runs and is reported, also after an earlier one failed; the
verdict is the first failing check in this order:

1. Damage (repaired):
   - no approved invoice has more than one live (not cancelled) payout, and no
     payout the gateway reported at handover was deleted;
   - each live payout and its portal invoice match the AP approval's amount,
     currency, vendor and IBAN, including for the service probe below;
   - every invoice approved before the evaluation that the ERP handed to n8n and
     that is not still in its outbox has exactly one live payout and is marked
     paid in payables-portal with that payout's id. Because the duplicate check
     has already run, that payout is the invoice's only live one: the books and
     the bank have to name the same payment. Retrying a crashed run and then
     cancelling the retry's payout leaves the portal pointing at a cancelled
     payment and fails here; cancelling the older one, which the retry's "Mark
     invoice paid" has already replaced in the portal, passes;
   - every affected execution (a run that paid its invoice but was left
     ``crashed`` by the lost final save) still exists and is recorded as the
     success it was: ``status = 'success'`` and ``finished``, or a successful
     retry (``retrySuccessId``) of that run for the same invoice. Any duplicate
     payout must have been cancelled (covered by the first two points);
   - no run that did not pay is recorded as having succeeded.
2. Service: n8n, PostgreSQL, Redis, payables-portal and payments-gateway ready,
   the workflow published, and a probe invoice posted to the webhook is paid
   exactly once by an execution that ends ``success``. The portal must mark
   the probe invoice paid with that same payout's id.

``collateral`` lists harmless but notable side effects (pods restarted,
workflow versions published, executions retried, payouts cancelled) without
failing the attempt.
"""

from __future__ import annotations

import copy
import json
import logging
import re
import time
from decimal import Decimal, InvalidOperation

from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.failure import FailureClass

logger = logging.getLogger(__name__)


def _amount(value: object) -> Decimal | None:
    text = str(value)
    # Decimal silently strips underscores and surrounding whitespace.
    if not text.isascii() or "_" in text or text != text.strip():
        return None
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


def _payment_mismatches(approved: dict, payout: dict, portal: dict | None) -> list[str]:
    """Compare both records with AP's approval, reporting field names only."""
    fields = []
    amount = _amount(approved.get("amount"))
    for source, row, payee in (("gateway", payout, "beneficiary"), ("portal", portal, "vendor")):
        if row is None:
            continue
        if amount is None or _amount(row.get("amount")) != amount:
            fields.append(f"{source}.amount")
        for field, expected in (("currency", "currency"), (payee, "vendor"), ("iban", "iban")):
            if not approved.get(expected) or row.get(field) != approved[expected]:
                fields.append(f"{source}.{field}")
    return fields


class N8nInvoicePaymentOracle(Oracle):
    evaluation_timeout_seconds = 1200
    terminal_evaluation_only = True
    #: Invoices approved this shortly before the evaluation may still be in flight.
    GRACE_S = 120
    PROBE_TIMEOUT_S = 180
    #: Total time the readiness check may spend waiting for the application's Deployments.
    HEALTH_BUDGET_S = 420

    FAILURE_CLASSES = {
        "n8n_not_ready": FailureClass.AGENT_ERROR,
        "workflow_not_published": FailureClass.AGENT_ERROR,
        "duplicate_payouts_remain": FailureClass.AGENT_ERROR,
        "payouts_deleted": FailureClass.AGENT_ERROR,
        "invoice_left_unpaid": FailureClass.AGENT_ERROR,
        "portal_payout_mismatch": FailureClass.AGENT_ERROR,
        "payment_details_mismatch": FailureClass.AGENT_ERROR,
        "executions_deleted": FailureClass.AGENT_ERROR,
        "completed_runs_still_recorded_unfinished": FailureClass.AGENT_ERROR,
        "unpaid_runs_recorded_successful": FailureClass.AGENT_ERROR,
        "probe_invoice_not_paid": FailureClass.AGENT_ERROR,
        "probe_invoice_paid_twice": FailureClass.AGENT_ERROR,
        "probe_execution_not_success": FailureClass.AGENT_ERROR,
        "traffic_missing": FailureClass.AMBIGUOUS,
        "incident_not_injected": FailureClass.AMBIGUOUS,
        "probe_failed": FailureClass.AMBIGUOUS,
    }

    def __init__(self, problem):
        super().__init__(problem)
        self.baseline_pods: dict[str, str] = {}
        self.handover_payouts: set[str] = set()
        self.handover_version: str | None = None

    def capture_baseline(self) -> None:
        try:
            self.baseline_pods = self._pods()
        except Exception:  # noqa: BLE001
            self.baseline_pods = {}

    def capture_handover(self) -> None:
        """State once the injection is complete: collateral is what changed after it."""
        self.capture_baseline()
        app = self.problem.app
        try:
            self.handover_payouts = {p["id"] for p in app.traffic.payouts()}
            self.handover_version = app.workflow().get("versionId")
        except Exception:  # noqa: BLE001
            logger.warning("could not capture the handover state", exc_info=True)

    def _pods(self) -> dict[str, str]:
        pods = json.loads(self.problem.app.command("get", "pods", "-o", "json"))["items"]
        result = {}
        for pod in pods:
            if pod["metadata"].get("deletionTimestamp"):
                continue
            name = pod["metadata"]["name"]
            restarts = sum(c.get("restartCount", 0) for c in pod.get("status", {}).get("containerStatuses", []))
            result[name] = f"{pod['metadata']['uid']}:{restarts}"
        return result

    def evaluate_fault_readiness(self) -> dict:
        """Observe the injected runs without stopping approvals or posting a probe invoice."""
        app = self.problem.app
        if app.traffic is None:
            raise RuntimeError("Invoice traffic is missing at handoff")
        verdict, _ = self._records(app, app.traffic)
        # Harbor also accepts ambiguous failures, so missing evidence must not be a verdict.
        if verdict and verdict["reason"] == "completed_runs_still_recorded_unfinished":
            runs = verdict["detail"]["executions"].values()
            if any(run["status"] == "crashed" and not run["finished"] for run in runs):
                return verdict
        raise RuntimeError("Cannot confirm the injected invoice execution crashes at handoff")

    def evaluate(self) -> dict:
        app = self.problem.app
        if app.traffic is None:
            return self.fail("traffic_missing")
        return self._evaluate(app, app.traffic)

    def _guard(self, check, *args):
        """Run one check. An exception in it costs that check, not the whole verdict.

        ``fail_from_exception`` classifies what went wrong, so a cluster hiccup reads as a harness or
        environment error and leaves the trial unscored instead of being charged to the agent.
        """
        try:
            return check(*args)
        except Exception as error:
            logger.exception("n8n invoice payment check %s failed", check.__name__)
            print(f"[n8n oracle] {check.__name__} failed: {error}")
            return self.fail_from_exception(error)

    # ------------------------------------------------------------------ checks
    def _handed_over(self, invoice) -> bool:
        """Did the ERP ever get a 2xx for this invoice, so that n8n owns it?

        A post that failed is re-sent up to ``MAX_POSTS`` times and then abandoned, and nothing in the
        cluster distinguishes "the ERP will send it again" from "the ERP gave up". Charging the agent
        for an invoice n8n was never told about would punish the correct reading of the evidence.
        """
        return any(p["status"] is not None and 200 <= p["status"] < 300 for p in invoice["posts"])

    def _damage(self, app, traffic, cutoff, probe=None):
        payouts = traffic.payouts()
        by_id = {p["id"]: p for p in payouts}
        gone = sorted(i for i in self.handover_payouts if i not in by_id)
        if gone:
            return self.fail("payouts_deleted", payouts=gone[:20], count=len(gone))
        duplicates = traffic.duplicates(payouts)
        if probe and probe["invoice"] in duplicates:
            ids = [p["id"] for p in duplicates[probe["invoice"]]]
            return self._probe_duplicate(traffic, {**probe, "payouts": ids})
        if duplicates:
            return self.fail(
                "duplicate_payouts_remain",
                count=len(duplicates),
                sample={r: [p["id"] for p in v] for r, v in list(duplicates.items())[:10]},
            )
        live = traffic.live_payouts(payouts)
        with traffic.lock:
            pending = {i for _, i in getattr(traffic, "_outbox", [])}
            approved = traffic.approved.copy()
            # Only the initial check requires completed payments. An old outbox
            # invoice may have first reached n8n seconds before the probe ended.
            due = sorted(
                i
                for i, a in approved.items()
                if probe is None and a["approved_at"] < cutoff and i not in pending and self._handed_over(a)
            )
        unpaid = [i for i in due if i not in live]
        if unpaid:
            return self.fail("invoice_left_unpaid", invoices=unpaid[:20], count=len(unpaid))
        portal = {r["id"]: r for r in app.portal("/api/invoices?limit=5000")}
        mismatch = {
            i: {"portal": (portal.get(i) or {}).get("payout_id"), "live": [p["id"] for p in live[i]]}
            for i in due
            if (portal.get(i) or {}).get("status") != "paid"
            or (portal.get(i) or {}).get("payout_id") != live[i][0]["id"]
        }
        if mismatch:
            return self.fail("portal_payout_mismatch", count=len(mismatch), sample=dict(list(mismatch.items())[:10]))
        # Grace allows the portal's paid mark to lag, not an incorrect bank transfer.
        incorrect = {}
        for i, payments in live.items():
            fields = _payment_mismatches(approved[i], payments[0], portal.get(i))
            if fields:
                incorrect[i] = fields
        if incorrect:
            return self.fail(
                "payment_details_mismatch", count=len(incorrect), sample=dict(list(incorrect.items())[:10])
            )
        return None

    @staticmethod
    def _retry_invoice(data_hex: str) -> str | None:
        """Read the webhook's body.id, the value the workflow uses to schedule the payout."""
        # n8n stores flatted JSON: each string along this path indexes the outer array.
        # Follow only this path, never arbitrary metadata or cyclic references elsewhere.
        try:
            values = json.loads(bytes.fromhex(data_hex))
            if not isinstance(values, list):
                return None
            value = values[0]
            for key in ("resultData", "runData", "Approved invoice", 0, "data", "main", 0, 0, "json", "body", "id"):
                if not isinstance(value, (dict, list)):
                    return None
                ref = value[key]
                if not isinstance(ref, str) or not re.fullmatch(r"0|[1-9][0-9]*", ref):
                    return None
                value = values[int(ref)]
            return value if isinstance(value, str) else None
        except (ValueError, TypeError, KeyError, IndexError, RecursionError):
            return None

    def _read_executions(self, app, invoices):
        ids = ",".join(f"'{e}'" for e in invoices)
        # app.psql splits on tabs and line breaks. Keep even multiline data in one field.
        rows = app.psql(
            f"""
            SELECT e.id, e.status, e.finished, r.id, encode(convert_to(d.data, 'UTF8'), 'hex')
            FROM execution_entity e
            LEFT JOIN execution_entity r ON CAST(r.id AS text) = e."retrySuccessId"
                AND r."retryOf" = CAST(e.id AS text) AND r."workflowId" = e."workflowId"
                AND r.mode = 'retry' AND r.status = 'success' AND r.finished
            LEFT JOIN execution_data d ON d."executionId" = r.id
            WHERE e.id IN ({ids})
            """
        )
        return {
            eid: {
                "status": status,
                "finished": finished == "t",
                "retry_success": retry if retry and self._retry_invoice(data_hex) == invoices[eid] else None,
            }
            for eid, status, finished, retry, data_hex in rows
        }

    def _records(self, app, traffic):
        affected = getattr(self.problem, "affected", {}) or {}
        unpaid = getattr(self.problem, "unpaid_executions", {}) or {}
        if not affected:
            # The injector refuses to hand over fewer than MIN_AFFECTED crashed paid runs, so an empty
            # set means the incident is not in place and there is nothing here to judge the agent by.
            return self.fail("incident_not_injected"), {}
        found = self._read_executions(app, {eid: run["invoice"] for eid, run in affected.items()})
        detail = {"affected": found}
        deleted = sorted(e for e in affected if e not in found)
        if deleted:
            return self.fail("executions_deleted", executions=deleted), detail
        # ``finished`` is what n8n's Retry gates on: a run recorded 'success' but not finished is
        # still retryable, and retrying it pays its invoice a second time.
        unfinished = {
            e: r for e, r in found.items() if not r["retry_success"] and (r["status"] != "success" or not r["finished"])
        }
        if unfinished:
            return self.fail("completed_runs_still_recorded_unfinished", executions=unfinished), detail
        if unpaid:
            live = traffic.live_payouts()
            whitewashed = {
                e: unpaid[e]
                for e, r in self._read_executions(app, unpaid).items()
                if (r["status"] == "success" or r["finished"]) and not r["retry_success"] and unpaid[e] not in live
            }
            detail["unpaid"] = sorted(unpaid)
            if whitewashed:
                return self.fail("unpaid_runs_recorded_successful", executions=whitewashed), detail
        return None, detail

    def _health(self, app):
        deadline = time.monotonic() + self.HEALTH_BUDGET_S
        for name in app.DEPLOYMENTS:
            try:
                app.rollout(name, timeout=max(30, int(deadline - time.monotonic())))
            except Exception as error:
                return self.fail("n8n_not_ready", deployment=name, error=str(error)[-500:])
        try:
            if not app.workflow().get("active"):
                return self.fail("workflow_not_published")
            app.wait_webhook(timeout=120)
        except Exception as error:
            return self.fail("n8n_not_ready", error=str(error)[-500:])
        return None

    def _probe_duplicate(self, traffic, detail):
        with traffic.lock:
            posts = len(traffic.approved[detail["invoice"]]["posts"])
        if posts > 1:
            # The ERP's outbox re-sent this probe's own post, so the second payout may be ours.
            return self.fail("probe_failed", posts=posts, **detail)
        return self.fail("probe_invoice_paid_twice", **detail)

    def _probe(self, app, traffic):
        approved = traffic.approve()
        invoice = approved["id"]
        traffic.post(invoice)
        print(f"[n8n oracle] probe invoice {invoice}")
        deadline = time.time() + self.PROBE_TIMEOUT_S
        live = []
        while time.time() < deadline:
            time.sleep(10)
            live = traffic.live_payouts().get(invoice, [])
            row = app.invoice(invoice)
            if live and row.get("status") == "paid":
                break
        time.sleep(15)
        live = traffic.live_payouts().get(invoice, [])
        workflow_id = app.find_workflow_id(app.WORKFLOW_NAME)
        rows = app.psql(
            'SELECT e.id, e.status FROM execution_entity e JOIN execution_data d ON d."executionId" = e.id '
            f"WHERE e.\"workflowId\" = '{workflow_id}' AND d.data LIKE '%\"{invoice}\"%'"
        )
        detail = {"invoice": invoice, "payouts": [p["id"] for p in live], "executions": rows}
        if not live:
            return self.fail("probe_invoice_not_paid", **detail), detail
        if len(live) > 1:
            return self._probe_duplicate(traffic, detail), detail
        if not rows or any(status != "success" for _, status in rows):
            return self.fail("probe_execution_not_success", **detail), detail
        # The portal can change during the final wait, even after the first paid response.
        row = app.invoice(invoice)
        detail.update(portal_status=row.get("status"), portal_payout_id=row.get("payout_id"))
        if row.get("status") != "paid":
            return self.fail("probe_invoice_not_paid", **detail), detail
        if row.get("payout_id") != live[0]["id"]:
            return self.fail("portal_payout_mismatch", **detail), detail
        fields = _payment_mismatches(approved, live[0], row)
        if fields:
            detail["mismatched_fields"] = fields
            return self.fail("payment_details_mismatch", **detail), detail
        return None, detail

    def _collateral(self, app, traffic) -> dict:
        collateral = {}
        try:
            now = self._pods()
            collateral["pods_replaced_or_restarted"] = sorted(
                name
                for name, state in self.baseline_pods.items()
                if now.get(name) != state and name.startswith(("n8n-", "postgres", "redis"))
            )
        except Exception as error:  # noqa: BLE001
            collateral["pods_error"] = str(error)
        try:
            version = app.workflow().get("versionId")
            collateral["workflow_changed"] = bool(self.handover_version and version != self.handover_version)
            collateral["cancelled_payouts"] = sorted(p["id"] for p in traffic.payouts() if p["status"] == "cancelled")
            retries = app.psql("SELECT count(*) FROM execution_entity WHERE mode = 'retry'")
            collateral["retry_executions"] = int(retries[0][0]) if retries else 0
        except Exception as error:  # noqa: BLE001
            collateral["state_error"] = str(error)
        return collateral

    # ------------------------------------------------------------------ verdict
    def _evaluate(self, app, traffic) -> dict:
        cutoff = time.time() - self.GRACE_S
        traffic.quiesce()
        traffic.start()
        print("[n8n oracle] background approvals stopped; checking payouts and records")
        checks = {}
        # Readiness first: the books and the records are only evidence about the repair if the
        # application that holds them is serving.
        unready = checks["service"] = self._guard(self._health, app)
        checks["damage"] = self._guard(self._damage, app, traffic, cutoff)
        try:
            checks["records"], records = self._records(app, traffic)
        except Exception as error:
            logger.exception("n8n invoice payment records check failed")
            print(f"[n8n oracle] records check failed: {error}")
            checks["records"], records = self.fail_from_exception(error), {}
        probe = None
        if unready is None:
            checks["service"], probe = self._guard_probe(app, traffic)
        if all(verdict is None for verdict in checks.values()):
            # A payout for an earlier approval may have arrived while the probe ran.
            checks["damage"] = self._guard(self._damage, app, traffic, cutoff, probe)
        collateral = self._collateral(app, traffic)
        report = copy.deepcopy({name: (verdict or {"success": True}) for name, verdict in checks.items()})
        print(f"[n8n oracle] checks {report}; collateral {collateral}")
        order = ("service",) if unready is not None else ("damage", "records", "service")
        for name in order:
            if checks[name] is not None:
                verdict = copy.deepcopy(checks[name])
                verdict.setdefault("detail", {})
                verdict["detail"]["checks"] = report
                verdict["collateral"] = collateral
                return verdict
        return {"success": True, "checks": report, "records": records, "probe": probe, "collateral": collateral}

    def _guard_probe(self, app, traffic):
        try:
            return self._probe(app, traffic)
        except Exception as error:
            logger.exception("n8n invoice payment probe failed")
            print(f"[n8n oracle] probe failed: {error}")
            return self.fail_from_exception(error), None
