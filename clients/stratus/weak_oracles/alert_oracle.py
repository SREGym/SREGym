import logging
import math
import os
import statistics
import subprocess
import time
from collections.abc import Iterable

import requests

from clients.stratus.weak_oracles.base_oracle import BaseOracle, OracleResult
from sregym.alerts import alert_instance_key, firing_alerts

logger = logging.getLogger("all.stratus.alert_oracle")

_SUSTAINED_SILENCE_SECONDS = 120
_POLL_INTERVAL_SECONDS = 10
_BUFFER_SECONDS = 30
# Prometheus evaluates rules once per minute (observer values.yaml) and the
# locust error-rate rules compare a 2-minute window, so an alert can stay
# "firing" for up to ~3.5 minutes after the fault is fixed (2 min window +
# 1 min evaluation + scrape). Keep polling for that long before declaring the
# alerts persistent; a measured fix cleared the alerts 138-183 s after it was
# applied.
_RESOLVE_GRACE_SECONDS = 300
_SUBMISSION_RESERVE_SECONDS = 30
# The observer alerts above 50 req/s. Only discount that alert for services
# already above the threshold, allowing headroom for normal workload jitter.
_REQUEST_RATE_THRESHOLD = 50
_RATE_HEADROOM = 1.5


def get_validation_deadline() -> float | None:
    """Convert the runner's remaining budget to this process's monotonic clock."""
    start = time.monotonic()
    try:
        api_hostname = os.getenv("API_HOSTNAME", "localhost")
        api_port = os.getenv("API_PORT", "8000")
        response = requests.get(f"http://{api_hostname}:{api_port}/status", timeout=5)
        response.raise_for_status()
        remaining = response.json().get("agent_remaining_seconds")
        if isinstance(remaining, (int, float)) and not isinstance(remaining, bool):
            return start + max(0.0, remaining - _SUBMISSION_RESERVE_SECONDS)
    except (requests.RequestException, ValueError, TypeError):
        logger.warning("Could not read the benchmark's remaining agent budget")
        # An unavailable budget must not start a long optional check. Submit the
        # current state to the authoritative evaluator instead.
        return start
    return None


def _get_benchmark_status() -> str:
    try:
        api_hostname = os.getenv("API_HOSTNAME", "localhost")
        api_port = os.getenv("API_PORT", "8000")
        response = requests.get(f"http://{api_hostname}:{api_port}/status", timeout=5)
        if response.status_code == 200:
            return response.json().get("stage", "unknown")
    except Exception:
        pass
    return "unknown"


