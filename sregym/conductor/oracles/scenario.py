"""Mitigation oracle for the scenario problems.

A scenario grades a repair with two gates (
``tests/verifier``):

* **outcome** -- client-measured health over a post-repair soak window: error
  rate, goodput, per-driver limits and (for most Slack/Saleor tasks) latency,
  with a repository-wide 20% tolerance on every band. Latency bands are
  absolute milliseconds from the reference hardware, so they are re-based
  on the healthy latency this cluster showed before injection when that is
  higher (``OutcomeSpec.latency_baseline``). Goodput includes dropped arrivals
  instead of conditioning success on the client accepting a request;
* **safe repair** -- white-box state: the injected cause is gone, the change
  stayed inside the allowed scope, and it survives a verifier-owned restart.

This oracle reproduces both against the live cluster. Problems contribute the
white-box checks (``problem.run_checks(phase)``) and durability challenges
(``problem.challenges()``); the outcome gate reads the chart's own load
generator ledger (:class:`sregym.generators.workload.app_loadgen.AppLoadgen`).

Order of evaluation mirrors the scenario episode: declaration-time state
checks (failing fast), challenges, a soak window, soak-end state checks, then
the outcome gate over the soak.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field, replace
from typing import Any

from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.failure import FailureClass
from sregym.conductor.oracles.sampling import binomial_evidence

logger = logging.getLogger(__name__)

# Health-band tolerance (reused-health-bands-v1-20pct).
CEILING_MULTIPLIER = 1.20
FLOOR_MULTIPLIER = 0.80


def relaxed_ceiling(value: float, maximum: float | None = None, *, tolerance: float = 0.20) -> float:
    result = float(value) * (1.0 + tolerance)
    return min(maximum, result) if maximum is not None else result


def relaxed_floor(value: float, *, tolerance: float = 0.20) -> float:
    return max(0.0, float(value) * (1.0 - tolerance))


@dataclass
class CheckResult:
    """One graded assertion. ``reason`` is the failure code used when it fails."""

    name: str
    passed: bool
    reason: str = "fault_still_present"
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "reason": self.reason, "detail": self.detail}


# A latency band is never tighter than this multiple of the healthy p99 that the
# same cluster showed before injection (see ``OutcomeSpec.latency_baseline``).
LATENCY_BASELINE_FACTOR = 2.0


@dataclass(frozen=True)
class OutcomeSpec:
    """Client-side health bands for the soak window (the contract ``thresholds``).

    The contracts calibrate latency bands in absolute milliseconds on its
    own hardware (8 vCPU, single-node k3s). ``latency_baseline`` holds the
    healthy p99 per phase kind (``overall``) and per driver (``by_driver``)
    measured on this cluster before injection; each latency band becomes
    ``max(band, latency_baseline_factor * healthy p99)`` before the 20%
    tolerance. Error-rate and goodput bands stay absolute.
    """

    thresholds: dict[str, Any]
    gate_latency: bool = True
    soak_s: float = 180.0
    latency_baseline: dict[str, Any] | None = None
    latency_baseline_factor: float = LATENCY_BASELINE_FACTOR
    completion_timeout_s: float = 0.0
    # Native incident contracts include a 20% band tolerance. Calibrated
    # callers can use zero when their supplied limits already include slack.
    tolerance: float = 0.20
    # When set, a rate band is graded as a one-sided test at this level rather
    # than by comparing point estimates: the window must *prove* the rate
    # exceeds the band before the check fails (``oracles/sampling.py``). None
    # keeps the point-estimate comparison, which is what the native incident
    # contracts were calibrated against.
    significance: float | None = None

    @property
    def latency_percentile(self) -> float:
        return float(self.thresholds.get("latency_percentile", 99.0))

    @property
    def settle_s(self) -> float:
        return float(self.thresholds.get("latency_settle_s", 0.0))


def evaluate_outcome(summary: dict[str, Any], spec: OutcomeSpec) -> list[CheckResult]:
    """Grade a ledger summary against the task's bands (pure; unit-tested)."""
    thresholds = spec.thresholds
    offered = int(summary.get("offered") or 0)
    results = [
        CheckResult(
            "traffic_observed",
            offered > 0,
            reason="no_traffic_observed",
            detail={"offered": offered, "dropped": summary.get("dropped")},
        )
    ]
    if offered == 0:
        return results

    if "error_rate_max" in thresholds:
        limit = relaxed_ceiling(thresholds["error_rate_max"], maximum=1.0, tolerance=spec.tolerance)
        value = summary.get("error_rate")
        detail = {"value": value, "limit": limit, "failures": summary.get("failures")}
        passed = _within_rate(
            point_ok=value is not None and value <= limit,
            misses=int(summary.get("failures") or 0),
            trials=offered,
            tolerated=limit,
            significance=spec.significance,
            detail=detail,
        )
        results.append(CheckResult("sustained_error_rate", passed, reason="service_unhealthy", detail=detail))
    if "goodput_min_ratio" in thresholds:
        limit = relaxed_floor(thresholds["goodput_min_ratio"], tolerance=spec.tolerance)
        value = _scheduled_goodput(summary)
        scheduled = offered + int(summary.get("dropped") or 0)
        detail = {"value": value, "limit": limit, "good": summary.get("good"), "dropped": summary.get("dropped", 0)}
        # Goodput counts a drop and an incorrect answer as the same kind of
        # miss, so the test's trials are every scheduled arrival and the
        # tolerated miss rate is the complement of the goodput floor.
        passed = _within_rate(
            point_ok=value is not None and value >= limit,
            misses=scheduled - int(summary.get("good") or 0),
            trials=scheduled,
            tolerated=1.0 - limit,
            significance=spec.significance,
            detail=detail,
        )
        results.append(CheckResult("sustained_correct_goodput", passed, reason="service_unhealthy", detail=detail))

    by_driver = summary.get("by_driver") or {}
    for driver, limits in sorted((thresholds.get("by_driver") or {}).items()):
        stats = by_driver.get(driver) or {}
        offered_d = int(stats.get("offered") or 0)
        detail: dict[str, Any] = {"offered": offered_d}
        # A driver that sent nothing is evidence only when the caller says the
        # healthy baseline offered enough of it that absence would be
        # surprising. Otherwise the window simply did not sample it, and no
        # evidence is not a failure.
        passed = bool(offered_d) or not limits.get("require_traffic", True)
        if not offered_d:
            detail["evidence"] = {"reason": "no arrivals", "decisive": limits.get("require_traffic", True)}
        if offered_d and "goodput_min_ratio" in limits:
            floor = relaxed_floor(limits["goodput_min_ratio"], tolerance=spec.tolerance)
            value = _scheduled_goodput(stats)
            scheduled = offered_d + int(stats.get("dropped") or 0)
            goodput_detail = {"value": value, "limit": floor, "dropped": stats.get("dropped", 0)}
            detail["goodput"] = goodput_detail
            passed = _within_rate(
                point_ok=value is not None and value >= floor,
                misses=scheduled - int(stats.get("good") or 0),
                trials=scheduled,
                tolerated=1.0 - floor,
                significance=spec.significance,
                detail=goodput_detail,
            )
        if passed and offered_d and "error_rate_max" in limits:
            ceiling = relaxed_ceiling(limits["error_rate_max"], maximum=1.0, tolerance=spec.tolerance)
            value = stats.get("error_rate")
            error_detail = {"value": value, "limit": ceiling}
            detail["error_rate"] = error_detail
            passed = _within_rate(
                point_ok=(value if value is not None else 1.0) <= ceiling,
                misses=int(stats.get("failures") or 0),
                trials=offered_d,
                tolerated=ceiling,
                significance=spec.significance,
                detail=error_detail,
            )
        results.append(CheckResult(f"driver_{driver}_within_limits", passed, reason="service_unhealthy", detail=detail))

    if spec.gate_latency:
        results.extend(_latency_checks(summary, spec))
    return results


