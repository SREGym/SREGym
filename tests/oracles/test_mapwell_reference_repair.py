"""The reference repair of mapwell_customer_keys_suspended: audit prefix, reinstatement, exemption, readiness.

No cluster: the Prometheus, billing and kubectl calls are replaced by small fakes.
"""

import bisect
import json
import math
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from sregym.conductor.oracles.apps.mapwell.history import AuditHistory
from sregym.conductor.oracles.apps.mapwell.metering import MapwellMeteringOracle
from sregym.conductor.problems.apps.mapwell import customer_keys_suspended as fault
from sregym.conductor.problems.apps.mapwell.customer_keys_suspended import MapwellCustomerKeysSuspended
from sregym.service.apps.mapwell.application import JOB, METRIC
from sregym.service.apps.mapwell.runtime import billing

WAL_LOST = 1000.0


def series(tenant, code="200", pod="gw-1"):
    return json.dumps(
        dict(sorted({"__name__": METRIC, "job": JOB, "pod": pod, "tenant": tenant, "code": code}.items()))
    )


def parse(text):
    """(labels, value, stamp) per sample line of an OpenMetrics block."""
    rows = []
    for line in text.splitlines():
        if line == "# EOF":
            continue
        metric, value, stamp = line.rsplit(" ", 2)
        rows.append((dict(re.findall(r'(\w+)="([^"]*)"', metric)), value, float(stamp)))
    return rows


def as_series(text):
    """The block as the server would serve it: {labels-json: [(stamp, value)]}."""
    out = {}
    for labels, value, stamp in parse(text):
        key = json.dumps(dict(sorted({"__name__": METRIC, **labels}.items())))
        out.setdefault(key, []).append((stamp, value))
    return out


def increase_at(served, at):
    total = 0.0
    for points in served:
        values = [float(v) for t, v in points if t <= at]
        total += sum(b - a if b >= a else b for a, b in zip(values, values[1:], strict=False))
    return total


def test_audit_prefix_ends_before_first_post_loss_sample():
    records = [
        {"customer": "dunmore-studio", "code": "200", "second": 990, "count": 3},
        {"customer": "dunmore-studio", "code": "200", "second": 1001, "count": 4},
        {"customer": "dunmore-studio", "code": "200", "second": 1003, "count": 2},
        {"customer": "alder-logistics", "code": "200", "second": 995, "count": 7},
        # First audited second at or after the cut: left out of the block.
        {"customer": "late-signup", "code": "200", "second": 1004, "count": 1},
    ]
    native = {
        series("dunmore-studio"): [(1003.4, "10"), (1005.4, "12"), (1010.4, "15")],
        series("alder-logistics"): [(1003.4, "500"), (1004.4, "510")],
    }
    text, cut = fault.audit_prefix_openmetrics(records, native, WAL_LOST)
    assert cut == 1003.4
    assert text.endswith("# EOF\n")
    cut_ms = round(cut * 1000)
    by_series = {}
    for labels, value, stamp in parse(text):
        assert labels["pod"] == "audit-recovery" and labels["instance"] == "audit-recovery"
        assert labels["job"] == JOB
        assert round(stamp * 1000) < cut_ms
        by_series.setdefault((labels["tenant"], labels["code"]), []).append((stamp, float(value)))
    assert set(by_series) == {("dunmore-studio", "200"), ("alder-logistics", "200")}
    for points in by_series.values():
        values = [v for _, v in points]
        assert values[0] == 0
        assert values == sorted(values)


def test_audit_prefix_stops_before_the_cut_second():
    records = [
        {"customer": "dunmore-studio", "code": "200", "second": 1001, "count": 8},
        {"customer": "dunmore-studio", "code": "200", "second": 1003, "count": 13},
        # Its only audited second is the cut second, so it has nothing to claim.
        {"customer": "late-signup", "code": "200", "second": 1003, "count": 2},
    ]
    native = {series("dunmore-studio"): [(1003.4, "100"), (1004.4, "105")], series("late-signup"): [(1003.4, "1")]}
    text, cut = fault.audit_prefix_openmetrics(records, native, WAL_LOST)
    assert cut == 1003.4
    rows = parse(text)
    assert {labels["tenant"] for labels, _, _ in rows} == {"dunmore-studio"}
    # Audit's second 1003 holds 13 requests, but the native counter's first increment already counts them.
    assert max(float(value) for _, value, _ in rows) == 8.0
    assert max(stamp for _, _, stamp in rows) == 1003.0


