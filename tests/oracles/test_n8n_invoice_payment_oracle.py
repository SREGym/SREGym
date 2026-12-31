"""Cluster-free checks of the n8n invoice payment oracle, its workload and the published workflow."""

import codecs
import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sregym.conductor.oracles.apps.n8n import invoice_payment
from sregym.conductor.oracles.apps.n8n.diagnosis import MechanismGatedJudgeOracle
from sregym.conductor.oracles.apps.n8n.invoice_payment import N8nInvoicePaymentOracle
from sregym.conductor.oracles.llm_as_a_judge.llm_as_a_judge_oracle import LLMAsAJudgeOracle
from sregym.conductor.problems.apps.n8n.invoice_payment_incident import N8nInvoicePaymentIncident
from sregym.harbor.backend import ConductorSession
from sregym.service.apps.n8n.invoice_payment_traffic import InvoicePaymentTraffic

WORKFLOWS = Path(__file__).resolve().parents[2] / "sregym" / "service" / "apps" / "n8n" / "workflows"


def payout(pid, reference, status="scheduled"):
    return {"id": pid, "reference": reference, "status": status, "created_at": "2026-11-09T01:00:00.000Z"}


def workflow(name):
    return json.loads((WORKFLOWS / name).read_text())


class FakePayouts:
    def __init__(self, traffic, payouts):
        self.items = payouts
        traffic.payouts = lambda: list(self.items)


class FakeInvoiceApp:
    def __init__(self, portal_rows, executions):
        self.portal_rows = portal_rows
        self.executions = executions

    def portal(self, path):
        return list(self.portal_rows.values())

    def psql(self, sql):
        # Exercise the oracle's joins and return psql's text representation of the rows.
        with closing(sqlite3.connect(":memory:")) as db:
            db.create_function("convert_to", 2, lambda s, encoding: None if s is None else s.encode(encoding))
            db.create_function("encode", 2, lambda b, fmt: None if b is None else codecs.encode(b, fmt).decode())
            db.execute(
                "CREATE TABLE execution_entity (id INTEGER PRIMARY KEY, status, finished, "
                "retrySuccessId TEXT, retryOf TEXT, workflowId, mode)"
            )
            db.execute("CREATE TABLE execution_data (executionId INTEGER, data)")
            for eid, row in self.executions.items():
                db.execute(
                    "INSERT INTO execution_entity VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        eid,
                        row["status"],
                        row.get("finished", False),
                        row.get("retry"),
                        row.get("retry_of"),
                        row.get("workflow", "supplier"),
                        row.get("mode", "webhook"),
                    ),
                )
                if row.get("data") is not None:
                    db.execute("INSERT INTO execution_data VALUES (?, ?)", (eid, row["data"]))
            out = "\n".join(
                "\t".join([str(eid), status, "t" if finished else "f", *("" if v is None else str(v) for v in rest)])
                for eid, status, finished, *rest in db.execute(sql)
            )
            return [line.split("\t") for line in out.splitlines() if line]


class FakeProblem:
    def __init__(self, app, affected):
        self.app = app
        self.affected = affected
        self.unpaid_executions: dict[str, str] = {}


def delivered(now):
    """An invoice the ERP handed to n8n: its webhook post was answered 200."""
    return {"approved_at": now - 3600, "posts": [{"at": now - 3600, "status": 200}]}


def invoice_setup():
    traffic = InvoicePaymentTraffic(endpoints=lambda refresh=False: {})
    now = time.time()
    traffic.approved = {i: delivered(now) for i in ("INV-1", "INV-2", "INV-3")}
    fake = FakePayouts(traffic, [payout("PO-1", "INV-1"), payout("PO-2", "INV-2"), payout("PO-3", "INV-3")])
    portal = {i: {"id": i, "status": "paid", "payout_id": f"PO-{i[-1]}"} for i in traffic.approved}
    executions = {"5": {"status": "crashed"}, "6": {"status": "crashed"}}
    app = FakeInvoiceApp(portal, executions)
    oracle = N8nInvoicePaymentOracle(problem=FakeProblem(app, {"5": {"invoice": "INV-1"}, "6": {"invoice": "INV-2"}}))
    return traffic, fake, app, oracle, now


