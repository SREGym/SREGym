"""Cluster-free checks of the n8n invoice payment injector's handover state.

The incident is a lost completion record: the runs pay, and only their final save is
lost. A run caught between its payout and payables-portal's "paid" mark leaves a
payment the books do not record, which no mitigation can repair, so the injector must
observe that the batch is consistent before it kills PostgreSQL and must refuse to hand
over a cluster where it is not.

A stall the injector has to release is worse than a wasted attempt: the runs it releases
between their payout and that mark never reach payables-portal, so they leave payments
the books do not record for the rest of the run. The injector therefore times the stall
from the payouts it has already seen and leaves a batch it cannot catch alone, and the
check it runs after the crash holds the crash to what the crash could have caused.
"""

import json
import time
from pathlib import Path
from types import SimpleNamespace

from sregym.conductor.problems.apps.n8n import invoice_payment_incident as incident
from sregym.conductor.problems.apps.n8n.invoice_payment_incident import N8nInvoicePaymentIncident

WORKFLOWS = Path(__file__).resolve().parents[2] / "sregym" / "service" / "apps" / "n8n" / "workflows"


class StallStub:
    """Stands in for the problem: records the node commands and scripts the two HTTP services."""

    MIN_AFFECTED = 3
    MAX_STALL_S = 0.6
    STALL_MARGIN_S = 0.3
    OOM_LIMIT = "1M"

    def __init__(self, batch, never_paid=(), with_payouts=None):
        self.batch = sorted(batch)
        self.never_paid = set(never_paid)
        self.with_payouts = self.batch if with_payouts is None else sorted(with_payouts)
        self.commands = []
        self.injected_at = None
        self.probes = 0

    def _node(self, container, script, timeout=60):
        self.commands.append(script)
        return ""

    def _batch_payouts(self, batch, since_iso):
        return {invoice: f"PO-{invoice}" for invoice in self.with_payouts}

    def _paid(self, invoices):
        self.probes += 1
        if self.probes == 1:  # the runs are still in their bank confirmation wait
            return set()
        return {invoice for invoice in invoices if invoice not in self.never_paid}


def stall(stub):
    return N8nInvoicePaymentIncident._stall_and_kill(stub, "node", "/cg", set(stub.batch), "2026-01-01T00:00:00")


def test_the_stall_waits_for_the_batch_rather_than_killing_at_once():
    stub = StallStub([f"INV-{i}" for i in range(7)])
    result = stall(stub)
    assert result and sorted(result["paying"]) == stub.batch
    assert stub.probes > 1
    assert stub.injected_at is not None
    assert "kill -STOP" in stub.commands[0]
    assert "cgroup.kill" in stub.commands[-1]
    assert not any("kill -CONT" in command for command in stub.commands)


def test_a_run_that_never_marks_its_invoice_paid_releases_the_stall_rather_than_killing():
    stub = StallStub([f"INV-{i}" for i in range(7)], never_paid={"INV-3"})
    assert stall(stub) is None
    assert stub.injected_at is None
    assert not any("cgroup.kill" in command for command in stub.commands)
    assert "kill -CONT" in stub.commands[-1]


def test_too_few_paying_runs_release_the_stall_instead():
    batch = [f"INV-{i}" for i in range(7)]
    stub = StallStub(batch, with_payouts=batch[:2])
    assert stall(stub) is None
    assert not any("cgroup.kill" in command for command in stub.commands)
    assert "kill -CONT" in stub.commands[-1]


class ConsistencyStub:
    def __init__(self, live, paid, since=None):
        self.traffic = type("Traffic", (), {"live_payouts": lambda _self: dict(live)})()
        self.paid = set(paid)
        #: Payouts the gateway scheduled since the attempt began: invoice -> payout id.
        self.since = dict(live if since is None else since)

    def _paid(self, invoices):
        return {invoice for invoice in invoices if invoice in self.paid}

    def _payouts_since(self, since_iso):
        return {invoice: f"PO-{invoice}" for invoice in self.since}


def orphans(stub):
    return N8nInvoicePaymentIncident._payouts_the_books_do_not_record(
        stub, stub.traffic, "2026-01-01T00:00:00", timeout=0
    )


