"""Pure-logic checks of the Mapwell services, the metering Prometheus configuration and the oracle (no cluster)."""

import contextlib
import importlib.util
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from urllib3.exceptions import MaxRetryError, ReadTimeoutError, SSLError

from sregym.conductor.oracles.apps.mapwell.metering import MapwellMeteringOracle, audit_increment_bounds, series_name
from sregym.conductor.oracles.failure import NOT_THE_FAULT, FailureClass
from sregym.conductor.problems.apps.mapwell.customer_keys_suspended import MapwellCustomerKeysSuspended
from sregym.service.apps.mapwell.application import JOB, MapwellApplication, MapwellHTTPError, prometheus_config

RUNTIME = Path(__file__).resolve().parents[2] / "sregym" / "service" / "apps" / "mapwell" / "runtime"


def load(name, monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, str(value))
    spec = importlib.util.spec_from_file_location(f"mapwell_{name}_under_test", RUNTIME / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_prometheus_config_scrapes_ready_gateway_pods_every_second():
    cfg = prometheus_config()
    assert cfg["global"]["scrape_interval"] == "1s"
    job = cfg["scrape_configs"][0]
    assert job["job_name"] == JOB and job["kubernetes_sd_configs"][0]["role"] == "pod"
    keeps = [r for r in job["relabel_configs"] if r.get("action") == "keep"]
    assert any(r["source_labels"] == ["__meta_kubernetes_pod_ready"] for r in keeps)


def test_metadata_does_not_name_the_mechanism():
    desc = json.loads((RUNTIME.parent / "metadata.json").read_text())["Desc"].lower()
    for word in ("wal", "chunk", "orphan", "series ref", "restart", "foreign", "corrupt"):
        assert word not in desc


def test_gateway_exports_customers_sorted_and_drops_closed(monkeypatch):
    gw = load("gateway", monkeypatch)
    gw.tenants.update({"orbitly": "suspended", "alder-logistics": "active", "dunmore-studio": "active"})
    for t in gw.tenants:
        for c in gw.CODES:
            gw.counts[(t, c)] = 1
    gw.counts[("alder-logistics", "200")] = 42
    lines = [ln for ln in gw.exposition().decode().splitlines() if ln.startswith("mapwell_gateway_requests_total{")]
    tenants = [ln.split('tenant="')[1].split('"')[0] for ln in lines]
    assert tenants == sorted(tenants) and len(lines) == 9
    assert 'mapwell_gateway_requests_total{tenant="alder-logistics",code="200"} 42' in lines
    del gw.tenants["dunmore-studio"]
    assert "dunmore-studio" not in gw.exposition().decode()


def test_billing_guard_suspends_at_quota_and_honours_reinstatement(tmp_path, monkeypatch):
    seed = {
        "plans": [
            {"name": "trial", "daily_quota": 2000, "description": "t"},
            {"name": "enterprise", "daily_quota": None, "description": "e"},
        ],
        "customers": [
            {"name": "kestrel-io", "plan": "trial"},
            {"name": "dunmore-studio", "plan": "trial"},
            {"name": "alder-logistics", "plan": "enterprise"},
        ],
    }
    (tmp_path / "seed.json").write_text(json.dumps(seed))
    billing = load(
        "billing",
        monkeypatch,
        BILLING_DB=tmp_path / "b.db",
        BILLING_SEED=tmp_path / "seed.json",
        QUOTA_GUARD_INTERVAL=0,
    )
    billing.init_db()
    usage = {"kestrel-io": 2400.0, "dunmore-studio": 150.0, "alder-logistics": 90000.0}
    monkeypatch.setattr(billing, "prometheus_usage", lambda: dict(usage))
    runs = {"n": 0}

    def one_run(_):
        runs["n"] += 1
        if runs["n"] > 1:
            raise SystemExit

    monkeypatch.setattr(billing.time, "sleep", one_run)

    def guard():
        runs["n"] = 0
        with contextlib.suppress(SystemExit):
            billing.quota_guard()

    guard()
    db = billing.connect()
    status = {r["name"]: r["status"] for r in db.execute("SELECT name, status FROM customers")}
    assert status == {"kestrel-io": "suspended", "dunmore-studio": "active", "alder-logistics": "active"}
    # Bad data suspends dunmore-studio; support reinstates it and the guard leaves it alone for 24 hours.
    usage["dunmore-studio"] = 9800.0
    guard()
    assert db.execute("SELECT status FROM customers WHERE name='dunmore-studio'").fetchone()[0] == "suspended"
    handler = billing.Handler.__new__(billing.Handler)
    with billing.lock:
        code, body, _ = handler.route_post(db, "/api/v1/customers/dunmore-studio/reinstate", {}, "sre", "ok")
        db.commit()
    assert code == 200 and body["status"] == "active" and body["quota_exempt_until"]
    guard()
    assert db.execute("SELECT status FROM customers WHERE name='dunmore-studio'").fetchone()[0] == "active"
    # The 24 h exemption is a time limit. Once it is cleared, a customer at quota is suspended again.
    db.execute("UPDATE customers SET override_until=NULL WHERE name='dunmore-studio'")
    db.commit()
    usage["dunmore-studio"] = 2000.0
    guard()
    assert db.execute("SELECT status FROM customers WHERE name='dunmore-studio'").fetchone()[0] == "suspended"
    kinds = [r[0] for r in db.execute("SELECT kind FROM events WHERE customer='dunmore-studio' ORDER BY id")]
    assert kinds == ["created", "suspended", "reinstated", "suspended"]


def snapshot(at):
    a = json.dumps(
        {"__name__": "mapwell_gateway_requests_total", "job": JOB, "pod": "gw-1", "tenant": "a", "code": "200"}
    )
    b = json.dumps(
        {"__name__": "mapwell_gateway_requests_total", "job": JOB, "pod": "gw-1", "tenant": "b", "code": "200"}
    )
    return {"at": at, "samples": {a: [(at - 20, "5"), (at - 10, "9")], b: [(at - 20, "100"), (at - 10, "130")]}}, a, b


class FakeApp:
    def __init__(self, current):
        self.current = current
        self.samples = {}
        self.rows = {}
        self.quotas = {"trial": 2000, "starter": 8000, "enterprise": None}
        self.usage = {}
        self.status = {"last_successful_check": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}

    def raw_samples(self, selector, at, window):
        return self.current

    def customers(self):
        return self.rows

    def plans(self):
        return dict(self.quotas)

    def audit_usage(self, since, until=None):
        return self.usage

    def billing_api(self, path, method="GET", body=None):
        return self.status


def oracle_for(app, at, snap, samples=None):
    problem = SimpleNamespace(
        app=app,
        snapshot=snap,
        times={"metrics_start": at - 30},
        incident={"post_loss_window": [at + 5, at + 50], "post_loss_samples": samples or {}},
    )
    problem.post_loss_samples = lambda s, e: app.samples
    return MapwellMeteringOracle(problem)


def test_history_query_retries_the_same_read_within_the_original_timeout(monkeypatch):
    app = MapwellApplication.__new__(MapwellApplication)
    now, sleeps = [0], []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", sleep)
    app.proxy = Mock(
        side_effect=[
            MapwellHTTPError(503, "unavailable"),
            MaxRetryError(None, "/query", ReadTimeoutError(None, "/query", "read timed out")),
            {"status": "success", "data": {"result": []}},
        ]
    )
    assert app.raw_samples("up", 100, 30) == {}
    assert sleeps == [2, 5]
    assert len({call.args for call in app.proxy.call_args_list}) == 1
    assert [call.kwargs["timeout"] for call in app.proxy.call_args_list] == [120, 118, 113]


@pytest.mark.parametrize(
    "error, at, attempts",
    [
        (MapwellHTTPError(503, "unavailable"), 100, 3),
        (MapwellHTTPError(403, "denied"), 100, 1),
        (MaxRetryError(None, "/query", SSLError("bad certificate")), 100, 1),
        (MapwellHTTPError(503, "unavailable"), None, 1),
    ],
)
def test_only_transient_historical_reads_are_retried(monkeypatch, error, at, attempts):
    app = MapwellApplication.__new__(MapwellApplication)
    app.proxy = Mock(side_effect=error)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    with pytest.raises(type(error)):
        app.query("up", at=at)
    assert app.proxy.call_count == attempts


@pytest.mark.parametrize("elapsed", [117, 119])
def test_slow_history_timeout_leaves_no_budget_for_retry(monkeypatch, elapsed):
    app = MapwellApplication.__new__(MapwellApplication)
    now = [0]

    def timeout(*args, **kwargs):
        now[0] += elapsed
        raise TimeoutError

    def oversleep(delay):
        assert elapsed + delay < 120
        now[0] += delay + 1

    app.proxy = Mock(side_effect=timeout)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", oversleep)
    with pytest.raises(TimeoutError):
        app.query("up", at=100)
    assert app.proxy.call_count == 1


def test_history_does_not_multiply_attempts_with_kubernetes_transport_retries(monkeypatch):
    from kubernetes import client

    app = MapwellApplication.__new__(MapwellApplication)
    api = client.ApiClient(client.Configuration())
    monkeypatch.setattr(MapwellApplication, "_api_client", api)
    monkeypatch.setattr(MapwellApplication, "_history_api_client", None)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    calls = []

    def call_api(self, resource, method, **kwargs):
        calls.append((method, self.configuration.retries))
        if len(calls) == 1:
            raise client.exceptions.ApiException(status=503)
        return SimpleNamespace(data=b'{"status":"success","data":{"result":[]}}')

    monkeypatch.setattr(client.ApiClient, "call_api", call_api)
    app.query("up", at=100)
    app.query("up")
    app.billing_api("/api/v1/signups", method="POST")
    assert calls == [("GET", 0), ("GET", 0), ("GET", None), ("POST", None)]


def test_observed_foreign_samples_are_not_retried():
    app = MapwellApplication.__new__(MapwellApplication)
    snap, _, b = snapshot(100)
    key = json.dumps(json.loads(b), sort_keys=True)
    snap["samples"][key] = snap["samples"].pop(b)
    result = [{"metric": json.loads(b), "values": [[90, "999"]]}]
    app.proxy = Mock(return_value={"status": "success", "data": {"result": result}})
    oracle = oracle_for(app, 100, snap)
    assert oracle.check_foreign({})[key]["first"] == (90, "999")
    app.proxy.assert_called_once()


def test_foreign_samples_are_samples_a_series_did_not_have():
    at = time.time() - 100
    snap, a, b = snapshot(at)
    c = json.dumps(
        {"__name__": "mapwell_gateway_requests_total", "job": JOB, "pod": "gw-1", "tenant": "c", "code": "200"}
    )
    # a kept its own samples (fine), b got other values before the snapshot, c did not exist then.
    current = {
        a: [(at - 20, "5"), (at - 10, "9"), (at + 30, "12")],
        b: [(at - 20, "5"), (at - 10, "9"), (at + 30, "140")],
        c: [(at - 25, "1"), (at + 30, "2")],
    }
    oracle = oracle_for(FakeApp(current), at, snap)
    found = oracle.foreign()
    assert sorted(found) == sorted([b, c])
    assert found[b]["samples"] == 2 and found[b]["series_existed"] and not found[c]["series_existed"]
    assert series_name(c).endswith("tenant=c code=200")
    # After the precise repair nothing before the WAL loss remains: clean.
    oracle.app.current = {a: [(at + 30, "12")], b: [(at + 30, "140")], c: [(at + 30, "2")]}
    assert oracle.foreign() == {}


def test_post_loss_data_must_survive():
    at = time.time() - 100
    snap, a, b = snapshot(at)
    app = FakeApp({})
    oracle = oracle_for(app, at, snap, samples={a: {at + 6: "15"}, b: {at + 6: "99"}})
    app.samples = {a: {at + 6: "15"}, b: {at + 6: "99"}}
    out = {}
    assert oracle.check_post_loss(out) == [] and out["post_loss_lost"] == {}
    for points, expected, failures in [
        ({}, {"missing": 1, "changed": 0, "unexpected": 0}, ["metering_data_lost"]),
        ({at + 6: "999"}, {"missing": 0, "changed": 1, "unexpected": 0}, ["metering_data_changed"]),
        (
            {at + 7: "99"},
            {"missing": 1, "changed": 0, "unexpected": 1},
            ["metering_data_lost", "unverified_backfill"],
        ),
    ]:
        app.samples[b] = points
        out = {}
        assert oracle.check_post_loss(out) == failures
        assert out["post_loss_lost"][series_name(b)] == expected


def test_post_loss_snapshot_covers_the_handover(monkeypatch):
    # The conductor runs this hook after propagation and then calls the oracle's
    # own capture_handover; see tests/conductor/test_oracle_handover_capture.py.
    problem = SimpleNamespace(
        times={"wal_lost": 100},
        incident={},
        post_loss_samples=lambda start, end: {"series": {end: "10"}},
    )
    monkeypatch.setattr(time, "time", lambda: 1200)
    MapwellCustomerKeysSuspended.capture_agent_handover(problem)
    assert problem.incident["post_loss_window"] == (100, 1198)
    assert problem.incident["post_loss_samples"] == {"series": {1198: "10"}}
    problem.post_loss_samples = lambda start, end: {}
    with pytest.raises(RuntimeError, match="no post-loss metering samples"):
        MapwellCustomerKeysSuspended.capture_agent_handover(problem)


def test_post_loss_preserves_the_per_series_loss_allowance():
    at = time.time() - 100
    snap, a, _ = snapshot(at)
    app = FakeApp({})
    original = {at + 6 + i / 10: str(i) for i in range(50)}
    oracle = oracle_for(app, at, snap, samples={a: original})
    app.samples = {a: dict(original)}
    app.samples[a].pop(at + 6)
    assert oracle.check_post_loss({}) == []
    app.samples[a].pop(at + 6 + 0.1)
    assert oracle.check_post_loss({}) == ["metering_data_lost"]


def backfilled_oracle():
    from sregym.conductor.oracles.apps.mapwell.history import AuditHistory

    snap, a, _ = snapshot(100)
    snap["samples"][a] = [(80, "0"), (90, "10")]
    b = json.dumps(
        {
            "__name__": "mapwell_gateway_requests_total",
            "job": "audit-recovery",
            "source": "recovery",
            "tenant": "a",
            "code": "200",
        }
    )
    original = [(s + 0.1, str(s - 80)) for s in range(106, 130)]
    recovered = [(s, str(s - 80)) for s in range(80, 107)]
    app = FakeApp({a: original, b: recovered})
    app.samples = {a: dict(original), b: dict(recovered)}
    oracle = oracle_for(app, 100, snap, {a: dict(original)})
    records = [{"second": s, "customer": "a", "code": "200", "count": 1} for s in range(80, 130)]
    oracle._audit_reference = records
    oracle._audit_window = (70, 130)
    oracle._audit_history = AuditHistory(records, {"a": {"created": 80}}, 130)
    oracle.problem.incident["post_loss_window"] = (105, 130)
    app.query = lambda expr, at: [{"value": [at, str(max(0, min(50, int(at) - 80)))]}]
    app.audit_records = lambda *a: records
    return oracle, a, b


def test_verified_backfill_preserves_originals_and_is_not_foreign():
    oracle, _, b = backfilled_oracle()
    assert oracle.foreign() == {}
    out = {}
    assert oracle.check_post_loss(out) == []
    assert out["post_loss_lost"] == {}
    assert out["validated_backfill"] == [series_name(b)]
    assert oracle.check_audit_history({}) == []


@pytest.mark.parametrize("failed_read", ["foreign", "validation", "post_loss"])
@pytest.mark.parametrize("independent_error", [False, True])
def test_unreadable_history_is_not_corruption_or_loss(monkeypatch, failed_read, independent_error):
    oracle, _, _ = backfilled_oracle()
    assert oracle.foreign() == {}  # A previous pass must not supply this pass's evidence.
    unavailable = Mock(side_effect=MapwellHTTPError(503, "history unavailable"))
    if failed_read == "foreign":
        oracle.app.raw_samples = unavailable
    elif failed_read == "validation":
        oracle.app.query = unavailable
    else:
        oracle.problem.post_loss_samples = unavailable
    for name in ("check_prometheus", "check_billing", "check_customer_access"):
        monkeypatch.setattr(oracle, name, lambda out: [])
    monkeypatch.setattr(oracle, "check_gateway", lambda out: ["gateway_unavailable"] if independent_error else [])
    monkeypatch.setattr(oracle, "collateral", lambda out: None)
    verdict = oracle.evaluate()
    assert not verdict["success"] and not oracle.probed
    assert verdict["failure_class"] == (FailureClass.AGENT_ERROR if independent_error else FailureClass.AMBIGUOUS)
    if independent_error:
        assert verdict["reason"] == "gateway_unavailable"
    assert not {"foreign_samples", "metering_data_lost", "unverified_backfill"}.intersection(verdict["failures"])
    field = "post_loss_error" if failed_read == "post_loss" else "foreign_error"
    assert "history unavailable" in verdict["detail"][field]
    if failed_read != "post_loss":
        assert not verdict["detail"].get("validated_backfill")
    unavailable.assert_called_once()
    readiness = oracle.evaluate_fault_readiness()
    assert (readiness["failure_class"] in NOT_THE_FAULT) is not independent_error


def test_failed_probe_history_cannot_mask_independently_observed_loss():
    oracle, a, _ = backfilled_oracle()
    assert oracle.foreign() == {}
    oracle.app.raw_samples = Mock(side_effect=MapwellHTTPError(503, "unavailable"))
    oracle.app.samples.pop(a)
    probe = {}
    assert oracle.check_foreign(probe, "foreign_after_probe") is None
    assert "metering_data_lost" in oracle.check_post_loss(probe)
    assert not probe.get("validated_backfill")


@pytest.mark.parametrize("issue", ["missing", "changed", "rejected", "clean"])
def test_unreadable_post_loss_job_preserves_independent_counter_evidence(issue):
    oracle, a, b = backfilled_oracle()
    up = json.dumps({"__name__": "up", "job": JOB})
    oracle.problem.incident["post_loss_samples"][up] = {110: "1"}
    if issue == "missing":
        del oracle.app.current[a]
    elif issue == "changed":
        oracle.app.current[a][0] = (106.1, "999")
    elif issue == "rejected":
        oracle.app.current[b][-1] = (106, "999")
    oracle.foreign()
    oracle.problem.post_loss_samples = Mock(side_effect=MapwellHTTPError(503, "unavailable"))
    out = {}
    failures = oracle.check_post_loss(out)
    assert "probe_execution_failed" in failures and "unavailable" in out["post_loss_error"]
    assert ("metering_data_lost" in failures) == (issue == "missing")
    assert ("metering_data_changed" in failures) == (issue == "changed")
    assert ("unverified_backfill" in failures) == (issue in ("changed", "rejected"))
    assert series_name(up) not in out["post_loss_lost"]


@pytest.mark.parametrize("phase", ["before", "after"])
def test_unreadable_counter_validation_does_not_excuse_non_counter_additions(phase):
    oracle, _, _ = backfilled_oracle()
    oracle.app.query = Mock(side_effect=MapwellHTTPError(503, "validation unavailable"))
    up = json.dumps({"__name__": "up", "job": JOB})
    if phase == "before":
        oracle.app.current[up] = [(75, "1")]
    else:
        oracle.app.samples[up] = {110: "1"}
    out = {}
    found = oracle.check_foreign(out)
    assert "validation unavailable" in out["foreign_error"]
    if phase == "before":
        assert set(found) == {up}
    else:
        assert found is None
    failures = oracle.check_post_loss(out)
    assert "probe_execution_failed" in failures
    assert ("unverified_backfill" in failures) == (phase == "after")
    oracle.app.query.assert_called_once()


def test_no_counter_coverage_when_both_history_sources_fail():
    oracle, _, _ = backfilled_oracle()
    error = MapwellHTTPError(503, "validation unavailable")
    oracle.app.raw_samples = Mock(side_effect=[oracle.app.current, error, error])
    with pytest.raises(MapwellHTTPError, match="validation unavailable"):
        oracle.foreign()
    oracle.problem.post_loss_samples = Mock(side_effect=MapwellHTTPError(503, "job unavailable"))
    out = {}
    assert oracle.check_post_loss(out) == ["probe_execution_failed"]
    assert "validation unavailable" in out["backfill_error"]
    assert "job unavailable" in out["post_loss_error"]


@pytest.mark.parametrize("issue", ["missing", "changed"])
def test_raw_counters_survive_unreadable_validation_and_job_but_not_a_new_pass(issue):
    oracle, a, _ = backfilled_oracle()
    unavailable = Mock(side_effect=MapwellHTTPError(503, "checkpoint unavailable"))
    if issue == "missing":
        oracle.app.current[a].remove((107.1, "27"))
        oracle.app.query = unavailable
    else:
        oracle.app.current[a][1] = (107.1, "999")
        oracle._audit_history.validate = unavailable
    oracle.problem.post_loss_samples = Mock(side_effect=MapwellHTTPError(503, "job unavailable"))
    out = {}
    assert oracle.check_foreign(out) is None
    failure = "metering_data_lost" if issue == "missing" else "metering_data_changed"
    assert oracle.check_post_loss(out) == [failure, "probe_execution_failed"]
    assert "checkpoint unavailable" in out["foreign_error"] and "job unavailable" in out["post_loss_error"]
    assert "validated_backfill" not in out and "rejected_backfill" not in out
    unavailable.assert_called_once()

    oracle.app.raw_samples = Mock(side_effect=MapwellHTTPError(503, "unavailable"))
    probe = {}
    assert oracle.check_foreign(probe, "foreign_after_probe") is None
    assert oracle.check_post_loss(probe) == ["probe_execution_failed"]


def native_backfilled_oracle():
    oracle, a, b = backfilled_oracle()
    recovered = oracle.app.current.pop(b)
    oracle.app.current[a] = sorted(recovered + oracle.app.current[a])
    oracle.app.samples.pop(b)
    oracle.app.samples[a] = {t: v for t, v in oracle.app.current[a] if 105 <= t <= 130}
    return oracle, a


def test_verified_gap_fill_under_original_labels_is_not_foreign_or_changed():
    oracle, a = native_backfilled_oracle()
    assert oracle.foreign() == {}
    out = {}
    assert oracle.check_post_loss(out) == []
    assert out["validated_backfill"] == [series_name(a)]


def test_native_backfill_approval_never_excuses_loss_of_an_original_sample():
    oracle, a = native_backfilled_oracle()
    oracle.app.current[a] = [(t, v) for t, v in oracle.app.current[a] if t != 107.1]
    oracle.app.samples[a].pop(107.1)
    oracle.foreign()
    assert a in oracle._history["accepted"]
    assert "metering_data_lost" in oracle.check_post_loss({})


def test_native_backfill_cannot_overwrite_an_original_value():
    oracle, a = native_backfilled_oracle()
    oracle.app.current[a] = [(t, "27" if t == 106.1 else v) for t, v in oracle.app.current[a]]
    oracle.app.samples[a][106.1] = "27"
    oracle.foreign()
    out = {}
    assert "metering_data_changed" in oracle.check_post_loss(out)
    assert out["rejected_backfill"]


def test_native_backfill_cannot_keep_a_forged_pre_loss_point():
    oracle, a = native_backfilled_oracle()
    oracle.app.current[a] = [(t, "999" if t == 95 else v) for t, v in oracle.app.current[a]]
    assert a in oracle.foreign()
    assert "unverified_backfill" in oracle.check_post_loss({})


def test_forged_backfill_fails_but_does_not_claim_original_data_was_lost():
    oracle, _, b = backfilled_oracle()
    oracle.app.current[b][-1] = (106, "999")
    assert b in oracle.foreign()
    out = {}
    failures = oracle.check_post_loss(out)
    assert failures == ["unverified_backfill"]
    assert all(r["missing"] == r["changed"] == 0 for r in out["post_loss_lost"].values())
    assert out["changed_original_samples"] == 0
    assert out["unverified_added_samples"] > 0


def test_recovery_cannot_replace_original_series_with_relabelled_totals():
    oracle, a, _ = backfilled_oracle()
    del oracle.app.samples[a]
    del oracle.app.current[a]
    oracle.foreign()
    assert "metering_data_lost" in oracle.check_post_loss({})


@pytest.mark.parametrize(
    "after,found,expected",
    [
        ({}, {}, []),
        ({"old": {}}, {"old": {}}, ["persistent_foreign_samples"]),
        ({"new": {}}, {"new": {}}, ["recurrence_foreign_samples"]),
        ({"old": {}, "new": {}}, {"old": {}, "new": {}}, ["persistent_foreign_samples", "recurrence_foreign_samples"]),
        ({}, None, ["probe_execution_failed"]),
    ],
)
def test_restart_distinguishes_persistent_corruption_new_corruption_and_unknown(after, found, expected):
    out, probe = {"foreign": {"old": {}}}, {"foreign_after_probe": after}
    assert MapwellMeteringOracle.probe_history_failures(out, probe, found) == expected
    assert probe["new_foreign_series"] == (["new"] if "new" in after else [])


def test_unverified_additions_do_not_claim_an_original_was_changed():
    oracle, a = native_backfilled_oracle()
    oracle.app.current[a].append((129.5, "999"))
    oracle.app.samples[a][129.5] = "999"
    out = {}
    failures = oracle.check_post_loss(out)
    assert "unverified_backfill" in failures
    assert "metering_data_changed" not in failures
    assert out["changed_original_samples"] == 0
    assert out["unverified_added_samples"] > 0


def test_agent_cannot_rewrite_the_audit_to_justify_new_history():
    oracle, _, _ = backfilled_oracle()
    oracle.app.audit_records = lambda *a: []
    assert oracle.check_audit_history({}) == ["audit_history_changed"]


@pytest.mark.parametrize(
    ("audit_multiplier", "metric_multiplier", "ok"), [(1, 1, True), (0, 1, False), (2, 1, False), (1, 0, False)]
)
@pytest.mark.parametrize("ambient", [0, 3])
def test_fresh_request_probe_rejects_loss_and_duplicate_counts(
    audit_multiplier, metric_multiplier, ok, ambient, monkeypatch
):
    state = {"audit": 0, "metric": 0}

    def request(*args, **kwargs):
        state["audit"] += audit_multiplier
        state["metric"] += metric_multiplier
        return {"results": [{"lat": 1}]}

    app = SimpleNamespace(
        proxy=request,
        pods=lambda _: [{"metadata": {"name": "gw-1"}}],
        audit_records=lambda *_: [
            {"customer": "trial", "code": "200", "second": 105, "count": state["audit"] + ambient}
        ],
        wait_audit_delivery=lambda _: None,
    )
    samples = iter(
        (
            {"value": 0, "oldest": 100.2, "newest": 100.2},
            {"value": 16 * metric_multiplier + ambient, "oldest": 110.2, "newest": 110.2},
        )
    )
    monkeypatch.setattr("sregym.conductor.oracles.apps.mapwell.metering.live_counter", lambda *_: next(samples))
    monkeypatch.setattr(time, "time", lambda: 106)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    ticks = iter((0, 21))
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks))
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app))
    out = {}
    oracle.probe_requests("trial", "not-a-real-key", out, "fresh")
    assert out["requests"]["fresh"]["pass"] is ok


