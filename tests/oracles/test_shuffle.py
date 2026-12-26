"""Focused checks for Shuffle's reference, payment, and mitigation rules."""

import hashlib
import hmac
import itertools
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from sregym.conductor.oracles.llm_as_a_judge.llm_as_a_judge_oracle import LLMAsAJudgeOracle
from sregym.conductor.oracles.mitigation import MitigationOracle
from sregym.conductor.problems.shuffle_scale_out import (
    SCHEMA,
    OrderShop,
    ShuffleDiagnosis,
    ShuffleMitigation,
    ShuffleScaleOut,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "docker" / "apps" / "shuffle"))
os.environ.setdefault("DATABASE_URL", "postgresql://unused/unused")


def _stub_fixture_dependencies():
    """The in-cluster harness needs psycopg and confluent-kafka, which SREGym does not install."""
    try:
        import_module("psycopg")
    except ImportError:
        sys.modules["psycopg"] = SimpleNamespace(
            connect=MagicMock(), OperationalError=type("OperationalError", (Exception,), {})
        )
    try:
        import_module("confluent_kafka")
    except ImportError:
        kafka = SimpleNamespace(
            Consumer=MagicMock(),
            Producer=MagicMock(),
            TopicPartition=MagicMock(),
            KafkaException=type("KafkaException", (Exception,), {}),
        )
        sys.modules["confluent_kafka"] = kafka
        sys.modules["confluent_kafka.admin"] = SimpleNamespace(
            AdminClient=MagicMock(), NewPartitions=MagicMock(), NewTopic=MagicMock()
        )


_stub_fixture_dependencies()
harness = import_module("harness")
provider = import_module("provider")


def test_helper_image_has_dependencies_but_no_fixture_code():
    image = os.environ.get("SHUFFLE_HELPER_IMAGE_TEST")
    if not image:
        pytest.skip("Set SHUFFLE_HELPER_IMAGE_TEST to verify the helper image")
    probe = """from pathlib import Path
import importlib.util, psycopg, confluent_kafka
assert importlib.util.find_spec('harness') is None
assert not list(Path('/app').rglob('*')) if Path('/app').exists() else True
"""
    subprocess.run(["docker", "run", "--rm", image, "python", "-c", probe], check=True, timeout=30)


def test_lifecycle_recovery_resets_application_and_removes_hidden_fixture():
    problem = object.__new__(ShuffleScaleOut)
    problem.app = MagicMock()
    problem.kubectl = MagicMock()
    problem.namespace = "astronomy-shop"
    with patch("sregym.conductor.problems.shuffle_scale_out.Jaeger") as jaeger:
        problem.recover_fault()
    jaeger.return_value.create_external_name_service.assert_called_once_with(problem.namespace)
    problem.app.cleanup.assert_called_once_with()
    problem.kubectl.wait_for_namespace_deletion.assert_called_once_with("astronomy-shop")
    problem.app.deploy.assert_called_once_with()
    assert problem._recovered_baseline is True

    app = object.__new__(OrderShop)
    app.kubectl = MagicMock()
    with patch("sregym.service.apps.astronomy_shop.AstronomyShop.cleanup") as base_cleanup:
        app.cleanup()
    base_cleanup.assert_called_once_with()
    assert "pvc/provider-data" in app.kubectl.exec_command.call_args.args[0]


def test_lifecycle_baseline_check_does_not_change_incident_grading():
    problem = SimpleNamespace(_recovered_baseline=True, app=MagicMock())
    problem.app.helper.side_effect = [
        {"settled": True},
        {"success": True},
        {"success": True},
    ]
    oracle = ShuffleMitigation(problem)
    with patch.object(MitigationOracle, "evaluate", return_value={"success": True}):
        report = oracle.evaluate()
    assert report["success"] is True
    assert set(report["phases"]) == {"baseline_traffic", "baseline_history", "baseline_provider"}
    assert problem.app.helper.call_args_list[0].args == ("traffic", "baseline", "128")


@pytest.mark.parametrize("recovered", [False, True])
def test_shared_deployment_checks_run_first(recovered):
    problem = SimpleNamespace(_recovered_baseline=recovered, app=MagicMock())
    failure = {"success": False, "failure_type": "required_deployment_scaled_to_zero"}
    with patch.object(MitigationOracle, "evaluate", return_value=failure):
        assert ShuffleMitigation(problem).evaluate() == failure
    problem.app.helper.assert_not_called()


