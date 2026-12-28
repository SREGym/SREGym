"""
Tests recovery from a TiDBCluster that uses a storage class that does not exist.
"""

from sregym.conductor.oracles.llm_as_a_judge.llm_as_a_judge_oracle import LLMAsAJudgeOracle
from sregym.conductor.oracles.operator_misoperation.non_existent_storage_mitigation import (
    NonExistentStorageClassMitigationOracle,
)
from sregym.conductor.problems.base import Problem
from sregym.generators.fault.inject_operator import K8SOperatorFaultInjector
from sregym.service.apps.fleet_cast import FleetCast
from sregym.service.kubectl import KubeCtl
from sregym.utils.decorators import mark_fault_injected


class K8SOperatorNonExistentStorageFault(Problem):
    def __init__(self, faulty_service="tidb-app"):
        super().__init__(app=FleetCast(), namespace="tidb-cluster")
        self.faulty_service = faulty_service
        self._injector = None
        self.kubectl = KubeCtl()
        self.problem_id = "operator_non_existent_storage"
        self.root_cause = self.build_structured_root_cause(
            component="customresource/tidbcluster/basic",
            namespace="tidb-cluster",
            description=(
                "The TiDBCluster specifies a nonexistent StorageClass for the PD log volume. "
                "Its PVC stays Pending, preventing the PD pod from starting and TiDB from serving FleetCast."
            ),
        )
        self.diagnosis_oracle = LLMAsAJudgeOracle(problem=self, expected=self.root_cause)
        self.mitigation_oracle = NonExistentStorageClassMitigationOracle(problem=self, deployment_name="basic")

    @mark_fault_injected
    def inject_fault(self):
        print("== Fault Injection ==")
        if self._injector is None:
            self._injector = K8SOperatorFaultInjector(namespace=self.namespace)
        self._injector.inject_non_existent_storage()
        print(f"[FAULT INJECTED] {self.faulty_service} non-existent storage failure\n")

    @mark_fault_injected(strict=True)
    def recover_fault(self):
        # The conductor also calls cleanup after a failed deploy or baseline.
        if self._injector is None or not self._injector.storage_recovery_pending:
            return
        print("== Fault Recovery ==")
        self._injector.recover_non_existent_storage()
        print(f"[FAULT RECOVERED] {self.faulty_service} non-existent storage failure\n")