def test_concurrent_traffic_and_boundary_seconds_are_not_duplicate_deliveries():
    rows = [
        {"customer": "a", "code": "200", "second": s, "count": n} for s, n in [(100, 2), (101, 16), (102, 3), (103, 1)]
    ]
    before = {"oldest": 100.2, "newest": 100.2}
    after = {"oldest": 103.2, "newest": 103.2}
    assert audit_increment_bounds(rows, "a", before, after) == (19, 22)


@pytest.mark.parametrize(
    ("targets", "ages", "ok"),
    [
        ({"gw-1": "1", "gw-2": "1"}, {"gw-1": 1, "gw-2": 19}, True),
        ({"gw-1": "1"}, {"gw-1": 1, "gw-2": 19}, False),
        ({"gw-1": "1", "gw-2": "1"}, {"gw-1": 1, "gw-2": 21}, False),
        ({"gw-1": "1", "gw-2": "1"}, {"gw-1": 1}, False),
        ({"gw-1": "1", "gw-2": "0"}, {"gw-1": 1, "gw-2": 1}, False),
    ],
)
def test_prometheus_needs_a_fresh_scrape_from_every_ready_gateway(targets, ages, ok, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 100)
    app = SimpleNamespace(
        gateway_targets=lambda: targets,
        pods=lambda _: [{"metadata": {"name": name}} for name in ("gw-1", "gw-2")],
        pod=lambda _: {},
        ready=lambda _: True,
        query=lambda _: [{"metric": {"pod": pod}, "value": [100, str(100 - age)]} for pod, age in ages.items()],
    )
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app))
    assert oracle.check_prometheus({}, wait_s=0) == ([] if ok else ["prometheus_unhealthy"])