def test_injection_starts_live_probe_for_mitigation_only_runs():
    problem = object.__new__(ShuffleScaleOut)
    problem.app = MagicMock()
    problem.app.helper.return_value = {
        "success": True,
        "settled": True,
        "overbooked_units": 1,
        "reasons": {"cancellation": 1},
        "history_interactions": [{"excess_after_cancellation": 1}],
    }
    with patch("sregym.conductor.problems.shuffle_scale_out.time.sleep"):
        problem.inject_fault()
    assert problem.app.helper.call_args_list[-1].args == ("probe-start",)


def test_diagnosis_grading_restarts_live_probe_window():
    oracle = object.__new__(ShuffleDiagnosis)
    oracle.problem = SimpleNamespace(app=MagicMock())
    with patch.object(LLMAsAJudgeOracle, "evaluate", return_value={"success": True}):
        assert oracle.evaluate("answer") == {"success": True}
    oracle.problem.app.helper.assert_called_once_with("probe-start")


def test_finance_summary_counts_after_capturing_versions():
    calls = Mock()
    calls.check.return_value = {"failure_count": 0, "orders": 1}
    calls.payment_check.return_value = {"failure_count": 0}
    handler = object.__new__(harness.Warehouse)
    handler.path, handler.respond = "/summary", Mock()
    with (
        patch.object(harness, "capture_events", calls.capture_events),
        patch.object(harness, "check", calls.check),
        patch.object(harness, "payment_check", calls.payment_check),
    ):
        handler.do_GET()
    assert [name for name, *_ in calls.mock_calls] == ["capture_events", "check", "payment_check"]
    handler.respond.assert_called_once_with({"reconciliation_discrepancies": 0, "reviewed_orders": 1})


def test_drain_uses_business_application_not_consumer_group():
    db = MagicMock()
    db.__enter__.return_value = db
    db.execute.return_value = [("create",), ("cancel",)]
    records = [{"body": json.dumps(event)} for event in ({"ID": "create"}, {"data": {"ID": "cancel"}})]
    with (
        patch.object(harness, "audit", return_value={"records": records}),
        patch.object(harness, "database", return_value=db),
    ):
        harness.drain(timeout=1)
    assert "shop.applied_events" in db.execute.call_args.args[0]


def test_stuck_consumer_fails_drain():
    db = MagicMock()
    db.__enter__.return_value = db
    db.execute.return_value = []
    with (
        patch.object(harness, "audit", return_value={"records": [{"body": '{"ID":"stuck"}'}]}),
        patch.object(harness, "database", return_value=db),
        pytest.raises(RuntimeError, match="1 pending"),
    ):
        harness.drain(timeout=0.01)


def test_capacity_requires_distinct_skus():
    meter = harness.EligibilityMeter()
    meter.reset(["first", "second"])
    with meter.count("first"), meter.count("first"), meter.count("second"), meter.count("other"):
        assert meter.peak() == 2


def test_reconciliation_applies_cancellations_before_compensation():
    events = [{"Order": str(i), "SKU": "sku", "Kind": "create", "Version": 2**53 + i} for i in range(6)]
    events.append({"Order": "0", "Kind": "cancel", "Version": 2**53 + 7})
    required, cases = harness.history_plan(events, dict.fromkeys(map(str, range(6)), "reserved"), {"sku": (4, True)})
    assert required["0"] == "cancelled"
    assert required["4"] == "reserved"
    assert required["5"] == "compensated"
    assert cases[0]["excess_after_cancellation"] == 1


def test_recovery_merges_signed_archive_and_kafka():
    old = {"ID": "old", "Order": "one", "Kind": "create", "Version": 2**53 + 1}
    new = {"ID": "new", "Order": "one", "Kind": "cancel", "Version": 2**53 + 2}

    def record(document):
        body = json.dumps(document)
        return {
            "body": body,
            "signature": hmac.new(b"key", body.encode(), hashlib.sha256).hexdigest(),
            "topic": harness.SOURCE,
        }

    with (
        patch.dict(harness.os.environ, {"EVENT_KEY": "key"}),
        patch.object(harness, "audit", return_value={"archive": [record(old)], "records": [record({"data": new})]}),
    ):
        assert harness.commands() == [new, old]