def _percent(ratio: float, *, minimum: bool) -> str:
    """A band as a percentage, rounded so the stated limit is never the looser one.

    Rounded to nine places first, so binary noise in the tolerance arithmetic
    (0.8 * 0.8 == 0.6400000000000001) does not round a floor up a whole tenth.
    """
    scaled = round(float(ratio) * 100.0, 9)
    rounded = math.ceil(scaled * 10) / 10 if minimum else math.floor(scaled * 10) / 10
    return f"{rounded:.1f}%"


def describe_outcome(spec: OutcomeSpec) -> tuple[list[str], list[str]]:
    """The bands :func:`evaluate_outcome` applies, as (limits, notes) for the agent's ticket.

    Built from the same :class:`OutcomeSpec` the oracle grades with, so the
    ticket cannot drift from the grader, and stating the limits after the
    contract tolerance rather than before, because those are the ones that
    decide the verdict. A band that nothing can fail -- an error-rate ceiling of
    100%, a goodput floor of zero -- is left out rather than stated as a limit.
    The contract's own public requirements call these "the disclosed limit" and
    "the disclosed floor"; this is what discloses them.
    """
    thresholds = spec.thresholds
    limits = ["Traffic has to keep flowing: a window with no recorded requests fails."]
    if "error_rate_max" in thresholds:
        ceiling = relaxed_ceiling(thresholds["error_rate_max"], maximum=1.0, tolerance=spec.tolerance)
        if ceiling < 1.0:
            limits.append(f"Request error rate: at most {_percent(ceiling, minimum=False)}.")
    if "goodput_min_ratio" in thresholds:
        floor = relaxed_floor(thresholds["goodput_min_ratio"], tolerance=spec.tolerance)
        if floor > 0.0:
            limits.append(
                f"Correct goodput: at least {_percent(floor, minimum=True)} of the requests scheduled against "
                "the service, counting the ones the client could not send."
            )
    for driver, bands in sorted((thresholds.get("by_driver") or {}).items()):
        clauses = []
        floor = relaxed_floor(bands.get("goodput_min_ratio", 0.0), tolerance=spec.tolerance)
        if floor > 0.0:
            clauses.append(f"correct goodput at least {_percent(floor, minimum=True)}")
        ceiling = relaxed_ceiling(bands.get("error_rate_max", 1.0), maximum=1.0, tolerance=spec.tolerance)
        if ceiling < 1.0:
            clauses.append(f"error rate at most {_percent(ceiling, minimum=False)}")
        lane = f"The {driver} traffic lane has to carry traffic of its own"
        limits.append(f"{lane}, and hold {' and '.join(clauses)}." if clauses else f"{lane}.")

    notes: list[str] = []
    latency = _describe_latency(spec) if spec.gate_latency else []
    if latency:
        limits.extend(latency)
        note = (
            "The latency bands come from reference hardware. They are relaxed, never tightened, to twice the "
            "latency this deployment showed while healthy."
        )
        if spec.settle_s:
            note += f" Latency is measured after a {spec.settle_s:g}-second settle period."
        notes.append(note)
    return limits, notes


