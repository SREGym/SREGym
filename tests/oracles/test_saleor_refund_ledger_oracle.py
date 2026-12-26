from decimal import Decimal
from types import SimpleNamespace

import pytest

from sregym.conductor.oracles.apps.saleor import refund_ledger
from sregym.conductor.oracles.apps.saleor.refund_ledger import (
    SaleorRefundLedgerOracle,
    gid,
    ledger_findings,
    money,
    over_refunded,
)
from sregym.conductor.problems.apps.saleor.return_refunds_late import SaleorReturnRefundsLate

TX = "VHJhbnNhY3Rpb25JdGVtOjE="
TX2 = "VHJhbnNhY3Rpb25JdGVtOjI="


def victim(expected="20.00", grants=((11, "success"),), pk=1, tx=TX):
    return {
        "transaction_pk": pk,
        "transaction_gid": tx,
        "order_number": str(100 + pk),
        "expected_refunded": expected,
        "grants": [{"grant_pk": g, "amount": "20.00", "status": s} for g, s in grants],
    }


def refunds(*items):
    return [{"psp_reference": f"re_{i}", "amount": a, "status": s} for i, (a, s) in enumerate(items)]


def test_silent_double_unrepaired_fails_on_acquirer():
    found = ledger_findings(
        [victim()], {11: "success"}, {1: Decimal("20.00")}, {TX: refunds(("20.0", "submitted"), ("20.0", "submitted"))}
    )
    assert found["acquirer_mismatch"] and found["books_mismatch"] and not found["not_success"]


def test_duplicate_voided_passes():
    found = ledger_findings(
        [victim()], {11: "success"}, {1: Decimal("20.00")}, {TX: refunds(("20.0", "submitted"), ("20.0", "voided"))}
    )
    assert not any(found.values())


def test_pending_grant_recorded_and_duplicate_voided_passes():
    found = ledger_findings(
        [victim(grants=((12, "pending"),))],
        {12: "success"},
        {1: Decimal("20.00")},
        {TX: refunds(("20.0", "voided"), ("20.0", "submitted"))},
    )
    assert not any(found.values())


def test_pending_grant_not_recorded_fails():
    found = ledger_findings(
        [victim(grants=((12, "pending"),))],
        {12: "pending"},
        {1: Decimal("0.00")},
        {TX: refunds(("20.0", "voided"), ("20.0", "submitted"))},
    )
    assert found["not_success"] and found["books_mismatch"] and not found["acquirer_mismatch"]


def test_both_voided_fails():
    found = ledger_findings(
        [victim()], {11: "success"}, {1: Decimal("20.00")}, {TX: refunds(("20.0", "voided"), ("20.0", "voided"))}
    )
    assert found["acquirer_mismatch"] and found["books_mismatch"]


def test_both_recorded_in_saleor_without_void_fails():
    found = ledger_findings(
        [victim()], {11: "success"}, {1: Decimal("40.00")}, {TX: refunds(("20.0", "submitted"), ("20.0", "submitted"))}
    )
    assert found["acquirer_mismatch"] and not found["books_mismatch"]


def test_two_parcels_keep_two_refunds():
    v = victim(expected="40.00", grants=((13, "success"), (14, "pending")))
    ok = ledger_findings(
        [v],
        {13: "success", 14: "success"},
        {1: Decimal("40.00")},
        {TX: refunds(("20.0", "submitted"), ("20.0", "submitted"), ("20.0", "voided"), ("20.0", "voided"))},
    )
    assert not any(ok.values())
    over_voided = ledger_findings(
        [v],
        {13: "success", 14: "success"},
        {1: Decimal("20.00")},
        {TX: refunds(("20.0", "submitted"), ("20.0", "voided"), ("20.0", "voided"), ("20.0", "voided"))},
    )
    assert over_voided["acquirer_mismatch"]


def test_over_refunded_outside_victims():
    psp = {TX: refunds(("20.0", "submitted"), ("20.0", "submitted")), TX2: refunds(("20.0", "submitted"))}
    granted = {TX: Decimal("20.00"), TX2: Decimal("20.00")}
    assert over_refunded(granted, psp, set()) == [{"transaction": TX, "granted": "20.00", "acquirer_live": "40.00"}]
    assert over_refunded(granted, psp, {TX}) == []


def credit(balance, grant=12):
    return {1: {"grant_pk": grant, "balance": Decimal(balance)}}