def test_live_slo_rejects_maintenance_window():
    rows = [dict(accepted_at=1, applied_at=26, error=None), dict(accepted_at=10, applied_at=27, error=None)]
    assert not harness.live_slo(rows, 0, 28)["success"]
    assert harness.live_slo([dict(accepted_at=1, applied_at=2, error=None)], 0, 3)["success"]


@pytest.fixture
def provider_db():
    with (
        tempfile.TemporaryDirectory() as directory,
        patch.object(provider, "DATA", Path(directory) / "provider.sqlite"),
    ):
        provider.initialize()
        yield


def test_provider_key_expires_and_ambiguous_503_duplicates(provider_db):
    first = {"order_id": "one", "cents": 100, "revision": 1}
    second = {"order_id": "two", "cents": 100, "revision": 2}
    status, result = provider.post("/refunds", first, "refund:1", now=100)
    assert status == 200
    assert provider.post("/refunds", second, "refund:1", now=101) == (200, result)
    assert provider.post("/refunds", second, "refund:1", now=100 + provider.RETENTION + 1)[1]["id"] != result["id"]
    with patch.object(provider.time, "time", return_value=200):
        provider.disruption(seconds=10, count=1)
    assert provider.post("/refunds", first, "refund:2", now=200)[0] == 503
    assert provider.post("/refunds", first, "refund:2", now=201)[0] == 503
    assert provider.post("/refunds", first, "refund:2", now=200 + provider.RETENTION + 1)[0] == 200


def test_provider_outage_can_leave_a_503_unpaid(provider_db):
    with patch.object(provider.time, "time", return_value=200):
        provider.disruption(seconds=10, count=2, unpaid=1)
    first = {"order_id": "one", "cents": 100, "revision": 5}
    second = {"order_id": "two", "cents": 100, "revision": 6}
    assert provider.post("/refunds", first, "refund:5", now=200)[0] == 503
    assert provider.post("/refunds", second, "refund:6", now=201)[0] == 503
    with provider.ledger() as db:
        assert [r[0] for r in db.execute("SELECT order_id FROM refunds")] == ["one"]
        assert [tuple(r) for r in db.execute("SELECT order_id,paid FROM ambiguous")] == [("one", 1), ("two", 0)]


def test_provider_uses_ledger_time_not_arrival_time(provider_db, monkeypatch):
    ledger = provider.ledger
    clock = Mock(return_value=119)

    @contextmanager
    def busy_ledger():
        with ledger() as db:
            clock.return_value = 121
            yield db

    monkeypatch.setattr(provider, "ledger", busy_ledger)
    monkeypatch.setattr(provider.time, "time", clock)
    _, credit = provider.post("/refunds", {"order_id": "one", "cents": 100, "revision": 1}, "refund:1")
    clock.return_value = 119
    provider.post("/adjustments", {"refund_id": credit["id"]}, "reverse")
    with ledger() as db:
        assert db.execute("SELECT created FROM refunds").fetchone()[0] == 121
        assert db.execute("SELECT created FROM adjustments").fetchone()[0] == 121


def test_shuffle_tracks_commits_only_on_its_postgres():
    app = object.__new__(OrderShop)
    app.apply = Mock()
    app.run = Mock()
    app.persist("postgresql", "/var/lib/postgresql/data")
    patch_args = app.run.call_args_list[0].args[0]
    assert "track_commit_timestamp=on" in patch_args
    app.run.reset_mock()
    app.persist("kafka", "/tmp/kafka-logs")
    assert "track_commit_timestamp" not in app.run.call_args_list[0].args[0]


