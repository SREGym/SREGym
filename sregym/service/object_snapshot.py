"""Snapshot, compare and restore the contents of shared Kubernetes objects.

Problem namespaces are deleted after each attempt, but cluster-scoped objects and
the namespaces protected from cleanup are not. An agent can edit, delete or add
objects there, so the cluster baseline keeps their contents and not just their names.
"""

import copy
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from kubernetes import client
from kubernetes.client.rest import ApiException

logger = logging.getLogger("all.infra.cluster_state")

# Namespaces whose objects are compared with the baseline. `openebs`, `chaos-mesh`
# and `sregym` are absent because the conductor installs them after the capture.
SNAPSHOT_NAMESPACES = ("kube-system", "default", "kube-public", "kube-node-lease")

REQUEST_TIMEOUT = 30


@dataclass(frozen=True)
class ObjectKind:
    kind: str
    api_version: str
    plural: str
    namespaced: bool = True
    # False: only additions are detected and removed. Used where contents must not
    # be written to disk (Secrets) or cannot usefully be recreated (Pods, Jobs).
    restorable: bool = True


# Ordered for restore: admission configuration first, because an attempt's webhook or
# policy can reject the other requests, then dependencies before the workloads using them.
OBJECT_KINDS = (
    ObjectKind(
        "ValidatingAdmissionPolicyBinding",
        "admissionregistration.k8s.io/v1",
        "validatingadmissionpolicybindings",
        False,
    ),
    ObjectKind("ValidatingAdmissionPolicy", "admissionregistration.k8s.io/v1", "validatingadmissionpolicies", False),
    ObjectKind(
        "ValidatingWebhookConfiguration", "admissionregistration.k8s.io/v1", "validatingwebhookconfigurations", False
    ),
    ObjectKind(
        "MutatingWebhookConfiguration", "admissionregistration.k8s.io/v1", "mutatingwebhookconfigurations", False
    ),
    ObjectKind("ClusterRole", "rbac.authorization.k8s.io/v1", "clusterroles", False),
    ObjectKind("ClusterRoleBinding", "rbac.authorization.k8s.io/v1", "clusterrolebindings", False),
    ObjectKind("StorageClass", "storage.k8s.io/v1", "storageclasses", False),
    ObjectKind("PriorityClass", "scheduling.k8s.io/v1", "priorityclasses", False),
    ObjectKind("ResourceQuota", "v1", "resourcequotas"),
    ObjectKind("LimitRange", "v1", "limitranges"),
    ObjectKind("NetworkPolicy", "networking.k8s.io/v1", "networkpolicies"),
    ObjectKind("ServiceAccount", "v1", "serviceaccounts"),
    ObjectKind("Role", "rbac.authorization.k8s.io/v1", "roles"),
    ObjectKind("RoleBinding", "rbac.authorization.k8s.io/v1", "rolebindings"),
    ObjectKind("ConfigMap", "v1", "configmaps"),
    ObjectKind("Secret", "v1", "secrets", restorable=False),
    ObjectKind("Service", "v1", "services"),
    ObjectKind("HorizontalPodAutoscaler", "autoscaling/v2", "horizontalpodautoscalers"),
    ObjectKind("PodDisruptionBudget", "policy/v1", "poddisruptionbudgets"),
    ObjectKind("CronJob", "batch/v1", "cronjobs"),
    ObjectKind("Job", "batch/v1", "jobs", restorable=False),
    ObjectKind("Deployment", "apps/v1", "deployments"),
    ObjectKind("DaemonSet", "apps/v1", "daemonsets"),
    ObjectKind("StatefulSet", "apps/v1", "statefulsets"),
    ObjectKind("ReplicaSet", "apps/v1", "replicasets", restorable=False),
    ObjectKind("Pod", "v1", "pods", restorable=False),
    ObjectKind("PersistentVolumeClaim", "v1", "persistentvolumeclaims", restorable=False),
)
_KINDS = {kind.kind: kind for kind in OBJECT_KINDS}
_WORKLOAD_KINDS = ("Deployment", "DaemonSet", "StatefulSet")

# Written by the API server or controllers, never by whoever owns the object.
_SERVER_METADATA = (
    "creationTimestamp",
    "deletionGracePeriodSeconds",
    "deletionTimestamp",
    "generation",
    "managedFields",
    "resourceVersion",
    "selfLink",
    "uid",
)
# Bookkeeping that changes without a change of desired state. SREGym itself restarts
# CoreDNS and Calico between problems, which sets `restartedAt`.
_IGNORED_ANNOTATIONS = frozenset(
    {
        "control-plane.alpha.kubernetes.io/leader",
        "deployment.kubernetes.io/revision",
        "deprecated.daemonset.template.generation",
        "kubectl.kubernetes.io/restartedAt",
    }
)


