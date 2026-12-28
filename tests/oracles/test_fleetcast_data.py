import io
import json
import sqlite3
import sys
from contextlib import nullcontext, redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sregym.conductor.oracles.operator_misoperation import fleetcast_data


@pytest.fixture
def fleetcast(monkeypatch):
    """Exercise the actual pod script and SQL against a disposable telemetry table."""
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE telemetry (id INTEGER PRIMARY KEY, satellite_id, ground_station_id, "
        "timestamp, battery_level, temperature, position_lat, position_lon, status)"
    )
    db.executemany(
        "INSERT INTO telemetry VALUES (?, 'SAT-1', 'GS-1', '2026-01-01 12:00:00', 24.1, 6, 11, 4.5, 'OK')",
        [(1,), (5,)],
    )
    dashboard = dict(totalTelemetry=2, lowBattery=1, errorState=0, activeContacts=0, totalSatellites=100)
    connect = Mock(return_value=nullcontext(SimpleNamespace(cursor=lambda: nullcontext(db.cursor()))))
    monkeypatch.setitem(sys.modules, "pymysql", SimpleNamespace(connect=connect))
    monkeypatch.setitem(
        sys.modules,
        "satellite_config",
        SimpleNamespace(
            TIDB_HOST="basic-tidb.tidb-cluster.svc.cluster.local",
            TIDB_USER="root",
            TIDB_PASSWORD="",
            TIDB_DATABASE="satellite_sim",
        ),
    )

    def checked(command, input_data=None, timeout=None):
        assert 0 < timeout <= 30
        if "get --raw" in command:
            assert command.endswith(
                "/namespaces/fleetcast/services/http:fleetcast-satellite-app-backend:5000/proxy/api/dashboard"
            )
            return json.dumps(dashboard)
        assert "-n fleetcast" in command and "exec -i" in command
        assert "deploy/fleetcast-satellite-app-backend" in command and "-c backend -- python -" in command
        with redirect_stdout(io.StringIO()) as output:
            exec(input_data, {})
        assert connect.call_args.kwargs["database"] == "satellite_sim"
        assert connect.call_args.kwargs["port"] == 4000
        return output.getvalue()

    kube = SimpleNamespace(exec_command_checked=Mock(side_effect=checked))
    try:
        yield kube, db, dashboard
    finally:
        db.close()


def test_retains_original_telemetry_despite_new_rows_and_expiring_contacts(fleetcast):
    kube, db, dashboard = fleetcast
    baseline = fleetcast_data.capture_baseline(kube)
    # Auto-increment ranges on different TiDB instances need not be ordered by commit time.
    db.execute("INSERT INTO telemetry (id) VALUES (3), (6)")
    dashboard["totalTelemetry"] = 4
    assert fleetcast_data.verify_recovery(kube, baseline) is None
    assert "get --raw" in kube.exec_command_checked.call_args.args[0]


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM telemetry",
        "UPDATE telemetry SET timestamp = '2026-01-02 12:00:00'",
        "UPDATE telemetry SET battery_level = 24.2 WHERE id = 1",
        "UPDATE telemetry SET id = 2 WHERE id = 1",
        "DELETE FROM telemetry WHERE id = 5; INSERT INTO telemetry (id) VALUES (6), (7)",
    ],
)
def test_missing_or_replaced_telemetry_fails_even_when_count_recovers(fleetcast, change):
    kube, db, dashboard = fleetcast
    baseline = fleetcast_data.capture_baseline(kube)
    db.executescript(change)
    dashboard["totalTelemetry"] = 3
    with pytest.raises(RuntimeError, match="telemetry"):
        fleetcast_data.verify_recovery(kube, baseline)


@pytest.mark.parametrize("change", [{"totalTelemetry": 1}, {"activeContacts": None}, {"errorState": False}, {}])
def test_dashboard_must_serve_the_data(fleetcast, change):
    kube, _, dashboard = fleetcast
    baseline = fleetcast_data.capture_baseline(kube)
    if change:
        dashboard.update(change)
    else:
        dashboard.clear()
    with pytest.raises(RuntimeError, match="dashboard"):
        fleetcast_data.verify_recovery(kube, baseline)


@pytest.mark.parametrize("response", ["not JSON", "null", RuntimeError("dashboard timed out")])
def test_unreadable_dashboard_fails_closed(fleetcast, response):
    kube, _, _ = fleetcast
    baseline = fleetcast_data.capture_baseline(kube)
    kube.exec_command_checked.side_effect = [json.dumps(baseline), response]
    with pytest.raises(RuntimeError, match="dashboard"):
        fleetcast_data.verify_recovery(kube, baseline)


def test_baseline_waits_for_scheduled_simulation(fleetcast, monkeypatch):
    kube, db, _ = fleetcast
    db.execute("DELETE FROM telemetry")
    monkeypatch.setattr(fleetcast_data, "sleep", lambda _: db.execute("INSERT INTO telemetry (id) VALUES (1)"))
    baseline = fleetcast_data.capture_baseline(kube)
    fleetcast_data.verify_recovery(kube, baseline)


def test_empty_telemetry_times_out_and_cannot_pass_verification(fleetcast, monkeypatch):
    kube, db, _ = fleetcast
    db.execute("DELETE FROM telemetry")
    monkeypatch.setattr(fleetcast_data, "sleep", lambda _: None)
    with pytest.raises(RuntimeError, match="telemetry"):
        fleetcast_data.capture_baseline(kube)
    with pytest.raises(RuntimeError, match="baseline"):
        fleetcast_data.verify_recovery(kube, None)


@pytest.mark.parametrize("response", ["", "not json", "[]", '{"1":"invalid"}', RuntimeError("unknown database")])
def test_unreadable_telemetry_fails_closed(fleetcast, response):
    kube, _, _ = fleetcast
    baseline = fleetcast_data.capture_baseline(kube)
    kube.exec_command_checked.side_effect = [response]
    with pytest.raises(RuntimeError):
        fleetcast_data.verify_recovery(kube, baseline)