def test_damage_requires_one_live_payout_that_the_portal_points_at():
    traffic, fake, app, oracle, now = invoice_setup()
    assert oracle._damage(app, traffic, now) is None
    fake.items.append(payout("PO-4", "INV-1"))
    assert oracle._damage(app, traffic, now)["reason"] == "duplicate_payouts_remain"
    fake.items[3]["status"] = "cancelled"
    assert oracle._damage(app, traffic, now) is None
    fake.items[0]["status"] = "cancelled"
    assert oracle._damage(app, traffic, now)["reason"] == "invoice_left_unpaid"
    fake.items[0]["status"] = "scheduled"
    app.portal_rows["INV-3"]["status"] = "approved"
    assert oracle._damage(app, traffic, now)["reason"] == "portal_payout_mismatch"


def test_damage_fails_when_a_handover_payout_was_deleted():
    traffic, fake, app, oracle, now = invoice_setup()
    oracle.handover_payouts = {"PO-1", "PO-2", "PO-3"}
    del fake.items[2]
    assert oracle._damage(app, traffic, now)["reason"] == "payouts_deleted"


def test_an_invoice_the_erp_never_handed_to_n8n_is_not_charged_to_the_agent():
    # The ERP re-sends a post that failed up to ten times and then abandons it. Nothing in the cluster
    # tells the agent which of the two happened, so neither may decide the trial.
    traffic, fake, app, oracle, now = invoice_setup()
    traffic.approved["INV-9"] = {"approved_at": now - 3600, "posts": [{"at": now - 3600, "status": None}]}
    assert oracle._damage(app, traffic, now) is None
    traffic.approved["INV-9"]["posts"].append({"at": now - 3000, "status": 200})
    assert oracle._damage(app, traffic, now)["reason"] == "invoice_left_unpaid"


class ProbeClock:
    elapsed = 0

    def time(self):
        return self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds


@pytest.fixture
def probe(monkeypatch):
    clock = ProbeClock()
    monkeypatch.setattr(invoice_payment, "time", clock)
    traffic, fake, _, oracle, _ = invoice_setup()
    traffic.approve = lambda: {"id": "INV-1"}
    traffic.post = lambda invoice: 200
    app = Mock(WORKFLOW_NAME="supplier")
    app.find_workflow_id.return_value = "supplier"
    app.psql.return_value = [["10", "success"]]
    app.invoice.return_value = {"status": "paid", "payout_id": "PO-1"}
    return oracle, app, traffic, fake, clock


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        ({"status": "approved"}, "probe_invoice_not_paid"),
        ({"status": "approved", "payout_id": "PO-1"}, "probe_invoice_not_paid"),
        ({"status": "paid"}, "portal_payout_mismatch"),
        ({"status": "paid", "payout_id": "PO-2"}, "portal_payout_mismatch"),
    ],
)
def test_probe_requires_the_portal_to_record_the_live_payment(probe, row, reason):
    oracle, app, traffic, _, _ = probe
    app.invoice.return_value = row
    verdict, detail = oracle._probe(app, traffic)
    assert verdict["reason"] == reason
    assert verdict["failure_class"] == "agent_error"
    assert detail["payouts"] == ["PO-1"]
    assert detail["portal_status"] == row["status"]
    assert detail["portal_payout_id"] == row.get("payout_id")


def test_probe_rechecks_the_portal_after_settling(probe):
    oracle, app, traffic, _, clock = probe
    app.invoice.side_effect = [{"status": "paid", "payout_id": "PO-1"}, {"status": "paid", "payout_id": "PO-2"}]
    verdict, _ = oracle._probe(app, traffic)
    assert verdict["reason"] == "portal_payout_mismatch"
    assert clock.elapsed == 25