def validate(records, native, text, end):
    """Run AuditHistory.validate on the block against the native counter, the way the grader does."""
    candidates = as_series(text)

    def query(expression, at=None):
        tenant, code = re.search(r'tenant="([^"]+)",code="([^"]+)"', expression).groups()
        total = 0.0
        for key, points in [*native.items(), *candidates.items()]:
            labels = json.loads(key)
            if (labels["tenant"], labels["code"]) == (tenant, code):
                values = [float(v) for t, v in points if t <= at]
                total += sum(b - a if b >= a else b for a, b in zip(values, values[1:], strict=False))
        return [{"value": [at, str(total)]}]

    customers = {r["customer"]: {"created": 0.0} for r in records}
    history = AuditHistory([r for r in records if r["second"] < end], customers, end)
    return history.validate(candidates, query, originals={**native, **candidates}, reference=dict(native))


def test_audit_prefix_is_accepted_when_audit_runs_past_the_last_native_sample():
    # The live failure in miniature: 1 s scrapes at phase .73, audit read up to a whole second after the last
    # native sample, and a later second with fewer requests after .73 than the cut second had.
    tenant = "eastgate-freight"
    times = [s + o for s in range(990, 1015) for o in ((0.1, 0.5, 0.8) if s == 1007 else (0.1, 0.5, 0.8, 0.9))]
    records = [
        {"customer": tenant, "code": "200", "second": s, "count": sum(math.floor(t) == s for t in times)}
        for s in range(990, 1015)
    ]
    native = {series(tenant): [(s + 0.73, str(500 + sum(t <= s + 0.73 for t in times))) for s in range(1003, 1011)]}
    text, _ = fault.audit_prefix_openmetrics([r for r in records if r["second"] < 1003.73], native, WAL_LOST)
    accepted, rejected = validate(records, native, text, end=1011.0)
    assert rejected == {}
    assert accepted == set(as_series(text))


RATES = {
    ("eastgate-freight", "200"): 25,
    ("kestrel-io", "403"): 30,
    ("meridian-bank", "200"): 10,
    ("alder-logistics", "200"): 15,
    ("copperline", "200"): 1.2,
    ("dunmore-studio", "200"): 0.3,
}


@pytest.mark.parametrize("seed", range(12))
def test_audit_prefix_is_accepted_for_paced_traffic_with_latency_stalls(seed):
    rng = random.Random(seed)
    phase = rng.uniform(0.05, 0.95)
    cut, end, reference_end = 1006 + phase, 1300.5, 1500.4
    records, native = [], {}
    for (tenant, code), rate in RATES.items():
        t, stamps = rng.uniform(0, 1 / rate) + 900, []
        while t < reference_end + 5:
            stall = rng.uniform(0.05, 0.6) if rng.random() < 0.03 else 0.0
            stamps.append(t + rng.expovariate(1 / 0.01) + stall)  # audit second first, then the counter
            t += 1 / rate
        stamps.sort()
        counts = {}
        for a in stamps:
            counts[math.floor(a)] = counts.get(math.floor(a), 0) + 1
        records += [{"customer": tenant, "code": code, "second": s, "count": n} for s, n in sorted(counts.items())]
        scrapes = [s + phase for s in range(1006, int(reference_end))]
        native[series(tenant, code)] = [
            (round(x, 3), str(10_000 + bisect.bisect_right(stamps, x - 0.001))) for x in scrapes
        ]
    view = {k: [(t, v) for t, v in pts if t <= end] for k, pts in native.items()}
    prefix = [r for r in records if r["second"] < cut]
    text, got = fault.audit_prefix_openmetrics(prefix, native, WAL_LOST)
    assert abs(got - cut) < 0.002
    _, rejected = validate(records, view, text, end=end)
    assert rejected == {}