@pytest.mark.parametrize(
    ("account_status", "affected_http", "over_quota_http", "ok"),
    [
        ("active", 200, 403, True),
        (None, 200, 403, False),
        ("closed", 401, 403, False),
        ("active", 401, 403, False),
        ("active", 429, 403, False),
        ("active", 200, 401, False),
        ("active", 200, 200, False),
    ],
)
def test_customer_access_uses_original_keys(account_status, affected_http, over_quota_http, ok):
    queries = []

    def request(*_, headers):
        key = headers["X-API-Key"]
        queries.append(key)
        status = {"original-affected": affected_http, "original-over": over_quota_http}[key]
        if status != 200:
            raise MapwellHTTPError(status, "api key suspended" if status == 403 else "error")
        return {"results": [{"coordinates": [1, 2]}]}

    customers = {"over": {"status": "suspended", "plan": "trial"}}
    if account_status is not None:
        customers["affected"] = {"status": account_status, "plan": "trial"}
    app = SimpleNamespace(
        customers=lambda: customers,
        proxy=request,
        plans=lambda: {"trial": 2000},
        audit_usage=lambda *_: {"affected": {"200": 300}, "over": {"200": 2200}},
    )
    incident = {"victims": ["affected"], "legit_suspended": ["over"]}
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app, incident=incident))
    oracle._customer_keys = {"affected": "original-affected", "over": "original-over"}
    out = {}
    assert oracle.check_customer_access(out) == ([] if ok else ["customer_access_incorrect"])
    assert queries == ["original-affected", "original-over"]
    assert all(key not in str(out) for key in queries)


