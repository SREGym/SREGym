from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sregym.conductor.oracles import workload_health as common
from sregym.conductor.oracles.scenario import OutcomeSpec, evaluate_outcome
from sregym.generators.workload.app_loadgen_ledger import summarize


def summary(*, correct=True, dropped=0, latency=10, critical_broken=False):
    return summarize(
        [
            {
                "sent_s": 210 + number,
                "driver": "critical" if number < 4 else "read",
                "ok": not (critical_broken and number < 4),
                "correct": correct,
                "dropped": number < dropped,
                "phase": "peak" if number % 2 else "trough",
                "latency_ms": latency,
            }
            for number in range(100)
        ]
    )


@pytest.fixture
def state(monkeypatch):
    sleeps = []
    monkeypatch.setattr(common.time, "sleep", sleeps.append)
    workload = Mock()
    workload.status.side_effect = [{"episode_id": "one", "latest_sent_s": point} for point in [200, 230, 350, 410]]
    workload.summary.return_value = summary()
    app = SimpleNamespace(wrk=workload, app_id="slack-spine", WORKLOAD_COMPLETION_TIMEOUT_S=60)
    oracle = common.LoadgenHealthOracle(SimpleNamespace(app=app))
    oracle.baseline = summary()
    return oracle, workload, sleeps


def test_healthy_complete_window_passes(state):
    oracle, workload, sleeps = state
    assert oracle.evaluate()["success"] is True
    assert sleeps == [30, 120, 60]
    workload.summary.assert_called_once_with(230.0, until_s=350.0)


@pytest.mark.parametrize(
    "measurement",
    [summary(correct=False), summary(dropped=99), summary(latency=60000), summary(critical_broken=True)],
)
def test_correctness_drops_latency_and_each_regular_driver_are_graded(state, measurement):
    oracle, workload, _ = state
    workload.summary.return_value = measurement
    result = oracle.evaluate()
    assert result["success"] is False
    assert result["reason"] == "service_unhealthy"


@pytest.mark.parametrize("during", [1, 2, 3])
def test_episode_replacement_cannot_supply_a_healthy_measurement(state, during):
    oracle, workload, _ = state
    states = [{"episode_id": "one", "latest_sent_s": value} for value in [200, 230, 350, 410]]
    states[during]["episode_id"] = "two"
    workload.status.side_effect = states
    result = oracle.evaluate()
    assert result["success"] is False
    assert result["reason"] == "loadgen_unavailable"
    workload.summary.assert_not_called()


def test_stalled_workload_does_not_reuse_old_records(state):
    oracle, workload, _ = state
    workload.status.side_effect = None
    workload.status.return_value = {"episode_id": "one", "latest_sent_s": 200}
    assert oracle.evaluate()["success"] is False
    workload.summary.assert_not_called()


def test_capture_requires_a_healthy_complete_baseline(state):
    oracle, workload, sleeps = state
    workload.status.side_effect = [{"episode_id": "one", "latest_sent_s": value} for value in [200, 260]]
    oracle.capture_baseline()
    workload.summary.assert_called_once_with(80.0, until_s=200.0)
    assert sleeps == [60]


def test_incorrect_baseline_stops_before_injection(state):
    oracle, workload, _ = state
    oracle.BASELINE_TIMEOUT_S = 0
    workload.summary.return_value = summary(correct=False)
    with pytest.raises(RuntimeError, match="baseline is not healthy"):
        oracle.capture_baseline()
    assert oracle.baseline is None


def test_transient_startup_errors_must_clear_before_baseline_is_accepted(state):
    oracle, workload, _ = state
    workload.status.side_effect = [{"episode_id": "one", "latest_sent_s": value} for value in [200, 260, 270, 330]]
    workload.summary.side_effect = [summary(critical_broken=True), summary()]
    oracle.capture_baseline()
    assert oracle.baseline["failures"] == 0
    assert workload.summary.call_count == 2


def test_intermittent_file_download_is_not_required_in_every_window(state):
    oracle, workload, _ = state
    oracle.baseline = deepcopy(oracle.baseline)
    oracle.baseline["by_driver"]["session_file_download"] = deepcopy(oracle.baseline["by_driver"]["read"])
    assert oracle.evaluate()["success"] is True


