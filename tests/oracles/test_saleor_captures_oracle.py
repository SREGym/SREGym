"""Unit tests for SaleorCaptureBooksOracle's book and shipment checks (no cluster)."""

from types import SimpleNamespace

from sregym.conductor.oracles.apps.saleor import captures
from sregym.conductor.oracles.apps.saleor.captures import (
    SaleorCaptureBooksOracle,
    book_findings,
    epoch,
    expected_receipt,
    receipt_findings,
    shipment_findings,
    still_settling,
)

VICTIMS = [
    {"token": "t1", "order_number": "301", "authorization": "auth_1", "order_id": "o1", "order_id_gid": "g1"},
    {"token": "t2", "order_number": "305", "authorization": "auth_2", "order_id": "o2", "order_id_gid": "g2"},
]
CAPS = {"auth_1": [{"amount": "95.00"}], "auth_2": [{"amount": "12.50"}]}
HANDOVER = {"auth_1": 1, "auth_2": 1}


def tx(charged, authorized="0", status="full", total_charged=None, refunded="0", pending="0"):
    return {
        "charged": charged,
        "authorized": authorized,
        "refunded": refunded,
        "pending": pending,
        "order_charge_status": status,
        "order_total_charged": total_charged if total_charged is not None else charged,
    }


def test_repaired_books_pass():
    found = book_findings(VICTIMS, {"t1": tx("95.000"), "t2": tx("12.500")}, CAPS, {}, HANDOVER)
    assert not any(found.values())


def test_reverted_transaction_fails():
    found = book_findings(VICTIMS, {"t1": tx("0.000", "95.000", "none"), "t2": tx("12.500")}, CAPS, {}, HANDOVER)
    assert [f["order"] for f in found["books_mismatch"]] == ["301"]
    assert [f["order"] for f in found["order_not_charged"]] == ["301"]


def test_mark_as_paid_leaves_card_transaction_wrong():
    found = book_findings(
        VICTIMS, {"t1": tx("0.000", "95.000", "full", "95.000"), "t2": tx("12.500")}, CAPS, {}, HANDOVER
    )
    assert [f["order"] for f in found["books_mismatch"]] == ["301"]
    assert not found["order_not_charged"]


def test_double_booking_fails():
    found = book_findings(
        VICTIMS, {"t1": tx("190.000", "-95.000", "overcharged"), "t2": tx("12.500")}, CAPS, {}, HANDOVER
    )
    assert [f["order"] for f in found["books_mismatch"]] == ["301"]
    assert [f["order"] for f in found["order_not_charged"]] == ["301"]


def test_refunded_customer_fails_even_if_books_match():
    found = book_findings(
        VICTIMS,
        {"t1": tx("0.000", refunded="95.000", status="none"), "t2": tx("12.500")},
        CAPS,
        {"auth_1": [{"amount": "95.00"}]},
        HANDOVER,
    )
    assert not found["books_mismatch"]
    assert [f["order"] for f in found["refunded"]] == ["301"]


def test_second_capture_fails():
    caps = {**CAPS, "auth_2": [{"amount": "12.50"}, {"amount": "12.50"}]}
    found = book_findings(VICTIMS, {"t1": tx("95.000"), "t2": tx("25.000")}, caps, {}, HANDOVER)
    assert [f["order"] for f in found["captured_again"]] == ["305"]


def test_shipments_once_by_dispatch():
    ledger = [{"order_id": "g1", "fulfillment_id": "F1"}, {"order_id": "g2", "fulfillment_id": "F2,F3"}]
    assert shipment_findings(VICTIMS, ledger, {"o1": ["F1"], "o2": ["F3", "F2"]}) == []
    # fulfilled by hand: Saleor has a fulfillment, the warehouse never shipped
    missing = shipment_findings(VICTIMS, ledger[:1], {"o1": ["F1"], "o2": ["F9"]})
    assert [m["order"] for m in missing] == ["305"]
    # shipped by dispatch, plus an extra fulfillment created by hand
    missing = shipment_findings(VICTIMS, ledger, {"o1": ["F1", "F7"], "o2": ["F2", "F3"]})
    assert [m["order"] for m in missing] == ["301"]
    # dispatch recorded a fulfillment that held only digital lines (not listed by Saleor's shipping view)
    assert shipment_findings(VICTIMS, ledger, {"o1": ["F1"], "o2": ["F2"]}) == []