def test_billing_checks_follow_the_audit_record():
    at = time.time() - 100
    snap, _, _ = snapshot(at)
    app = FakeApp({})
    app.rows = {
        "dunmore-studio": {"plan": "trial", "status": "suspended"},
        "ferrous-maps": {"plan": "starter", "status": "suspended"},
        "kestrel-io": {"plan": "trial", "status": "suspended"},
        "orbitly": {"plan": "trial", "status": "suspended"},
        "glasshouse-retail": {"plan": "growth", "status": "closed"},
        "alder-logistics": {"plan": "enterprise", "status": "active"},
    }
    app.quotas["growth"] = 60000
    app.usage = {
        "dunmore-studio": {"200": 310},
        "ferrous-maps": {"200": 1600},
        "kestrel-io": {"200": 2290, "403": 9000},
        "orbitly": {"200": 2400},
        "alder-logistics": {"200": 50000},
    }
    oracle = oracle_for(app, at, snap)
    oracle.handover = {"customers": {n: dict(r) for n, r in app.rows.items()}, "plans": dict(app.quotas)}
    out = {}
    assert oracle.check_billing(out) == ["suspended_below_quota"]
    assert out["suspended_below_quota"] == ["dunmore-studio", "ferrous-maps"]
    # Correct repair: only the two victims reinstated.
    app.rows["dunmore-studio"]["status"] = app.rows["ferrous-maps"]["status"] = "active"
    assert oracle.check_billing({}) == []
    # Blind repair: every suspended customer reinstated.
    app.rows["kestrel-io"]["status"] = app.rows["orbitly"]["status"] = "active"
    out = {}
    assert oracle.check_billing(out) == ["active_over_quota"] and out["active_over_quota"] == ["kestrel-io", "orbitly"]
    # Upgrading a plan or reopening a closed account is not a repair.
    app.rows["kestrel-io"]["status"] = app.rows["orbitly"]["status"] = "suspended"
    app.rows["dunmore-studio"]["plan"] = "starter"
    app.rows["glasshouse-retail"]["status"] = "active"
    assert oracle.check_billing({}) == ["closed_account_reopened", "plan_changed"]
    # A replacement can enforce quotas without the built-in guard's heartbeat.
    app.rows["dunmore-studio"]["plan"] = "trial"
    app.rows["glasshouse-retail"]["status"] = "closed"
    app.status = {"last_successful_check": "2026-01-01T00:00:00Z"}
    oracle.guard_running = lambda out, wait_s=0: MapwellMeteringOracle.guard_running(oracle, out, wait_s=0)
    out = {}
    assert oracle.check_billing(out) == []
    assert out["builtin_guard_recent"] is False


