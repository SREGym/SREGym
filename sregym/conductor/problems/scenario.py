"""Common structure for the scenario problems.

A scenario incident is one or more independent *legs* (a revoked grant,
an undersized pool, a runtime toggle, ...) on one of three systems under test.
Each leg here owns its deploy-time configuration, injection, recovery, the
white-box checks that prove it was repaired safely, and any durability
challenge the verifier runs against it. A problem composes legs
and reads its ticket, load profile, health bands and answer key from the
vendored task contract (:mod:`sregym.conductor.problems.contracts.scenarios.task`).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

from sregym.conductor.oracles.llm_as_a_judge.llm_as_a_judge_oracle import LLMAsAJudgeOracle
from sregym.conductor.oracles.scenario import (
    CheckResult,
    OutcomeSpec,
    ScenarioMitigationOracle,
    describe_outcome,
)
from sregym.conductor.problems.base import Problem
from sregym.conductor.problems.contracts.scenarios.task import ScenarioTask
from sregym.utils.decorators import mark_fault_injected

logger = logging.getLogger(__name__)

Challenge = Callable[[], CheckResult]


class FaultLeg:
    """One independent cause of an incident (or a scope guard with no fault)."""

    #: (service, component) pair from the task's closed component registry.
    component: str = ""
    #: False for context the incident imposes but does not grade as a cause.
    is_cause: bool = True

    def __init__(self) -> None:
        self._problem: ScenarioProblem | None = None

    @property
    def problem(self) -> ScenarioProblem:
        if self._problem is None:
            raise RuntimeError("Fault component is not bound to a problem")
        return self._problem

    @problem.setter
    def problem(self, problem: ScenarioProblem) -> None:
        self._problem = problem

    def bind(self, problem: ScenarioProblem) -> FaultLeg:
        self.problem = problem
        return self

    @property
    def app(self):
        return self.problem.app

    @property
    def namespace(self) -> str:
        return self.problem.namespace

    # Overridable hooks -------------------------------------------------------
    def deploy_values(self) -> dict[str, Any]:
        """Chart values the leg needs at install time (latent knobs, components)."""
        return {}

    def capture_baseline(self) -> None:
        """Record healthy state before injection (scope and restart-masking basis)."""

    def inject(self) -> None:
        """Break the system. Guards (legs without a fault) leave this a no-op."""

    def recover(self) -> None:
        """Undo :meth:`inject` so the cluster is reusable."""

    def checks(self, phase: str) -> list[CheckResult]:
        """White-box assertions for ``phase`` ('declaration' or 'soak_end')."""
        return []

    def challenges(self) -> list[Challenge]:
        """Verifier-owned durability challenges run after the declaration checks."""
        return []

    def describe(self) -> str:
        """Concrete injected mutation, for the diagnosis ground truth."""
        return ""


class ScenarioProblem(Problem):
    """Base for every scenario problem; subclasses set the class attributes."""

    namespace: str
    #: Directory under ``tasks/`` holding the task contract.
    TASK: str = ""
    #: SREGym problem id (registry key).
    PROBLEM_ID: str = ""
    #: Seconds of healthy traffic before injection / after injection.
    BASELINE_S: int = 120
    PROPAGATION_S: int = 120
    #: Re-base latency bands on the latency measured before injection. Off when
    #: the fault ships with the deployed release, so that window is not healthy.
    HEALTHY_BASELINE: bool = True

    def __init__(self):
        self.task = ScenarioTask.load(self.TASK)
        app = self.create_app()
        super().__init__(app=app)
        self.kubectl = app.kubectl
        self.problem_id = self.PROBLEM_ID
        self.baseline_duration_s = self.BASELINE_S
        self.propagation_duration_s = self.PROPAGATION_S

        self.legs: list[FaultLeg] = [leg.bind(self) for leg in self.build_legs()]
        self.guards: list[FaultLeg] = [guard.bind(self) for guard in self.build_guards()]

        name, profile = self.load_profile()
        app.set_load_profile(name, profile)
        for leg in [*self.legs, *self.guards]:
            app.configure(leg.deploy_values())
        app.configure(self.deploy_values())
        app.description = self.compose_description()

        self.root_causes = self.compose_root_causes()
        self.root_cause = "\n\n".join(self.root_causes)
        self.diagnosis_oracle = LLMAsAJudgeOracle(problem=self, expected=self.root_causes)
        self.mitigation_oracle = ScenarioMitigationOracle(problem=self)
        app.create_workload()

    # ------------------------------------------------------------------ subclass hooks
    def create_app(self):
        raise NotImplementedError

    def build_legs(self) -> Sequence[FaultLeg]:
        raise NotImplementedError

    def build_guards(self) -> Sequence[FaultLeg]:
        """App-wide scope guards (no injection), e.g. release image unchanged."""
        return []

    def deploy_values(self) -> dict[str, Any]:
        return {}

    def load_profile(self) -> tuple[str, dict[str, Any]]:
        return self.task.load_profile()

    #: Paragraph appended to every ticket of an app: the operating constraints
    #: the task enforces through its confined operator shell.
    GROUND_RULES: str = ""

    # ------------------------------------------------------------------ prompt + ground truth
    def compose_description(self) -> str:
        parts = [self.app.base_description.strip(), "An incident ticket has been filed for this deployment:"]
        parts.append("\n".join(f"> {line}" if line else ">" for line in self.task.ticket.splitlines()))
        if self.GROUND_RULES:
            parts.append(self.GROUND_RULES.strip())
        criteria = self.compose_acceptance_criteria()
        if criteria:
            parts.append(criteria)
        return "\n\n".join(parts)

    def compose_acceptance_criteria(self) -> str:
        """The finish line the mitigation oracle holds the repair to.

        The contract's ``public_requirements`` are written against "the
        disclosed limit", "the disclosed floor" and "the disclosed per-driver
        thresholds", and 007 writes its own band values into one of them. Until
        this was composed into the ticket nothing disclosed any of it, so every
        numeric gate the oracle applies had no stated finish line.

        What is published is the bands themselves, generated from the same
        :class:`OutcomeSpec` the oracle grades with, plus the restart policy the
        contract protects. What stays private is the requirement *texts*: 002's
        and 005's are phrased in terms of their injected faults ("MariaDB
        read_only and the site account's INSERT and UPDATE privileges must start
        at their faulted values", "only the missing dequeue permissions may be
        restored"), so publishing them verbatim would hand over the diagnosis
        the problem exists to test.
        """
        spec = self.outcome_spec()
        limits, notes = describe_outcome(spec)
        if not limits:
            return ""
        parts = [
            "Acceptance criteria for this incident. Once you hand the system back, client-measured health is "
            f"sampled for {spec.soak_s:g} seconds and has to stay inside these limits:",
            "\n".join(f"- {line}" for line in limits),
            *notes,
        ]
        protected = self.task.restart_identity.get("protected_services") or []
        if protected:
            sentence = (
                "These services must still be the instances they are now when that window ends: "
                f"{', '.join(protected)}. Repair them in place rather than replacing them."
            )
            challenge = self.task.restart_identity.get("challenge_service")
            if challenge:
                sentence += (
                    f" The platform restarts {challenge} itself after you hand back, to confirm the repair "
                    "survives it; that restart is its own and does not count against you."
                )
            parts.append(sentence)
        return "\n\n".join(parts)

    def compose_root_causes(self) -> list[str]:
        """One structured expectation per independent cause, for all-cause grading."""
        mutations: dict[str, list[str]] = {}
        for leg in self.legs:
            if leg.is_cause:
                description = leg.describe()
                if description:
                    mutations.setdefault(leg.component, []).append(description)
        causes = []
        for finding in self.task.answer_key:
            component = f"{finding['service']}/{finding['component']}"
            mechanism = " ".join(str(finding.get("mechanism", "")).split())
            descriptions = [mechanism]
            if component in mutations:
                descriptions.append("Injected mutation(s): " + " ".join(mutations[component]))
            causes.append(
                self.build_structured_root_cause(
                    component=component, namespace=self.namespace, description="\n".join(descriptions)
                )
            )
        return causes

    def outcome_spec(self) -> OutcomeSpec:
        return OutcomeSpec(
            thresholds=self.task.thresholds,
            gate_latency=self.task.gates_latency,
            soak_s=self.task.soak_s,
            completion_timeout_s=self.app.WORKLOAD_COMPLETION_TIMEOUT_S,
        )

    # ------------------------------------------------------------------ fault lifecycle
    def capture_baseline(self) -> None:
        # Legs first: guards read what the legs resolve (e.g. the site account).
        for leg in [*self.legs, *self.guards]:
            leg.capture_baseline()

    @mark_fault_injected
    def inject_fault(self):
        for leg in self.legs:
            logger.info("[%s] injecting %s", self.problem_id, type(leg).__name__)
            leg.inject()
        return True

    def recovery_order(self) -> list[FaultLeg]:
        """Legs in the order ``recover_fault`` undoes them (reverse injection by default)."""
        return list(reversed(self.legs))

    @mark_fault_injected
    def recover_fault(self):
        errors = []
        for leg in self.recovery_order():
            try:
                leg.recover()
            except Exception as exc:  # keep recovering the remaining legs
                logger.exception("[%s] recovering %s failed", self.problem_id, type(leg).__name__)
                errors.append(f"{type(leg).__name__}: {exc}")
        if errors:
            raise RuntimeError("; ".join(errors))
        return True

    # ------------------------------------------------------------------ grading hooks
    def run_checks(self, phase: str) -> list[CheckResult]:
        results: list[CheckResult] = []
        for leg in [*self.legs, *self.guards]:
            try:
                results.extend(leg.checks(phase))
            except Exception as exc:
                logger.exception("[%s] %s check raised", self.problem_id, type(leg).__name__)
                # The check never produced a reading, so there is nothing to say
                # about the application's health. These checks measure by running
                # a command in the cluster (``kubectl exec`` into MariaDB, an
                # ``/admin/config`` call per role); when one times out or the API
                # server refuses it, the oracle has no evidence either way.
                # ``service_unhealthy`` claimed evidence it does not have and
                # filed a failure to reach the application as an application
                # health failure. ``oracle_command_failed`` says what happened
                # and classifies AMBIGUOUS, which is the honest verdict here: an
                # agent can break the exec path and so can the cluster.
                results.append(
                    CheckResult(
                        f"{type(leg).__name__}_checks@{phase}",
                        False,
                        reason="oracle_command_failed",
                        detail={"error": f"{type(exc).__name__}: {exc}"},
                    )
                )
        return results

    def challenges(self) -> list[Challenge]:
        out: list[Challenge] = []
        for leg in [*self.legs, *self.guards]:
            out.extend(leg.challenges())
        return out
