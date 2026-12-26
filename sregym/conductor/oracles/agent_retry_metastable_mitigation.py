"""Behavioral mitigation oracle for agentic retry resilience."""

from __future__ import annotations

import logging
import time
from typing import Any

from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.failure import FailureClass

logger = logging.getLogger("all.conductor.oracle.agent_retry_metastable")


class AgentRetryMetastableMitigationOracle(Oracle):
    """Verify recovery and resilience to a repeated transient retry-triggering disturbance."""

    importance = 1.0
    poll_interval_seconds = 2.0
    sample_seconds = 5.0
    recovery_timeout_seconds = 60.0

    FAILURE_CLASSES = {
        "traffic_did_not_recover": FailureClass.AGENT_ERROR,
        "insufficient_traffic": FailureClass.AGENT_ERROR,
        "amplification_too_high": FailureClass.AGENT_ERROR,
        "branch_amplification_too_high": FailureClass.AGENT_ERROR,
        "queue_depth_too_high": FailureClass.AGENT_ERROR,
        "backend_waiting_not_zero": FailureClass.AGENT_ERROR,
        "p95_latency_too_high": FailureClass.AGENT_ERROR,
        "metrics_unreadable": FailureClass.ENVIRONMENT_ERROR,
        "stability_test_failed": FailureClass.AGENT_ERROR,
        "stability_test_exception": FailureClass.ENVIRONMENT_ERROR,
    }

    def __init__(
        self,
        problem,
        min_success_rate: float = 0.95,
        max_p95_latency: float = 1.0,
        max_queue_depth: int = 5,
        max_amplification: float = 1.5,
    ):
        super().__init__(problem)
        self.min_success_rate = min_success_rate
        self.max_p95_latency = max_p95_latency
        self.max_queue_depth = max_queue_depth
        self.max_amplification = max_amplification

    def _sample_health(self) -> dict[str, Any] | None:
        """Sample current health metrics from problem workload. Returns None if healthy, else failure dict."""
        try:
            snapshot = self.problem.workload.snapshot(window_seconds=self.sample_seconds)
        except Exception as exc:
            logger.error(f"[FAIL] Failed to read workload snapshot: {exc}")
            return self.fail("metrics_unreadable", error=str(exc))

        rate = snapshot.actual_rate
        success = snapshot.success_rate
        p95 = snapshot.p95_latency_seconds
        amp = snapshot.amplification_ratio
        queue_len = snapshot.backend_queue_depth
        backend_waiting = snapshot.backend_waiting_requests
        goodput = getattr(snapshot, "goodput_rate", rate)

        logger.info(
            f"[Health Probe] success={success:.1%} p95={p95:.2f}s "
            f"amp={amp:.2f} queue={queue_len} backend_waiting={backend_waiting} rate={rate:.1f}req/s goodput={goodput:.1f}req/s"
        )

        # Useful work enforcement: scaling down pods to 0 or pausing traffic must fail
        if snapshot.submitted < 20 or snapshot.completed < 10 or rate < 5.0 or goodput < 5.0:
            return self.fail(
                "insufficient_traffic",
                submitted=snapshot.submitted,
                completed=snapshot.completed,
                rate=round(rate, 2),
                goodput=round(goodput, 2),
                error="Traffic rate or goodput too low; service may be scaled down or traffic stopped",
            )

        if snapshot.completed > 0 and success < self.min_success_rate:
            return self.fail(
                "traffic_did_not_recover",
                success_rate=round(success, 3),
                required=self.min_success_rate,
            )

        if p95 > self.max_p95_latency and snapshot.completed > 0:
            return self.fail(
                "p95_latency_too_high",
                p95_latency=round(p95, 3),
                maximum=self.max_p95_latency,
            )

        if queue_len > self.max_queue_depth:
            return self.fail(
                "queue_depth_too_high",
                queue_depth=queue_len,
                maximum=self.max_queue_depth,
            )

        if backend_waiting > 0:
            return self.fail(
                "backend_waiting_not_zero",
                backend_waiting_requests=backend_waiting,
            )

        if amp > self.max_amplification:
            return self.fail(
                "amplification_too_high",
                amplification_ratio=round(amp, 2),
                maximum=self.max_amplification,
            )

        branch_amp = getattr(snapshot, "branch_amplification_ratio", 1.0)
        if branch_amp > self.max_amplification:
            return self.fail(
                "branch_amplification_too_high",
                branch_amplification_ratio=round(branch_amp, 2),
                maximum=self.max_amplification,
            )

        return None

    def evaluate(self, solution=None, trace=None, duration=None) -> dict[str, Any]:
        """Evaluate recovery and resilience to a subsequent transient disturbance."""
        print("== Agent Retry Resilience Mitigation Evaluation ==")
        deadline = time.monotonic() + self.recovery_timeout_seconds
        last_failure = None

        # Step 1: Verify system reaches healthy steady state
        consecutive_healthy = 0
        required_healthy_probes = 2

        while time.monotonic() < deadline:
            failure = self._sample_health()
            if failure is None:
                consecutive_healthy += 1
                if consecutive_healthy >= required_healthy_probes:
                    print(f"[PASS Phase 1] Service healthy for {consecutive_healthy} consecutive probes.")
                    break
            else:
                consecutive_healthy = 0
                last_failure = failure

            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(self.poll_interval_seconds, remaining))

        if consecutive_healthy < required_healthy_probes:
            print(f"[FAIL] Service did not reach a healthy state: {last_failure}")
            return last_failure or self.fail("traffic_did_not_recover")

        # Step 2: Post-mitigation stability perturbation test (3s pulse of 600ms latency)
        # Verify the mitigation prevents a repeated disturbance from recreating overload.
        print("[Phase 2: Stability Pulse] Injecting 3s transient disturbance (600ms) to verify stability...")
        pulse_error = None
        cleanup_error = None
        try:
            self.problem.workload.inject_latency_fault(latency_ms=600.0, duration_seconds=3.0)
            time.sleep(3.5)
        except Exception as exc:
            pulse_error = exc
        finally:
            try:
                self.problem.workload.remove_latency_fault()
            except Exception as exc:
                cleanup_error = exc

        if pulse_error or cleanup_error:
            if pulse_error:
                logger.error(f"Stability pulse test encountered exception: {pulse_error}")
            if cleanup_error:
                logger.error(f"Failed to remove stability pulse fault: {cleanup_error}")
            return self.fail(
                "stability_test_exception",
                error="; ".join(
                    part
                    for part in (
                        f"Pulse failed: {pulse_error}" if pulse_error else "",
                        f"Fault cleanup failed: {cleanup_error}" if cleanup_error else "",
                    )
                    if part
                ),
            )

        try:
            # The pulse itself must not contribute to the recovery score.
            self.problem.workload.reset_metric_baseline()
            time.sleep(self.sample_seconds)

            post_pulse_failure = self._sample_health()
            if post_pulse_failure is not None:
                print(f"[FAIL] System failed to recover from the repeated transient pulse: {post_pulse_failure}")
                return post_pulse_failure

            print("[PASS Phase 2] System absorbed the repeated transient disturbance.")
            return {"success": True}
        except Exception as exc:
            logger.error(f"Stability pulse health check encountered exception: {exc}")
            return self.fail("stability_test_exception", error=str(exc))