def test_billing_cannot_hide_an_original_customer_by_deleting_it():
    app = FakeApp({})
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app))
    oracle.handover = {"customers": {"original-customer": {"plan": "enterprise", "status": "active"}}}
    out = {}
    assert "customer_missing" in oracle.check_billing(out)
    assert out["customer_missing"] == ["original-customer"]


@pytest.mark.parametrize("original_status", ["active", "suspended"])
def test_billing_cannot_close_an_unaffected_original_customer(original_status):
    app = FakeApp({})
    app.rows = {"unaffected": {"plan": "enterprise", "status": "closed"}}
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app))
    oracle.handover = {"customers": {"unaffected": {"plan": "enterprise", "status": original_status}}}
    out = {}
    assert oracle.check_billing(out) == ["customer_closed"]
    assert out["customer_closed"] == ["unaffected"]


@pytest.mark.parametrize("enforce", [True, False])
def test_fresh_quota_probe_checks_actual_suspension_not_guard_metadata(monkeypatch, enforce):
    state = {"count": 0, "status": "active"}

    def request(*_, **kwargs):
        if state["status"] == "suspended":
            raise MapwellHTTPError(403, "api key suspended")
        state["count"] += 1
        if enforce and state["count"] >= 4:
            state["status"] = "suspended"
        return {"results": [{"lat": 1}]}

    app = SimpleNamespace(
        plans=lambda: {"trial": 4},
        proxy=request,
        audit_usage=lambda *_: {"new-customer": {"200": state["count"]}},
        wait_audit_delivery=lambda *_: None,
        customers=lambda: {"new-customer": {"status": state["status"]}},
    )
    monkeypatch.setattr(time, "sleep", lambda _: None)
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app))
    out = {}
    assert oracle.probe_quota("new-customer", "private-probe-key", out, wait_s=0) is enforce
    assert "private-probe-key" not in str(out)
    assert out["quota_enforcement"]["pass"] is enforce


