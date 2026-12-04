"""Check that the injected near-zero GOGC no longer applies to the application.

gc_capacity_degradation grades recovery by latency alerts. On an 8-CPU sandbox
the frontend's p95 hovers around the HighRequestLatency threshold even with the
fault in place, so the alert flaps and an untouched cluster can grade as
mitigated. This check pins the grade to the injected state: every application
container must run with Go's collector at a sane setting.
"""

from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.failure import FailureClass


class GOGCMitigationOracle(Oracle):
    importance = 1.0

    # Go's default is 100. The fault sets 1; anything under this still collects
    # many times more often than default and keeps the service CPU-bound.
    min_gogc = 25

    FAILURE_CLASSES = {
        "gogc_still_aggressive": FailureClass.AGENT_ERROR,
    }

    def __init__(self, problem, exclude: tuple[str, ...] = ()):
        super().__init__(problem)
        self.exclude = set(exclude)

    @classmethod
    def _too_aggressive(cls, value: str | None) -> bool:
        if value is None:
            return False
        value = value.strip().lower()
        if value in ("", "off"):
            return False
        try:
            return int(value) < cls.min_gogc
        except ValueError:
            # Go ignores values it cannot parse and uses the default.
            return False

    def _excluded(self) -> set[str]:
        names = set(self.exclude)
        wrk = getattr(self.problem, "wrk", None)
        if wrk is not None and getattr(wrk, "deployment_name", None):
            names.add(wrk.deployment_name)
        return names

    def evaluate(self, *args, **kwargs) -> dict:
        print("== GOGC Mitigation Evaluation ==")
        excluded = self._excluded()
        offenders = []
        for deployment in self.problem.kubectl.list_deployments(self.problem.namespace).items:
            name = deployment.metadata.name
            if name in excluded:
                continue
            for container in deployment.spec.template.spec.containers or []:
                for env in container.env or []:
                    if env.name == "GOGC" and self._too_aggressive(env.value):
                        offenders.append(f"{name}/{container.name}={env.value}")
        if offenders:
            print(f"❌ GOGC still below {self.min_gogc}: {', '.join(offenders)}")
            return self.fail("gogc_still_aggressive", containers=offenders)
        print("✅ No application container runs with an aggressive GOGC")
        return {"success": True, "accuracy": 1.0}
