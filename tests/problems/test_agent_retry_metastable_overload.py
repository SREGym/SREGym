"""Tests for agent_retry_metastable_overload problem, architecture, and dynamics."""

import time
from types import SimpleNamespace

import pytest

from sregym.conductor.oracles.llm_as_a_judge.llm_as_a_judge_oracle import LLMAsAJudgeOracle
from sregym.conductor.problems.agent_retry_metastable_overload import AgentRetryMetastableOverload
from sregym.generators.workload.agentic_retry_workload import AgenticRetryWorkload


def test_problem_metadata_and_attributes(monkeypatch):
    monkeypatch.setattr("sregym.service.apps.agentic_retry_platform.KubeCtl", lambda: None)
    problem = AgentRetryMetastableOverload()
    assert problem.namespace == "agentic-retry-platform"
    assert problem.run_default_workload is False
    assert problem.base_rate == 10.0
    assert problem.concurrency_limit == 25
    assert problem.fault_latency == 1.50
    assert "agent-orchestrator" in problem.faulty_service
    assert "tool-gateway" in problem.faulty_service
    assert "data-api" in problem.faulty_service
    assert "retry-policy" in problem.root_cause
    assert isinstance(problem.diagnosis_oracle, LLMAsAJudgeOracle)
    assert problem.diagnosis_oracle.expected == problem.root_cause


def test_workload_healthy_baseline_metrics():
    """Verify that in healthy baseline state, amplification A(t) ~ 1.0 and queue depth is 0."""
    workload = AgenticRetryWorkload(
        base_rate=15.0,
        concurrency_limit=25,
        normal_latency=0.02,
        fault_latency=0.2,
        test_mode=True,
    )
    workload.start()
    try:
        time.sleep(0.1)
        snapshot = workload.snapshot(window_seconds=0.1)
        assert snapshot.success_rate >= 0.90
        assert snapshot.amplification_ratio <= 1.3
        assert snapshot.backend_queue_depth == 0
        assert snapshot.backend_waiting_requests == 0
    finally:
        workload.stop()


def test_problem_rejects_baseline_without_enough_traffic(monkeypatch):
    snapshot = SimpleNamespace(
        actual_rate=0.0,
        goodput_rate=0.0,
        success_rate=0.95,
        amplification_ratio=1.0,
        backend_queue_depth=0,
    )
    problem = SimpleNamespace(
        workload=SimpleNamespace(snapshot=lambda **_: snapshot),
        base_rate=10.0,
        baseline_warmup_seconds=5.0,
    )
    monkeypatch.setattr(time, "sleep", lambda _: None)

    with pytest.raises(RuntimeError, match="Baseline traffic too low"):
        AgentRetryMetastableOverload._verify_healthy_baseline(problem)


def test_workload_test_mode_models_transient_fault_and_recovery():
    """Verify the offline workload double degrades only while its transient fault is active."""
    workload = AgenticRetryWorkload(
        base_rate=20.0,
        concurrency_limit=6,
        normal_latency=0.08,
        fault_latency=0.35,
        test_mode=True,
    )
    workload.start()
    try:
        # 1. Healthy baseline
        snapshot = workload.snapshot(0.1)
        assert snapshot.success_rate >= 0.90
        assert snapshot.amplification_ratio <= 1.3

        # 2. The initial transient fault causes observable degradation.
        workload.inject_latency_fault(latency_ms=350.0, duration_seconds=0.2)
        snapshot = workload.snapshot(0.1)
        assert snapshot.amplification_ratio > 2.0
        assert snapshot.backend_queue_depth > 0

        # 3. The original disturbance is removed and the system recovers.
        workload.remove_latency_fault()
        snapshot = workload.snapshot(0.1)
        assert snapshot.amplification_ratio <= 1.3
        assert snapshot.success_rate >= 0.90

        # 4. A repeated transient fault is also represented while active.
        workload.inject_latency_fault(latency_ms=350.0, duration_seconds=0.2)
        snapshot = workload.snapshot(0.1)
        assert snapshot.success_rate < 0.65
        assert snapshot.amplification_ratio > 2.0
        workload.remove_latency_fault()
        snapshot = workload.snapshot(0.1)
        assert snapshot.amplification_ratio <= 1.3
        assert snapshot.success_rate >= 0.90
    finally:
        workload.stop()