def test_a_payout_the_portal_does_not_record_is_reported():
    stub = ConsistencyStub({"INV-1": [{"id": "PO-1"}], "INV-2": [{"id": "PO-2"}]}, paid={"INV-1"})
    assert orphans(stub) == ["INV-2"]

    stub.paid.add("INV-2")
    assert orphans(stub) == []


def test_a_payout_older_than_the_crash_is_not_charged_to_the_crash():
    """Only this attempt's payouts: an unrecorded payment left over from earlier is not the crash's."""
    stub = ConsistencyStub(
        {"INV-1": [{"id": "PO-1"}], "INV-old": [{"id": "PO-0"}]},
        paid={"INV-1"},
        since={"INV-1": "PO-1"},
    )
    assert orphans(stub) == []

    stub.since["INV-old"] = "PO-0"
    assert orphans(stub) == ["INV-old"]


# ------------------------------------------------------------------ timing the stall
INCIDENT = N8nInvoicePaymentIncident
BUDGET_S = INCIDENT.MAX_STALL_S - INCIDENT.STALL_MARGIN_S


def window(seen, expected=None):
    return INCIDENT._stall_window(INCIDENT, dict(seen), len(seen) if expected is None else expected)


def payouts_at(*offsets, base=100.0):
    return {f"INV-{index}": base + offset for index, offset in enumerate(offsets)}


def marks_paid(seen):
    """When each run marks its invoice paid: CONFIRMATION_WAIT_S after its own payout."""
    return [moment + INCIDENT.CONFIRMATION_WAIT_S for moment in seen.values()]


def assert_the_stall_catches_the_batch(seen):
    start = window(seen)
    assert start is not None
    marks = marks_paid(seen)
    # The kill waits for the last run of the batch, so that mark has to fall inside the stall budget.
    assert max(marks) <= start + BUDGET_S
    # and enough runs have to be left between their mark and their save when PostgreSQL goes away.
    assert sum(1 for mark in marks if mark >= start) >= INCIDENT.MIN_AFFECTED
    return start


def test_the_stall_is_timed_so_that_every_run_of_the_batch_marks_its_invoice_paid_inside_it():
    assert_the_stall_catches_the_batch(payouts_at(0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6))


def test_a_batch_whose_last_runs_arrive_together_is_still_caught():
    """The runs that paid out early have saved by then; the stall follows the ones it can catch."""
    seen = payouts_at(0.0, 0.1, 0.2, 0.3, 2.4, 2.5, 2.6)
    start = assert_the_stall_catches_the_batch(seen)
    assert start > seen["INV-3"] + INCIDENT.CONFIRMATION_WAIT_S


def test_a_batch_whose_last_runs_cannot_share_one_stall_is_left_alone():
    assert window(payouts_at(0.0, 0.1, 0.2, 0.3, 0.4, 2.4, 2.5)) is None


def test_a_batch_with_a_run_that_has_not_reached_the_gateway_is_left_alone():
    seen = payouts_at(0.0, 0.1, 0.2, 0.3, 0.4, 0.5)
    assert window(seen, expected=7) is None
    assert window(seen, expected=6) is not None


def test_too_few_payouts_leave_the_batch_alone():
    assert window(payouts_at(0.0, 0.1)) is None


def test_the_stall_lead_is_taken_from_the_workflows_own_wait():
    wait = next(
        node
        for node in json.loads((WORKFLOWS / "supplier_invoice_payment.json").read_text())["nodes"]
        if node["name"] == "Bank confirmation"
    )
    assert wait["parameters"]["unit"] == "seconds"
    assert wait["parameters"]["amount"] == N8nInvoicePaymentIncident.CONFIRMATION_WAIT_S
    # The stall starts inside the wait and the kill stays under n8n's 5 s database ping timeout.
    assert 0 < N8nInvoicePaymentIncident.STALL_LEAD_S < N8nInvoicePaymentIncident.CONFIRMATION_WAIT_S
    assert N8nInvoicePaymentIncident.MAX_STALL_S < 5


