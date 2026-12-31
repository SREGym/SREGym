from types import SimpleNamespace

import pytest

import sregym.conductor.oracles.scenario as oracle_module
from sregym.conductor.oracles.failure import FailureClass
from sregym.conductor.oracles.scenario import (
    CheckResult,
    OutcomeSpec,
    ScenarioMitigationOracle,
    evaluate_outcome,
    relaxed_ceiling,
    relaxed_floor,
)


def _summary(**overrides):
    summary = {
        "offered": 100,
        "dropped": 0,
        "failures": 5,
        "good": 90,
        "error_rate": 0.05,
        "goodput_ratio": 0.9,
        "latency": {"peak": {"n": 50, "p_ms": 400.0}, "trough": {"n": 50, "p_ms": 300.0}},
        "by_driver": {
            "write_readback": {"offered": 100, "good": 90, "error_rate": 0.05, "goodput_ratio": 0.9, "latency": {}},
        },
    }
    summary.update(overrides)
    return summary


THRESHOLDS = {
    "p99_ms_by_phase": {"peak": 462, "trough": 467},
    "error_rate_max": 0.05,
    "goodput_min_ratio": 0.9,
    "by_driver": {"write_readback": {"goodput_min_ratio": 0.75, "error_rate_max": 0.1}},
    "latency_percentile": 90,
}


def _by_name(results):
    return {r.name: r for r in results}


def test_bands_use_the_contract_tolerance():
    assert relaxed_ceiling(0.1) == 0.12
    assert relaxed_ceiling(0.9, maximum=1.0) == 1.0
    assert relaxed_floor(0.8) == 0.8 * 0.8


def test_calibrated_bands_can_disable_additional_tolerance():
    measurement = _summary(error_rate=0.06)
    assert _by_name(evaluate_outcome(measurement, OutcomeSpec(THRESHOLDS)))["sustained_error_rate"].passed
    assert not _by_name(evaluate_outcome(measurement, OutcomeSpec(THRESHOLDS, tolerance=0)))[
        "sustained_error_rate"
    ].passed


def test_healthy_soak_passes_every_gate():
    results = evaluate_outcome(_summary(), OutcomeSpec(THRESHOLDS))
    assert all(r.passed for r in results), [r for r in results if not r.passed]
    assert {"traffic_observed", "sustained_error_rate", "sustained_correct_goodput", "sustained_latency"} <= set(
        _by_name(results)
    )


def test_error_rate_beyond_relaxed_ceiling_fails():
    results = _by_name(evaluate_outcome(_summary(error_rate=0.07), OutcomeSpec(THRESHOLDS)))
    assert not results["sustained_error_rate"].passed
    assert results["sustained_error_rate"].reason == "service_unhealthy"


def test_latency_is_only_graded_when_the_task_gates_it():
    slow = _summary(latency={"peak": {"n": 5, "p_ms": 5000.0}, "trough": {"n": 5, "p_ms": 1.0}})
    assert not _by_name(evaluate_outcome(slow, OutcomeSpec(THRESHOLDS)))["sustained_latency"].passed
    assert "sustained_latency" not in _by_name(evaluate_outcome(slow, OutcomeSpec(THRESHOLDS, gate_latency=False)))


@pytest.mark.parametrize("phase", ["peak", "trough"])
@pytest.mark.parametrize("missing", [{}, {"n": 0, "p_ms": None}, {"n": 0, "p_ms": 1}])
def test_latency_requires_samples_in_every_graded_phase(phase, missing):
    summary = _summary()
    summary["latency"][phase] = missing
    check = _by_name(evaluate_outcome(summary, OutcomeSpec(THRESHOLDS)))["sustained_latency"]
    assert not check.passed
    assert check.reason == "no_traffic_observed"
    assert check.detail[phase]["pass"] is False


def test_driver_latency_requires_its_own_phase_samples():
    summary = _summary()
    summary["by_driver"]["write_readback"]["latency"] = {"trough": {"n": 10, "p_ms": 100}}
    spec = OutcomeSpec({**THRESHOLDS, "latency_by_driver": {"write_readback": {"peak": 500, "trough": 500}}})
    checks = _by_name(evaluate_outcome(summary, spec))
    assert checks["sustained_latency"].passed
    assert not checks["driver_write_readback_latency"].passed
    assert checks["driver_write_readback_latency"].reason == "no_traffic_observed"


