"""Read-only FleetCast checks for the TiDB storage recovery oracle."""

import json
import re
from time import sleep

_TELEMETRY = "kubectl -n fleetcast exec -i deploy/fleetcast-satellite-app-backend -c backend -- python -"
_DASHBOARD = "kubectl get --raw /api/v1/namespaces/fleetcast/services/http:fleetcast-satellite-app-backend:5000/proxy/api/dashboard"

# Run in the backend image, using its own connection settings. FleetCast
# expires contact_windows, but only appends to telemetry. Return fingerprints
# rather than the telemetry itself; new TiDB IDs may fill gaps in old ranges.
_PROBE = """
import hashlib
import json
import ssl

import pymysql
from satellite_config import TIDB_DATABASE, TIDB_HOST, TIDB_PASSWORD, TIDB_USER

with pymysql.connect(
    host=TIDB_HOST, port=4000, user=TIDB_USER, password=TIDB_PASSWORD, database=TIDB_DATABASE,
    ssl={"ca": "/app/tidb-ca.pem", "check_hostname": True, "verify_mode": ssl.CERT_REQUIRED},
    connect_timeout=5, read_timeout=10,
) as db, db.cursor() as cursor:
    cursor.execute(
        "SELECT id, satellite_id, ground_station_id, timestamp, battery_level, temperature, "
        "position_lat, position_lon, status FROM telemetry ORDER BY id"
    )
    print(json.dumps({row[0]: hashlib.sha256(json.dumps(row, default=str).encode()).hexdigest() for row in cursor}))
"""


def _read_telemetry(kubectl) -> dict[str, str]:
    try:
        rows = json.loads(kubectl.exec_command_checked(_TELEMETRY, input_data=_PROBE, timeout=20))
    except ValueError as exc:
        raise RuntimeError("Invalid FleetCast telemetry response") from exc
    if not isinstance(rows, dict) or not all(
        key.isdecimal() and isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value)
        for key, value in rows.items()
    ):
        raise RuntimeError("Invalid FleetCast telemetry fingerprints")
    return rows


def capture_baseline(kubectl) -> dict[str, str]:
    """Wait for FleetCast's scheduled simulation (every 10s) to populate the new schema."""
    for attempt in range(7):
        if attempt:
            sleep(5)
        if rows := _read_telemetry(kubectl):
            return rows
    raise RuntimeError("FleetCast telemetry remained empty before fault injection")


def verify_recovery(kubectl, baseline: dict[str, str]) -> None:
    """Require every original telemetry row and a functioning database-backed dashboard."""
    if not baseline:
        raise RuntimeError("Missing FleetCast baseline")
    rows = _read_telemetry(kubectl)
    if not baseline.items() <= rows.items():
        raise RuntimeError("Original FleetCast telemetry is missing or changed")

    try:
        dashboard = json.loads(kubectl.exec_command_checked(_DASHBOARD, timeout=15))
    except ValueError as exc:
        raise RuntimeError("Invalid FleetCast dashboard response") from exc
    fields = ("totalTelemetry", "totalSatellites", "lowBattery", "errorState", "activeContacts")
    if not isinstance(dashboard, dict) or not all(
        type(dashboard.get(key)) is int and dashboard[key] >= 0 for key in fields
    ):
        raise RuntimeError("Invalid FleetCast dashboard counters")
    if dashboard["totalTelemetry"] < len(rows):
        raise RuntimeError("FleetCast dashboard does not reflect recovered telemetry")