def _strip_annotations(metadata: dict) -> None:
    annotations = {k: v for k, v in (metadata.get("annotations") or {}).items() if k not in _IGNORED_ANNOTATIONS}
    if annotations:
        metadata["annotations"] = annotations
    else:
        metadata.pop("annotations", None)


def desired_state(kind: ObjectKind, item: dict) -> dict:
    """Return the part of a live object that its owner controls."""
    result = copy.deepcopy(item)
    result.update(apiVersion=kind.api_version, kind=kind.kind)
    result.pop("status", None)
    metadata = result["metadata"]
    for name in _SERVER_METADATA:
        metadata.pop(name, None)
    _strip_annotations(metadata)
    template_metadata = ((result.get("spec") or {}).get("template") or {}).get("metadata")
    if template_metadata:
        _strip_annotations(template_metadata)
    if result.get("aggregationRule"):
        # A controller fills in these rules from other ClusterRoles, so installing
        # metrics-server changes `view`. Tracking the source roles is enough.
        result.pop("rules", None)
    return result


def _references_config_map(workload: dict, name: str) -> bool:
    spec = workload["spec"]["template"]["spec"]
    for volume in spec.get("volumes") or []:
        sources = [volume, *((volume.get("projected") or {}).get("sources") or [])]
        if any((source.get("configMap") or {}).get("name") == name for source in sources):
            return True
    for container in [*(spec.get("containers") or []), *(spec.get("initContainers") or [])]:
        if any((source.get("configMapRef") or {}).get("name") == name for source in container.get("envFrom") or []):
            return True
        for variable in container.get("env") or []:
            if ((variable.get("valueFrom") or {}).get("configMapKeyRef") or {}).get("name") == name:
                return True
    return False


# {kind: {"name" or "namespace/name": desired state, or None when only the name is kept}}
Snapshot = dict[str, dict[str, dict | None]]