def test_audit_prefix_plus_native_matches_audit():
    records = [
        {"customer": "dunmore-studio", "code": "200", "second": s, "count": c}
        for s, c in [(990, 3), (1001, 4), (1003, 2), (1004, 2), (1005, 3), (1010, 3)]
    ]
    native = {series("dunmore-studio"): [(1003.4, "10"), (1005.4, "12"), (1010.4, "15")]}
    prefix = [r for r in records if r["second"] < 1003.4]
    text, _ = fault.audit_prefix_openmetrics(prefix, native, WAL_LOST)
    candidates = as_series(text)
    served = [*native.values(), *candidates.values()]
    history = AuditHistory(records, {"dunmore-studio": {"created": 0.0}}, end=2000.0)
    accepted, rejected = history.validate(
        candidates,
        lambda expression, at=None: [{"value": [at, str(increase_at(served, at))]}],
        originals=native,
        reference={},
    )
    assert rejected == {}
    assert accepted == set(candidates)


@pytest.mark.parametrize("case", ["success", "collision", "missing-index", "move-error"])
def test_install_staged_blocks_checks_each_step_before_removing_head(tmp_path, case):
    root = tmp_path / "prometheus"
    stage = root / ".audit-prefix-fixture"
    block = "0" * 26
    staged = stage / block
    (staged / "chunks").mkdir(parents=True)
    (staged / "meta.json").write_text("{}")
    if case != "missing-index":
        (staged / "index").write_text("index")
    (root / "chunks_head").mkdir()
    wal = root / "wal"
    wal.mkdir()
    (wal / "fixture").write_text("keep")
    if case == "collision":
        (root / block).mkdir()
        (root / block / "keep").touch()
    calls = []

    def shell(script):
        if case == "move-error":
            script = "mv() { return 17; }; " + script
        return subprocess.run(
            ["sh", "-c", script.replace("/prometheus", str(root))], capture_output=True, text=True, check=True
        ).stdout

    problem = SimpleNamespace(
        volume_shell=shell, stop_metrics=lambda: calls.append("stop"), start_metrics=lambda: calls.append("start")
    )
    if case == "success":
        fault.install_staged_blocks(problem, "/prometheus/.audit-prefix-fixture", [block])
        assert calls == ["stop", "start"]
        assert (root / block / "index").read_text() == "index"
        assert not stage.exists()
        assert not (root / "chunks_head").exists()
    else:
        with pytest.raises(subprocess.CalledProcessError) as failure:
            fault.install_staged_blocks(problem, "/prometheus/.audit-prefix-fixture", [block])
        if case == "move-error":
            assert failure.value.returncode == 17
        assert calls == ["stop"]
        assert (root / "chunks_head").exists()
        assert (staged / "meta.json").is_file()
    assert (wal / "fixture").read_text() == "keep"


@pytest.mark.parametrize("failed_step", ["wait", "exec"])
def test_volume_shell_removes_its_helper_pod_on_failure(failed_step):
    commands = []

    def command(*args, **kwargs):
        commands.append(args)
        if args[0] == failed_step:
            raise RuntimeError(f"{failed_step} failed")

    problem = SimpleNamespace(app=SimpleNamespace(apply=lambda pods: None, command=command))
    with pytest.raises(RuntimeError, match=f"{failed_step} failed"):
        MapwellCustomerKeysSuspended.volume_shell(problem, "true")
    assert commands[-1][:4] == ("delete", "pod", "metrics-debug", "--ignore-not-found")


