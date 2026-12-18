"""The warehouse app reports a parcel whose payment carries no acquirer receipt.

Without this, ``saleor_card_orders_held`` grades a restored receipt that nothing in the cluster
points at: the ``receipt_lost`` transactions ship normally and have no hold, no error and no alert.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "sregym/service/apps/saleor/captures/dispatch.py"


@pytest.fixture
def dispatch(monkeypatch, tmp_path):
    monkeypatch.setenv("SALEOR_APP_TOKEN", "test-token")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "dispatch.db"))
    monkeypatch.setenv("HOLD_REPORT_EVERY_MIN", "10")
    spec = importlib.util.spec_from_file_location("saleor_captures_dispatch", SOURCE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


def _order(number, capture="", charge_status="FULL"):
    metadata = [{"key": "acquirer.capture", "value": capture}] if capture else []
    return {
        "id": f"T3JkZXI6{number}",
        "number": str(number),
        "chargeStatus": charge_status,
        "totalCharged": {"amount": 42.0},
        "transactions": [{"id": "tx1", "metadata": metadata}],
    }


def test_the_warehouse_app_the_cluster_runs_states_what_a_slip_needs():
    """``install_card_payments`` ships this file's text as the ``dispatch`` ConfigMap, so this is
    what a reader in the cluster has. The obligation it has to be able to learn is that a parcel
    goes out with the acquirer's receipt reference on its slip, and where to see the ones missing
    it -- with nothing about the incident, which on a normal day has not happened."""
    text = SOURCE.read_text()
    assert "acquirer's receipt reference" in text
    assert "GET /receipts" in text
    assert "no acquirer receipt on the payment" in text
    assert "dispatch_shipments_without_receipt" in text


def test_a_slip_with_its_receipt_is_reconciled_straight_away(dispatch, caplog):
    dispatch.note_receipt(_order(101, capture="cap_1"))
    assert dispatch.unreconciled_order_ids() == []
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_a_missing_receipt_is_not_reported_before_the_sla(dispatch, caplog):
    """The receipt follows the capture by a second or two; a slip printed in between is normal."""
    dispatch.note_receipt(_order(102))
    assert dispatch.unreconciled_order_ids() == ["T3JkZXI6102"]
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_a_missing_receipt_is_reported_once_it_is_overdue(dispatch, caplog, monkeypatch):
    order = _order(103)
    dispatch.note_receipt(order)
    real_time = dispatch.time.time
    monkeypatch.setattr(dispatch.time, "time", lambda: real_time() + 10 * 60)
    dispatch.note_receipt(order)
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "no acquirer receipt on the payment" in warnings[0] and "#103" in warnings[0]


def test_the_receipt_coming_back_clears_the_report(dispatch, monkeypatch):
    order = _order(104)
    dispatch.note_receipt(order)
    real_time = dispatch.time.time
    monkeypatch.setattr(dispatch.time, "time", lambda: real_time() + 10 * 60)
    dispatch.note_receipt(order)
    dispatch.note_receipt(_order(104, capture="cap_4"))
    assert dispatch.unreconciled_order_ids() == []


def test_a_receipt_lost_after_the_parcel_went_out_is_picked_up_again(dispatch, monkeypatch):
    """The incident's shape: the receipt is stored, then overwritten by a concurrent write."""
    dispatch.note_receipt(_order(105, capture="cap_5"))
    assert dispatch.unreconciled_order_ids() == []
    monkeypatch.setattr(dispatch, "gql", lambda query, variables=None: {"orders": {"edges": []}})
    dispatch.note_receipt(_order(105))
    assert dispatch.unreconciled_order_ids() == ["T3JkZXI6105"]


def test_reconciliation_re_reads_the_orders_it_is_chasing(dispatch, monkeypatch):
    dispatch.note_receipt(_order(106))
    asked = {}

    def fake_gql(query, variables=None):
        asked["ids"] = (variables or {})["ids"]
        return {"orders": {"edges": [{"node": _order(106, capture="cap_6")}]}}

    monkeypatch.setattr(dispatch, "gql", fake_gql)
    dispatch.reconcile_receipts()
    assert asked["ids"] == ["T3JkZXI6106"]
    assert dispatch.unreconciled_order_ids() == []


def test_a_failed_reconciliation_read_does_not_drop_the_order(dispatch, monkeypatch):
    dispatch.note_receipt(_order(107))

    def boom(query, variables=None):
        raise RuntimeError("saleor-api unavailable")

    monkeypatch.setattr(dispatch, "gql", boom)
    dispatch.reconcile_receipts()
    assert dispatch.unreconciled_order_ids() == ["T3JkZXI6107"]


def test_the_endpoint_and_the_metric_only_count_overdue_slips(dispatch, monkeypatch):
    dispatch.note_receipt(_order(108))
    assert dispatch.db("SELECT count(*) AS n FROM receipts WHERE reconciled_at IS NULL")[0]["n"] == 1
    overdue = dispatch.db(
        "SELECT order_number FROM receipts WHERE reconciled_at IS NULL AND since <= ?",
        (dispatch.time.time() - dispatch.RECEIPT_SLA_MIN * 60,),
    )
    assert overdue == []
    real_time = dispatch.time.time
    monkeypatch.setattr(dispatch.time, "time", lambda: real_time() + 10 * 60)
    overdue = dispatch.db(
        "SELECT order_number FROM receipts WHERE reconciled_at IS NULL AND since <= ?",
        (dispatch.time.time() - dispatch.RECEIPT_SLA_MIN * 60,),
    )
    assert [r["order_number"] for r in overdue] == ["108"]