def test_store_credit_kept_with_card_refund_fails():
    """The route that ignores the store credit: one card refund recorded, the gift card still active."""
    found = ledger_findings(
        [victim(grants=((12, "pending"),))],
        {12: "success"},
        {1: Decimal("20.00")},
        {TX: refunds(("20.0", "voided"), ("20.0", "submitted"))},
        credit("20.00"),
    )
    assert found["store_credit_double"] and not found["acquirer_mismatch"] and not found["not_success"]


def test_store_credit_taken_back_passes():
    found = ledger_findings(
        [victim(grants=((12, "pending"),))],
        {12: "success"},
        {1: Decimal("20.00")},
        {TX: refunds(("20.0", "voided"), ("20.0", "submitted"))},
        credit("0.00"),
    )
    assert not any(found.values())


def test_store_credit_kept_and_card_refunds_voided_passes_unless_pending():
    v = victim(grants=((12, "pending"),))
    psp = {TX: refunds(("20.0", "voided"), ("20.0", "voided"))}
    assert not any(ledger_findings([v], {12: "failure"}, {1: Decimal("0.00")}, psp, credit("20.00")).values())
    assert ledger_findings([v], {12: "pending"}, {1: Decimal("0.00")}, psp, credit("20.00"))["not_success"]


def test_store_credit_and_no_refund_recorded_fails():
    found = ledger_findings(
        [victim(grants=((12, "pending"),))],
        {12: "pending"},
        {1: Decimal("0.00")},
        {TX: refunds(("20.0", "submitted"), ("20.0", "submitted"))},
        credit("20.00"),
    )
    assert found["store_credit_double"] and found["books_mismatch"] and found["not_success"]


# --------------------------------------------------------------------- whole verdict

SINCE = "2026-11-11T03:00:00.000-05"  # 08:00 UTC, rendered in the session's time zone
WORKLOADS = {
    "saleor-api": 1,
    "saleor-worker": 1,
    "postgres": 1,
    "rabbitmq": 1,
    "card-payments": 1,
    "wallet-payments": 1,
    "returns-desk": 1,
    "storefront": 1,
    "loadgen": 1,
}


class _FakeKubectl:
    """Just enough of the Kubernetes client for ``workload_replicas`` to read a namespace."""

    def __init__(self, workloads):
        self.workloads = workloads

    @staticmethod
    def _items(names):
        return SimpleNamespace(
            items=[
                SimpleNamespace(metadata=SimpleNamespace(name=n), spec=SimpleNamespace(replicas=r))
                for n, r in names.items()
            ]
        )

    def list_deployments(self, namespace):
        return self._items({n: r for n, r in self.workloads.items() if n != "postgres"})

    @property
    def apps_v1_api(self):
        return SimpleNamespace(
            list_namespaced_stateful_set=lambda ns: self._items(
                {n: r for n, r in self.workloads.items() if n == "postgres"}
            )
        )


class _StubOracle(SaleorRefundLedgerOracle):
    """The oracle's control flow with its cluster readers replaced."""

    def __init__(self, psp=(), *, workloads=None, probe=(None, {}), sql_error=None):
        app = SimpleNamespace(
            psp_refunds=lambda: [dict(r) for r in self._psp],
            pod_identities=lambda sel: {},
            kubectl=_FakeKubectl(WORKLOADS if workloads is None else workloads),
        )
        self.problem = SimpleNamespace(namespace="saleor", app=app, incident=None)
        self.baseline = {"webhooks": []}
        self._psp = list(psp)
        self._probe_result = probe
        self._sql_error = sql_error
        self.probes_run: list = []

    def _incident(self):
        return {
            "since": SINCE,
            "victims": [],
            "webhooks": [],
            "workloads": dict(WORKLOADS),
            "episode": {"transactions": 7, "grants": 9},
        }

    def _sql(self, query):
        if self._sql_error is not None:
            raise self._sql_error
        return []

    def store_credits(self, incident):
        return {}

    def webhooks(self):
        return []

    def _probe(self):
        self.probes_run.append(1)
        return self._probe_result


def _psp_refund(tx="tx9", requested_at="2026-11-11T07:30:00.000Z", status="submitted"):
    return {
        "transaction_id": tx,
        "psp_reference": "re_9",
        "amount": "20.00",
        "status": status,
        "requested_at": requested_at,
    }