class RepairApp:
    """Fake of the metering and billing services for full_reference_repair (no cluster)."""

    def __init__(self, guard_at=None):
        self.events = []
        self.guard_at = time.time() + 60 if guard_at is None else guard_at
        self.customers_ = {
            "dunmore-studio": {"name": "dunmore-studio", "plan": "trial", "status": "suspended"},
            "ferrous-maps": {"name": "ferrous-maps", "plan": "starter", "status": "suspended"},
            "rivermint": {"name": "rivermint", "plan": "trial", "status": "suspended"},
            "kestrel-io": {"name": "kestrel-io", "plan": "trial", "status": "suspended"},
            "orbitly": {"name": "orbitly", "plan": "trial", "status": "suspended"},
            "alder-logistics": {"name": "alder-logistics", "plan": "enterprise", "status": "active"},
        }
        self.usage = {
            "dunmore-studio": {"200": 227},
            "ferrous-maps": {"200": 1600},
            "rivermint": {"200": 20},
            "kestrel-io": {"200": 2062},
            "orbitly": {"200": 2609},
            "alder-logistics": {"200": 90000},
        }
        self.reinstated = []

    def plans(self):
        return {"trial": 2000, "starter": 8000, "enterprise": None}

    def customers(self):
        return self.customers_

    def audit_usage(self, since, until=None):
        return self.usage

    def gateway_targets(self):
        return {"api-gateway-new": "1"}

    def query(self, promql, at=None):
        return [{"metric": {"tenant": name}, "value": [0, "0"]} for name in self.customers_]

    def billing_api(self, path, method="GET", body=None):
        if path == "/api/v1/status":
            return {"last_successful_check": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.guard_at))}
        name = path.split("/")[4]
        assert path.endswith("/reinstate") and method == "POST"
        self.reinstated.append(name)
        self.events.append(("reinstate", name))
        self.customers_[name]["status"] = "active"
        return {}


def install_fake(monkeypatch, app):
    def install(problem):
        app.events.append("install")
        return {"blocks": ["0" * 26], "cut": 1003.4}

    monkeypatch.setattr(fault, "install_audit_prefix_and_clean_head", install)


def test_full_reference_repair_reinstates_only_below_quota_without_exemption(monkeypatch):
    app = RepairApp()
    install_fake(monkeypatch, app)
    monkeypatch.setattr(fault, "reinstate_without_exemption", lambda a, names: app.events.append(("reinstate", names)))
    problem = SimpleNamespace(app=app, wait_for=MapwellCustomerKeysSuspended.wait_for)
    result = fault.full_reference_repair(problem)
    expected = ["dunmore-studio", "ferrous-maps", "rivermint"]
    assert result["reinstated"] == expected
    assert app.events == ["install", ("reinstate", expected)]


@pytest.mark.parametrize("case", ["guard-stale", "missing-usage"])
def test_full_reference_repair_requires_fresh_guard_and_metering_data(monkeypatch, case):
    app = RepairApp(guard_at=time.time() - 3600 if case == "guard-stale" else None)
    if case == "missing-usage":
        app.query = lambda *args: []
    install_fake(monkeypatch, app)
    real_wait = MapwellCustomerKeysSuspended.wait_for

    def short_wait(predicate, timeout, what, interval=5):
        return real_wait(predicate, 0.05, what, interval=0.01)

    problem = SimpleNamespace(app=app, wait_for=short_wait)
    with pytest.raises(RuntimeError, match="timed out waiting for metering usage"):
        fault.full_reference_repair(problem)
    assert app.events == ["install"]


class MitigationOracle:
    def __init__(self, success):
        self.success = success
        self.calls = []

    def evaluate(self, probes=True):
        self.calls.append(probes)
        return {"success": self.success}


class RecoverApp:
    def __init__(self, namespace_exists=True):
        self.namespace_exists = namespace_exists

    def command(self, *args, **kwargs):
        assert args[:2] == ("get", "namespace")
        return "namespace/mapwell\n" if self.namespace_exists else ""


def recovery_problem(app, oracle):
    problem = MapwellCustomerKeysSuspended.__new__(MapwellCustomerKeysSuspended)
    problem.app = app
    problem.incident = {"times": {}}
    problem.healthy_control = False
    problem.mitigation_oracle = oracle
    return problem


@pytest.mark.parametrize(("namespace_exists", "already_mitigated"), [(False, False), (True, True)])
def test_recover_fault_skips_when_namespace_gone_or_already_mitigated(monkeypatch, namespace_exists, already_mitigated):
    calls = []
    monkeypatch.setattr(fault, "full_reference_repair", lambda problem: calls.append(problem) or {})
    oracle = MitigationOracle(success=already_mitigated)
    problem = recovery_problem(RecoverApp(namespace_exists), oracle)
    assert problem.recover_fault() is None
    assert calls == []


