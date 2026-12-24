"""Problem implementation for agent_retry_metastable_overload.

Category: Retry Resilience / Application + Distributed Systems
Application: agentic-retry-platform

This scenario tests whether an agent can diagnose and mitigate speculative
replanning, uncancelled orphaned work, and nested retries across workflow, tool,
and transport layers. The benchmark checks recovery from an initial transient
fault and resilience to a subsequent disturbance; it does not assume the initial
overload persists after that fault is removed.
"""

from __future__ import annotations

import logging
import time

from sregym.conductor.oracles.agent_retry_metastable_mitigation import AgentRetryMetastableMitigationOracle
from sregym.conductor.oracles.llm_as_a_judge.llm_as_a_judge_oracle import LLMAsAJudgeOracle
from sregym.conductor.problems.base import Problem
from sregym.generators.workload.agentic_retry_workload import AgenticRetryWorkload
from sregym.service.apps.agentic_retry_platform import AgenticRetryPlatform
from sregym.utils.decorators import mark_fault_injected

logger = logging.getLogger("all.conductor.problems.agent_retry_metastable_overload")


class AgentRetryMetastableOverload(Problem):
    """Multi-layer retry amplification under repeated transient backend disturbances."""

    run_default_workload = False

    base_rate = 10.0
    concurrency_limit = 25
    normal_latency = 0.10
    fault_latency = 1.50
    trigger_duration_seconds = 10.0

    baseline_warmup_seconds = 5.0
    post_fault_settle_seconds = 5.0

    def __init__(self):
        super().__init__(app=AgenticRetryPlatform(embedded=False))
        self.faulty_service = ["agent-orchestrator", "tool-gateway", "data-api"]
        self.workload = AgenticRetryWorkload(
            namespace=self.namespace,
            base_rate=self.base_rate,
            concurrency_limit=self.concurrency_limit,
            normal_latency=self.normal_latency,
            fault_latency=self.fault_latency,
            trigger_duration_seconds=self.trigger_duration_seconds,
            planner_max_retries=3,
            tool_max_retries=2,
            transport_max_retries=2,
        )
        self.app.workload = self.workload

        self.root_cause = self.build_structured_root_cause(
            component="agent-workflow/retry-policy",
            namespace=self.namespace,
            description=(
                "A transient backend slowdown caused the agent planner deadline to expire, launching "
                "speculative replacement tool operations across generations without cancelling earlier in-flight "
                "operations. Orphaned work combined with nested tool and transport retries to saturate the Data API's "
                "bounded worker pool and connection queue. The fault is transient; the benchmark evaluates whether the "
                "agent coordinates retries, cancellation, and retry budgets so a subsequent latency disturbance does not "
                "recreate the overload. Persistent overload after removal of the first disturbance is not assumed."
            ),
        )

        self.diagnosis_oracle = LLMAsAJudgeOracle(problem=self, expected=self.root_cause)
        self.mitigation_oracle = AgentRetryMetastableMitigationOracle(problem=self)
        self._injection_attempted = False

    def _verify_healthy_baseline(self):
        print(f"[Baseline] Warming up agent workflow at {self.base_rate:.0f} req/s...")
        time.sleep(self.baseline_warmup_seconds)
        snapshot = self.workload.snapshot(window_seconds=self.baseline_warmup_seconds)
        minimum_rate = min(5.0, self.base_rate * 0.5)
        print(
            f"[Baseline] rate={snapshot.actual_rate:.1f} req/s goodput={snapshot.goodput_rate:.1f} req/s "
            f"success={snapshot.success_rate:.1%} "
            f"amp={snapshot.amplification_ratio:.2f} queue={snapshot.backend_queue_depth}"
        )

        if snapshot.actual_rate < minimum_rate or snapshot.goodput_rate < minimum_rate:
            raise RuntimeError(
                f"Baseline traffic too low: rate={snapshot.actual_rate:.1f} req/s "
                f"goodput={snapshot.goodput_rate:.1f} req/s; need at least {minimum_rate:.1f} req/s"
            )
        if snapshot.success_rate < 0.90:
            raise RuntimeError(f"Baseline success rate too low: {snapshot.success_rate:.1%}")
        if snapshot.amplification_ratio > 1.3:
            raise RuntimeError(f"Baseline amplification unexpectedly high: {snapshot.amplification_ratio:.2f}")

    def _inject_and_verify_retry_amplification(self):
        print(
            f"[Trigger] Injecting temporary backend latency ({self.fault_latency}s) for {self.trigger_duration_seconds}s..."
        )
        self.workload.inject_latency_fault()
        try:
            time.sleep(self.trigger_duration_seconds)
            trigger_snapshot = self.workload.snapshot(window_seconds=self.trigger_duration_seconds)
        finally:
            print("[Trigger] Ending temporary backend latency perturbation; backend returned to normal service time")
            self.workload.remove_latency_fault()

        symptoms = []
        if trigger_snapshot.success_rate < 0.90:
            symptoms.append(f"success={trigger_snapshot.success_rate:.1%}")
        if trigger_snapshot.actual_rate < self.base_rate * 0.8:
            symptoms.append(f"rate={trigger_snapshot.actual_rate:.1f} req/s")
        if trigger_snapshot.p95_latency_seconds > 1.0:
            symptoms.append(f"p95={trigger_snapshot.p95_latency_seconds:.2f}s")
        if trigger_snapshot.amplification_ratio > 1.3:
            symptoms.append(f"amplification={trigger_snapshot.amplification_ratio:.2f}")
        if trigger_snapshot.backend_queue_depth > 0:
            symptoms.append(f"queue={trigger_snapshot.backend_queue_depth}")
        if trigger_snapshot.orphaned_operations > 0:
            symptoms.append(f"orphaned={trigger_snapshot.orphaned_operations}")
        if not symptoms:
            raise RuntimeError("Transient backend fault produced no observable retry or service-health symptoms")

        print(f"[Trigger Observed] Initial disturbance produced: {', '.join(symptoms)}")

        # Observe recovery, but do not require the initial transient fault to persist.
        print(f"[Observation] Observing post-fault behavior for {self.post_fault_settle_seconds}s...")
        time.sleep(self.post_fault_settle_seconds)
        snapshot = self.workload.snapshot(window_seconds=self.post_fault_settle_seconds)

        print(
            f"[Post-fault recovery observation] rate={snapshot.actual_rate:.1f} req/s "
            f"success={snapshot.success_rate:.1%} "
            f"amp={snapshot.amplification_ratio:.2f} queue={snapshot.backend_queue_depth} "
            f"active_workers={snapshot.backend_active_requests}"
        )
        print("[Trigger Complete] The agent must prevent retry amplification during a repeated disturbance.")

    @mark_fault_injected
    def inject_fault(self):
        print("== Fault Injection: agent_retry_metastable_overload ==")
        if self.fault_injected or self._injection_attempted:
            raise RuntimeError("Fault injection already active or attempted")
        self._injection_attempted = True

        workload_started = False
        try:
            self.workload.start()
            workload_started = True
            self._verify_healthy_baseline()
            self._inject_and_verify_retry_amplification()
        except Exception:
            if workload_started:
                try:
                    self.workload.remove_latency_fault()
                except Exception:
                    logger.exception("Failed to remove latency fault after injection setup failed")
            try:
                self.workload.stop()
            except Exception:
                logger.exception("Failed to stop workload after injection setup failed")
            raise

    @mark_fault_injected
    def recover_fault(self):
        print("== Fault Recovery: agent_retry_metastable_overload ==")
        self.workload.remove_latency_fault()
        self.workload.apply_mitigation(
            cap_planner_retries=1,
            disable_nested_retries=True,
        )
        # Give time for queue to drain
        time.sleep(1.0)

    def stop_workload(self):
        self.workload.stop()


if __name__ == "__main__":
    problem = AgentRetryMetastableOverload()
    problem.inject_fault()
    time.sleep(2)
    problem.recover_fault()