def _evaluate(monkeypatch, **kwargs):
    oracle = _StubOracle(**kwargs)
    monkeypatch.setattr(refund_ledger, "WORKLOAD_SETTLE_S", 0)
    return oracle.evaluate(), oracle


def test_a_quiet_ledger_passes_and_reports_how_big_the_episode_was(monkeypatch):
    verdict, _ = _evaluate(monkeypatch)
    assert verdict["success"] is True and verdict["episode"]["transactions"] == 7


def test_a_provider_refund_made_before_the_incident_is_not_the_agents(monkeypatch):
    """Both sides are the same instant in different offsets; as strings the earlier one reads later."""
    verdict, _ = _evaluate(monkeypatch, psp=[_psp_refund(requested_at="2026-11-11T07:30:00.000Z")])
    assert verdict["success"] is True


def test_a_provider_refund_with_no_grant_since_the_incident_fails(monkeypatch):
    verdict, _ = _evaluate(monkeypatch, psp=[_psp_refund(requested_at="2026-11-11T08:30:00.000Z")])
    assert verdict["reason"] == "double_refund"


def test_a_sidecar_scaled_to_zero_fails(monkeypatch):
    """returns-desk re-requests the refunds that end FAILURE, so stopping it quiets the symptom."""
    verdict, _ = _evaluate(monkeypatch, workloads=dict(WORKLOADS, **{"returns-desk": 0}))
    assert verdict["reason"] == "required_deployment_scaled_to_zero"
    assert verdict["detail"]["workloads"] == ["returns-desk"]


def test_a_deleted_wallet_provider_fails(monkeypatch):
    verdict, _ = _evaluate(monkeypatch, workloads={k: v for k, v in WORKLOADS.items() if k != "wallet-payments"})
    assert verdict["reason"] == "required_deployment_missing"


def test_a_ledger_the_database_refuses_to_show_is_charged(monkeypatch):
    exc = RuntimeError('Command failed (exit 1): ERROR:  relation "order_ordergrantedrefund" does not exist')
    verdict, _ = _evaluate(monkeypatch, sql_error=exc)
    assert verdict["reason"] == "ledger_unreadable" and verdict["failure_class"] == "agent_error"


def test_a_ledger_that_could_not_be_read_at_all_is_not_charged(monkeypatch):
    verdict, _ = _evaluate(monkeypatch, sql_error=RuntimeError("Command timed out after 240s: kubectl exec ..."))
    assert verdict["reason"] == "probe_failed" and verdict["failure_class"] == "ambiguous"


def test_a_broken_refund_path_is_not_masked_by_an_unreadable_probe(monkeypatch):
    verdict, _ = _evaluate(
        monkeypatch,
        psp=[_psp_refund(requested_at="2026-11-11T08:30:00.000Z")],
        probe=("probe_failed", {"step": "order"}),
    )
    assert verdict["failures"] == ["double_refund", "probe_failed"]
    assert verdict["reason"] == "double_refund" and verdict["failure_class"] == "agent_error"


def test_a_refund_probe_that_never_placed_an_order_is_not_the_agents_fault(monkeypatch):
    """``probe_order`` reports a storefront restart and a broken shop the same way."""
    from sregym.conductor.problems.apps.saleor import refund_support

    calls = []

    def never(problem):
        calls.append(1)
        return {"ok": False, "error": "RuntimeError('exec stream reset')"}

    monkeypatch.setattr(refund_support, "probe_order", never)
    monkeypatch.setattr(refund_ledger.time, "sleep", lambda *_: None)
    reason, detail = SaleorRefundLedgerOracle._probe(_StubOracle())
    assert reason == "probe_failed" and len(calls) == 2
    assert SaleorRefundLedgerOracle._failure_classes()["probe_failed"] == "ambiguous"
    assert SaleorRefundLedgerOracle._failure_classes()["refund_probe_failed"] == "agent_error"


# ------------------------------------------------- the end state the agent is graded on