def test_missing_well_sampled_driver_fails(state):
    """A driver the baseline offered 96 times is absent only if something stopped it."""
    oracle, workload, _ = state
    measurement = summary()
    del measurement["by_driver"]["read"]
    workload.summary.return_value = measurement
    assert oracle.evaluate()["success"] is False


def test_missing_rare_driver_is_not_evidence(state):
    """A driver the baseline offered four times is absent by luck one window in 55."""
    oracle, workload, _ = state
    measurement = summary()
    del measurement["by_driver"]["critical"]
    workload.summary.return_value = measurement
    result = oracle.evaluate()
    assert result["success"] is True
    check = next(c for c in result["checks"] if c["name"] == "driver_critical_within_limits")
    assert check["detail"]["evidence"] == {"reason": "no arrivals", "decisive": False}


# ---------------------------------------------------------------- sampling noise
#
# The driver mix below is the one measured in the 1.2 calibration logs (the
# per-driver counts of an accepted healthy slack-spine baseline), plus
# ``session_delete`` at the six requests that decided
# ``calico_route_reflector_label_drift_slack_spine`` attempt 2.
# ``session_history`` carries the arrivals the latency counts exclude so the
# window totals the 2,849 requests that attempt recorded.

SLACK_MIX = {
    "session_history": 2135,
    "session_unread": 255,
    "session_post": 199,
    "session_thread": 120,
    "session_file_upload": 29,
    "session_presence": 26,
    "session_login": 23,
    "session_reply": 19,
    "session_reaction": 16,
    "session_search": 13,
    "session_edit": 8,
    "session_delete": 6,
}


def window(*, failures=None, latency_ms=41.0, mix=None):
    """A ledger summary for one measurement window of the slack-spine mix."""
    failures = failures or {}
    mix = SLACK_MIX if mix is None else mix
    records = []
    sent = 100.0
    for driver, offered in mix.items():
        for index in range(offered):
            sent += 0.04
            failed = index < failures.get(driver, 0)
            records.append(
                {
                    "sent_s": sent,
                    "driver": driver,
                    "ok": not failed,
                    "correct": not failed,
                    "dropped": False,
                    "phase": "c1.peak" if index % 3 else "c1.trough",
                    "latency_ms": latency_ms,
                }
            )
    return summarize(records)


@pytest.fixture
def slack(monkeypatch):
    """A slack-spine health oracle over a clean measured baseline."""
    monkeypatch.setattr(common.time, "sleep", lambda *_: None)
    workload = Mock()
    workload.status.side_effect = [{"episode_id": "one", "latest_sent_s": p} for p in [200, 230, 350, 410]]
    app = SimpleNamespace(wrk=workload, app_id="slack-spine", WORKLOAD_COMPLETION_TIMEOUT_S=60)
    oracle = common.LoadgenHealthOracle(SimpleNamespace(app=app))
    oracle.baseline = window()
    return oracle, workload


def test_the_reproduced_flake_no_longer_fails_the_attempt(slack):
    """calico attempt 2: one failed request in 2,849, landing on a 6-request driver.

    Attempt 1 had the same single failure on a 25-request driver and passed.
    Opposite verdicts from identical evidence is the defect; both must pass.
    """
    oracle, workload = slack
    workload.summary.return_value = window(failures={"session_delete": 1})
    result = oracle.evaluate()
    assert result["success"] is True
    delete = next(c for c in result["checks"] if c["name"] == "driver_session_delete_within_limits")
    assert delete["detail"]["goodput"]["value"] == pytest.approx(5 / 6)
    assert delete["detail"]["goodput"]["evidence"]["decisive"] is False


def test_the_same_window_failed_before_the_fix(slack):
    """The control for the test above: point estimates fail it, evidence does not."""
    oracle, _ = slack
    measurement = window(failures={"session_delete": 1})
    spec = oracle._spec(measurement)
    failed = [c.name for c in evaluate_outcome(measurement, replace(spec, significance=None)) if not c.passed]
    assert failed == ["driver_session_delete_within_limits"]
    assert [c.name for c in evaluate_outcome(measurement, spec) if not c.passed] == []


def test_the_reproduced_pass_still_passes(slack):
    """calico attempt 1: the same lone failure on the 25-request driver."""
    oracle, workload = slack
    workload.summary.return_value = window(failures={"session_reaction": 1})
    assert oracle.evaluate()["success"] is True