def test_latency_bands_rebase_on_a_slower_healthy_baseline():
    slow = _summary(latency={"peak": {"n": 50, "p_ms": 1500.0}, "trough": {"n": 50, "p_ms": 300.0}})
    absolute = _by_name(evaluate_outcome(slow, OutcomeSpec(THRESHOLDS)))["sustained_latency"]
    assert not absolute.passed

    # This cluster served 800ms at healthy peaks: the band becomes 2 x 800ms (+20%).
    healthy = {"overall": {"peak": 800.0, "trough": 100.0}, "by_driver": {}}
    rebased = _by_name(evaluate_outcome(slow, OutcomeSpec(THRESHOLDS, latency_baseline=healthy)))["sustained_latency"]
    assert rebased.passed
    assert rebased.detail["peak"]["limit"] == relaxed_ceiling(1600.0)
    # A fast healthy baseline never tightens the contract's own band.
    assert rebased.detail["trough"]["limit"] == relaxed_ceiling(467)


def test_rebased_latency_bands_still_catch_regressions():
    regressed = _summary(latency={"peak": {"n": 50, "p_ms": 2500.0}, "trough": {"n": 50, "p_ms": 300.0}})
    healthy = {"overall": {"peak": 800.0}, "by_driver": {}}
    spec = OutcomeSpec(THRESHOLDS, latency_baseline=healthy)
    assert not _by_name(evaluate_outcome(regressed, spec))["sustained_latency"].passed


def test_missing_driver_traffic_fails_its_lane():
    summary = _summary(by_driver={})
    assert not _by_name(evaluate_outcome(summary, OutcomeSpec(THRESHOLDS)))[
        "driver_write_readback_within_limits"
    ].passed


def test_no_traffic_short_circuits():
    results = evaluate_outcome(_summary(offered=0), OutcomeSpec(THRESHOLDS))
    assert [r.name for r in results] == ["traffic_observed"]
    assert results[0].reason == "no_traffic_observed"


def test_dropped_arrivals_cannot_hide_behind_successful_responses():
    summary = _summary(offered=1, dropped=99, good=1, error_rate=0, goodput_ratio=1, by_driver={})
    checks = _by_name(evaluate_outcome(summary, OutcomeSpec(THRESHOLDS)))
    assert not checks["sustained_correct_goodput"].passed
    assert checks["sustained_correct_goodput"].detail["value"] == 0.01


def test_driver_goodput_includes_its_dropped_arrivals():
    summary = _summary(
        by_driver={
            "write_readback": {"offered": 1, "dropped": 99, "good": 1, "error_rate": 0, "goodput_ratio": 1},
        }
    )
    checks = _by_name(evaluate_outcome(summary, OutcomeSpec(THRESHOLDS)))
    assert not checks["driver_write_readback_within_limits"].passed
    assert checks["driver_write_readback_within_limits"].detail["goodput"]["value"] == 0.01


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    slept = []
    monkeypatch.setattr(oracle_module.time, "sleep", slept.append)
    return slept


class _Workload:
    def __init__(self):
        self.calls = []

    def latest_sent_s(self):
        self.calls.append("latest")
        return 100.0

    def wait_for_traffic(self):
        self.calls.append("wait")
        return 100.0

    def summary(self, since, latency_percentile, settle_s):
        self.calls.append(("summary", since, latency_percentile, settle_s))
        return _summary()


class _Problem:
    def __init__(self, declaration_pass=True, challenge_pass=True):
        self.app = SimpleNamespace(wrk=_Workload())
        self.phases = []
        self.declaration_pass = declaration_pass
        self.challenge_pass = challenge_pass
        self.baseline_captured = False

    def capture_baseline(self):
        self.baseline_captured = True

    def outcome_spec(self):
        return OutcomeSpec(THRESHOLDS, soak_s=0)

    def run_checks(self, phase):
        self.phases.append(phase)
        passed = self.declaration_pass or phase != "declaration"
        return [CheckResult(f"root_cause@{phase}", passed)]

    def challenges(self):
        return [lambda: CheckResult("restart", self.challenge_pass, reason="repair_not_durable")]