class AlertOracle(BaseOracle):
    """Check for new alerts and sustained rate spikes relative to healthy traffic.

    Explicit exclusions replace baseline filtering; an empty list ignores nothing.
    """

    def __init__(
        self,
        namespace: str,
        sustained_silence_seconds: int = _SUSTAINED_SILENCE_SECONDS,
        poll_interval_seconds: int = _POLL_INTERVAL_SECONDS,
        buffer_seconds: int = _BUFFER_SECONDS,
        resolve_grace_seconds: int = _RESOLVE_GRACE_SECONDS,
        *,
        deadline: float | None = None,
        exclude_alerts: Iterable[str] | None = None,
        baseline: dict | None = None,
    ):
        self.namespace = namespace
        self.sustained_silence_seconds = sustained_silence_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self.buffer_seconds = buffer_seconds
        self.resolve_grace_seconds = resolve_grace_seconds
        self.deadline = deadline
        self.exclude_alerts = set(exclude_alerts) if exclude_alerts is not None else None
        if not isinstance(baseline, dict) or baseline.get("namespace") != namespace:
            baseline = {}
        alerts = baseline.get("alerts")
        self.baseline_alerts = {
            alert_instance_key(labels)
            for labels in (alerts if isinstance(alerts, list) else [])
            if isinstance(labels, dict) and all(isinstance(v, str) for v in labels.values())
        }
        rates = baseline.get("request_rates")
        self.request_rates = rates if isinstance(rates, dict) else {}

    def _wait(self, seconds: float) -> bool:
        """Wait only within the validation budget; leave the submission reserve intact."""
        if self.deadline is not None:
            seconds = min(seconds, max(0.0, self.deadline - time.monotonic()))
        time.sleep(seconds)
        return self.deadline is None or time.monotonic() < self.deadline

    def _query_firing_alerts(self) -> list[dict] | None:
        """Return firing alerts, or None when Prometheus cannot be checked."""
        timeout = 15
        if self.deadline is not None:
            timeout = min(timeout, self.deadline - time.monotonic())
            if timeout <= 0:
                return None
        try:
            return firing_alerts(self.namespace, timeout=timeout)
        except (subprocess.SubprocessError, KeyError, TypeError, ValueError, OSError) as exc:
            logger.warning("Failed to query Prometheus alerts: %s", exc)
            return None

    def _is_regression(self, alert: dict) -> bool | None:
        labels = alert["labels"]
        name = labels.get("alertname")
        if self.exclude_alerts is not None:
            return name not in self.exclude_alerts
        if name != "HighRequestRate":
            return alert_instance_key(labels) not in self.baseline_alerts

        # The same alert can be firing at both 390 and 5,000 req/s. Its
        # identity alone cannot tell us whether the incident has cleared.
        service = labels.get("service_name")
        if not self.request_rates or not service:
            return None
        if service not in self.request_rates:
            return True
        samples = self.request_rates[service]
        if not isinstance(samples, list) or len(samples) < 3:
            return None
        if not all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in samples):
            return None
        healthy = statistics.median(samples)
        try:
            current = float(alert["value"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(current) or current < 0:
            return None
        return healthy <= _REQUEST_RATE_THRESHOLD or current > healthy * _RATE_HEADROOM

    def validate(self) -> OracleResult:
        logger.info(f"Waiting {self.buffer_seconds}s before checking alerts...")
        budget_exhausted = OracleResult(success=None, issues=["Validation budget exhausted; submit for final grading"])
        if not self._wait(self.buffer_seconds):
            return budget_exhausted

        start = time.monotonic()
        silence_start = None
        last_names = ""
        while True:
            if self.deadline is not None and time.monotonic() >= self.deadline:
                return budget_exhausted
            status = _get_benchmark_status()
            if status in ("tearing_down", "done"):
                logger.info(f"[AlertOracle] Benchmark is '{status}', stopping alert polling.")
                return OracleResult(success=None, issues=[f"Benchmark is {status}; alerts were not fully checked"])

            alerts = self._query_firing_alerts()
            if alerts is None:
                return OracleResult(success=None, issues=["Could not query Prometheus alerts"])
            checks = [(alert, self._is_regression(alert)) for alert in alerts]
            firing = [alert for alert, regressed in checks if regressed]
            now = time.monotonic()
            if self.deadline is not None and now >= self.deadline:
                return budget_exhausted
            if firing:
                last_names = ", ".join(a.get("labels", {}).get("alertname", "?") for a in firing)
                # Alerts need up to a scrape + evaluation interval to resolve after
                # a fix. Give them that time instead of failing on the first poll.
                if now - start >= self.resolve_grace_seconds:
                    logger.info(
                        f"[AlertOracle] FAIL — alerts still firing in namespace '{self.namespace}' after "
                        f"{self.resolve_grace_seconds}s: {last_names}"
                    )
                    return OracleResult(success=False, issues=[f"Firing alerts: {last_names}"])
                logger.info(f"Firing alerts in {self.namespace}: {last_names} (waiting for them to resolve)")
                silence_start = None
            elif any(regressed is None for _, regressed in checks):
                # Keep watching for definite failures, but do not treat an
                # unmeasured interval as evidence of sustained recovery.
                silence_start = None
                if now - start >= self.sustained_silence_seconds:
                    return OracleResult(success=None, issues=["No reliable request rate baseline"])
            else:
                if silence_start is None:
                    silence_start = now
                if now - silence_start >= self.sustained_silence_seconds:
                    break

            if not self._wait(self.poll_interval_seconds):
                return budget_exhausted

        logger.info(
            f"[AlertOracle] PASS — no new or worsened alerts in namespace '{self.namespace}' for {self.sustained_silence_seconds}s"
        )
        return OracleResult(success=True, issues=[])