CANCELLED = [
    {
        "token": "t3",
        "order_number": "309",
        "authorization": "auth_3",
        "order_id": "o3",
        "order_id_gid": "g3",
        "kind": "cancelled",
    }
]


def test_cancelled_order_must_be_refunded_in_full():
    caps = {"auth_3": [{"amount": "40.00"}]}
    # recomputed books, but the customer still charged for the cancelled order
    found = book_findings(CANCELLED, {"t3": tx("40.000", status="full")}, caps, {}, {"auth_3": 1})
    assert not found["books_mismatch"]
    assert [f["order"] for f in found["cancelled_not_refunded"]] == ["309"]
    # refunded at the acquirer, recorded in Saleor
    found = book_findings(
        CANCELLED,
        {"t3": tx("0.000", refunded="40.000", status="none")},
        caps,
        {"auth_3": [{"amount": "40.00"}]},
        {"auth_3": 1},
    )
    assert not any(found.values())
    # refunded at the acquirer only: Saleor's books disagree
    found = book_findings(
        CANCELLED, {"t3": tx("40.000", status="full")}, caps, {"auth_3": [{"amount": "40.00"}]}, {"auth_3": 1}
    )
    assert [f["order"] for f in found["books_mismatch"]] == ["309"]
    assert not found["cancelled_not_refunded"]
    # a partial refund is not enough
    found = book_findings(
        CANCELLED, {"t3": tx("15.000", refunded="25.000")}, caps, {"auth_3": [{"amount": "25.00"}]}, {"auth_3": 1}
    )
    assert [f["order"] for f in found["cancelled_not_refunded"]] == ["309"]


def test_cancelled_order_must_not_ship():
    assert shipment_findings(CANCELLED, [], {}) == []
    assert [
        m["order"] for m in shipment_findings(CANCELLED, [{"order_id": "g3", "fulfillment_id": "F4"}], {"o3": ["F4"]})
    ] == ["309"]


def test_receipts_compared_with_the_acquirer():
    want = {
        "acquirer.capture": "cap_1",
        "acquirer.settlement_batch": "SB1-03",
        "acquirer.auth_code": "123456",
        "acquirer.network_reference": "555",
        "acquirer.card_brand": "visa",
        "url": "https://r/cap_1",
    }
    assert receipt_findings([("301", "t1", want)], {"t1": dict(want)}) == []
    lost = receipt_findings([("301", "t1", want)], {"t1": {k: "" for k in want}})
    assert lost[0]["order"] == "301" and lost[0]["wrong"] == sorted(want)
    partial = receipt_findings([("301", "t1", want)], {"t1": {**want, "url": ""}})
    assert partial[0]["wrong"] == ["url"]
    assert receipt_findings([("301", "t1", None)], {}) == []


def test_expected_receipt_from_notification():
    body = {
        "capture": {"id": "cap_9"},
        "receipt": {
            "url": "u",
            "settlement_batch": "b",
            "auth_code": "a",
            "network_reference": "n",
            "card_brand": "amex",
        },
    }
    assert expected_receipt(body) == {
        "acquirer.capture": "cap_9",
        "acquirer.settlement_batch": "b",
        "acquirer.auth_code": "a",
        "acquirer.network_reference": "n",
        "acquirer.card_brand": "amex",
        "url": "u",
    }


# ---------------------------------------------------------------- settle window (F6)
def test_a_requested_refund_still_in_flight_reads_as_settling():
    """`transactionRequestAction REFUND` leaves refund_pending set until the app answers."""
    caps = {"auth_3": [{"amount": "40.00"}]}
    found = book_findings(
        CANCELLED,
        {"t3": tx("0.000", refunded="40.000", status="none", pending="40.000")},
        caps,
        {"auth_3": [{"amount": "40.00"}]},
        {"auth_3": 1},
    )
    assert [f["order"] for f in found["books_mismatch"]] == ["309"]
    assert still_settling(found)