def test_oracle_passes_after_declaration_challenge_soak_and_outcome():
    problem = _Problem()
    oracle = ScenarioMitigationOracle(problem)
    oracle.capture_baseline()
    verdict = oracle.evaluate()
    assert problem.baseline_captured
    assert verdict["success"] is True
    assert problem.phases == ["declaration", "soak_end"]
    assert problem.app.wrk.calls[-1] == ("summary", 100.0, 90.0, 0.0)


def test_capture_baseline_measures_healthy_latency_over_a_full_window(no_sleep):
    problem = _Problem()
    oracle = ScenarioMitigationOracle(problem)
    oracle.capture_baseline()
    # Only 100s of traffic so far: wait for the rest of the 180s window, then read it.
    assert no_sleep == [80.0]
    assert ("summary", 100.0 - 180.0, 90.0, 0.0) in problem.app.wrk.calls
    assert oracle.latency_baseline == {
        "overall": {"peak": 400.0, "trough": 300.0},
        "by_driver": {"write_readback": {}},
    }
    sustained = next(c for c in oracle.evaluate()["checks"] if c["name"] == "sustained_latency")
    assert sustained["detail"]["peak"]["healthy"] == 400.0


def test_capture_baseline_falls_back_to_absolute_bands(no_sleep):
    problem = _Problem()

    def no_traffic():
        raise RuntimeError("load generator produced no traffic")

    problem.app.wrk.wait_for_traffic = no_traffic
    oracle = ScenarioMitigationOracle(problem)
    oracle.capture_baseline()
    assert problem.baseline_captured
    assert oracle.latency_baseline is None


def test_oracle_fails_fast_when_the_fault_is_still_present():
    problem = _Problem(declaration_pass=False)
    verdict = ScenarioMitigationOracle(problem).evaluate()
    assert verdict["success"] is False
    assert verdict["reason"] == "fault_still_present"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR
    assert problem.phases == ["declaration"]
    assert problem.app.wrk.calls == []


def test_oracle_reports_non_durable_repairs():
    verdict = ScenarioMitigationOracle(_Problem(challenge_pass=False)).evaluate()
    assert verdict["reason"] == "repair_not_durable"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_oracle_reports_no_traffic_when_the_load_generator_cannot_be_started():
    problem = _Problem()

    def no_traffic():
        raise RuntimeError("load generator produced no traffic within 900s")

    problem.app.wrk.wait_for_traffic = no_traffic
    verdict = ScenarioMitigationOracle(problem).evaluate()
    assert verdict["success"] is False
    assert verdict["reason"] == "no_traffic_observed"
    assert verdict["detail"]["failed_checks"] == ["traffic_observed"]
    assert problem.phases == ["declaration"]


def test_capture_baseline_skips_calibration_when_the_fault_ships_with_the_release(no_sleep):
    problem = _Problem()
    problem.HEALTHY_BASELINE = False
    oracle = ScenarioMitigationOracle(problem)
    oracle.capture_baseline()
    assert oracle.latency_baseline is None
    assert problem.app.wrk.calls == []


class _CompletedWindowWorkload(_Workload):
    def __init__(self, latest, episodes=("a", "a")):
        super().__init__()
        self.latest = iter(latest)
        self.episodes = iter(episodes)
        self.windows = []
        self.last_latest = 100

    def latest_sent_s(self):
        self.last_latest = next(self.latest)
        return self.last_latest

    def status(self):
        return {"latest_sent_s": self.last_latest, "episode_id": next(self.episodes)}

    def summary(self, since, latency_percentile, settle_s, until_s=None):
        self.windows.append((since, until_s))
        return _summary()


def test_baseline_waits_for_late_requests_then_reads_the_closed_window(no_sleep):
    problem = _Problem()
    workload = _CompletedWindowWorkload([180, 240])
    problem.app.wrk = workload
    problem.outcome_spec = lambda: OutcomeSpec(THRESHOLDS, completion_timeout_s=60)
    oracle = ScenarioMitigationOracle(problem)
    oracle.capture_baseline()
    assert no_sleep == [80, 60]
    assert workload.windows == [(0, 180)]
    assert oracle.latency_baseline["overall"]["peak"] == 400