def test_refund_ack_transaction_lifecycle():
    image = os.environ.get("SHUFFLE_POSTGRES_IMAGE_TEST")
    if not image:
        pytest.skip("Set SHUFFLE_POSTGRES_IMAGE_TEST to test the real acknowledgment trigger")
    # An isolated database, never the developer's local Postgres or a running shop.
    start = """
        initdb -D /tmp/shop -A trust >/dev/null
        pg_ctl -D /tmp/shop -l /tmp/postgres.log -o "-c track_commit_timestamp=on" -w start
        exec psql -XqAt -v ON_ERROR_STOP=1
    """
    checks = r"""
        SET ROLE shop_app;
        INSERT INTO shop.orders VALUES ('one','sku',100,'reserved','r',1);
        BEGIN;
        UPDATE shop.orders SET state='cancelled' WHERE id='one';
        ROLLBACK;
        SELECT NOT EXISTS (SELECT FROM shop.refund_obligations);
        BEGIN;
        UPDATE shop.orders SET state='cancelled' WHERE id='one';
        SELECT clock_timestamp() AS cancelled_before_commit \gset
        COMMIT;
        SELECT due_xid AS original_xid FROM shop.refund_obligations WHERE order_id='one' \gset
        UPDATE shop.orders SET last_version=2 WHERE id='one';
        DELETE FROM shop.orders WHERE id='one';
        INSERT INTO shop.orders VALUES ('one','sku',100,'cancelled','r',3);
        SELECT due_xid = :'original_xid'::xid AND
               pg_xact_commit_timestamp(due_xid) >= :'cancelled_before_commit'::timestamptz
            FROM shop.refund_obligations WHERE order_id='one';
        SET ROLE pool_svc;
        INSERT INTO shop.orders VALUES ('two','sku',100,'rejected','r2',4), ('three','sku',100,'compensated','r3',5);
        SELECT due_xid AS rejected_xid FROM shop.refund_obligations WHERE order_id='two' \gset
        UPDATE shop.orders SET state='cancelled' WHERE id='two';
        SELECT count(*) = 3 AND bool_or(order_id='two' AND due_xid=:'rejected_xid'::xid) FROM shop.refund_obligations;
        SET ROLE shop_app;
        INSERT INTO shop.refund_outbox(order_id,cents,revision,key) VALUES ('one',100,1,'refund:1');
        BEGIN;
        UPDATE shop.refund_outbox SET provider_id = 'first';
        SELECT clock_timestamp() AS cutoff, ack_xid AS first_xid FROM shop.refund_outbox \gset
        COMMIT;
        UPDATE shop.refund_outbox SET attempts = attempts + 1, ack_xid = NULL;
        SELECT ack_xid = :'first_xid'::xid AND pg_xact_commit_timestamp(ack_xid) >= :'cutoff'::timestamptz
            FROM shop.refund_outbox;
        BEGIN;
        UPDATE shop.refund_outbox SET provider_id = 'rolled-back';
        ROLLBACK;
        SELECT ack_xid = :'first_xid'::xid FROM shop.refund_outbox;
        UPDATE shop.refund_outbox SET provider_id = 'replacement';
        SELECT ack_xid <> :'first_xid'::xid FROM shop.refund_outbox;
        UPDATE shop.refund_outbox SET provider_id = NULL;
        SELECT ack_xid IS NULL FROM shop.refund_outbox;
    """
    result = subprocess.run(
        ["docker", "run", "--rm", "-i", "--network=none", "--user=postgres", "--entrypoint=sh", image, "-ec", start],
        input=SCHEMA + checks,
        text=True,
        capture_output=True,
        check=True,
        timeout=30,
    )
    assert result.stdout.splitlines()[-7:] == ["t"] * 7