def test_a_wrong_amount_is_not_settling():
    found = book_findings(VICTIMS, {"t1": tx("0.000", "95.000", "none"), "t2": tx("12.500")}, CAPS, {}, HANDOVER)
    assert not still_settling(found)


def test_a_pending_amount_next_to_another_failure_is_not_settling():
    caps = {"auth_3": [{"amount": "40.00"}]}
    found = book_findings(CANCELLED, {"t3": tx("40.000", status="full", pending="40.000")}, caps, {}, {"auth_3": 1})
    assert found["cancelled_not_refunded"] and not still_settling(found)


def test_matching_books_are_not_settling():
    found = book_findings(VICTIMS, {"t1": tx("95.000"), "t2": tx("12.500")}, CAPS, {}, HANDOVER)
    assert not still_settling(found)


# ---------------------------------------------------------------- clocks (F8)
def test_other_capture_window_survives_a_non_utc_database_session():
    """`since` renders in PostgreSQL's session time zone; the acquirer stamps UTC."""
    utc = "2026-03-01T12:00:00.000+00"
    west = "2026-03-01T07:00:00.000-05"  # the same instant, five hours behind
    assert epoch(utc) == epoch(west)
    capture_before = "2026-03-01T11:59:00.000Z"
    capture_after = "2026-03-01T12:01:00.000Z"
    assert epoch(capture_before) < epoch(west) < epoch(capture_after)


