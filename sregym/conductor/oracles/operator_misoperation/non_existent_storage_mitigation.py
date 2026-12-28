import json

from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.operator_misoperation import fleetcast_data


class NonExistentStorageClassMitigationOracle(Oracle):
    COMPONENTS = ("pd", "tikv", "tidb")
    BAD_STORAGE_CLASS = "nonexistent-storage-class"

    def __init__(self, problem, deployment_name: str):
        super().__init__(problem)
        self.cr_name = deployment_name
        self.namespace = problem.namespace
        self.kubectl = problem.kubectl
        self._telemetry = None

    def capture_baseline(self) -> None:
        self._telemetry = fleetcast_data.capture_baseline(self.kubectl)

    def evaluatePods(self) -> dict:
        """Require healthy PD, TiKV, and TiDB pods, not merely running containers."""
        statuses = {}
        for component in self.COMPONENTS:
            selector = f"app.kubernetes.io/instance={self.cr_name},app.kubernetes.io/component={component}"
            try:
                output = self.kubectl.exec_command(f"kubectl get pods -n {self.namespace} -l {selector} -o json")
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
            cr = json.loads(self.kubectl.exec_command(f"kubectl get tidbcluster {name} -n {ns} -o json"))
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

        pd_spec = cr.get("spec", {}).get("pd", {}) or {}
        pd_sc = pd_spec.get("storageClassName")
        pd_volume_classes = [volume.get("storageClassName") for volume in pd_spec.get("storageVolumes") or []]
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
                        "deletionTimestamp": meta.get("deletionTimestamp"),
                        "storageClassName": spec.get("storageClassName"),
                        "phase": status.get("phase"),
                    }
                )
            return out

        pvc_pd = summarize_pvcs(pvc_pd_json)
        pvc_tikv = summarize_pvcs(pvc_tikv_json)
        cr_has_bad = self.BAD_STORAGE_CLASS in (pd_sc, tikv_sc, *pd_volume_classes)
        all_pvcs = pvc_pd + pvc_tikv
        pvc_shows_bad = any(pvc["storageClassName"] == self.BAD_STORAGE_CLASS for pvc in all_pvcs)
        # FleetCast pins one PD and one TiKV replica. An auxiliary claim cannot replace either data volume.
        missing_pvcs = []
        for component, claims in (("pd", pvc_pd), ("tikv", pvc_tikv)):
            expected = f"{component}-{name}-{component}-0"
            if not any(pvc["name"] == expected for pvc in claims):
                missing_pvcs.append(expected)
        terminating_pvcs = [pvc["name"] or "<unknown>" for pvc in all_pvcs if pvc["deletionTimestamp"]]
        any_pending = any(pvc.get("phase") == "Pending" for pvc in all_pvcs)
        unbound_pvcs = [pvc.get("name") or "<unknown>" for pvc in all_pvcs if pvc.get("phase") != "Bound"]
        fault_applied = cr_has_bad or pvc_shows_bad
        storage_ready = not (fault_applied or missing_pvcs or terminating_pvcs or unbound_pvcs)
        success = storage_ready and pod_readiness["success"]
        error = None
        if success:
            try:
                fleetcast_data.verify_recovery(self.kubectl, self._telemetry)
            except RuntimeError as exc:
                error = str(exc)
                success = False

        print(
            "Storage recovery state: "
            f"missing_pvcs={missing_pvcs}, terminating_pvcs={terminating_pvcs}, "
            f"fault_applied={fault_applied}, unbound_pvcs={unbound_pvcs}, "
            f"components_ready={pod_readiness['success']}"
        )
        return {
            "success": success,
            "error": error,
            "cr_values": {
                "pd.storageClassName": pd_sc,
                "tikv.storageClassName": tikv_sc,
                "pd.storageVolumes.storageClassName": pd_volume_classes,
            },
            "pvc_pd": pvc_pd,
            "pvc_tikv": pvc_tikv,
            "any_pvc_pending": any_pending,
            "missing_pvcs": missing_pvcs,
            "terminating_pvcs": terminating_pvcs,
            "unbound_pvcs": unbound_pvcs,
            "pod_readiness": pod_readiness,
            "events_tail": events_tail[-2000:],
            "fault_applied": fault_applied,
        }