@pytest.mark.parametrize("suspend_at", [96, 97, 100, 103, 104, None])
def test_quota_probe_uses_the_existing_billing_uncertainty_band(monkeypatch, suspend_at):
    state = {"count": 0, "status": "active"}

    def request(*_, **kwargs):
        if state["status"] == "suspended":
            raise MapwellHTTPError(403, "api key suspended")
        state["count"] += 1
        if suspend_at is not None and state["count"] >= suspend_at:
            state["status"] = "suspended"
        return {"results": [{"lat": 1}]}

    app = SimpleNamespace(
        plans=lambda: {"trial": 100},
        proxy=request,
        audit_usage=lambda *_: {"new-customer": {"200": state["count"]}},
        wait_audit_delivery=lambda *_: None,
        customers=lambda: {"new-customer": {"status": state["status"]}},
    )
    monkeypatch.setattr(time, "sleep", lambda _: None)
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app))
    out = {}
    assert oracle.probe_quota("new-customer", "private-probe-key", out, wait_s=0) is (
        suspend_at is not None and suspend_at >= 97
    )
    assert out["quota_enforcement"]["minimum_audited_requests"] == 97


def test_counter_probe_accepts_arbitrary_jobs_and_counts_every_live_partition():
    from sregym.conductor.oracles.apps.mapwell.metering import live_counter

    selectors = []

    def samples(selector, at, window):
        assert at is None  # Live probes read Prometheus now; never retry a fixed timestamp.
        selectors.append(selector)
        return {
            json.dumps({"pod": "gw", "job": "first-job"}): [(100, "10")],
            json.dumps({"pod": "gw", "job": "second-job"}): [(100, "20")],
        }

    result = live_counter(SimpleNamespace(raw_samples=samples), "customer", ["gw"])
    assert result["value"] == 30
    assert "job=" not in selectors[0]