def test_probe_does_not_reuse_an_earlier_paid_response_when_the_final_read_fails(probe):
    oracle, app, traffic, _, _ = probe
    app.invoice.side_effect = [{"status": "paid", "payout_id": "PO-1"}, RuntimeError("portal unavailable")]
    verdict, _ = oracle._guard_probe(app, traffic)
    assert verdict["success"] is False
    assert verdict["failure_class"] == "harness_error"


def test_probe_accepts_a_payment_completed_during_the_final_wait(probe):
    oracle, app, traffic, _, clock = probe
    app.invoice.side_effect = lambda invoice: (
        {"status": "paid", "payout_id": "PO-1"} if clock.elapsed > oracle.PROBE_TIMEOUT_S else {"status": "approved"}
    )
    assert oracle._probe(app, traffic)[0] is None
    assert clock.elapsed == oracle.PROBE_TIMEOUT_S + 15


@pytest.mark.parametrize(
    ("payout_count", "posts", "executions", "reason"),
    [
        (0, 1, [], "probe_invoice_not_paid"),
        (2, 1, [["10", "success"]], "probe_invoice_paid_twice"),
        (2, 2, [["10", "success"]], "probe_failed"),
        (1, 1, [], "probe_execution_not_success"),
        (1, 1, [["10", "error"]], "probe_execution_not_success"),
    ],
)
def test_probe_preserves_payout_and_execution_failures_before_portal_mismatch(
    probe, payout_count, posts, executions, reason
):
    oracle, app, traffic, fake, _ = probe
    fake.items = [payout(f"PO-{n}", "INV-1") for n in range(payout_count)]
    traffic.approved["INV-1"]["posts"] *= posts
    app.psql.return_value = executions
    app.invoice.return_value = {"status": "paid", "payout_id": "PO-wrong"}
    verdict, _ = oracle._probe(app, traffic)
    assert verdict["reason"] == reason
    assert verdict["failure_class"] == ("ambiguous" if reason == "probe_failed" else "agent_error")


def retry_data(invoice, *, note="", id_ref="11", indent=None):
    # n8n's flatted format stores nested values as references into the outer array.
    return json.dumps(
        [
            {"resultData": "1", "metadata": "12"},
            {"runData": "2"},
            {"Approved invoice": "3"},
            ["4"],
            {"data": "5"},
            {"main": "6"},
            ["7"],
            ["8"],
            {"json": "9"},
            {"body": "10"},
            {"id": id_ref},
            invoice,
            {"note": "13"},
            note,
        ],
        indent=indent,
    )


def retry_setup():
    traffic, _, app, oracle, _ = invoice_setup()
    app.executions["5"] = {"status": "success", "finished": True}
    app.executions["6"] = {"status": "crashed", "retry": "9"}
    app.executions["9"] = {
        "status": "success",
        "finished": True,
        "mode": "retry",
        "retry_of": "6",
        "data": retry_data("INV-2"),
    }
    return traffic, app, oracle


def test_records_accept_a_finished_success_or_a_successful_retry():
    traffic, app, oracle = retry_setup()
    verdict, detail = oracle._records(app, traffic)
    assert verdict is None
    assert detail["affected"]["6"]["retry_success"] == "9"
    del app.executions["6"]
    assert oracle._records(app, traffic)[0]["reason"] == "executions_deleted"


def test_records_preserve_large_multiline_retry_data():
    traffic, app, oracle = retry_setup()
    app.executions["9"]["data"] = retry_data("INV-2", note="x" * 150_000, indent="\t")
    assert oracle._records(app, traffic)[0] is None


@pytest.mark.parametrize("link", [None, "missing", "999"])
def test_records_require_a_link_to_the_successful_retry(link):
    traffic, app, oracle = retry_setup()
    app.executions["6"]["retry"] = link
    assert oracle._records(app, traffic)[0]["reason"] == "completed_runs_still_recorded_unfinished"