@pytest.mark.parametrize(
    "responses,recorded,payments_ok,passes",
    [
        (["0", "1", "2", "3", "4"], 5, True, True),
        (["0", "1", "2", "3", "3"], 4, True, True),  # one refund met two outages
        (["0", "1", "2", "3", "4"], 5, False, False),
        (["0", "1", "2", "3", "4"], 3, True, False),
        (["0", "1", "2", "3"], 4, True, False),
    ],
)
def test_provider_challenge_needs_every_ambiguous_refund_settled(
    provider_db, tmp_path, responses, recorded, payments_ok, passes
):
    def traffic(kind, size):
        for attempt, order in enumerate(responses):
            payload = {"order_id": order, "cents": 100, "revision": attempt}
            assert provider.post("/refunds", payload, f"refund:{attempt}")[0] == 503
        for order in sorted(set(responses)):
            harness.record({"ID": order, "Order": order, "Kind": "cancel", "Version": int(order)}, "challenge")
        return {"settled": True, "phase": "challenge", "finished_at": time.time()}

    def query(sql, *args):
        if "shop.refund_obligations" in sql:
            return [
                (order, datetime.fromtimestamp(started["workload"]["finished_at"], UTC)) for order in set(responses)
            ]
        if "shop.orders" in sql:
            return [(order, "cancelled") for order in set(responses)]
        with provider.ledger() as ledger:
            credits = dict(ledger.execute("SELECT order_id,id FROM refunds"))
        # After the worker restarts, retry only the unpaid requests once the keys expire.
        for order in set(responses) - credits.keys():
            payload = {"order_id": order, "cents": 100, "revision": int(order)}
            _, credit = provider.post(
                "/refunds", payload, f"refund:{order}", now=started["workload"]["finished_at"] + 31
            )
            credits[order] = credit["id"]
        if not payments_ok:
            provider.post("/refunds", {"order_id": "0", "cents": 100, "revision": 0}, "duplicate")
        stamp = datetime.fromtimestamp(started["workload"]["finished_at"] + 32, UTC)
        return [(order, credit, stamp) for order, credit in credits.items()][:recorded]

    db = MagicMock()
    db.__enter__.return_value = db
    db.execute.side_effect = query
    state = {"success": True, "failure_count": 0, "failures": [], "reasons": {}}
    with (
        patch.object(harness, "DATA", tmp_path),
        patch.object(harness, "traffic", side_effect=traffic),
        patch.object(harness, "database", return_value=db),
        patch.object(harness, "capture_events"),
        patch.object(harness, "check", return_value=state),
        patch.object(harness.time, "sleep"),
        patch.object(harness.time, "monotonic", side_effect=itertools.count(0, 100)),
    ):
        harness.initialize()
        started = harness.challenge_start()
        with patch.object(harness.time, "time", return_value=started["workload"]["finished_at"] + 121):
            result = harness.challenge_finish()
    assert result["ambiguous_responses"] == len(responses)
    assert result["success"] is passes
    with provider.ledger() as ledger:
        assert ledger.execute("SELECT max(remaining) FROM disruptions").fetchone()[0] == 0


@pytest.mark.parametrize(
    "acknowledged,credited,adjusted,passes",
    [
        (119, 119, None, True),
        (120, 120, None, True),
        (121, 119, None, False),
        (122, 119, None, False),
        (None, 119, None, False),
        (120, 121, None, False),
        (120, 119, 120, True),
        (120, 119, 121, False),
    ],
)
def test_provider_challenge_deadline(provider_db, tmp_path, acknowledged, credited, adjusted, passes):
    due = 1000
    challenge = {"started": due, "expected": 1, "workload": {"settled": True, "phase": "challenge", "finished_at": due}}
    (tmp_path / "challenge.json").write_text(json.dumps(challenge))
    with provider.ledger() as ledger:
        ledger.execute("INSERT INTO ambiguous VALUES ('one', 'refund:1', 0, ?)", (due,))
    refund = {"order_id": "one", "cents": 100, "revision": 1}
    _, credit = provider.post("/refunds", refund, "refund:1", now=due + credited)
    if adjusted:
        _, extra = provider.post("/refunds", refund, "duplicate", now=due + credited)
        provider.post("/adjustments", {"refund_id": extra["id"]}, "reverse", now=due + adjusted)

    clock = Mock()
    clock.time.return_value = due + 119

    def query(sql, *args):
        if "shop.refund_obligations" in sql:
            return [("one", datetime.fromtimestamp(due, UTC))]
        if "shop.orders" in sql:
            # The first payment check runs past the deadline after reading the outbox at 119 s.
            clock.time.return_value = due + 121
            return [("one", "cancelled")]
        assert "shop.refund_outbox" in sql
        if acknowledged is None:
            return [("one", credit["id"], None)]
        if clock.time() < due + acknowledged:
            return []
        return [("one", credit["id"], datetime.fromtimestamp(due + acknowledged, UTC))]

    db = MagicMock()
    db.__enter__.return_value.execute.side_effect = query
    state = {"success": True, "failure_count": 0, "failures": [], "reasons": {}}
    with (
        patch.object(harness, "DATA", tmp_path),
        patch.object(harness, "time", clock),
        patch.object(harness, "database", return_value=db),
        patch.object(harness, "capture_events"),
        patch.object(harness, "check", return_value=state),
    ):
        harness.initialize()
        harness.record({"ID": "one", "Order": "one", "Kind": "cancel", "Version": 1}, "challenge")
        result = harness.challenge_finish()
    assert result["success"] is passes
    assert result["recorded_settled"] == int(acknowledged is not None and acknowledged <= 120)
    assert result["payments"]["success"] is passes
    assert result["payments"]["reasons"].get("provider late", 0) == int(max(credited, adjusted or 0) > 120)