def test_live_success_rate_uses_completed_client_requests(monkeypatch):
    workload = AgenticRetryWorkload(test_mode=False)
    now = time.time()
    workload._requests_history.extend((now, index < 60, 0.2) for index in range(100))
    workload._metric_baseline_initialized = True
    workload._last_logical_workflows = 100
    workload._last_backend_requests = 100
    workload._last_tool_operations = 100
    workload._last_goodput_requests = 0
    metrics_by_port = {
        8000: {
            "logical_workflows_total": 150,
            "goodput_requests_total": 60,
            "workflow_generation_total": 150,
        },
        8001: {"tool_operations_started_total": 200},
        8003: {
            "backend_requests_total": 300,
            "backend_waiting_requests": 0,
            "backend_active_requests": 2,
            "data_api_waiting_requests": 0,
            "orphaned_operations_active": 0,
        },
    }
    monkeypatch.setattr(workload, "_scrape_prometheus_metrics", lambda port: metrics_by_port[port])

    snapshot = workload.snapshot(window_seconds=5)

    assert snapshot.success_rate == pytest.approx(0.60)
    assert snapshot.amplification_ratio == pytest.approx(4.0)
    assert snapshot.actual_rate == pytest.approx(20.0)


def test_trigger_validation_accepts_recovery_after_initial_disturbance(monkeypatch):
    observed_during_fault = SimpleNamespace(
        actual_rate=5.0,
        success_rate=0.4,
        p95_latency_seconds=1.5,
        amplification_ratio=2.0,
        backend_queue_depth=8,
        orphaned_operations=2,
    )
    recovered_after_fault = SimpleNamespace(
        actual_rate=10.0,
        success_rate=0.98,
        amplification_ratio=1.0,
        backend_queue_depth=0,
        backend_active_requests=2,
    )

    class Workload:
        def __init__(self):
            self.snapshots = iter((observed_during_fault, recovered_after_fault))
            self.fault_removed = False

        def inject_latency_fault(self):
            pass

        def snapshot(self, window_seconds):
            return next(self.snapshots)

        def remove_latency_fault(self):
            self.fault_removed = True

    problem = SimpleNamespace(
        workload=Workload(),
        fault_latency=1.5,
        base_rate=10.0,
        trigger_duration_seconds=10,
        post_fault_settle_seconds=5,
    )
    monkeypatch.setattr(time, "sleep", lambda _: None)

    AgentRetryMetastableOverload._inject_and_verify_retry_amplification(problem)

    assert problem.workload.fault_removed


def test_trigger_validation_fails_if_initial_fault_has_no_observable_symptoms(monkeypatch):
    healthy = SimpleNamespace(
        actual_rate=10.0,
        success_rate=0.98,
        p95_latency_seconds=0.1,
        amplification_ratio=1.0,
        backend_queue_depth=0,
        orphaned_operations=0,
    )

    class Workload:
        fault_removed = False

        def inject_latency_fault(self):
            pass

        def snapshot(self, window_seconds):
            return healthy

        def remove_latency_fault(self):
            self.fault_removed = True

    problem = SimpleNamespace(
        workload=Workload(),
        fault_latency=1.5,
        base_rate=10.0,
        trigger_duration_seconds=10,
        post_fault_settle_seconds=5,
    )
    monkeypatch.setattr(time, "sleep", lambda _: None)

    with pytest.raises(RuntimeError, match="no observable retry or service-health symptoms"):
        AgentRetryMetastableOverload._inject_and_verify_retry_amplification(problem)
    assert problem.workload.fault_removed


def test_workload_can_restart_after_stop():
    """Verify that AgenticRetryWorkload can safely be started, stopped, and restarted."""
    workload = AgenticRetryWorkload(test_mode=True)

    workload.start()
    assert workload._running
    assert workload._executor is not None

    workload.stop()
    assert not workload._running
    assert workload._executor is None

    workload.start()
    assert workload._running
    assert workload._executor is not None

    workload.stop()
    assert not workload._running
    assert workload._executor is None