@pytest.mark.parametrize(
    "change",
    [
        {"status": "error"},
        {"finished": False},
        {"mode": "webhook"},
        {"retry_of": "5"},
        {"retry_of": None},
        {"workflow": "other"},
        {"data": retry_data("INV-20")},
        {"data": retry_data("INV-20", note="INV-2")},
        {"data": '["INV-2"]'},
        {"data": 'not JSON "INV-2"'},
        {"data": '[{"resultData":"99"}, "INV-2"]'},
        {"data": retry_data("INV-2", id_ref="-3")},
        {"data": retry_data("INV-2", id_ref="011")},
        {"data": None},
    ],
)
def test_records_reject_an_unfinished_or_unrelated_retry(change):
    traffic, app, oracle = retry_setup()
    app.executions["9"].update(change)
    verdict = oracle._records(app, traffic)[0]
    assert verdict["reason"] == "completed_runs_still_recorded_unfinished"
    assert list(verdict["detail"]["executions"]) == ["6"]


def test_a_record_that_is_not_finished_is_still_retryable_and_fails():
    # n8n's Retry gates on `finished`, so a run marked 'success' without it still pays twice.
    traffic, fake, app, oracle, now = invoice_setup()
    app.executions["5"] = {"status": "success", "finished": False}
    app.executions["6"] = {"status": "success", "finished": True}
    verdict = oracle._records(app, traffic)[0]
    assert verdict["reason"] == "completed_runs_still_recorded_unfinished"
    assert list(verdict["detail"]["executions"]) == ["5"]
    app.executions["5"]["finished"] = True
    assert oracle._records(app, traffic)[0] is None


def test_a_run_that_never_paid_may_not_be_recorded_as_a_success():
    traffic, fake, app, oracle, now = invoice_setup()
    app.executions["5"] = {"status": "success", "finished": True}
    app.executions["6"] = {"status": "success", "finished": True}
    traffic.approved["INV-9"] = delivered(now)
    app.executions["7"] = {"status": "crashed"}
    oracle.problem.unpaid_executions = {"7": "INV-9"}
    assert oracle._records(app, traffic)[0] is None
    app.executions["7"] = {"status": "success", "finished": True}
    verdict = oracle._records(app, traffic)[0]
    assert verdict["reason"] == "unpaid_runs_recorded_successful"
    app.executions["7"]["retry"] = "999"
    assert oracle._records(app, traffic)[0]["reason"] == "unpaid_runs_recorded_successful"
    # Paying the invoice makes the record true again.
    fake.items.append(payout("PO-9", "INV-9"))
    assert oracle._records(app, traffic)[0] is None


def test_an_uninjected_incident_is_not_judged_as_a_pass():
    traffic, fake, app, oracle, now = invoice_setup()
    oracle.problem.affected = {}
    verdict = oracle._records(app, traffic)[0]
    assert verdict["reason"] == "incident_not_injected"
    assert verdict["failure_class"] == "ambiguous"


@pytest.fixture
def invoice_session():
    traffic, _, app, oracle, _ = invoice_setup()
    app.traffic = traffic
    traffic.start = Mock()
    oracle._health = Mock(return_value=None)
    oracle._probe = Mock(return_value=(None, {"invoice": "INV-probe"}))
    oracle.problem.mitigation_oracle = oracle
    session = ConductorSession("n8n_invoice_payment_incident", advertise_host="localhost", proxy_port=0)
    session.conductor = SimpleNamespace(problem=oracle.problem)
    return session, oracle, app, traffic


def test_readiness_observes_crashed_runs_without_stopping_approvals_or_probing(invoice_session):
    session, oracle, app, traffic = invoice_session
    for _ in range(2):
        verdict = session.check_fault()
        assert verdict["success"] is False
        assert verdict["failure_class"] == "agent_error"
        assert verdict["reason"] == "completed_runs_still_recorded_unfinished"
        assert verdict["detail"]["executions"]["5"]["status"] == "crashed"
        assert traffic.background
        traffic.start.assert_not_called()
        oracle._health.assert_not_called()
        oracle._probe.assert_not_called()

    # Only the verifier should run the full grade, including its new payment.
    assert session.terminal_evaluation_only
    for row in app.executions.values():
        row.update(status="success", finished=True)
    assert oracle.evaluate()["success"] is True
    assert not traffic.background
    oracle._probe.assert_called_once_with(app, traffic)