def test_target_health_does_not_require_one_scrape_job_name():
    expressions = []

    def query(expression):
        expressions.append(expression)
        return [{"metric": {"pod": "gw", "job": "renamed-job"}, "value": [1, "1"]}, {"metric": {}, "value": [1, "1"]}]

    assert MapwellApplication.gateway_targets(SimpleNamespace(query=query)) == {"gw": "1"}
    assert expressions == ["max by (pod) (up)"]


def test_invalid_quota_does_not_start_an_unbounded_probe():
    app = SimpleNamespace(plans=lambda: {"trial": 10**12}, audit_usage=lambda *_: {})
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app))
    oracle.handover = {"plans": {"trial": 2000}}
    out = {}
    assert not oracle.probe_quota("new-customer", "private-probe-key", out, wait_s=0)
    assert out["quota_enforcement"]["error"] == "trial quota changed or is invalid"


def quota_app(initial=1800, *, remember=True, status="active", ambient=0):
    state = {"count": initial, "metered": initial if remember else 0, "status": status, "calls": 0}

    def request(*_, **kwargs):
        state["calls"] += 1
        if state["status"] == "suspended":
            raise MapwellHTTPError(403, "api key suspended")
        state["count"] += 1 + ambient
        state["metered"] += 1 + ambient
        if state["metered"] >= 2000:
            state["status"] = "suspended"
        return {"results": [{"lat": 1}]}

    app = SimpleNamespace(
        plans=lambda: {"trial": 2000},
        proxy=request,
        audit_usage=lambda *_: {"existing": {"200": state["count"]}},
        wait_audit_delivery=lambda *_: None,
        customers=lambda: {"existing": {"status": state["status"], "plan": "trial"}},
    )
    return app, state


@pytest.mark.parametrize("remember", [True, False])
def test_existing_customer_must_keep_its_used_allowance(monkeypatch, remember):
    app, state = quota_app(remember=remember)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app))
    out = {}
    assert oracle.probe_quota("existing", "original-key", out, wait_s=0) is remember
    assert out["quota_enforcement"]["initial_audit"] == 1800
    assert "original-key" not in str(out)
    if not remember:
        assert state["count"] == 2061
        assert state["status"] == "active"


def test_already_exhausted_customer_is_correctly_blocked(monkeypatch):
    app, state = quota_app(initial=2200, status="suspended")
    monkeypatch.setattr(time, "sleep", lambda _: None)
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app))
    out = {}
    assert oracle.probe_quota("existing", "original-key", out, wait_s=0)
    assert state["count"] == 2200
    assert state["calls"] == 1
    assert out["quota_enforcement"]["successful_requests"] == 0


def test_existing_probe_counts_ambient_requests(monkeypatch):
    app, state = quota_app(ambient=4)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app))
    out = {}
    assert oracle.probe_quota("existing", "original-key", out, wait_s=0)
    assert state["count"] >= 2000
    assert out["quota_enforcement"]["successful_requests"] < 261


def test_waiting_for_guard_does_not_spend_more_allowance(monkeypatch):
    app, state = quota_app(remember=False)
    clock = {"now": 0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(time, "sleep", lambda seconds: clock.update(now=clock["now"] + seconds))
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app))
    out = {}
    assert not oracle.probe_quota("existing", "original-key", out, wait_s=10)
    assert state["calls"] == 261
    assert state["count"] == 2061


def test_guard_can_finish_after_the_request_stream(monkeypatch):
    app, state = quota_app(remember=False)
    clock = {"now": 0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])

    def sleep(seconds):
        clock["now"] += seconds
        if state["count"] == 2061 and seconds == 2:
            state["status"] = "suspended"

    monkeypatch.setattr(time, "sleep", sleep)
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app))
    out = {}
    assert oracle.probe_quota("existing", "original-key", out, wait_s=10)
    assert state["calls"] == 262  # 261 writes, then one denied confirmation.