class ObjectSnapshotter:
    """Read and restore the objects listed in OBJECT_KINDS.

    ``is_preserved(kind, key)`` marks objects the conductor installs after the
    baseline and keeps between problems. They are neither recorded nor touched.
    """

    def __init__(self, is_preserved: Callable[[str, str], bool], api_client: client.ApiClient | None = None):
        self._api = api_client or client.ApiClient()
        self._is_preserved = is_preserved
        # Restored ConfigMaps whose workloads have not all been restarted yet.
        self._pending_restarts: set[str] = set()

    def capture(self) -> Snapshot:
        """Read every tracked object. Raises rather than return a partial snapshot."""
        snapshot: Snapshot = {}
        for kind in OBJECT_KINDS:
            snapshot[kind.kind] = {}
            for namespace in SNAPSHOT_NAMESPACES if kind.namespaced else (None,):
                for item in self._list(kind, namespace):
                    metadata = item["metadata"]
                    # An owner's controller creates and removes owned objects
                    # itself; restoring the owner is what restores them.
                    key = f"{namespace}/{metadata['name']}" if namespace else metadata["name"]
                    if metadata.get("ownerReferences") or self._is_preserved(kind.kind, key):
                        continue
                    # kubeadm edits kube-public/cluster-info when join tokens expire.
                    restorable = kind.restorable and namespace not in ("kube-public", "kube-node-lease")
                    snapshot[kind.kind][key] = desired_state(kind, item) if restorable else None
        return snapshot

    def differences(self, baseline: Snapshot) -> list[tuple[str, str, str]]:
        """Compare the cluster with a snapshot as (action, kind, key), in restore order.

        ``action`` is what would undo the difference: delete, create or replace, or
        "restart users of" for a restored ConfigMap that workloads may not have loaded.
        """
        current = self.capture()
        result = []
        for kind in OBJECT_KINDS:
            before, now = baseline.get(kind.kind, {}), current[kind.kind]
            result += [
                ("delete", kind.kind, key)
                for key in sorted(now.keys() - before.keys())
                # Kubernetes itself can add these, for example after an upgrade.
                if not (kind.kind in ("ClusterRole", "ClusterRoleBinding") and key.startswith(("system:", "kubeadm:")))
            ]
            # An object without saved contents cannot be recreated, and may be gone
            # for a good reason: kubeadm's join-token Secrets expire after a day.
            result += [("create", kind.kind, key) for key in sorted(before.keys() - now.keys()) if before[key]]
            result += [
                ("replace", kind.kind, key)
                for key in sorted(before.keys() & now.keys())
                if before[key] and before[key] != now[key]
            ]
        return result + [("restart users of", "ConfigMap", key) for key in sorted(self._pending_restarts)]

    def restore(self, baseline: Snapshot) -> list[str]:
        """Undo every difference once and return what was attempted.

        Failures are logged and not raised: the caller verifies the outcome.
        """
        changes = []
        for action, kind_name, key in self.differences(baseline):
            if action == "restart users of":
                continue  # Handled below, together with those this call adds.
            kind = _KINDS[kind_name]
            description = f"{action} {kind_name} {key}"
            logger.info(f"Restoring baseline: {description}")
            changes.append(description)
            try:
                if action == "delete":
                    self._delete(kind, key)
                elif action == "create":
                    self._create(kind, key, baseline[kind_name][key] or {})
                else:
                    self._replace(kind, key, baseline[kind_name][key] or {})
            except ApiException as error:
                logger.warning(f"Failed to {description}: {error.status} {error.reason}")
        # Last, so that restarted workloads start from their restored specs.
        for key in sorted(self._pending_restarts):
            try:
                self._restart_config_map_users(*key.split("/"))
                self._pending_restarts.remove(key)
            except ApiException as error:
                logger.warning(f"Failed to restart users of ConfigMap {key}: {error.status} {error.reason}")
        return changes

    def _create(self, kind: ObjectKind, key: str, desired: dict) -> None:
        self._request("POST", self._path(kind, key, collection=True), desired)
        if kind.kind == "ConfigMap":
            # Its previous contents are unknown, and workloads may still run with them.
            self._pending_restarts.add(key)

    def _replace(self, kind: ObjectKind, key: str, desired: dict) -> None:
        path = self._path(kind, key)
        live = self._request("GET", path)
        body = copy.deepcopy(desired)
        body["metadata"]["resourceVersion"] = live["metadata"]["resourceVersion"]
        try:
            self._request("PUT", path, body)
        except ApiException as error:
            if error.status != 422:
                raise
            # Immutable fields such as a PriorityClass value need a new object.
            logger.info(f"{kind.kind} {key} cannot be updated in place; recreating it")
            self._delete(kind, key)
            self._create(kind, key, desired)
        if kind.kind == "ConfigMap" and any(live.get(f) != desired.get(f) for f in ("data", "binaryData")):
            self._pending_restarts.add(key)

    def _restart_config_map_users(self, namespace: str, name: str) -> None:
        """Restart workloads that may still run with the replaced configuration."""
        patch = {
            "spec": {
                "template": {
                    "metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": datetime.now(UTC).isoformat()}}
                }
            }
        }
        for kind in (_KINDS[name] for name in _WORKLOAD_KINDS):
            for workload in self._list(kind, namespace):
                if _references_config_map(workload, name):
                    key = f"{namespace}/{workload['metadata']['name']}"
                    logger.info(f"Restarting {kind.kind} {key} to load ConfigMap {name}")
                    self._request("PATCH", self._path(kind, key), patch)

    def _delete(self, kind: ObjectKind, key: str) -> None:
        body = {"propagationPolicy": "Background"}
        if kind.kind == "Pod":
            body["gracePeriodSeconds"] = 0
        try:
            self._request("DELETE", self._path(kind, key), body)
        except ApiException as error:
            if error.status != 404:
                raise

    def _list(self, kind: ObjectKind, namespace: str | None) -> list[dict]:
        try:
            return self._request("GET", self._path(kind, f"{namespace}/" if namespace else "", collection=True))[
                "items"
            ]
        except ApiException as error:
            if error.status == 404:  # The cluster does not serve this API version.
                return []
            raise

    @staticmethod
    def _path(kind: ObjectKind, key: str, collection: bool = False) -> str:
        namespace, _, name = key.rpartition("/")
        path = f"/api/{kind.api_version}" if kind.api_version == "v1" else f"/apis/{kind.api_version}"
        if kind.namespaced:
            path += f"/namespaces/{namespace}"
        path += f"/{kind.plural}"
        return path if collection else f"{path}/{name}"

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        content_type = "application/merge-patch+json" if method == "PATCH" else "application/json"
        response = self._api.call_api(
            path,
            method,
            header_params={"Accept": "application/json", "Content-Type": content_type},
            body=body,
            auth_settings=["BearerToken"],
            _preload_content=False,
            _return_http_data_only=True,
            _request_timeout=REQUEST_TIMEOUT,
        )
        return json.loads(response.data)
