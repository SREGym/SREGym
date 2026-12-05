"""Oracles: workload health."""

from __future__ import annotations

import math
import time

from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.scenario import OutcomeSpec, evaluate_outcome


class LoadgenHealthOracle(Oracle):
    """Compare a complete post-repair traffic window with the healthy baseline.

    This is the application-health half of every ported 1.2 problem, so what
    it can and cannot decide is worth stating plainly.

    **It grades correctness, and only coarsely grades speed.** Error rate and
    goodput are what it measures well. The latency band is derived from the
    healthy baseline but is bounded below by an absolute band, because the
    baseline is captured while the application is still warming: across 44
    paired windows in the 1.2 calibration logs the accepted healthy baseline
    p99 ranged from 36 ms to 10.5 s, while the graded windows clustered at
    32-152 ms. A band read straight off such a baseline would be meaningless
    in both directions.

    **A latency-shaped fault can still pass it.** On
    ``workload_imbalance_slack_spine`` the graded window's p99 was *lower*
    than the healthy baseline's in all three attempts where the injected
    9-18x CPU skew was still present (33.0 ms against a 39.8 ms baseline at
    an 18.6x skew). The skew does not reach client latency at this load, so
    no band, however tight, would catch it. That problem needs its own
    oracle to grade the skew; this gate is not a substitute, and tightening
    the band further would only fail healthy clusters.

    **Rate bands are graded as evidence, not as point estimates.** See
    ``oracles/sampling.py``: a check fails only when the window rules out the
    null that the true rate sits at the band. A driver offering six requests
    cannot fail on one error, and says in its own detail what it could have
    caught.
    """

    FAILURE_CLASSES = {
        "service_unhealthy": "ambiguous",
        "no_traffic_observed": "ambiguous",
        "loadgen_unavailable": "ambiguous",
    }
    WINDOW_S = 120.0
    SOAK_S = 30.0
    ABS_CEILING = 0.05
    BASELINE_FACTOR = 2.0
    SLACK = 0.02
    MAX_CEILING = 0.15
    BASELINE_TIMEOUT_S = 600.0
    # Chance this gate fails a healthy window, per graded attempt. Split
    # across every rate check the window grades rather than spent per check,
    # so thirteen drivers do not get thirteen chances to be unlucky.
    FAMILY_ALPHA = 0.01
    # Headroom over the healthy p99 before a window counts as slow. Measured
    # on the 44 paired (baseline, graded) windows in the 1.2 calibration logs:
    # the largest healthy window-to-window p99 ratio was 2.48, so 4.0 clears
    # the observed maximum by 60%, and none of the 44 would fail this band.
    LATENCY_HEADROOM = 4.0
    # The band a clean baseline produces, and the one a baseline candidate is
    # held to. Error rate zero, so the bands collapse to ABS_CEILING.
    HEALTHY_REFERENCE = {"error_rate": 0.0}

    def __init__(self, problem, window_s: float | None = None, soak_s: float | None = None):
        super().__init__(problem)
        self.window_s = float(window_s if window_s is not None else self.WINDOW_S)
        self.soak_s = float(soak_s if soak_s is not None else self.SOAK_S)
        self.baseline: dict | None = None

    @property
    def workload(self):
        app = self.problem.app
        if not hasattr(app, "wrk"):
            app.create_workload()
        return app.wrk

    def _state(self, *, episode: str | None = None, minimum: float = 0.0) -> dict:
        state = self.workload.status()
        latest = state.get("latest_sent_s")
        current_episode = state.get("episode_id")
        if latest is None or current_episode is None or float(latest) < minimum:
            raise RuntimeError("The workload measurement window is incomplete")
        if episode is not None and current_episode != episode:
            raise RuntimeError("The workload restarted during the measurement window")
        return state

    def _completed_window(self, since: float, until: float, episode: str) -> dict:
        # The pinned application declares the longest possible request path.
        # Late completion records must join the closed arrival cohort.
        time.sleep(self.problem.app.WORKLOAD_COMPLETION_TIMEOUT_S)
        self._state(episode=episode, minimum=until)
        return self.workload.summary(since, until_s=until)

    @classmethod
    def _limits(cls, stats: dict) -> dict:
        error_rate = float(stats.get("error_rate") or 0.0)
        ceiling = min(cls.MAX_CEILING, max(cls.ABS_CEILING, cls.BASELINE_FACTOR * error_rate + cls.SLACK))
        return {"error_rate_max": ceiling, "goodput_min_ratio": 1.0 - ceiling}

    @classmethod
    def _latency_bands(cls, stats: dict) -> dict:
        """Per-phase p99 ceilings for a window, from the healthy baseline.

        ``max(1000 ms, 2 x healthy)`` on its own is inert for a fast
        application: against a 40 ms baseline the band is the 1000 ms floor,
        so p99 would have to grow 25x to fail. Capping the band at
        ``LATENCY_HEADROOM x healthy`` makes it track the application that
        was measured. The cap can only lower a band, never raise one, so the
        gate is never weaker here than it was.
        """
        return {
            kind: min(max(1000.0, 2.0 * value["p_ms"]), cls.LATENCY_HEADROOM * value["p_ms"])
            for kind, value in (stats.get("latency") or {}).items()
            if value.get("n") and value.get("p_ms") is not None
        }

    @staticmethod
    def _absence_is_evidence(stats: dict, significance: float) -> bool:
        """Would a healthy window this long be unlikely to offer nothing?

        Baseline and graded windows are both ``window_s`` long, so the
        baseline's own count is the expected count. A driver offering six
        requests to the baseline is absent from one window in 400 by chance
        alone, which is not something to fail an attempt over; one offering
        two hundred is absent only if something stopped it.
        """
        return math.exp(-float(stats.get("offered") or 0)) < significance

    def _significance(self, drivers: int) -> float:
        """The per-check level that spends ``FAMILY_ALPHA`` over the window."""
        # Two aggregate rate checks plus one per driver.
        return self.FAMILY_ALPHA / (drivers + 2)

    def _spec(self, summary: dict) -> OutcomeSpec:
        baseline = self.baseline
        if baseline is None:
            raise RuntimeError("The healthy workload baseline is missing")
        drivers = baseline.get("by_driver") or {}
        # A file download exists only after a session chooses an uploaded file;
        # it is not a periodic driver. Grade it when present, not by absence.
        intermittent = {"session_file_download"} if self.problem.app.app_id == "slack-spine" else set()
        required = set(drivers) - intermittent
        observed = set(summary.get("by_driver") or {})
        names = required | observed
        significance = self._significance(len(names))
        thresholds = {
            **self._limits(baseline),
            "p99_ms_by_phase": self._latency_bands(baseline),
            "by_driver": {
                name: {
                    **self._limits(drivers.get(name) or baseline),
                    "require_traffic": name in required
                    and self._absence_is_evidence(drivers.get(name) or {}, significance),
                }
                for name in names
            },
        }
        return OutcomeSpec(thresholds, tolerance=0.0, significance=significance)

    def _acceptance_spec(self, candidate: dict) -> OutcomeSpec:
        """Grade a baseline candidate the way a graded window will be graded.

        The bands a graded window must clear are derived from the baseline, so
        holding a *candidate* to bands derived from itself is a check that
        cannot fail: ``_limits`` always admits the error rate it was built
        from, which is why the retry loop below used to reject only the
        windows where one request failed on a small driver -- noise -- while
        accepting windows whose p99 was ten seconds. The candidate is held to
        the gate's tightest bands instead, which is the bar a graded window
        clears whenever the accepted baseline is clean.
        """
        names = sorted(candidate.get("by_driver") or {})
        floor = self._limits(self.HEALTHY_REFERENCE)
        thresholds = {
            **floor,
            # Self-referential, and left that way deliberately: it asserts
            # only that the window carries latency samples at all. Holding a
            # candidate to an absolute latency band would reject the
            # warm-up windows this loop exists to let age out, and on the
            # 1.2 calibration logs it would have rejected 4 baselines in 15.
            "p99_ms_by_phase": self._latency_bands(candidate),
            "by_driver": {name: dict(floor) for name in names},
        }
        return OutcomeSpec(thresholds, tolerance=0.0, significance=self._significance(len(names)))

    def capture_baseline(self) -> None:
        deadline = time.monotonic() + self.BASELINE_TIMEOUT_S
        windows = 0
        while True:
            state = self._state(minimum=self.window_s)
            until = float(state["latest_sent_s"])
            windows += 1
            self.baseline = self._completed_window(until - self.window_s, until, state["episode_id"])
            checks = evaluate_outcome(self.baseline, self._acceptance_spec(self.baseline))
            if self.baseline.get("by_driver") and all(check.passed for check in checks):
                # Each retry slides the window forward by about a minute
                # rather than drawing a fresh one, so this counts warm-up
                # aging, not resampling. It is printed because a count above
                # one is the only visible sign that the accepted baseline was
                # selected at all, and selection is what makes a baseline and
                # a graded window stop being comparable.
                print(
                    f"[LoadgenHealth] baseline: {self.baseline['offered']} requests; "
                    f"error_rate={self.baseline['error_rate']}; windows={windows}"
                )
                by_driver_latency = {
                    name: stats.get("latency") for name, stats in (self.baseline.get("by_driver") or {}).items()
                }
                print(
                    f"[LoadgenHealth] baseline_latency: overall={self.baseline.get('latency')}; "
                    f"by_driver={by_driver_latency}"
                )
                return
            for check in checks:
                if not check.passed:
                    print(f"[LoadgenHealth] baseline not ready: {check.name}: {check.detail}")
            self.baseline = None
            # Keep the same health gate. Let startup requests and newly queued
            # work age out rather than tear down a healthy, still-warming app.
            if time.monotonic() + self.problem.app.WORKLOAD_COMPLETION_TIMEOUT_S + 5 >= deadline:
                raise RuntimeError("The pre-injection workload baseline is not healthy and complete")
            time.sleep(5)

    def evaluate(self, *args, **kwargs) -> dict:
        print("== Load generator health ==")
        try:
            first = self._state()
            time.sleep(self.soak_s)
            start = self._state(episode=first["episode_id"], minimum=float(first["latest_sent_s"]))
            time.sleep(self.window_s)
            end = self._state(episode=start["episode_id"], minimum=float(start["latest_sent_s"]) + self.window_s * 0.9)
            summary = self._completed_window(
                float(start["latest_sent_s"]), float(end["latest_sent_s"]), start["episode_id"]
            )
            checks = evaluate_outcome(summary, self._spec(summary))
        except Exception as exc:
            print(f"❌ Load generator ledger unavailable: {exc}")
            return self.fail("loadgen_unavailable", error=str(exc))
        detail = {"summary": summary, "checks": [check.as_dict() for check in checks]}
        for check in checks:
            print(f"{'✅' if check.passed else '❌'} {check.name}: {check.detail}")
        failed = next((check for check in checks if not check.passed), None)
        if failed:
            return self.fail(failed.reason, **detail)
        return {"success": True, **detail}