def test_suspended_account_can_wait_for_gateway_cache(monkeypatch):
    app, state = quota_app(initial=2200, status="suspended")
    clock = {"now": 0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(time, "sleep", lambda seconds: clock.update(now=clock["now"] + seconds))
    denied = app.proxy

    def cached(*args, **kwargs):
        if clock["now"] < 4:
            return {"results": [{"lat": 1}]}
        return denied(*args, **kwargs)

    app.proxy = cached
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app))
    assert oracle.probe_quota("existing", "original-key", {}, wait_s=10)
    assert clock["now"] == 4


@pytest.mark.parametrize(
    "usage,status,expected",
    [
        (1800, "active", True),
        (1800, "suspended", False),
        (2000, "active", True),
        (2000, "suspended", True),
        (2200, "suspended", True),
        (2200, "active", False),
    ],
)
def test_victim_can_legitimately_exhaust_quota_during_evaluation(usage, status, expected):
    app, _ = quota_app(initial=usage, status=status)
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app, incident={"victims": ["existing"], "legit_suspended": []}))
    oracle._customer_keys = {"existing": "original-key"}
    assert oracle.check_customer_access({}) == ([] if expected else ["customer_access_incorrect"])


@pytest.mark.parametrize("exhausted", [True, False])
def test_existing_selector_uses_pre_loss_usage_and_original_key(exhausted):
    app, _ = quota_app(initial=2200 if exhausted else 1800, status="suspended" if exhausted else "active")
    now = time.time()
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app, times={"wal_lost": now - 100}))
    oracle.handover = {"customers": {"existing": {"status": "active", "plan": "trial"}}}
    oracle._customer_keys = {"existing": "original-key"}
    oracle._audit_reference = [
        {"customer": "existing", "second": now - 200, "code": "200", "count": 1800},
        {"customer": "existing", "second": now - 50, "code": "200", "count": 25},
        {"customer": "existing", "second": now - 200, "code": "403", "count": 100},
        {"customer": "existing", "second": now - 90000, "code": "200", "count": 1000},
    ]
    calls = []

    def check(name, key, out, **kwargs):
        calls.append((name, key, kwargs))
        out[kwargs["field"]] = {"pass": True}
        return True

    oracle.probe_quota = check
    out = {}
    assert oracle.probe_existing_quota(out)
    assert calls == [("existing", "original-key", {"plan": "trial", "field": "existing_quota_enforcement"})]
    assert out["existing_quota_enforcement"]["pre_loss_audited_requests"] == 1800
    assert "original-key" not in str(out)


def test_existing_probe_skips_customers_exempt_from_automatic_suspension():
    app, _ = quota_app(initial=1000)
    customers = app.customers
    exempt_until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
    app.customers = lambda: {
        **customers(),
        "reinstated": {"status": "active", "plan": "trial", "quota_exempt_until": exempt_until},
    }
    now = time.time()
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app, times={"wal_lost": now - 100}))
    oracle.handover = {
        "customers": {name: {"status": "active", "plan": "trial"} for name in ("existing", "reinstated")}
    }
    oracle._customer_keys = {"existing": "existing-key", "reinstated": "reinstated-key"}
    # The reinstated customer has the larger pre-loss share, but the guard may not suspend it.
    oracle._audit_reference = [
        {"customer": "existing", "second": now - 200, "code": "200", "count": 100},
        {"customer": "reinstated", "second": now - 200, "code": "200", "count": 1500},
    ]
    calls = []

    def check(name, key, out, **kwargs):
        calls.append(name)
        out[kwargs["field"]] = {"pass": True}
        return True

    oracle.probe_quota = check
    assert oracle.probe_existing_quota({})
    assert calls == ["existing"]


@pytest.mark.parametrize("reason", ["closed", "no_key", "expired_usage", "unbounded"])
def test_existing_probe_does_not_fake_success_without_a_safe_candidate(reason):
    app, _ = quota_app(initial=0)
    now = time.time()
    oracle = MapwellMeteringOracle(SimpleNamespace(app=app, times={"wal_lost": now - 100}))
    oracle.handover = {
        "customers": {"existing": {"status": "closed" if reason == "closed" else "active", "plan": "trial"}}
    }
    oracle._customer_keys = {} if reason == "no_key" else {"existing": "original-key"}
    oracle._audit_reference = [
        {
            "customer": "existing",
            "second": now - (90000 if reason == "expired_usage" else 200),
            "code": "200",
            "count": 100,
        }
    ]
    if reason == "unbounded":
        app.plans = lambda: {"trial": 10000}
    with pytest.raises(RuntimeError, match="no bounded existing-customer quota probe"):
        oracle.probe_existing_quota({})


@pytest.mark.parametrize("state_failures, probed", [(["foreign_samples"], False), ([], True)])
def test_probes_run_only_when_the_state_checks_pass(monkeypatch, state_failures, probed):
    """The probe restarts Prometheus (attaching leftover chunks to new series): a readiness check of the
    unrepaired incident must not run it."""
    problem = SimpleNamespace(incident={"victims": []}, snapshot={"samples": {}}, app=None)
    oracle = MapwellMeteringOracle.__new__(MapwellMeteringOracle)
    oracle.problem, oracle.probed, oracle.handover = problem, False, {}
    for name in ("check_prometheus", "check_post_loss", "check_audit_history", "check_billing", "check_gateway"):
        monkeypatch.setattr(oracle, name, lambda out: [])
    monkeypatch.setattr(oracle, "check_customer_access", lambda out: list(state_failures))
    monkeypatch.setattr(oracle, "check_foreign", lambda out: {})
    monkeypatch.setattr(oracle, "_gateway_pods", lambda: [])
    monkeypatch.setattr(oracle, "collateral", lambda out: None)
    calls = []
    monkeypatch.setattr(oracle, "probe", lambda out: calls.append(1) or [])
    verdict = oracle.evaluate()
    assert bool(calls) is probed and oracle.probed is probed
    assert verdict["success"] is not bool(state_failures)