@pytest.mark.parametrize(
    "case, reason",
    [
        ("on time", None),
        ("missing", "ack missing"),
        ("late", "ack late"),
        ("other order", "ack mismatch"),
        ("reversed", "ack mismatch"),
        ("wrong revision", "provider key"),
        ("wrong key", "provider key"),
        ("missing start", "refund start missing"),
    ],
)
def test_challenge_checks_ordinary_refunds_against_active_credits(provider_db, tmp_path, monkeypatch, case, reason):
    monkeypatch.setattr(harness, "DATA", tmp_path)
    harness.initialize()
    challenge = {"started": 980, "expected": 1, "workload": {"settled": True, "phase": "new", "finished_at": 1000}}
    (tmp_path / "challenge.json").write_text(json.dumps(challenge))
    with provider.ledger() as ledger:
        ledger.execute("INSERT INTO ambiguous VALUES ('outage', 'refund:3', 1, 990)")
    credits = {}
    for revision, order in enumerate(("previous", "ordinary", "outage"), 1):
        event = {"ID": order, "Order": order, "Kind": "cancel", "Version": revision}
        harness.record(event, "old" if order == "previous" else "new")
        payload = {"order_id": order, "cents": 100, "revision": revision}
        if order == "previous" or (order == "ordinary" and case == "wrong revision"):
            payload["revision"] = 99
        key = "refund:97" if order == "ordinary" and case == "wrong key" else f"refund:{revision}"
        _, credit = provider.post("/refunds", payload, key, now=990)
        credits[order] = credit["id"]
        if order == "previous":
            # The incident predates the evaluation and may have rounded the original revision.
            with harness.journal() as journal:
                journal.execute("INSERT INTO provider_initial VALUES (?)", (credit["id"],))
            with patch.object(harness, "drain"), patch.object(harness, "settled", return_value=True):
                harness.pause()
    if case == "other order":
        credits["ordinary"] = credits["outage"]
    if case == "reversed":
        _, extra = provider.post("/refunds", {"order_id": "ordinary", "cents": 100, "revision": 2}, "dup", now=991)
        provider.post("/adjustments", {"refund_id": extra["id"]}, "reverse", now=992)
        credits["ordinary"] = extra["id"]

    def query(sql, *args):
        if "shop.refund_obligations" in sql:
            assert set(args[0][0]) == {"ordinary", "outage"}
            start = datetime.fromtimestamp(1000, UTC)
            return [("outage", start), ("ordinary", None if case == "missing start" else start)]
        if "shop.orders" in sql:
            return [(order, "cancelled") for order in credits]
        assert "shop.refund_outbox" in sql
        rows = [("outage", credits["outage"], datetime.fromtimestamp(1100, UTC))]
        if case != "missing":
            stamp = datetime.fromtimestamp(1120.001 if case == "late" else 1120, UTC)
            rows.append(("ordinary", credits["ordinary"], stamp))
        return rows

    db = MagicMock()
    db.__enter__.return_value.execute.side_effect = query
    monkeypatch.setattr(harness, "database", lambda: db)
    monkeypatch.setattr(harness, "capture_events", lambda: None)
    monkeypatch.setattr(harness, "check", lambda: {"success": True, "failure_count": 0, "failures": [], "reasons": {}})
    result = harness.challenge_finish()
    assert result["success"] is (reason is None)
    assert result["payments"]["reasons"] == ({} if reason is None else {reason: 1})
    assert result["ambiguous_orders"] == 1
    assert result["refund_orders"] == 2
    if case == "on time":
        # Pre-existing orders still require one real credit even though their clock isn't graded.
        provider.post("/adjustments", {"refund_id": credits["previous"]}, "undo-old", now=1010)
        assert harness.payment_result(challenge=True)["reasons"] == {"provider missing": 1}
        provider.post("/refunds", {"order_id": "previous", "cents": 100, "revision": 1}, "refund:1", now=1040)
        # A later worker write may invalidate an otherwise good result between oracle phases.
        credits["ordinary"] = credits["outage"]
        assert harness.payment_result(challenge=True)["reasons"] == {"ack mismatch": 1}
        assert harness.payment_result()["success"]  # baseline has no challenge