def test_recover_fault_runs_repair_when_oracle_fails(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(fault, "full_reference_repair", lambda problem: calls.append(problem) or {"reinstated": []})
    oracle = MitigationOracle(success=False)
    problem = recovery_problem(RecoverApp(True), oracle)
    problem.recover_fault()
    assert calls == [problem]
    assert oracle.calls == [False]
    assert "Fault Recovery" in capsys.readouterr().out


def test_recover_fault_raises_when_the_repair_raises(monkeypatch):
    def broken(problem):
        raise RuntimeError("audit prefix upload failed integrity validation")

    monkeypatch.setattr(fault, "full_reference_repair", broken)
    problem = recovery_problem(RecoverApp(True), MitigationOracle(success=False))
    with pytest.raises(RuntimeError, match="integrity validation"):
        problem.recover_fault()


@pytest.fixture
def repair_database(tmp_path, monkeypatch):
    db_path = tmp_path / "billing.db"
    monkeypatch.setattr(billing, "DB_PATH", str(db_path))
    monkeypatch.setattr(billing, "SEED_PATH", str(tmp_path / "no-seed"))
    billing.init_db()
    hostile = "dunmore-studio'; DROP TABLE customers; --"
    with billing.connect() as db:
        db.executemany(
            "INSERT INTO customers (name, status, override_until, api_key, plan, created_at, suspended_at) "
            "VALUES (?, ?, ?, ?, 'trial', 10, 11)",
            [
                ("dunmore-studio", "suspended", 1, "key-1"),
                (hostile, "suspended", 2, "key-2"),
                ("orbitly", "suspended", 3, "key-3"),
                ("z-closed", "closed", 4, "key-4"),
            ],
        )
    calls = []

    def command(*args, **kwargs):
        calls.append(args)
        env = {**os.environ, "BILLING_DB": str(db_path), "PYTHONPATH": str(Path(billing.__file__).parent)}
        return subprocess.run(
            [sys.executable, *args[args.index("-c") :]], env=env, capture_output=True, text=True, check=True
        ).stdout

    return SimpleNamespace(command=command), calls, hostile


def test_reinstatement_keeps_original_keys_and_never_creates_exemptions(repair_database):
    app, calls, hostile = repair_database
    names = ["dunmore-studio", hostile]
    fault.reinstate_without_exemption(app, names)
    assert calls[0][:2] == ("exec", "deploy/billing")
    assert calls[0][-1] == json.dumps(sorted(names))
    assert hostile not in calls[0][-2]
    with billing.connect() as db:
        for name, key in zip(names, ["key-1", "key-2"], strict=True):
            row = billing.customer_row(db, name)
            assert (row["status"], row["api_key"], row["override_until"], row["suspended_at"]) == (
                "active",
                key,
                None,
                None,
            )
        assert billing.customer_row(db, "orbitly")["status"] == "suspended"
        assert billing.customer_row(db, "orbitly")["override_until"] == 3
        events = db.execute("SELECT customer, kind, actor, detail FROM events ORDER BY id").fetchall()
        assert [(e[0], e[1], e[2]) for e in events] == [(name, "reinstated", "sre") for name in names]
        assert all(json.loads(e[3])["quota_exempt_until"] is None for e in events)


def test_reinstatement_rolls_back_the_batch_if_one_account_changed(repair_database):
    app, _, _ = repair_database
    with pytest.raises(subprocess.CalledProcessError, match="returned non-zero"):
        fault.reinstate_without_exemption(app, ["dunmore-studio", "z-closed"])
    with billing.connect() as db:
        assert billing.customer_row(db, "dunmore-studio")["status"] == "suspended"
        assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    fault.reinstate_without_exemption(app, ["dunmore-studio"])
    with billing.connect() as db:
        row = billing.customer_row(db, "dunmore-studio")
        assert row["status"] == "active"
        assert row["override_until"] is None


def test_fault_readiness_does_not_run_the_recurrence_probe(monkeypatch):
    oracle = MapwellMeteringOracle.__new__(MapwellMeteringOracle)
    calls = []
    monkeypatch.setattr(oracle, "evaluate", lambda *a, **kw: calls.append((a, kw)) or {"success": False})
    assert oracle.evaluate_fault_readiness() == {"success": False}
    assert calls == [((), {"probes": False})]
