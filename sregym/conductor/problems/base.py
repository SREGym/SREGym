"""Problem base class"""

from abc import ABC, abstractmethod


class Problem(ABC):
    run_default_workload = True
    # Problems whose resources are removed by app cleanup may skip in-place recovery here.
    recover_before_undeploy = True

    def __init__(self, app, namespace: str | None = None):
        self.app = app
        self.namespace = app.namespace if namespace is None else namespace
        self.fault_injected = False
        self.results = {}
        self.root_cause = None  # root cause of the problem in natural language

        # Seconds of steady-state traffic to run before fault injection. Override in subclass.
        self.baseline_duration_s: int = 0

        # Seconds to wait after fault injection for it to reach telemetry. Override in subclass.
        self.propagation_duration_s: int = 0

        # Optional: attach oracles in subclass
        self.diagnosis_oracle = None
        self.mitigation_oracle = None

    @classmethod
    def build_structured_root_cause(
        cls,
        *,
        component: str,
        namespace: str,
        description: str,
    ) -> str:
        """Return canonical structured root_cause text for judge-side parsing.

        Format:
        [fault_spec] component=<...>; namespace=<...> || <human-readable-description>
        """
        kv = [("component", component), ("namespace", namespace)]
        meta = "; ".join(f"{k}={str(v).strip()}" for k, v in kv)

        return f"[fault_spec] {meta} || {description.strip()}"

    def capture_agent_handover(self) -> None:  # noqa: B027 - optional lifecycle hook
        """Capture evaluation evidence after propagation and before the first agent stage."""

    def end_attempt(self) -> None:  # noqa: B027 - optional lifecycle hook
        """Stop this problem's background workload: the attempt is over.

        The conductor calls this once, immediately before the terminal
        mitigation grade, and never during a readiness check. A mitigation
        oracle must not stop the workload itself, however much its measurement
        wants a quiet cluster: the same ``evaluate()`` runs repeatedly and long
        before the attempt ends -- as Harbor's pre-agent fault-readiness gate
        (``harbor/backend.py``), in its post-recovery settle loop, and in the
        problem validator's poll -- and a joined thread never comes back. The
        oracles that did this killed the incident's own ongoing activity before
        the agent was handed the cluster.

        Stopping the workload again from ``recover_fault`` or ``cleanup``, as
        every problem that owns such a thread already does, stays correct: this
        hook ends the attempt, it does not tear the problem down, and it must
        be idempotent.
        """

    @abstractmethod
    def inject_fault(self) -> bool | None:
        pass

    @abstractmethod
    def recover_fault(self) -> bool | None:
        pass
