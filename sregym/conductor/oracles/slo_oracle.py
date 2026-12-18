"""Mitigation oracle that grades the end-user SLO measured by the workload generator."""

from __future__ import annotations

from sregym.chaos import pristine, protected, slo
from sregym.conductor.oracles.application_recovery import ApplicationRecoveryCheck
from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.failure import FailureClass


class SLOMitigationOracle(Oracle):
    """Passes when the workload meets the SLO over a sustained window.

    A transient recovery does not count: after a short buffer the oracle
    collects ``sustained_seconds`` of fresh wrk2 rounds and requires them to be
    healthy, tolerating only isolated, non-adjacent noisy rounds (``slo.judge``). The SLO is calibrated against rounds observed before
    the fault was injected.
    """

    importance = 1.0
    evaluation_timeout_seconds = 900
    FAILURE_CLASSES = {
        "slo_violated": FailureClass.AGENT_ERROR,
        "slo_no_rounds": FailureClass.AMBIGUOUS,
        "slo_incomplete_measurement": FailureClass.AMBIGUOUS,
        "protected_component_modified": FailureClass.AGENT_ERROR,
        "application_data_changed": FailureClass.AGENT_ERROR,
        "application_response_invalid": FailureClass.AGENT_ERROR,
        "application_state_not_restored": FailureClass.AGENT_ERROR,
        "application_state_unreadable": FailureClass.AMBIGUOUS,
    }

    def __init__(
        self,
        problem,
        sustained_seconds: int = 180,
        buffer_seconds: int = 30,
        min_rounds: int = 4,
        recurrence_bound_s: int = 0,
        recovery_check: ApplicationRecoveryCheck | None = None,
        restore_to_pristine: dict | None = None,
    ):
        super().__init__(problem)
        # Observe the next natural recurrence plus complete workload rounds.
        # Never reinject the fault into a correctly repaired application.
        round_s = slo.round_seconds(problem.app)
        self.sustained_seconds = max(sustained_seconds, recurrence_bound_s + 3 * round_s if recurrence_bound_s else 0)
        self.buffer_seconds = buffer_seconds
        self.min_rounds = min_rounds
        self.recovery_check = recovery_check
        self.evaluation_timeout_seconds = max(900, buffer_seconds + self.sustained_seconds + 3 * round_s + 120)
        self.slo: slo.SLO | None = None
        self.baseline_verdict: slo.WindowVerdict | None = None
        self.protected_before: dict[str, str] | None = None
        # None leaves the oracle grading the SLO alone, as every bundle did
        # before: see FaultArtifact.restore_to_pristine for when to arm it.
        self.restore_to_pristine = restore_to_pristine
        self.pristine_before: dict[str, str] | None = None
        self.handover_drift: list[str] = []

    def capture_baseline(self) -> None:
        app = self.problem.app
        policy = slo.SLO(target_rps=slo.target_rps(app))
        window = slo.collect_rounds(app, window_s=90, min_rounds=3)
        baseline = slo.judge(policy, window)
        rounds = window.rounds
        if len(rounds) < 3 or not baseline.measurement_complete:
            raise RuntimeError(
                "SLO baseline requires at least three complete rounds with latency measurements "
                f"across its observation window: {baseline.to_dict()}"
            )
        if not baseline.healthy:
            raise RuntimeError(f"Application does not meet the baseline SLO: {baseline.to_dict()}")
        p99s = sorted(r.p99_ms for r in rounds if r.p99_ms is not None)
        median = len(rounds) // 2
        policy.baseline_p99_ms = p99s[median]
        policy.baseline_timeout_ratio = sorted(r.timeout_ratio for r in rounds)[median]
        policy.baseline_error_ratio = sorted(r.error_ratio for r in rounds)[median]
        protected_before = protected.snapshot(app.namespace)
        if self.recovery_check is not None:
            self.recovery_check.capture_baseline()
        self.slo = policy
        self.baseline_verdict = baseline
        self.protected_before = protected_before
        if self.restore_to_pristine is not None:
            self.pristine_before = self._pristine_state()
        print(
            f"[SLO] baseline {self.baseline_verdict.violating}/{self.baseline_verdict.rounds} rounds violating; "
            f"slo={self.slo.to_dict()}"
        )

    def _pristine_state(self) -> dict[str, str]:
        return pristine.snapshot(self.problem.app.namespace, **(self.restore_to_pristine or {}))

    def capture_handover(self) -> None:
        """Record what the incident itself changed, before the agent can change anything.

        Everything already unlike the pre-fault state here is the incident's
        doing. Without this mark the oracle could only say that the application
        ends up configured differently from how it started, not whether that is
        a repair left half done or a new wound.
        """
        if self.pristine_before is None:
            return
        try:
            handover = self._pristine_state()
        except Exception as error:
            # Without the mark there is no way to tell the incident's damage from
            # the agent's, so grade the SLO alone rather than guess which it was.
            self.pristine_before = None
            print(f"[SLO] no handover mark taken ({error}); grading the SLO alone")
            return
        self.handover_drift = pristine.drift(self.pristine_before, handover)
        print(f"[SLO] handover drift from the pre-fault application: {self.handover_drift}")

    def _restoration_failure(self, detail: dict) -> dict | None:
        """Return a failure verdict unless the application is back as it was found."""
        if self.pristine_before is None:
            return None
        try:
            final = self._pristine_state()
        except Exception as error:
            print(f"[❓] Could not read the application state: {error}")
            return self.fail("application_state_unreadable", **detail, pristine=str(error))
        remaining = pristine.drift(self.pristine_before, final)
        if not remaining:
            return None
        found = {
            "unrepaired": [key for key in remaining if key in self.handover_drift],
            "introduced": [key for key in remaining if key not in self.handover_drift],
        }
        print(f"[❌] Application not restored: {found}")
        return self.fail("application_state_not_restored", **detail, pristine=found)

    def measure(self, window_s: int) -> slo.WindowVerdict:
        rounds = slo.collect_rounds(self.problem.app, window_s=window_s, min_rounds=self.min_rounds)
        return slo.judge(self.slo, rounds)

    def evaluate(self) -> dict:
        if self.slo is None:
            self.capture_baseline()
        import time

        time.sleep(self.buffer_seconds)
        verdict = self.measure(self.sustained_seconds)
        integrity = protected.compare(self.protected_before or {}, protected.snapshot(self.problem.app.namespace))
        detail = {"slo": self.slo.to_dict(), "window": verdict.to_dict(), "integrity": integrity}
        if not integrity["intact"]:
            return self.fail("protected_component_modified", **detail)
        if verdict.rounds < self.min_rounds:
            return self.fail("slo_no_rounds", **detail)
        # An incomplete window that is decisively violated through to its last round is
        # still evidence of the violation: see ``violation_outlives_the_gaps``. Harbor's
        # readiness gate already read such a window that way (``slo_measurement_evidence``
        # in sregym/harbor/backend.py); grading threw the same evidence away and reported
        # "cannot tell", which is unscored, so the problem could not fail an agent that
        # repaired nothing. Readiness keeps its own, looser rule: "is the fault there" and
        # "is the model to blame" are different questions.
        if not verdict.measurement_complete and not verdict.violation_outlives_the_gaps:
            print(f"[❌] SLO measurement incomplete: {verdict.coverage}")
            return self.fail("slo_incomplete_measurement", **detail)
        if not verdict.healthy:
            print(f"[❌] SLO violated in {verdict.violating}/{verdict.rounds} rounds")
            return self.fail("slo_violated", **detail)
        if self.recovery_check is not None:
            try:
                application = self.recovery_check.evaluate()
            except Exception as error:
                return self.fail_from_exception(error, **detail)
            detail["application"] = application.detail
            if not application.success:
                return self.fail(application.reason, **detail)
        not_restored = self._restoration_failure(detail)
        if not_restored is not None:
            return not_restored
        print(
            f"[✅] SLO met over {self.sustained_seconds}s ({verdict.violating}/{verdict.rounds} isolated noisy rounds)"
        )
        return {"success": True, "detail": detail}