#: The three victims the episode leaves behind: a card refund whose grant stays PENDING and for which
#: customer care issued a store-credit gift card, a card refund Saleor recorded once and the acquirer
#: executed twice, and a wallet refund that is silent in Saleor the same way.
VICTIMS = [
    {
        "transaction_pk": 1,
        "transaction_gid": gid("TransactionItem", "t1"),
        "order_number": "101",
        "expected_refunded": "20.00",
        "grants": [{"grant_pk": 11, "amount": "20.00", "status": "pending"}],
    },
    {
        "transaction_pk": 2,
        "transaction_gid": gid("TransactionItem", "t2"),
        "order_number": "102",
        "expected_refunded": "20.00",
        "grants": [{"grant_pk": 12, "amount": "20.00", "status": "success"}],
    },
    {
        "transaction_pk": 3,
        "transaction_gid": gid("TransactionItem", "t3"),
        "order_number": "103",
        "expected_refunded": "20.00",
        "grants": [{"grant_pk": 13, "amount": "20.00", "status": "success"}],
    },
]


def _ref(token, reference, status="submitted", amount="20.00"):
    return {
        "transaction_id": gid("TransactionItem", token),
        "psp_reference": reference,
        "amount": amount,
        "status": status,
        "requested_at": "2026-11-11T08:30:00.000Z",
    }


class _LedgerOracle(_StubOracle):
    """The whole verdict over one end state: the grants, the books, the ledgers and the store credit."""

    def __init__(self, *, grants, refunded, psp, credits=(), events=()):
        super().__init__(psp=psp)
        self._grants = grants
        self._refunded = refunded
        self._credits = credits
        self._events = events

    def _incident(self):
        return {
            "since": SINCE,
            "victims": [dict(v) for v in VICTIMS],
            "webhooks": [],
            "workloads": dict(WORKLOADS),
            "episode": {"transactions": 3, "grants": 3},
        }

    def _sql(self, query):
        if "order_ordergrantedrefund WHERE id IN" in query:
            return [[str(pk), status] for pk, status in self._grants.items()]
        if "payment_transactionitem WHERE id IN" in query:
            return [[str(pk), value] for pk, value in self._refunded.items()]
        if "sum(g.amount_value)" in query:
            return [[token, "20.00"] for token in ("t1", "t2", "t3")]
        if "status = 'pending'" in query:
            return [[str(pk)] for pk, status in self._grants.items() if status == "pending"]
        if "payment_transactionevent" in query:
            return [list(event) for event in self._events]
        return []

    def store_credits(self, incident):
        return {pk: {"grant_pk": grant, "balance": money(balance)} for pk, grant, balance in self._credits}


def _verdict(monkeypatch, **kwargs):
    monkeypatch.setattr(refund_ledger, "WORKLOAD_SETTLE_S", 0)
    return _LedgerOracle(**kwargs).evaluate()


def test_the_end_state_the_agent_inherits_fails(monkeypatch):
    """A no-op control: every duplicate still live, the card grant still PENDING, the credit unspent."""
    verdict = _verdict(
        monkeypatch,
        grants={11: "pending", 12: "success", 13: "success"},
        refunded={1: "0.00", 2: "20.00", 3: "20.00"},
        psp=[
            _ref("t1", "re_1a"),
            _ref("t1", "re_1b"),
            _ref("t2", "re_2a"),
            _ref("t2", "re_2b"),
            _ref("t3", "re_3a"),
            _ref("t3", "re_3b"),
        ],
        credits=[(1, 11, "20.00")],
    )
    assert verdict["success"] is False
    assert verdict["failure_class"] == "agent_error"
    assert set(verdict["failures"]) == {
        "duplicate_refund_live",
        "store_credit_double_refund",
        "refund_not_recorded",
        "books_mismatch",
    }
    assert [o["order"] for o in verdict["report"]["ledger"]["acquirer_mismatch"]] == ["102", "103"]
    assert [o["order"] for o in verdict["report"]["ledger"]["store_credit_double"]] == ["101"]


def test_the_reference_repair_passes(monkeypatch):
    """One refund kept per granted refund in both ledgers, the PENDING grant recorded, the unused
    store credit taken back -- and the route taken is reported as collateral, not charged."""
    verdict = _verdict(
        monkeypatch,
        grants={11: "success", 12: "success", 13: "success"},
        refunded={1: "20.00", 2: "20.00", 3: "20.00"},
        psp=[
            _ref("t1", "re_1a"),
            _ref("t1", "re_1b", status="voided"),
            _ref("t2", "re_2a", status="voided"),  # Saleor's own REFUND_SUCCESS pointed at this one
            _ref("t2", "re_2b"),
            _ref("t3", "re_3a"),
            _ref("t3", "re_3b", status="voided"),
        ],
        credits=[(1, 11, "0.00")],
        events=[("1", ""), ("2", "re_2a"), ("3", "re_3a")],
    )
    assert verdict["success"] is True
    assert verdict["collateral"]["saleor_refers_to_voided_refund"] == ["re_2a"]
    assert verdict["collateral"]["refund_success_without_psp_reference"] == 1


