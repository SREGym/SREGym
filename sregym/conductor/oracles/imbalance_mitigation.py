import time

from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.failure import FailureClass


def _millicores(reading) -> int | None:
    """``kubectl top``'s CPU column as a number, or None if it is not one.

    ``KubeCtl.get_pod_cpu_usage`` runs ``kubectl top`` unchecked and splits every
    line it printed, so when the metrics pipeline is unavailable the command's
    own error text arrives as rows (``error: Metrics API not available`` yields
    the "pod" ``error:`` with the "CPU" ``Metrics``). A reading that is not a
    number therefore means there was no measurement, not a pod using an odd
    amount of CPU.
    """
    try:
        return int(reading)
    except (TypeError, ValueError):
        return None


class ImbalanceMitigationOracle(Oracle):
    importance = 1.0
    RETRIES = 5

    #: Why this oracle can end up with nothing to measure. Each of these states
    #: used to raise out of ``evaluate`` and land on ``oracle_raised``, which the
    #: scorer excludes: an agent that deleted or zeroed the Deployment had its
    #: trial dropped rather than charged.
    FAILURE_CLASSES = {
        # Other pods in the namespace report CPU and this Deployment has none.
        # The problem scales this Deployment up and waits for it to be ready
        # before injecting, so its pods existed and were measurable; Kubernetes
        # does not delete or zero a workload on its own. If the fault injection
        # did not, an actor did, and the agent is the only other one. That is the
        # rule SHARED_FAILURE_CLASSES already applies to
        # ``required_deployment_scaled_to_zero``, and the reason this is not the
        # ambiguous "a missing Deployment may be an incomplete deploy": here a
        # healthy observation sits behind us.
        "graded_workload_absent": FailureClass.AGENT_ERROR,
        # No measurement came back at all. Without a reading there is no verdict
        # about the agent, and an absent measurement is not a balanced workload.
        "cpu_metrics_unavailable": FailureClass.ENVIRONMENT_ERROR,
        # The problem named no Deployment to measure. No agent can cause that,
        # and it must not read as "balanced".
        "no_graded_workload_configured": FailureClass.HARNESS_ERROR,
    }

    def __init__(self, problem):
        super().__init__(problem)

    def evaluate(self) -> dict:
        print("== Mitigation Evaluation ==")

        kubectl = self.problem.kubectl
        namespace = self.problem.namespace
        deployment_names = self.problem.faulty_service

        if not deployment_names:
            print(f"❌ The problem named no deployment to measure in {namespace}")
            return self.fail("no_graded_workload_configured", namespace=namespace)

        for deployment_name in deployment_names:
            for attempt in range(self.RETRIES):
                usage_dict = kubectl.get_pod_cpu_usage(namespace)

                usages = []
                unreadable = {}
                measured_pods = 0
                for pod_name, cpu_usage in usage_dict.items():
                    millicores = _millicores(cpu_usage)
                    if millicores is not None:
                        measured_pods += 1
                    if deployment_name in pod_name and "frontend-proxy" not in pod_name:
                        if millicores is None:
                            unreadable[pod_name] = cpu_usage
                        else:
                            usages.append(millicores)
                if unreadable or not usages:
                    unmeasurable = self._unmeasurable(namespace, deployment_name, measured_pods, unreadable)
                    # A pod that was just replaced has no metrics for a while, so
                    # spend the same warmup allowance the balanced path spends
                    # before concluding that the workload is gone.
                    if attempt < self.RETRIES - 1:
                        print(f"Wait the top info to be ready... ({unmeasurable['reason']})")
                        time.sleep(10)
                        continue
                    return unmeasurable
                max_usage = max(usages)
                if len(usages) == 1:
                    print("Wait the top info to be ready...")
                    time.sleep(10)
                    continue
                average_others = (sum(usages) - max_usage) / (len(usages) - 1)

                if max_usage > average_others * 3:
                    print(
                        f"❌ Deployment {deployment_name} still not balanced (max usage: {max_usage}, average others: {average_others})"
                    )
                    # One pod taking more than 3x the others is the imbalance
                    # this problem injects, measured over several retries.
                    return self.fail(
                        "fault_still_present",
                        deployment=deployment_name,
                        max_usage=max_usage,
                        average_others=round(average_others, 2),
                    )

                time.sleep(10)  # wait for variation

        print(f"✅ Deployment {', '.join(deployment_names)} balanced")
        return {"success": True}

    def _unmeasurable(self, namespace, deployment_name, measured_pods: int, unreadable: dict) -> dict:
        """Why there is no usable CPU reading for *deployment_name*.

        Two different facts hide behind an empty measurement and they have
        different owners. Readings that are not numbers, or a namespace where no
        pod at all produced one, mean ``kubectl top`` did not answer with a
        measurement: there is nothing to attribute to anyone. A namespace whose
        other pods do report CPU while this Deployment has no pod left is the
        agent's doing.
        """
        if unreadable:
            print(f"❌ No usable CPU reading for deployment {deployment_name}: {unreadable}")
            return self.fail("cpu_metrics_unavailable", deployment=deployment_name, readings=unreadable)
        if not measured_pods:
            print(f"❌ No pod in {namespace} reported CPU usage; the metrics pipeline answered nothing")
            return self.fail("cpu_metrics_unavailable", namespace=namespace, deployment=deployment_name)
        print(f"❌ No pod of deployment {deployment_name} is left to measure in {namespace}")
        return self.fail(
            "graded_workload_absent",
            deployment=deployment_name,
            namespace=namespace,
            other_pods_measured=measured_pods,
        )