def test_soak_waits_for_late_requests_without_counting_later_arrivals(no_sleep):
    problem = _Problem()
    workload = _CompletedWindowWorkload([280, 340])
    problem.app.wrk = workload
    problem.outcome_spec = lambda: OutcomeSpec(THRESHOLDS, soak_s=180, completion_timeout_s=60)
    assert ScenarioMitigationOracle(problem).evaluate()["success"] is True
    assert no_sleep == [180, 60]
    assert workload.windows == [(100, 280)]


def test_workload_restart_cannot_replace_the_measurement_window():
    problem = _Problem()
    workload = _CompletedWindowWorkload([280, 340], episodes=("old", "new"))
    problem.app.wrk = workload
    problem.outcome_spec = lambda: OutcomeSpec(THRESHOLDS, soak_s=180, completion_timeout_s=60)
    result = ScenarioMitigationOracle(problem).evaluate()
    assert result["success"] is False
    # Not "no traffic": the load generator sent plenty. Its clock went backwards
    # across a restart, so the window cannot be measured.
    assert result["reason"] == "workload_window_unusable"
    assert result["failure_class"] == FailureClass.AMBIGUOUS
    assert workload.windows == []


def test_native_baseline_rejects_missing_latency_samples(monkeypatch):
    problem = _Problem()
    workload = _CompletedWindowWorkload([180, 240])
    problem.app.wrk = workload
    problem.outcome_spec = lambda: OutcomeSpec(THRESHOLDS, completion_timeout_s=60)
    summary = _summary()
    summary["latency"].pop("peak")
    monkeypatch.setattr(workload, "summary", lambda *args, **kwargs: summary)
    with pytest.raises(RuntimeError, match="complete healthy latency window") as raised:
        ScenarioMitigationOracle(problem).capture_baseline()
    assert "missing required samples" in str(raised.value.__cause__)


def test_missing_latency_is_an_incomplete_measurement_not_an_agent_error(monkeypatch):
    problem = _Problem()
    summary = _summary()
    summary["latency"].pop("peak")
    monkeypatch.setattr(problem.app.wrk, "summary", lambda *args, **kwargs: summary)
    result = ScenarioMitigationOracle(problem).evaluate()
    assert result["success"] is False
    assert result["reason"] == "no_traffic_observed"
    assert result["failure_class"] == FailureClass.AMBIGUOUS


def test_summary_error_returns_a_measurement_failure(monkeypatch):
    problem = _Problem()

    def unavailable(*args, **kwargs):
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(problem.app.wrk, "summary", unavailable)
    result = ScenarioMitigationOracle(problem).evaluate()
    assert result["success"] is False
    assert result["detail"]["failed_checks"] == ["workload_window_intact"]
    assert result["reason"] == "workload_window_unusable"
    assert "ledger unavailable" in result["detail"]["checks"][-1]["detail"]["error"]


def test_a_check_that_could_not_be_run_is_not_reported_as_an_unhealthy_application(offline_cluster):
    """A `kubectl exec` that times out at grade time measured nothing about the app."""
    from sregym.conductor.oracles.failure import classify
    from tests.scenarios.cases import SCENARIO_PROBLEMS

    problem = SCENARIO_PROBLEMS["frappe_writes_and_queue_oom"]()

    def unreachable(phase):
        raise RuntimeError("Command timed out after 60s: kubectl exec -n frappe sts/frappe-mariadb-subchart")

    problem.legs[0].checks = unreachable
    failed = [result for result in problem.run_checks("declaration") if not result.passed]

    assert failed, "the raised check is still recorded as a failure"
    assert all(result.reason != "service_unhealthy" for result in failed)
    assert failed[0].reason == "oracle_command_failed"
    assert "timed out" in failed[0].detail["error"]
    # Unscored rather than charged to the model: an agent can break the exec
    # path and so can the cluster, and this check cannot tell them apart.
    assert classify(failed[0].reason, ScenarioMitigationOracle.FAILURE_CLASSES) == FailureClass.AMBIGUOUS