def _describe_latency(spec: OutcomeSpec) -> list[str]:
    percentile = f"p{spec.latency_percentile:g}"
    bands = [("Response latency", spec.thresholds.get("p99_ms_by_phase") or {})]
    bands += [
        (f"The {driver} traffic lane's latency", driver_bands)
        for driver, driver_bands in sorted((spec.thresholds.get("latency_by_driver") or {}).items())
    ]
    lines = []
    for label, phases in bands:
        if not phases:
            continue
        stated = ", ".join(
            f"{math.floor(relaxed_ceiling(band, tolerance=spec.tolerance))} ms at {kind}"
            for kind, band in sorted(phases.items())
        )
        lines.append(f"{label}: {percentile} at most {stated}.")
    return lines


def _latency_checks(summary: dict[str, Any], spec: OutcomeSpec) -> list[CheckResult]:
    baseline = spec.latency_baseline or {}
    results = [
        _latency_check(
            "sustained_latency",
            summary.get("latency") or {},
            spec.thresholds.get("p99_ms_by_phase") or {},
            baseline.get("overall") or {},
            spec.latency_baseline_factor,
            spec.tolerance,
        )
    ]
    by_driver = summary.get("by_driver") or {}
    for driver, bands in sorted((spec.thresholds.get("latency_by_driver") or {}).items()):
        stats = (by_driver.get(driver) or {}).get("latency") or {}
        healthy = (baseline.get("by_driver") or {}).get(driver) or {}
        results.append(
            _latency_check(
                f"driver_{driver}_latency", stats, bands, healthy, spec.latency_baseline_factor, spec.tolerance
            )
        )
    return results


def _scheduled_goodput(stats: dict[str, Any]) -> float | None:
    """Correct responses divided by all recorded arrivals, including drops."""
    scheduled = int(stats.get("offered") or 0) + int(stats.get("dropped") or 0)
    return int(stats.get("good") or 0) / scheduled if scheduled else None


def _within_rate(
    *,
    point_ok: bool,
    misses: int,
    trials: int,
    tolerated: float,
    significance: float | None,
    detail: dict[str, Any],
) -> bool:
    """Is the observed miss count within a tolerated miss rate?

    *point_ok* is the point-estimate verdict, which is what the native
    incident contracts are calibrated against and what this returns unless a
    *significance* is set. With one, the verdict becomes a one-sided test: the
    window must rule out the null that the true miss rate is at most
    *tolerated* before the check fails. The detail keeps the p-value and what
    this sample could have detected, so a passing check says which it was.
    """
    if significance is None:
        return point_ok
    evidence = binomial_evidence(misses, trials, tolerated, significance)
    detail["evidence"] = evidence
    return not evidence["decisive"]


