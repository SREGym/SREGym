"""Fixer-visible telemetry signals used by the observability gate.

The DeathStarBench apps export no span metrics, so the golden-signal alerts
rarely fire for them. Besides new Prometheus alerts, the gate therefore
accepts a clear surge of error-like log lines in Loki for some container of
the application, measured against the same window before injection.
"""

from __future__ import annotations

import json
import subprocess
import urllib.parse

LOKI = "http://loki.observe.svc.cluster.local:3100"
ERROR_PATTERN = (
    "(?i)(error|fail|exception|unavailable|refused|timeout|timed out|denied|panic|unimplemented|reset by peer)"
)


def _wget_from_prometheus(url: str) -> dict | None:
    # Same access path as AlertOracle: no dependency on cluster DNS from the host.
    cmd = [
        "kubectl",
        "-n",
        "observe",
        "exec",
        "deploy/prometheus-server",
        "-c",
        "prometheus-server",
        "--",
        "wget",
        "-qO-",
        url,
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return json.loads(out.stdout) if out.returncode == 0 else None
    except (subprocess.TimeoutExpired, json.JSONDecodeError):
        return None


def error_log_counts(namespace: str, window_s: int = 120) -> dict[str, float] | None:
    """Error-like log lines per container over the last ``window_s`` seconds.

    ``None`` means the query itself did not answer. An unreachable Loki is not
    the same observation as a quiet application, and the gate must not read one
    as the other.
    """
    query = f'sum by (container) (count_over_time({{namespace="{namespace}"}} |~ "{ERROR_PATTERN}" [{int(window_s)}s]))'
    data = _wget_from_prometheus(f"{LOKI}/loki/api/v1/query?query={urllib.parse.quote(query)}")
    if not data or data.get("status") != "success":
        return None
    return {r["metric"].get("container", "?"): float(r["value"][1]) for r in data.get("data", {}).get("result", [])}


def log_surges(
    before: dict[str, float], after: dict[str, float], min_lines: int = 30, factor: float = 3.0
) -> dict[str, list[float]]:
    """Containers whose error-line count rose clearly above their own baseline."""
    return {
        container: [before.get(container, 0.0), count]
        for container, count in after.items()
        if count >= min_lines and count >= factor * before.get(container, 0.0) + min_lines
    }


def cpu_by_container(namespace: str, window_s: int = 120) -> dict[str, float] | None:
    """CPU cores per container (cAdvisor) over ``window_s``; ``None`` if Prometheus did not answer."""
    query = (
        f'sum by (container) (rate(container_cpu_usage_seconds_total{{namespace="{namespace}",container!=""}}'
        f"[{int(window_s)}s]))"
    )
    data = _wget_from_prometheus(f"http://localhost:9090/api/v1/query?query={urllib.parse.quote(query)}")
    if not data or data.get("status") != "success":
        return None
    return {r["metric"].get("container", "?"): float(r["value"][1]) for r in data["data"]["result"]}


def cpu_surges(
    before: dict[str, float], after: dict[str, float], min_cores: float = 0.25, factor: float = 2.0
) -> dict[str, list[float]]:
    """Containers whose CPU use rose clearly above their own baseline (saturation, hot loops, retries)."""
    return {
        container: [round(before.get(container, 0.0), 3), round(cores, 3)]
        for container, cores in after.items()
        if cores >= factor * before.get(container, 0.0) and cores >= before.get(container, 0.0) + min_cores
    }


class Signals:
    """Snapshot fixer-visible signals before a fault; report what changed afterwards."""

    def __init__(self, namespace: str, window_s: int = 120):
        self.namespace = namespace
        self.window_s = window_s
        self.logs: dict[str, float] | None = None
        self.cpu: dict[str, float] | None = None

    def capture_baseline(self) -> None:
        self.logs = error_log_counts(self.namespace, self.window_s)
        self.cpu = cpu_by_container(self.namespace, self.window_s)

    def changes(self) -> dict:
        """Surges since the baseline, plus which signals could not be read at all."""
        logs, cpu = error_log_counts(self.namespace, self.window_s), cpu_by_container(self.namespace, self.window_s)
        return {
            "log_surges": log_surges(self.logs or {}, logs or {}),
            "cpu_surges": cpu_surges(self.cpu or {}, cpu or {}),
            "telemetry_unavailable": sorted(
                source
                for source, readings in (("logs", (self.logs, logs)), ("cpu", (self.cpu, cpu)))
                if any(reading is None for reading in readings)
            ),
        }