def test_a_broadly_failing_application_still_fails(slack):
    """7% of the busiest driver failing is a real regression, and is caught."""
    oracle, workload = slack
    workload.summary.return_value = window(failures={"session_history": 150})
    result = oracle.evaluate()
    assert result["success"] is False
    assert result["reason"] == "service_unhealthy"


def test_a_rare_driver_that_is_entirely_broken_still_fails(slack):
    """Few samples must not become immunity: all six requests failing is decisive."""
    oracle, workload = slack
    workload.summary.return_value = window(failures={"session_delete": 6})
    result = oracle.evaluate()
    assert result["success"] is False
    assert result["reason"] == "service_unhealthy"


def test_every_driver_losing_one_request_still_fails(slack):
    """The aggregate keeps its power when no single driver has any."""
    oracle, workload = slack
    workload.summary.return_value = window(failures={driver: offered // 3 for driver, offered in SLACK_MIX.items()})
    assert oracle.evaluate()["success"] is False


def test_a_slow_window_fails_a_band_the_old_floor_let_through(slack, monkeypatch):
    """A 500 ms p99 against a 41 ms healthy baseline is a regression."""
    oracle, workload = slack
    workload.summary.return_value = window(latency_ms=500.0)
    assert oracle.evaluate()["success"] is False

    # The control: the pre-fix band floored every phase at 1000 ms, so the
    # identical window passed. Removing the cap restores that behaviour.
    workload.status.side_effect = [{"episode_id": "one", "latest_sent_s": p} for p in [200, 230, 350, 410]]
    monkeypatch.setattr(common.LoadgenHealthOracle, "LATENCY_HEADROOM", float("inf"))
    assert oracle.evaluate()["success"] is True


def test_a_noisy_but_fast_window_passes(slack):
    """The worst healthy window-to-window p99 ratio measured in 1.2: 41 ms to 101.5 ms."""
    oracle, workload = slack
    workload.summary.return_value = window(latency_ms=101.5)
    assert oracle.evaluate()["success"] is True


def test_the_latency_band_tracks_the_baseline_and_never_loosens():
    """Derived from the healthy p99, and never above the band it replaced."""
    for healthy in (41.0, 86.0, 250.0, 500.0, 4134.0):
        stats = {"latency": {"peak": {"n": 1986, "p_ms": healthy}}}
        band = common.LoadgenHealthOracle._latency_bands(stats)["peak"]
        assert band <= max(1000.0, 2.0 * healthy)
        assert band <= 4.0 * healthy


def test_a_baseline_candidate_is_held_to_the_gates_own_bands(slack):
    """A sick window must not be accepted as the healthy reference.

    The acceptance bands used to be derived from the candidate itself, which
    admitted any window whose error rate was under 15%.
    """
    oracle, workload = slack
    oracle.BASELINE_TIMEOUT_S = 0
    workload.status.side_effect = [{"episode_id": "one", "latest_sent_s": p} for p in [200, 260]]
    workload.summary.return_value = window(failures={"session_history": 280})
    with pytest.raises(RuntimeError, match="baseline is not healthy"):
        oracle.capture_baseline()


def test_a_baseline_candidate_is_not_retried_for_one_unlucky_request(slack):
    """The retry loop ages out warm-up, it does not resample until a window is clean.

    One failed request on a 6-request driver used to reject the candidate and
    slide the window forward, which is what made the accepted baseline a
    best-of-N sample compared against a single-shot measurement.
    """
    oracle, workload = slack
    workload.status.side_effect = [{"episode_id": "one", "latest_sent_s": p} for p in [200, 260]]
    workload.summary.return_value = window(failures={"session_delete": 1})
    oracle.capture_baseline()
    assert workload.summary.call_count == 1


def test_native_contract_consumers_keep_point_estimate_grading():
    """The shared gate is unchanged for every oracle that did not opt in."""
    assert OutcomeSpec({}).significance is None
    measurement = window(failures={"session_delete": 1})
    spec = OutcomeSpec(
        {"by_driver": {"session_delete": {"error_rate_max": 0.05, "goodput_min_ratio": 0.95}}},
        gate_latency=False,
        tolerance=0.0,
    )
    failed = [c.name for c in evaluate_outcome(measurement, spec) if not c.passed]
    assert failed == ["driver_session_delete_within_limits"]
