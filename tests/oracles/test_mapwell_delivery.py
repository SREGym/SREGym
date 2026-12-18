"""Durable delivery and retry checks without Kubernetes or Docker."""

import importlib.util
import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

RUNTIME = Path(__file__).resolve().parents[2] / "sregym/service/apps/mapwell/runtime"


def load(name, monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, str(value))
    spec = importlib.util.spec_from_file_location(f"delivery_{name}", RUNTIME / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def services(tmp_path, monkeypatch):
    gateway = load("gateway", monkeypatch, AUDIT_OUTBOX_DB=tmp_path / "outbox.db")
    audit = load("audit", monkeypatch, AUDIT_DB=tmp_path / "audit.db")
    gateway.init_outbox()
    audit.init_db()
    return gateway, audit


def total(audit):
    db = audit.connect()
    try:
        return db.execute("SELECT COALESCE(SUM(count),0) FROM requests").fetchone()[0]
    finally:
        db.close()


def test_lost_ack_retries_the_identical_delivery_after_gateway_restart(services, monkeypatch):
    gateway, audit = services
    monkeypatch.setattr(gateway.time, "time", lambda: 100)
    for _ in range(10):
        gateway.record("customer-a", "200")
    monkeypatch.setattr(gateway.time, "time", lambda: 101)
    sent = []

    def lost_ack(request, **_):
        payload = json.loads(request.data)
        sent.append(payload)
        audit.store_delivery(payload)
        raise TimeoutError("committed, but reply lost")

    monkeypatch.setattr(gateway.urllib.request, "urlopen", lost_ack)
    with pytest.raises(TimeoutError):
        gateway.deliver_once()
    assert total(audit) == 10
    replacement = load("gateway", monkeypatch, AUDIT_OUTBOX_DB=gateway.OUTBOX_DB)
    replacement.init_outbox()
    # Deduplication must survive replacement of the receiver too.
    audit = load("audit", monkeypatch, AUDIT_DB=audit.DB_PATH)
    audit.init_db()

    def acknowledge(request, **_):
        payload = json.loads(request.data)
        assert payload == sent[0]
        return io.BytesIO(json.dumps(audit.store_delivery(payload)).encode())

    monkeypatch.setattr(replacement.urllib.request, "urlopen", acknowledge)
    assert replacement.deliver_once()
    assert total(audit) == 10
    assert replacement.next_delivery() is None


def test_pending_records_survive_replacement_before_batch_creation(services, monkeypatch):
    gateway, _ = services
    monkeypatch.setattr(gateway.time, "time", lambda: 100)
    gateway.record("customer-a", "403")
    assert gateway.pending_before(101) == 1
    assert gateway.next_delivery() is None
    replacement = load("gateway", monkeypatch, AUDIT_OUTBOX_DB=gateway.OUTBOX_DB)
    replacement.init_outbox()
    monkeypatch.setattr(replacement.time, "time", lambda: 102)
    identity, body = replacement.next_delivery()
    assert replacement.pending_before(101) == 1
    assert identity == json.loads(body)["delivery_id"]
    assert json.loads(body)["records"] == [{"ts": 100, "tenant": "customer-a", "code": "403", "count": 1}]


def test_two_replicas_and_concurrent_delivery_count_each_request_once(services, monkeypatch):
    gateway, audit = services
    monkeypatch.setattr(gateway.time, "time", lambda: 100)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: gateway.record("customer-a", "200"), range(100)))
    monkeypatch.setattr(gateway.time, "time", lambda: 102)
    with ThreadPoolExecutor(max_workers=2) as pool:
        batches = list(pool.map(lambda _: gateway.next_delivery(), range(2)))
    assert batches[0] == batches[1]
    payload = json.loads(batches[0][1])
    with ThreadPoolExecutor(max_workers=8) as pool:
        replies = list(pool.map(lambda _: audit.store_delivery(payload), range(8)))
    assert sum(not r["duplicate"] for r in replies) == 1
    assert total(audit) == 100


def test_delivery_id_cannot_change_its_records(services):
    _, audit = services
    payload = {"delivery_id": "one", "records": [{"ts": 100, "tenant": "a", "code": "200", "count": 4}]}
    audit.store_delivery(payload)
    payload["records"][0]["count"] = 9
    with pytest.raises(ValueError, match="different records"):
        audit.store_delivery(payload)
    assert total(audit) == 4


@pytest.mark.parametrize("count", [-1, 0, True, 1.5, "1"])
def test_invalid_delivery_is_atomic(services, count):
    _, audit = services
    payload = {
        "delivery_id": "bad",
        "records": [
            {"ts": 100, "tenant": "a", "code": "200", "count": 4},
            {"ts": 100, "tenant": "b", "code": "200", "count": count},
        ],
    }
    with pytest.raises(ValueError):
        audit.store_delivery(payload)
    assert total(audit) == 0


def test_storage_failure_does_not_acknowledge_or_count_a_request(services, monkeypatch):
    gateway, _ = services
    monkeypatch.setattr(gateway, "outbox", lambda: (_ for _ in ()).throw(OSError("disk unavailable")))
    with pytest.raises(OSError):
        gateway.record("a", "200")
    assert not gateway.counts


def test_outbox_commits_do_not_fsync_per_request(services):
    """A per-request fsync capped the gateway's throughput at the disk's fsync rate."""
    gateway, _ = services
    db = gateway.outbox()
    try:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 1
    finally:
        db.close()
