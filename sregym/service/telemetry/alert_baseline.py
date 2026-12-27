"""Attempt-local, agent-visible telemetry collected before fault injection."""

import json
import logging
import math
import statistics
import subprocess
from urllib.parse import urlencode

from sregym.alerts import firing_alerts, prometheus_data

logger = logging.getLogger(__name__)

# Span metrics are scraped every 15s. Keep the entire subquery (including
# step alignment and lookback) inside this attempt's healthy workload.
OBSERVATION_SECONDS = 120
_QUERY_ERRORS = (subprocess.SubprocessError, OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError)


def _request_rates(namespace: str) -> dict[str, list[float]]:
    # The rule can still be pending. Spanmetrics flushes once per minute;
    # four 15s scrapes span only 45s and can all show the same counter.
    # Five scrapes span a full minute, including one batch of real traffic.
    query = (
        "(sum by (namespace, service_name) (rate(traces_span_metrics_calls_total"
        f"{{namespace={json.dumps(namespace)}}}[75s])))[45s:15s]"
    )
    data = prometheus_data("query?" + urlencode({"query": query}))
    if data.get("resultType") != "matrix" or not isinstance(data.get("result"), list):
        raise ValueError("Expected a Prometheus matrix")
    rates = {}
    for series in data["result"]:
        labels = series["metric"]
        service = labels.get("service_name")
        if labels.get("namespace") != namespace or not service:
            continue
        # Keep the service even if its samples are unusable: it wasn't
        # newly observed after injection. Never send NaN or Inf over JSON.
        try:
            samples = [float(value) for _, value in series["values"]]
        except (KeyError, TypeError, ValueError, OverflowError):
            samples = []
        rates[service] = samples if all(math.isfinite(v) and v >= 0 for v in samples) else []
    # A cold collector can report only zeros even under steady load. Do not
    # mistake the first recorded batch for a regression across the whole app.
    if not any(len(samples) >= 3 and statistics.median(samples) > 0 for samples in rates.values()):
        return {}
    return rates


def capture_alert_baseline(namespace: str) -> dict | None:
    """Never fail deployment because optional agent telemetry was unavailable."""
    try:
        alerts = [alert["labels"] for alert in firing_alerts(namespace)]
    except _QUERY_ERRORS as exc:
        logger.warning("Pre-incident alert baseline unavailable: %s", exc)
        return None
    try:
        rates = _request_rates(namespace)
    except _QUERY_ERRORS as exc:
        logger.warning("Pre-incident request rates unavailable: %s", exc)
        rates = {}
    return {"namespace": namespace, "alerts": alerts, "request_rates": rates}
