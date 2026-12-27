"""Prometheus observations shared by the harness and agent, without grading policy."""

import json
import subprocess


def alert_instance_key(labels: dict[str, str]) -> tuple[tuple[str, str], ...]:
    """A different pod or service is a different alert, even with the same name."""
    return tuple(sorted(labels.items()))


def prometheus_data(path: str, *, timeout: float = 15) -> dict:
    # The filtered proxy forbids Service proxy subresources. Localhost in
    # the Prometheus pod also works while cluster DNS is broken.
    cmd = [
        "kubectl",
        "exec",
        "-n",
        "observe",
        "deploy/prometheus-server",
        "-c",
        "prometheus-server",
        "--",
        "wget",
        "-qO-",
        f"http://localhost:9090/api/v1/{path}",
    ]
    result = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        raise ValueError(f"Prometheus query failed (kubectl exit {result.returncode})")
    payload = json.loads(result.stdout)
    if not isinstance(payload, dict) or payload.get("status") != "success" or not isinstance(payload.get("data"), dict):
        raise ValueError("Unexpected Prometheus response")
    return payload["data"]


def firing_alerts(namespace: str, *, timeout: float = 15) -> list[dict]:
    alerts = prometheus_data("alerts", timeout=timeout)["alerts"]
    if not isinstance(alerts, list):
        raise ValueError("Unexpected Prometheus alerts")
    firing = []
    for alert in alerts:
        labels = alert["labels"]
        if not isinstance(labels, dict) or not all(isinstance(v, str) for v in labels.values()):
            raise ValueError("Unexpected Prometheus alert labels")
        if alert["state"] == "firing" and labels.get("namespace") == namespace:
            firing.append(alert)
    return firing