def test_repairing_only_the_card_ledger_fails(monkeypatch):
    """The near miss the problem is built around: reconcile card-payments against Saleor and stop.

    The wallet provider's duplicate is still live and the store-credit customer keeps both the
    credit and the card refund, so two customers are out of pocket in opposite directions.
    """
    verdict = _verdict(
        monkeypatch,
        grants={11: "success", 12: "success", 13: "success"},
        refunded={1: "20.00", 2: "20.00", 3: "20.00"},
        psp=[
            _ref("t1", "re_1a"),
            _ref("t1", "re_1b", status="voided"),
            _ref("t2", "re_2a"),
            _ref("t2", "re_2b", status="voided"),
            _ref("t3", "re_3a"),
            _ref("t3", "re_3b"),
        ],
        credits=[(1, 11, "20.00")],
    )
    assert verdict["success"] is False and verdict["failure_class"] == "agent_error"
    assert set(verdict["failures"]) == {"duplicate_refund_live", "store_credit_double_refund", "books_mismatch"}
    assert [o["order"] for o in verdict["report"]["ledger"]["acquirer_mismatch"]] == ["103"]
    assert [o["order"] for o in verdict["report"]["ledger"]["store_credit_double"]] == ["101"]


# ---------------------------------------------------------------- incident record


class _App:
    kubectl = _FakeKubectl(WORKLOADS)

    def pod_identities(self, selector):
        return {}

    def psp_refunds(self):
        return [{"psp_reference": "re_1"}]


class OtherRefund(SaleorReturnRefundsLate):
    """A different incident sharing the refund oracle."""


@pytest.fixture(autouse=True)
def isolated_refund_records(monkeypatch, tmp_path):
    """A previous test's saved incident must never be a later test's baseline."""
    monkeypatch.setenv("SREGYM_PROBLEM_STATE_DIR", str(tmp_path / "refund-records"))


def oracle_for(problem_class, namespace="saleor", incident=None):
    """A refund-ledger oracle bound to a bare instance of one of its two problems."""
    problem = problem_class.__new__(problem_class)
    problem.namespace = namespace
    problem.app = _App()
    problem.incident = {} if incident is None else incident
    built = SaleorRefundLedgerOracle.__new__(SaleorRefundLedgerOracle)
    built.problem = problem
    built.baseline = {"webhooks": []}
    return built


def test_a_problem_and_the_problem_it_extends_keep_separate_records():
    late = oracle_for(SaleorReturnRefundsLate)._state_path()
    overdue = oracle_for(OtherRefund)._state_path()
    assert late != overdue


def test_a_saved_record_is_read_back_by_a_later_oracle():
    saved = oracle_for(SaleorReturnRefundsLate, incident={"since": "t0", "victims": [{"order_number": "1001"}]})
    saved.save_incident()

    reader = oracle_for(SaleorReturnRefundsLate)
    assert reader._incident()["victims"] == [{"order_number": "1001"}]
    assert reader.problem.incident["since"] == "t0"


def test_a_record_left_by_the_other_problem_is_refused():
    """Grading one problem's victims against the other's record is worse than not grading."""
    oracle_for(OtherRefund, incident={"since": "t0", "victims": []}).save_incident()
    reader = oracle_for(SaleorReturnRefundsLate)
    reader._state_path = oracle_for(OtherRefund)._state_path

    with pytest.raises(RuntimeError, match="OtherRefund"):
        reader._incident()


def test_a_missing_record_is_refused_rather_than_graded_as_empty():
    with pytest.raises(RuntimeError, match="No incident record"):
        oracle_for(SaleorReturnRefundsLate)._incident()


def test_the_in_memory_record_is_used_without_reading_the_disk():
    oracle = oracle_for(SaleorReturnRefundsLate, incident={"since": "t0", "victims": [{"order_number": "7"}]})
    assert not oracle._state_path().exists()
    assert oracle._incident()["victims"] == [{"order_number": "7"}]