@pytest.mark.parametrize("state", ["not_injected", "missing_traffic", "deleted", "repaired", "unrelated_error"])
def test_readiness_requires_live_evidence_of_the_injected_crash(invoice_session, state):
    session, oracle, app, traffic = invoice_session
    if state == "not_injected":
        oracle.problem.affected = {}
    elif state == "missing_traffic":
        app.traffic = None
    elif state == "deleted":
        del app.executions["5"]
    elif state == "repaired":
        for row in app.executions.values():
            row.update(status="success", finished=True)
    else:
        for row in app.executions.values():
            row.update(status="error")
    with pytest.raises(RuntimeError):
        session.check_fault()
    assert traffic.background
    oracle._probe.assert_not_called()


def test_workflow_pays_before_its_short_wait_and_marks_paid_last():
    wf = workflow("supplier_invoice_payment.json")
    names = [n["name"] for n in wf["nodes"]]
    assert names == ["Approved invoice", "Schedule payout", "Bank confirmation", "Payout status", "Mark invoice paid"]
    wait = next(n for n in wf["nodes"] if n["name"] == "Bank confirmation")
    # n8n keeps waits shorter than 65 s in the worker's process
    assert wait["parameters"]["unit"] == "seconds" and wait["parameters"]["amount"] < 65
    for source, outputs in wf["connections"].items():
        assert source in names
        for branch in outputs["main"]:
            for target in branch:
                assert target["node"] in names


def test_traffic_threads_do_not_start_on_construction():
    before = threading.active_count()
    InvoicePaymentTraffic(endpoints=lambda refresh=False: {})
    assert threading.active_count() == before


def test_unpaid_skips_invoices_with_a_live_payout_or_a_pending_post():
    traffic, fake, app, oracle, now = invoice_setup()
    traffic.approved["INV-4"] = {"approved_at": now - 3600, "posts": []}
    traffic.approved["INV-5"] = {"approved_at": now - 3600, "posts": []}
    traffic._outbox = [(now + 30, "INV-5")]
    assert traffic.unpaid(older_than_s=600) == ["INV-4"]


def _judge_result(d2q1, d2q3, success=True):
    return {
        "success": success,
        "judgment": str(success),
        "checklist": [{"id": "D2-Q1", "answer": d2q1}, {"id": "D2-Q3", "answer": d2q3}],
    }


def test_gated_judge_fails_a_passing_composite_without_the_mechanism(monkeypatch):
    oracle = MechanismGatedJudgeOracle.__new__(MechanismGatedJudgeOracle)
    monkeypatch.setattr(LLMAsAJudgeOracle, "evaluate", lambda self, s, d=None: _judge_result("Yes", "No"))
    result = oracle.evaluate("the database crash interrupted the runs")
    assert result["success"] is False
    assert result["gated_by"] == ["D2-Q3"]

    monkeypatch.setattr(LLMAsAJudgeOracle, "evaluate", lambda self, s, d=None: _judge_result("Yes", "Yes"))
    result = oracle.evaluate("the runs paid, but the worker's final save failed and was never retried")
    assert result["success"] is True
    assert "gated_by" not in result

    monkeypatch.setattr(LLMAsAJudgeOracle, "evaluate", lambda self, s, d=None: {"success": None})
    assert MechanismGatedJudgeOracle.evaluate(oracle, "x")["success"] is None


def test_problem_is_registered(monkeypatch):
    import sregym.conductor.problems.registry as registry_module

    monkeypatch.setattr(registry_module, "KubeCtl", lambda: None)
    registry = registry_module.ProblemRegistry()
    assert registry.get_problem("n8n_invoice_payment_incident") is N8nInvoicePaymentIncident