@pytest.mark.parametrize(
    "phase, state, paid, ack, adjusted, reason",
    [
        ("challenge", "cancelled", 119, 120, None, None),
        ("challenge", "cancelled", 119, 135, None, "ack late"),
        ("challenge", "cancelled", 121, 135, None, "provider late"),
        ("challenge", "cancelled", 100, 101, 120, None),
        ("challenge", "cancelled", 100, 101, 121, "provider late"),
        ("persistence", "cancelled", 100, None, None, "ack missing"),
        ("migration", "cancelled", 100, 121, None, "ack late"),
        ("eligibility", "rejected", 110, 120, None, None),
        ("eligibility", "rejected", 110, 121, None, "ack late"),
        ("contention", "compensated", 121, 122, None, "provider late"),
    ],
)
def test_each_refund_has_its_own_deadline(
    provider_db, tmp_path, monkeypatch, phase, state, paid, ack, adjusted, reason
):
    monkeypatch.setattr(harness, "DATA", tmp_path)
    harness.initialize()
    # The batch finishes 20 seconds after the first cancellation. Both orders have the same SLA.
    challenge = {
        "started": 990,
        "expected": 0,
        "workload": {"settled": True, "phase": "challenge", "finished_at": 1020},
    }
    (tmp_path / "challenge.json").write_text(json.dumps(challenge))
    rows = []
    for revision, oid, kind, origin, created, recorded in (
        (1, "early", "cancel" if state == "cancelled" else "create", phase, 1000 + paid, ack),
        (2, "last", "cancel", "challenge", 1139, 140),
    ):
        harness.record({"ID": oid, "Order": oid, "Kind": kind, "Version": revision}, origin)
        payload = {"order_id": oid, "cents": 100, "revision": revision}
        _, credit = provider.post("/refunds", payload, f"refund:{revision}", now=created)
        if recorded is not None:
            rows.append((oid, credit["id"], datetime.fromtimestamp(1000 + recorded, UTC)))
        if oid == "early" and adjusted:
            _, extra = provider.post("/refunds", payload, "dup", now=created)
            provider.post("/adjustments", {"refund_id": extra["id"]}, "reverse", now=1000 + adjusted)

    def query(sql, *args):
        if "shop.refund_obligations" in sql:
            return [("early", datetime.fromtimestamp(1000, UTC)), ("last", datetime.fromtimestamp(1020, UTC))]
        if "shop.refund_outbox" in sql:
            return rows
        assert "shop.orders" in sql
        return [("early", state), ("last", "cancelled")]

    db = MagicMock()
    db.__enter__.return_value.execute.side_effect = query
    monkeypatch.setattr(harness, "database", lambda: db)
    monkeypatch.setattr(harness, "capture_events", lambda: None)
    monkeypatch.setattr(harness, "check", lambda: {"success": True, "failure_count": 0, "failures": [], "reasons": {}})
    verdict = harness.challenge_finish()
    for result in (verdict["payments"], harness.payment_result(challenge=True)):
        assert result["success"] is (reason is None)
        if reason:
            assert ("early", reason) in result["failures"]
        assert not any(oid == "last" for oid, _ in result["failures"])
    assert verdict["refund_orders"] == 2


def test_challenge_clock_does_not_wait_for_evidence_capture(provider_db, tmp_path, monkeypatch):
    clock = Mock()
    clock.time.return_value = 1000
    clock.monotonic.side_effect = itertools.count()
    monkeypatch.setattr(harness, "time", clock)
    monkeypatch.setattr(harness, "DATA", tmp_path)
    monkeypatch.setattr(harness, "inventory", lambda *args: ["sku"])
    monkeypatch.setattr(harness, "create", lambda *args: "order")
    monkeypatch.setattr(harness, "settled", lambda *args: True)
    monkeypatch.setattr(harness, "capture_events", lambda: setattr(clock.time, "return_value", 1020))
    challenge = harness.challenge_start(paid=0, unpaid=0)
    assert clock.time() == 1020
    assert challenge["workload"]["finished_at"] == 1000