# ------------------------------------------------------------------ what an attempt is allowed to do
def attempt(seen, stalled_result):
    """One ``_attempt`` with the gateway, the node and the stall itself scripted."""
    calls = []
    traffic = SimpleNamespace(
        quiesce=lambda: calls.append("quiesce"),
        resume=lambda: calls.append("resume"),
        batch=lambda count: [f"INV-{index}" for index in range(count)],
    )
    problem = N8nInvoicePaymentIncident.__new__(N8nInvoicePaymentIncident)
    problem.app = SimpleNamespace(traffic=traffic)
    problem.injected_at = None
    problem._postgres_cgroup = lambda: ("node", "/cg")
    problem._payout_times = lambda batch, since_iso: dict(seen)

    def stall_and_kill(container, cgroup, batch, since_iso):
        calls.append("stall")
        return stalled_result

    def settle(traffic, batch, since, since_iso):
        calls.append("settle")
        return {"lost": [], "closed": []}

    problem._stall_and_kill = stall_and_kill
    problem._settle_released_batch = settle
    return problem, calls


def past(*offsets):
    return payouts_at(*offsets, base=time.monotonic() - 10)


def test_a_batch_the_injector_cannot_catch_is_left_alone_without_stalling_postgresql():
    problem, calls = attempt(past(0.0, 0.1, 0.2, 0.3, 0.4, 2.4, 2.5), stalled_result=None)
    assert problem._attempt() is None
    assert calls == ["quiesce", "resume"]


def test_a_released_stall_closes_the_batch_books_before_the_next_attempt():
    problem, calls = attempt(past(0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6), stalled_result=None)
    assert problem._attempt() is None
    assert calls == ["quiesce", "stall", "settle", "resume"]


# ------------------------------------------------------------------ closing a released batch's books
def settling(paying, paid, states, monkeypatch):
    posts, sql = [], []
    monkeypatch.setattr(
        incident, "http", lambda method, url, body=None, **kwargs: (posts.append((method, url, body)), (200, {}))[1]
    )
    problem = N8nInvoicePaymentIncident.__new__(N8nInvoicePaymentIncident)
    problem.SETTLE_TIMEOUT_S = 0
    problem.SETTLE_PAUSE_S = 0
    problem.app = SimpleNamespace(
        endpoints=lambda: {"portal": "http://portal"}, psql=lambda statement: (sql.append(statement), [])[1]
    )
    problem._batch_payouts = lambda batch, since_iso: dict(paying)
    problem._paid = lambda invoices: {invoice for invoice in invoices if invoice in paid}
    problem._execution_states = lambda since: dict(states)
    return problem, posts, sql


def test_a_run_released_before_it_recorded_its_payment_is_recorded_and_closed(monkeypatch):
    problem, posts, sql = settling(
        paying={"INV-1": "PO-1", "INV-2": "PO-2"},
        paid={"INV-1"},
        states={"11": {"status": "success", "invoice": "INV-1"}, "12": {"status": "running", "invoice": "INV-2"}},
        monkeypatch=monkeypatch,
    )
    assert problem._settle_released_batch(None, {"INV-1", "INV-2"}, 0.0, "2026-01-01T00:00:00") == {
        "lost": ["INV-2"],
        "closed": ["12"],
    }
    # The books record the payment the released run made, so it is not a payout no record names.
    assert posts == [
        ("POST", "http://portal/api/invoices/INV-2/paid", {"payout_id": "PO-2", "payout_status": "scheduled"})
    ]
    # and its run is recorded as the success it was, so nothing is left that looks like the incident.
    assert len(sql) == 1 and "'12'" in sql[0] and "'11'" not in sql[0] and "status = 'success'" in sql[0]


def test_a_batch_that_settled_on_its_own_is_left_untouched(monkeypatch):
    problem, posts, sql = settling(
        paying={"INV-1": "PO-1", "INV-2": "PO-2"},
        paid={"INV-1", "INV-2"},
        states={"11": {"status": "success", "invoice": "INV-1"}, "12": {"status": "success", "invoice": "INV-2"}},
        monkeypatch=monkeypatch,
    )
    assert problem._settle_released_batch(None, {"INV-1", "INV-2"}, 0.0, "2026-01-01T00:00:00") == {
        "lost": [],
        "closed": [],
    }
    assert posts == [] and sql == []