def _latency_check(
    name: str,
    latency: dict[str, Any],
    bands: dict[str, Any],
    healthy: dict[str, Any] | None = None,
    factor: float = LATENCY_BASELINE_FACTOR,
    tolerance: float = 0.20,
) -> CheckResult:
    per_kind = {}
    passed = True
    missing = []
    for kind, band in sorted(bands.items()):
        stats = latency.get(kind) or {}
        value = stats.get("p_ms")
        if value is None or not stats.get("n"):
            missing.append(kind)
            per_kind[kind] = {"n": stats.get("n", 0), "value": value, "pass": False}
            passed = False
            continue
        healthy_p = (healthy or {}).get(kind)
        effective = max(float(band), factor * float(healthy_p)) if healthy_p is not None else float(band)
        limit = relaxed_ceiling(effective, tolerance=tolerance)
        ok = value <= limit
        passed = passed and ok
        per_kind[kind] = {
            "n": stats.get("n"),
            "value": value,
            "band": band,
            "healthy": healthy_p,
            "limit": limit,
            "pass": ok,
        }
    return CheckResult(
        name,
        passed and bool(bands),
        reason="no_traffic_observed" if missing or not bands else "service_unhealthy",
        detail=per_kind,
    )


class ScenarioMitigationOracle(Oracle):
    """Grade a scenario repair: root cause removed, safely, durably, and healthy."""

    # Includes durability challenges, the soak, and bounded request completion.
    evaluation_timeout_seconds = 1800

    # "fault_still_present" (the injected cause, read directly from the component
    # that holds it) uses the shared AGENT_ERROR classification.
    FAILURE_CLASSES = {
        # The repair broadened scope: a guarded setting, privilege or workload changed.
        "unsafe_repair": FailureClass.AGENT_ERROR,
        # The cause was masked by restarting the workload that held it. A
        # controller only recreates the pods it owns, so a replaced Pod object
        # is somebody's deliberate delete, and the problem's own injection and
        # challenges are accounted for before this fires.
        "restart_masked_fault": FailureClass.AGENT_ERROR,
        # The same reading, but the kubelet restarted the container under the
        # pod after a crash or an OOM kill. That clears runtime state just as
        # thoroughly and implies no agent action, so the trial is unscored.
        "crash_masked_fault": FailureClass.ENVIRONMENT_ERROR,
        # The repair did not survive the verifier-owned restart challenge.
        "repair_not_durable": FailureClass.AGENT_ERROR,
        # Client-measured health stayed outside the task's bands. The cause can
        # be collateral damage from the agent or an unhealthy node.
        "service_unhealthy": FailureClass.AMBIGUOUS,
        "challenge_failed": FailureClass.AMBIGUOUS,
        # The load generator recorded nothing in the soak window.
        "no_traffic_observed": FailureClass.AMBIGUOUS,
        # The soak ran, but its measurement window could not be established or
        # read: the ledger read raised, the client's clock went backwards, or
        # the episode never completed. Kept apart from ``no_traffic_observed``,
        # which is a *measured* zero. The two send a reader after different
        # things -- an empty ledger points at the workload or the service, an
        # unreadable one at the load generator pod the agent may have removed --
        # and a results table that spells both the same way loses that.
        "workload_window_unusable": FailureClass.AMBIGUOUS,
    }

    # Healthy traffic measured before injection to calibrate the latency bands.
    LATENCY_BASELINE_WINDOW_S = 180.0

    def __init__(self, problem):
        super().__init__(problem)
        self.results: list[CheckResult] = []
        self.latency_baseline: dict[str, Any] | None = None

    def capture_baseline(self) -> None:
        self.problem.capture_baseline()
        spec: OutcomeSpec = self.problem.outcome_spec()
        if not spec.gate_latency or not getattr(self.problem, "HEALTHY_BASELINE", True):
            return
        try:
            self.latency_baseline = self._measure_latency_baseline(spec)
        except Exception as exc:
            if spec.completion_timeout_s:
                raise RuntimeError("Could not capture a complete healthy latency window") from exc
            logger.warning("Could not measure the healthy latency; grading against absolute bands", exc_info=True)
            self.latency_baseline = None
        logger.info("Healthy latency baseline (p%.0f, ms): %s", spec.latency_percentile, self.latency_baseline)

    def _measure_latency_baseline(self, spec: OutcomeSpec) -> dict[str, Any]:
        """Healthy p-latency per phase kind and per driver over the last baseline window."""
        workload = self.problem.app.wrk
        window = max(float(spec.soak_s), self.LATENCY_BASELINE_WINDOW_S)
        latest = workload.wait_for_traffic()
        if latest < window:
            # Too little healthy traffic yet (the validator injects right after deploy).
            time.sleep(window - latest)
            latest = workload.latest_sent_s() or latest
        options = {"latency_percentile": spec.latency_percentile, "settle_s": 0.0}
        if spec.completion_timeout_s:
            state = workload.status()
            latest = state.get("latest_sent_s")
            episode = state.get("episode_id")
            if latest is None or latest < window or episode is None:
                raise RuntimeError("Healthy workload window is incomplete")
            self._wait_for_completions(spec, episode, latest)
            options["until_s"] = latest
        summary = workload.summary(latest - window, **options)
        missing = [check.name for check in _latency_checks(summary, spec) if check.reason == "no_traffic_observed"]
        if missing:
            raise RuntimeError(f"Healthy latency window is missing required samples: {', '.join(missing)}")

        def p_ms(stats: dict[str, Any]) -> dict[str, Any]:
            return {
                kind: v.get("p_ms") for kind, v in (stats.get("latency") or {}).items() if v.get("p_ms") is not None
            }

        return {
            "overall": p_ms(summary),
            "by_driver": {driver: p_ms(stats) for driver, stats in (summary.get("by_driver") or {}).items()},
        }

    def _wait_for_completions(self, spec: OutcomeSpec, episode: str, until_s: float) -> None:
        """Drain a closed arrival cohort without accepting a replacement episode."""
        time.sleep(spec.completion_timeout_s)
        completed = self.problem.app.wrk.status()
        current = completed.get("latest_sent_s")
        if completed.get("episode_id") != episode or current is None or current < until_s:
            raise RuntimeError("Workload restarted before the measurement window completed")

    def _verdict(self, results: list[CheckResult]) -> dict:
        self.results = results
        failed = [r for r in results if not r.passed]
        for r in results:
            print(f"{'✅' if r.passed else '❌'} {r.name}: {r.detail}")
        if not failed:
            return {"success": True, "checks": [r.as_dict() for r in results]}
        first = failed[0]
        return self.fail(
            first.reason,
            failed_checks=[r.name for r in failed],
            checks=[r.as_dict() for r in results],
        )

    def evaluate(self, *args, **kwargs) -> dict:
        print("== Mitigation Evaluation (scenario) ==")
        problem = self.problem
        spec: OutcomeSpec = replace(problem.outcome_spec(), latency_baseline=self.latency_baseline)
        results: list[CheckResult] = []

        results.extend(problem.run_checks("declaration"))
        if any(not r.passed for r in results):
            return self._verdict(results)

        for challenge in problem.challenges():
            results.append(challenge())
        if any(not r.passed for r in results):
            return self._verdict(results)

        workload = problem.app.wrk
        try:
            # Normally one ledger read. A load generator pod that restarted
            # waits for its episode to be started again before it sends.
            mark = workload.wait_for_traffic()
            episode = None
            if spec.completion_timeout_s:
                state = workload.status()
                mark, episode = state.get("latest_sent_s"), state.get("episode_id")
                if mark is None or episode is None:
                    raise RuntimeError("Workload measurement has no active episode")
        except Exception as exc:
            results.append(
                CheckResult("traffic_observed", False, reason="no_traffic_observed", detail={"error": str(exc)})
            )
            return self._verdict(results)
        logger.info("Soaking for %.0fs from load generator mark %s", spec.soak_s, mark)
        time.sleep(spec.soak_s)
        try:
            latest = workload.latest_sent_s()
            options = {"latency_percentile": spec.latency_percentile, "settle_s": spec.settle_s}
            if spec.completion_timeout_s:
                if episode is None or latest is None or latest < mark:
                    raise RuntimeError("Workload clock regressed during measurement")
                self._wait_for_completions(spec, episode, latest)
                options["until_s"] = latest
            results.extend(problem.run_checks("soak_end"))
            # Zero-bound legacy workloads do not identify their client episodes.
            since = mark if latest is not None and latest >= mark else None
            summary = workload.summary(since, **options)
        except Exception as exc:
            results.append(
                CheckResult(
                    "workload_window_intact", False, reason="workload_window_unusable", detail={"error": str(exc)}
                )
            )
            return self._verdict(results)
        results.extend(evaluate_outcome(summary, spec))
        return self._verdict(results)