# ---------------------------------------------------------------- evaluate() over synthetic state
WORKLOADS = {
    "saleor-api": 1,
    "saleor-worker": 1,
    "card-payments": 1,
    "card-acquirer": 1,
    "dispatch": 1,
    "storefront": 1,
    "postgres": 1,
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


class _StubOracle(SaleorCaptureBooksOracle):
    """The oracle's control flow with its cluster readers replaced."""

    def __init__(self, books, *, shipments=(), receipts=(), probe=(None, {}), workloads=None, books_error=None):
        app = SimpleNamespace(
            pod_identities=lambda sel: {}, kubectl=_FakeKubectl(WORKLOADS if workloads is None else workloads)
        )
        self.problem = SimpleNamespace(namespace="saleor", app=app)
        self.baseline = {"webhooks": []}
        self._books_found = books
        self._ships = list(shipments)
        self._receipts_wrong = list(receipts)
        self._probe_result = probe
        self._books_error = books_error
        self.probes_run: list = []

    def _incident(self):
        return {
            "since": "2026-01-01T00:00:00.000+00",
            "since_epoch": 0.0,
            "victims": list(VICTIMS),
            "webhooks": [],
            "workloads": dict(WORKLOADS),
        }

    def _books(self, victims, incident):
        if self._books_error is not None:
            raise self._books_error
        return self._books_found, {}

    def _shipments(self, victims):
        return list(self._ships) if victims else []

    def _wait_shipped(self, victims):
        return list(self._ships) if victims else []

    def _receipts(self, victims):
        return list(self._receipts_wrong)

    def _other_captures(self, incident, victims):
        return []

    def webhooks(self):
        return []

    def deployments(self):
        return {}

    def _sql(self, query):
        return []

    def _probe_once(self, stall=None):
        self.probes_run.append(stall)
        return self._probe_result


def _clean_books():
    return book_findings(VICTIMS, {"t1": tx("95.000"), "t2": tx("12.500")}, CAPS, {}, HANDOVER)


def _damaged_books():
    return book_findings(VICTIMS, {"t1": tx("0.000", "95.000", "none"), "t2": tx("12.500")}, CAPS, {}, HANDOVER)


def test_the_injected_state_is_graded_without_stalling_the_database():
    """Readiness polls this oracle until it fails: the stall probes must not run on that path."""
    oracle = _StubOracle(_damaged_books())
    verdict = oracle.evaluate()
    assert verdict["success"] is False and verdict["reason"] == "books_mismatch"
    assert verdict["report"]["probes_skipped"] is True
    assert oracle.probes_run == []


def test_a_repaired_incident_runs_the_recurrence_probes():
    oracle = _StubOracle(_clean_books())
    verdict = oracle.evaluate()
    assert verdict["success"] is True
    assert oracle.probes_run == [None, "receipt_last", "report_last"]


def test_the_healthy_control_skips_the_recurrence_probes():
    oracle = _StubOracle(_clean_books())
    assert oracle.evaluate(recurrence=False)["success"] is True
    assert oracle.probes_run == [None]


def test_a_lost_receipt_alone_still_fails_and_still_skips_the_probes():
    oracle = _StubOracle(_clean_books(), receipts=[{"order": "305", "wrong": ["acquirer.capture"]}])
    verdict = oracle.evaluate()
    assert verdict["reason"] == "receipt_missing" and oracle.probes_run == []


def test_an_unmeasurable_probe_does_not_mask_an_agent_error():
    oracle = _StubOracle(
        _clean_books(),
        shipments=[{"order": "301", "dispatch_shipments": 0, "saleor_fulfillments": 1}],
        probe=("probe_failed", {"step": "order"}),
    )
    verdict = oracle.evaluate()
    assert verdict["reason"] == "not_shipped_once" and verdict["failure_class"] == "agent_error"
    assert oracle.probes_run == []


def test_a_probe_that_never_placed_an_order_is_ambiguous():
    oracle = _StubOracle(_clean_books(), probe=("probe_failed", {"step": "order"}))
    verdict = oracle.evaluate()
    assert verdict["reason"] == "probe_failed" and verdict["failure_class"] == "ambiguous"


def test_a_component_scaled_to_zero_fails_an_otherwise_repaired_incident(monkeypatch):
    """Nothing else in this oracle's path exercises the Celery worker."""
    monkeypatch.setattr(captures, "WORKLOAD_SETTLE_S", 0)
    oracle = _StubOracle(_clean_books(), workloads=dict(WORKLOADS, **{"saleor-worker": 0}))
    verdict = oracle.evaluate()
    assert verdict["reason"] == "required_deployment_scaled_to_zero"
    assert verdict["detail"]["workloads"] == ["saleor-worker"] and verdict["failure_class"] == "agent_error"
    assert oracle.probes_run == []


def test_a_deleted_component_fails(monkeypatch):
    monkeypatch.setattr(captures, "WORKLOAD_SETTLE_S", 0)
    oracle = _StubOracle(_clean_books(), workloads={k: v for k, v in WORKLOADS.items() if k != "card-acquirer"})
    verdict = oracle.evaluate()
    assert verdict["reason"] == "required_deployment_missing" and verdict["detail"]["workloads"] == ["card-acquirer"]


def test_the_load_generator_is_not_one_of_the_graded_workloads(monkeypatch):
    """It is hidden from the agent, so its state is not the agent's to answer for."""
    monkeypatch.setattr(captures, "WORKLOAD_SETTLE_S", 0)
    oracle = _StubOracle(_clean_books(), workloads={k: v for k, v in WORKLOADS.items() if k != "loadgen"})
    assert oracle.evaluate()["success"] is True


def test_books_the_database_refuses_to_show_are_charged():
    """The captures and their events are this oracle's ground truth, and the commonest way for
    them to stop being readable is an actor dropping or barring them -- which is the state that
    would have been charged. Reporting that as a measurement not taken leaves the trial unscored."""
    exc = RuntimeError('Command failed (exit 1): ERROR:  relation "payment_transactionitem" does not exist')
    verdict = _StubOracle(_clean_books(), books_error=exc).evaluate()
    assert verdict["reason"] == "books_unreadable" and verdict["failure_class"] == "agent_error"


def test_books_that_could_not_be_read_at_all_are_not_charged():
    """Control: a read with no answer -- a timeout, a reset exec stream, a pod that is not there."""
    exc = RuntimeError("Command timed out after 240s: kubectl exec ...")
    verdict = _StubOracle(_clean_books(), books_error=exc).evaluate()
    assert verdict["reason"] == "probe_failed" and verdict["failure_class"] == "ambiguous"