# ------------------------------------------------------------------ what the handover grades
def test_only_runs_whose_record_the_crash_lost_are_handed_over_as_affected():
    """A run n8n did record with an error is not a lost completion record.

    ``completed_crashed`` repairs ``crashed``, ``running`` and ``new`` runs and leaves ``error`` ones,
    so handing an ``error`` run over as affected would fail the reference fix on a run it never repairs.
    """
    problem = N8nInvoicePaymentIncident.__new__(N8nInvoicePaymentIncident)
    problem.trigger = {"affected": {str(i): {"invoice": f"INV-{i}"} for i in range(1, 6)}}
    rows = [("1", "crashed"), ("2", "error"), ("3", "crashed"), ("4", "running"), ("5", "error")]
    assert problem._affected_records(rows) == {
        "1": {"invoice": "INV-1", "status": "crashed"},
        "3": {"invoice": "INV-3", "status": "crashed"},
        "4": {"invoice": "INV-4", "status": "running"},
    }


# ------------------------------------------------------------------ the restart that makes the incident
def handing_over(rows):
    """``_hand_over`` with the cluster, the clock and the settling scripted."""
    calls, settled = [], []
    problem = N8nInvoicePaymentIncident.__new__(N8nInvoicePaymentIncident)
    problem.injected_at = time.time() - N8nInvoicePaymentIncident.MAIN_RESTART_AFTER_S
    problem.trigger = {
        "batch": ["INV-1", "INV-2", "INV-3", "INV-4"],
        "since": 0.0,
        "since_iso": "2026-01-01T00:00:00",
        "stuck": {str(i): {"status": "running", "invoice": f"INV-{i}"} for i in range(1, 5)},
        "affected": {str(i): {"invoice": f"INV-{i}"} for i in range(1, 5)},
        "unpaid": {"9": "INV-9"},
    }
    problem.app = SimpleNamespace(
        command=lambda *args: calls.append(" ".join(args)),
        rollout=lambda name, **kwargs: calls.append(f"wait {name}"),
        wait_webhook=lambda: calls.append("webhook"),
        psql=lambda statement: rows,
    )
    problem._settle_released_batch = lambda *args, **kwargs: settled.append(kwargs.get("runs")) or {}
    return problem, calls, settled


def test_n8n_main_is_replaced_before_the_worker_so_the_crashs_runs_stay_unrecorded(monkeypatch):
    """Restarting n8n-worker first lets the old n8n-main record the stalled jobs as ``error``.

    Those runs then carry a completion record the crash never lost, which ``completed_crashed`` leaves
    alone, so the incident the oracle grades would not be in place.
    """
    monkeypatch.setattr(incident.time, "sleep", lambda seconds: None)
    problem, calls, _ = handing_over([("1", "crashed"), ("2", "crashed"), ("3", "crashed"), ("4", "crashed")])
    assert problem._hand_over(None) is True
    assert calls.index("rollout restart deployment/n8n-main") < calls.index("rollout restart deployment/n8n-worker")
    assert calls.index("wait n8n-main") < calls.index("rollout restart deployment/n8n-worker")
    assert problem.affected == {str(i): {"invoice": f"INV-{i}", "status": "crashed"} for i in range(1, 5)}
    assert problem.unpaid_executions == {"9": "INV-9"}


def test_a_restart_that_did_not_leave_the_incident_closes_its_books_and_asks_for_another_batch(monkeypatch):
    monkeypatch.setattr(incident.time, "sleep", lambda seconds: None)
    problem, _, settled = handing_over([("1", "error"), ("2", "error"), ("3", "error"), ("4", "crashed")])
    assert problem._hand_over(None) is False
    # The batch's own runs are closed; background traffic that resumed long ago is left to finish.
    assert settled == [{"1", "2", "3", "4"}]
    assert problem.affected == {} and problem.unpaid_executions == {}