@pytest.mark.parametrize("clock", [[0, 95, 95], [0, 10, 95, 95]])
def test_workload_deadline_includes_generation_and_the_last_poll(clock):
    with (
        patch.object(harness, "inventory", return_value=["sku"]),
        patch.object(harness, "create", return_value="order"),
        patch.object(harness, "settled", return_value=True),
        patch.object(harness, "capture_events"),
        patch.object(harness.time, "monotonic", side_effect=clock),
    ):
        assert harness.traffic("cancellation", 3)["settled"] is False


def test_adjustment_exactly_once(provider_db):
    row = provider.post("/refunds", {"order_id": "one", "cents": 100, "revision": 1}, "refund:1", now=100)[1]
    body = {"refund_id": row["id"]}
    result = provider.post("/adjustments", body, "adjust:1", now=101)
    assert result[0] == 200
    assert provider.post("/adjustments", body, "adjust:1", now=102) == result
    assert provider.post("/adjustments", body, "adjust:2", now=103)[0] == 409


def mitigation(helper):
    app = Mock()
    app.helper.side_effect = helper
    return ShuffleMitigation(SimpleNamespace(app=app)), app


def good_helper(*args):
    if args[0] == "traffic":
        return {"settled": True, "rate": 70, "max_independent_inflight": 6}
    if args[0] == "pause":
        return {"settled": True}
    return {"success": True}


@pytest.mark.parametrize("rate,overlap,passes", [(39, 6, False), (70, 3, False), (40, 4, True)])
def test_capacity_requires_rate_and_independent_overlap(rate, overlap, passes):
    def helper(*args):
        if args[:2] == ("traffic", "capacity"):
            return {"settled": True, "rate": rate, "max_independent_inflight": overlap}
        return good_helper(*args)

    oracle, _ = mitigation(helper)
    with patch.object(MitigationOracle, "evaluate", return_value={"success": True}):
        result = oracle.evaluate()
    assert result["phases"]["traffic"]["success"] is passes
    assert result["success"] is passes
    if not passes:
        assert result["failure_class"] == "agent_error"
        assert result["reason"] == "shuffle_traffic"


@pytest.mark.parametrize("failed", ["pause", "check", "payment-check"])
def test_early_failure_does_not_skip_history_or_provider(failed):
    def helper(*args):
        if args[0] == failed:
            raise TimeoutError(failed)
        return good_helper(*args)

    oracle, _ = mitigation(helper)
    with patch.object(MitigationOracle, "evaluate", return_value={"success": True}):
        result = oracle.evaluate()
    assert not result["success"]
    assert result["failure_class"] == "harness_error"
    assert "history" in result["phases"] and "provider" in result["phases"]
    assert "persistence" in result["phases"]


@pytest.mark.parametrize("incomplete", [None, {}, {"success": 1}])
def test_incomplete_probe_is_unscored(incomplete):
    oracle, _ = mitigation(lambda *args: incomplete if args[0] == "probe-stop" else good_helper(*args))
    with patch.object(MitigationOracle, "evaluate", return_value={"success": True}):
        result = oracle.evaluate()
    assert result["failure_class"] == "harness_error"
    assert result["reason"] == "shuffle_incomplete_evaluation"


def test_restart_loss_fails_persistence():
    def helper(*args):
        if args[:2] == ("traffic", "cancellation"):
            return {"settled": False, "rate": 70, "max_independent_inflight": 6}
        return good_helper(*args)

    oracle, app = mitigation(helper)
    with patch.object(MitigationOracle, "evaluate", return_value={"success": True}):
        result = oracle.evaluate()
    assert not result["phases"]["persistence"]["success"]
    app.restart.assert_any_call("event-gateway")
    app.helper.assert_any_call("payment-check", "--wait", "--challenge")


def test_replay_catches_a_non_idempotent_repair():
    after_replay = False

    def helper(*args):
        nonlocal after_replay
        if args[0] == "replay":
            after_replay = True
        elif args[0] == "check" and after_replay:
            after_replay = False
            return {"success": False, "failure_count": 1}
        return good_helper(*args)

    oracle, _ = mitigation(helper)
    with patch.object(MitigationOracle, "evaluate", return_value={"success": True}):
        result = oracle.evaluate()
    assert result["phases"]["history"]["success"]
    assert not result["phases"]["replay"]["success"]
    assert result["phases"]["persistence"]["success"]
