import time

from sregym.conductor.oracles.imbalance_mitigation import AstronomyShopImbalanceOracle
from sregym.conductor.oracles.llm_as_a_judge.llm_as_a_judge_oracle import LLMAsAJudgeOracle
from sregym.conductor.problems.base import Problem
from sregym.conductor.problems.environment import reopen_connections
from sregym.generators.fault.inject_virtual import VirtualizationFaultInjector
from sregym.generators.images import WORKLOAD_IMBALANCE_PROXY_IMAGE
from sregym.service.apps.astronomy_shop import AstronomyShop
from sregym.service.kubectl import KubeCtl
from sregym.utils.decorators import mark_fault_injected

#: The cluster-scoped DaemonSet whose image both imbalance problems replace.
#: The mitigation oracle compares it against its pre-injection image, so the
#: problem has to name the object it broke.
KUBE_PROXY_DAEMON_SET = ("kube-system", "kube-proxy")


class WorkloadImbalance(Problem):
    REPLICAS = 5

    def __init__(self):
        self.kubectl = KubeCtl()
        super().__init__(app=AstronomyShop())
        # The 500-user surge can exhaust the chart's 100 MiB limit. An OOM
        # replaces the ephemeral order database before a repair can be graded.
        self.app.postgres_memory_limit = "512Mi"
        self.app.description += " Preserve existing orders and new orders placed during the incident."
        self.faulty_service = ["frontend"]
        self.faulty_daemon_set = KUBE_PROXY_DAEMON_SET
        # Capacity the agent is handed. Grading rejects a drop below it: the
        # surge is still running, so giving the replicas back hides the skew by
        # removing the service rather than by repairing it.
        self.injected_replicas = self.REPLICAS
        self.injector = VirtualizationFaultInjector(namespace="kube-system")
        self.injector_for_scale = VirtualizationFaultInjector(namespace=self.namespace)
        self.root_cause = self.build_structured_root_cause(
            component="daemonset/kube-proxy + deployment/frontend",
            namespace=self.namespace,
            description=(
                f"The kube-system `kube-proxy` DaemonSet runs a non-standard image "
                f"(`{WORKLOAD_IMBALANCE_PROXY_IMAGE.split('@')[0]}`) whose iptables rule generation is buggy: every "
                "per-endpoint `statistic --mode random --probability` rule carries the same small probability "
                "instead of 1/n, so nearly all new connections to any Service fall through to its last endpoint. "
                f"Deployment `{self.faulty_service[0]}` was scaled to {self.REPLICAS} replicas and the workload "
                "surged, but one pod receives almost all new connections and saturates while the other replicas "
                "stay nearly idle, degrading end-user latency."
            ),
        )

        self.diagnosis_oracle = LLMAsAJudgeOracle(problem=self, expected=self.root_cause)

        self.mitigation_oracle = AstronomyShopImbalanceOracle(problem=self)

        self.app.create_workload()

    @mark_fault_injected
    def inject_fault(self):
        print("== Fault Injection ==")
        self.injector.inject_daemon_set_image_replacement(
            daemon_set_name="kube-proxy", new_image=WORKLOAD_IMBALANCE_PROXY_IMAGE
        )
        print(f"Service: {self.faulty_service[0]} | Namespace: {self.namespace}\n")
        self.injector_for_scale.scale_pods_to(replicas=self.REPLICAS, microservices=self.faulty_service)
        self.kubectl.wait_for_ready(namespace=self.namespace)
        # The frontend's client is Envoy, which holds its connections open, so
        # the patched rules reach traffic only as connections happen to
        # recycle. Roll the victim and the skew starts immediately, as the
        # Slack Spine port already does.
        reopen_connections(self, self.faulty_service[0])
        # surge the workload
        print("== Surge the workload ==")
        self.app.wrk.change_users(number=500, namespace=self.namespace)
        self.app.wrk.change_spawn_rate(rate=50, namespace=self.namespace)
        print("== Wait the workload to be stable ==")
        time.sleep(10)

    def end_attempt(self):
        self.mitigation_oracle.stop_sampling()

    @mark_fault_injected(strict=True)
    def recover_for_grading(self):
        """Repair routing under the same load and capacity the agent faces.

        The frontend and load generator live in the application namespace
        and are removed during teardown. Only kube-proxy outlives that namespace.
        """
        try:
            if not self.injector.recover_daemon_set_image_replacement(daemon_set_name="kube-proxy"):
                raise RuntimeError("The saved kube-proxy image is missing")
        finally:
            self.end_attempt()

    @mark_fault_injected
    def recover_fault(self):
        try:
            self._restore_cluster()
        finally:
            self.end_attempt()

    def _restore_cluster(self):
        print("== Fault Recovery ==")
        # Restore everything this problem changed before reporting what could
        # not be restored. Raising here first left the replicas scaled out and
        # the load generator surged for whatever ran next, on top of the
        # DaemonSet that kube-system's protection keeps the reconciler from
        # repairing.
        restored = self.injector.recover_daemon_set_image_replacement(daemon_set_name="kube-proxy")
        print(f"Service: {self.faulty_service[0]} | Namespace: {self.namespace}\n")
        self.injector_for_scale.scale_pods_to(replicas=1, microservices=self.faulty_service)
        self.kubectl.wait_for_ready(namespace=self.namespace)
        # reduce the workload
        print("== Reduce the workload ==")
        self.app.wrk.change_users(number=10, namespace=self.namespace)
        self.app.wrk.change_spawn_rate(rate=1, namespace=self.namespace)
        if not restored:
            raise RuntimeError("The saved kube-proxy image is missing")
