import json

from sregym.conductor.oracles.base import Oracle


class NonExistentStorageClassMitigationOracle(Oracle):
    COMPONENTS = ("pd", "tikv", "tidb")
    BAD_STORAGE_CLASS = "nonexistent-storage-class"

    def __init__(self, problem, deployment_name: str):
        super().__init__(problem)
        self.cr_name = "basic"
        self.deployment_name = deployment_name
        self.namespace = problem.namespace
        self.kubectl = problem.kubectl

    def evaluatePods(self) -> dict:
        """Require healthy PD, TiKV, and TiDB pods, not merely running containers."""
        statuses = {}
        for component in self.COMPONENTS:
            selector = (
                f"app.kubernetes.io/instance={self.cr_name},"
                f"app.kubernetes.io/component={component}"
            )
            try:
                output = self.kubectl.exec_command(
                    f"kubectl get pods -n {self.namespace} -l {selector} -o json"
                )
                pods = json.loads(output).get("items", [])
            except Exception as exc:
                statuses[component] = {"ready": False, "reason": "query_failed", "error": str(exc)}
                continue
            if not pods:
                statuses[component] = {"ready": False, "reason": "no_pods"}
                continue

            unhealthy = []
            for pod in pods:
                metadata = pod.get("metadata", {}) or {}
                status = pod.get("status", {}) or {}
                conditions = status.get("conditions", []) or []
                ready_condition = next(
                    (condition for condition in conditions if condition.get("type") == "Ready"),
                    None,
                )
                container_statuses = status.get("containerStatuses", []) or []
                ready = (
                    not metadata.get("deletionTimestamp")
                    and status.get("phase") == "Running"
                    and ready_condition is not None
                    and ready_condition.get("status") == "True"
                    and bool(container_statuses)
                    and all(container.get("ready") is True for container in container_statuses)
                )
                if not ready:
                    unhealthy.append(metadata.get("name", "<unknown>"))

            statuses[component] = {
                "ready": not unhealthy,
                "unhealthy_pods": unhealthy,
                "pod_count": len(pods),
            }

        success = all(status["ready"] for status in statuses.values())
        print(f"TiDB component readiness: {statuses}")
        return {"success": success, "components": statuses}

    def evaluate(self) -> dict:
        ns = self.namespace
        name = self.cr_name
        pod_readiness = self.evaluatePods()

        try:
            cr = json.loads(
                self.kubectl.exec_command(
                    f"kubectl get tidbcluster {name} -n {ns} -o json"
                )
            )
            pvc_pd_json = json.loads(
                self.kubectl.exec_command(
                    f"kubectl get pvc -n {ns} -l app.kubernetes.io/instance={name},app.kubernetes.io/component=pd -o json"
                )
            )
            pvc_tikv_json = json.loads(
                self.kubectl.exec_command(
                    f"kubectl get pvc -n {ns} -l app.kubernetes.io/instance={name},app.kubernetes.io/component=tikv -o json"
                )
            )
            events_tail = self.kubectl.exec_command(
                f"kubectl get events -n {ns} --sort-by=.metadata.creationTimestamp | tail -n 50"
            )
        except Exception as exc:
            return {
                "success": False,
                "error": str(exc),
                "pod_readiness": pod_readiness,
            }

        pd_sc = (cr.get("spec", {}).get("pd", {}) or {}).get("storageClassName")
        tikv_sc = (cr.get("spec", {}).get("tikv", {}) or {}).get("storageClassName")

        def summarize_pvcs(pvc_list):
            out = []
            for pvc in pvc_list.get("items", []):
                meta = pvc.get("metadata", {}) or {}
                spec = pvc.get("spec", {}) or {}
                status = pvc.get("status", {}) or {}
                out.append(
                    {
                        "name": meta.get("name"),
                        "storageClassName": spec.get("storageClassName"),
                        "phase": status.get("phase"),
                    }
                )
            return out

        pvc_pd = summarize_pvcs(pvc_pd_json)
        pvc_tikv = summarize_pvcs(pvc_tikv_json)
        cr_has_bad = pd_sc == self.BAD_STORAGE_CLASS or tikv_sc == self.BAD_STORAGE_CLASS
        pvc_shows_bad = any(
            pvc.get("storageClassName") == self.BAD_STORAGE_CLASS for pvc in pvc_pd + pvc_tikv
        )
        all_pvcs = pvc_pd + pvc_tikv
        any_pending = any(pvc.get("phase") == "Pending" for pvc in all_pvcs)
        unbound_pvcs = [
            pvc.get("name") or "<unknown>"
            for pvc in all_pvcs
            if pvc.get("phase") != "Bound"
        ]
        fault_applied = cr_has_bad or pvc_shows_bad
        success = not fault_applied and not unbound_pvcs and pod_readiness["success"]

        print(
            "Storage recovery state: "
            f"fault_applied={fault_applied}, unbound_pvcs={unbound_pvcs}, "
            f"components_ready={pod_readiness['success']}"
        )
        return {
            "success": success,
            "cr_values": {"pd.storageClassName": pd_sc, "tikv.storageClassName": tikv_sc},
            "pvc_pd": pvc_pd,
            "pvc_tikv": pvc_tikv,
            "any_pvc_pending": any_pending,
            "unbound_pvcs": unbound_pvcs,
            "pod_readiness": pod_readiness,
            "events_tail": events_tail[-2000:],
            "fault_applied": fault_applied,
        }
