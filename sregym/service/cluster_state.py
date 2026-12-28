"""Cluster state management for resetting cluster between benchmark problems."""

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

from kubernetes import client
from kubernetes.client.rest import ApiException

from sregym.service.kubectl import KubeCtl
from sregym.service.object_snapshot import ObjectSnapshotter, Snapshot

logger = logging.getLogger("all.infra.cluster_state")
logger.propagate = True
logger.setLevel(logging.DEBUG)


# Namespaces that should never be deleted during reconciliation. `chaos-mesh`
# is included so that noise injection survives the per-problem cleanup —
# without it the conductor wipes the chaos-mesh helm release and CRDs after
# every problem and the next noise injection silently fails.
#
# `openebs` is included for the same reason plus one more. It is pure
# infrastructure: it holds no problem state, so rebuilding it between problems
# buys no trial independence, and it costs ~24s of redeploy each time. More
# importantly, deleting the namespace kills openebs-localpv-provisioner before
# it can run its cleanup helper pods, which is the leak that
# `gc_orphan_localpv_dirs` exists to mop up (see step 4b below). Keeping the
# provisioner alive lets it clean up properly.
#
# The `observe` namespace is deliberately NOT protected: Prometheus, Loki and
# Jaeger accumulate telemetry, and carrying that from one problem into the next
# would make results order-dependent.
PROTECTED_NAMESPACES = frozenset(
    {"kube-system", "kube-public", "kube-node-lease", "default", "sregym", "chaos-mesh", "openebs"}
)


def _is_chaos_mesh_resource(name: str) -> bool:
    """True if the cluster-scoped resource (CRD / ClusterRole / RoleBinding /
    webhook config) belongs to chaos-mesh and should be preserved across runs.

    chaos-mesh creates a sprawling set of cluster-scoped resources:
      - CRDs ending in `.chaos-mesh.org`
      - ClusterRoles named `chaos-mesh:*` or `chaos-controller-manager-*`
      - ClusterRoleBindings with the same prefixes
      - ValidatingWebhookConfigurations / MutatingWebhookConfigurations like
        `chaos-mesh-validation-auth`, `validate-auth`, `chaos-mesh-mutation`
    Any of them being deleted by reconcile_to_baseline breaks chaos-mesh, so
    we filter all of them out of the "unexpected" delete sets.
    """
    if not name:
        return False
    if name.endswith(".chaos-mesh.org"):
        return True
    return (
        ("chaos-mesh" in name) or ("chaos-controller" in name) or ("chaos-daemon" in name) or name in {"validate-auth"}
    )


# Exact cluster-scoped identities from openebs-operator.yaml and the
# metrics-server components.yaml used by Conductor. Keep this list aligned with
# those manifests when changing infrastructure versions. A matching substring
# or a matching name on another resource kind does not establish ownership.
_PRESERVED_INFRA_RESOURCES = {
    "ClusterRole": frozenset({"openebs-maya-operator", "system:aggregated-metrics-reader", "system:metrics-server"}),
    "ClusterRoleBinding": frozenset(
        {
            "openebs-maya-operator",
            "metrics-server:system:auth-delegator",
            "system:metrics-server",
        }
    ),
    "CustomResourceDefinition": frozenset({"blockdevices.openebs.io", "blockdeviceclaims.openebs.io"}),
    "StorageClass": frozenset({"openebs-hostpath", "openebs-device"}),
    # metrics-server is installed into kube-system after the baseline capture.
    "ServiceAccount": frozenset({"kube-system/metrics-server"}),
    "RoleBinding": frozenset({"kube-system/metrics-server-auth-reader"}),
    "Service": frozenset({"kube-system/metrics-server"}),
    "Deployment": frozenset({"kube-system/metrics-server"}),
}

# How long asynchronous deletions and controller updates may take to settle
# before a remaining difference from the baseline counts as a failed reset.
VERIFY_TIMEOUT = 60
VERIFY_INTERVAL = 2


class ClusterNotCleanError(RuntimeError):
    """The cluster still differs from its baseline after reconciliation."""


def _is_preserved_infra_resource(kind: str, name: str) -> bool:
    return name in _PRESERVED_INFRA_RESOURCES.get(kind, ())


# The cluster-scoped kinds in the Chaos Mesh chart. Its other objects are in its own namespace.
_CHAOS_MESH_KINDS = frozenset(
    {
        "ClusterRole",
        "ClusterRoleBinding",
        "CustomResourceDefinition",
        "MutatingWebhookConfiguration",
        "ValidatingWebhookConfiguration",
    }
)


def _is_preserved_object(kind: str, key: str) -> bool:
    """True for infrastructure kept between problems. ``key`` is "name" or "namespace/name"."""
    return (kind in _CHAOS_MESH_KINDS and _is_chaos_mesh_resource(key)) or _is_preserved_infra_resource(kind, key)


@dataclass
class ClusterBaseline:
    """Snapshot of cluster state to reconcile back to."""

    cluster_uid: str | None = None
    namespaces: set[str] = field(default_factory=set)
    cluster_roles: set[str] = field(default_factory=set)
    cluster_role_bindings: set[str] = field(default_factory=set)
    persistent_volumes: set[str] = field(default_factory=set)
    storage_classes: set[str] = field(default_factory=set)
    crds: set[str] = field(default_factory=set)
    validating_webhook_configs: set[str] = field(default_factory=set)
    mutating_webhook_configs: set[str] = field(default_factory=set)
    validating_admission_policies: set[str] = field(default_factory=set)
    validating_admission_policy_bindings: set[str] = field(default_factory=set)
    node_labels: dict[str, dict[str, str]] = field(default_factory=dict)
    node_taints: dict[str, list] = field(default_factory=dict)
    node_unschedulable: dict[str, bool] = field(default_factory=dict)
    coredns_configmap_data: dict[str, str] = field(default_factory=dict)
    # Contents of shared objects; see object_snapshot.py. The sets above hold names only.
    objects: Snapshot = field(default_factory=dict)

    def to_dict(self) -> dict:
        """Serialize baseline to a dictionary for logging/debugging."""
        return {
            "cluster_uid": self.cluster_uid,
            "namespaces": sorted(self.namespaces),
            "cluster_roles": sorted(self.cluster_roles),
            "cluster_role_bindings": sorted(self.cluster_role_bindings),
            "persistent_volumes": sorted(self.persistent_volumes),
            "storage_classes": sorted(self.storage_classes),
            "crds": sorted(self.crds),
            "validating_webhook_configs": sorted(self.validating_webhook_configs),
            "mutating_webhook_configs": sorted(self.mutating_webhook_configs),
            "validating_admission_policies": sorted(self.validating_admission_policies),
            "validating_admission_policy_bindings": sorted(self.validating_admission_policy_bindings),
            "node_labels": self.node_labels,
            "node_taints": self.node_taints,
            "node_unschedulable": self.node_unschedulable,
            "coredns_configmap_hash": hashlib.md5(
                json.dumps(self.coredns_configmap_data, sort_keys=True).encode()
            ).hexdigest(),
            "objects": {kind: sorted(objects) for kind, objects in self.objects.items()},
        }

    def to_json(self) -> dict:
        """Lossless serialization to a JSON-compatible dict (for persisting to disk)."""
        return {
            "cluster_uid": self.cluster_uid,
            "namespaces": sorted(self.namespaces),
            "cluster_roles": sorted(self.cluster_roles),
            "cluster_role_bindings": sorted(self.cluster_role_bindings),
            "persistent_volumes": sorted(self.persistent_volumes),
            "storage_classes": sorted(self.storage_classes),
            "crds": sorted(self.crds),
            "validating_webhook_configs": sorted(self.validating_webhook_configs),
            "mutating_webhook_configs": sorted(self.mutating_webhook_configs),
            "validating_admission_policies": sorted(self.validating_admission_policies),
            "validating_admission_policy_bindings": sorted(self.validating_admission_policy_bindings),
            "node_labels": self.node_labels,
            "node_taints": self.node_taints,
            "node_unschedulable": self.node_unschedulable,
            "coredns_configmap_data": self.coredns_configmap_data,
            "objects": self.objects,
        }

    @classmethod
    def from_json(cls, data: dict) -> "ClusterBaseline":
        """Deserialize from a JSON-compatible dict (loaded from disk)."""
        return cls(
            cluster_uid=data.get("cluster_uid"),
            namespaces=set(data.get("namespaces", [])),
            cluster_roles=set(data.get("cluster_roles", [])),
            cluster_role_bindings=set(data.get("cluster_role_bindings", [])),
            persistent_volumes=set(data.get("persistent_volumes", [])),
            storage_classes=set(data.get("storage_classes", [])),
            crds=set(data.get("crds", [])),
            validating_webhook_configs=set(data.get("validating_webhook_configs", [])),
            mutating_webhook_configs=set(data.get("mutating_webhook_configs", [])),
            validating_admission_policies=set(data.get("validating_admission_policies", [])),
            validating_admission_policy_bindings=set(data.get("validating_admission_policy_bindings", [])),
            node_labels=data.get("node_labels", {}),
            node_taints=data.get("node_taints", {}),
            node_unschedulable=data.get("node_unschedulable", {}),
            coredns_configmap_data=data.get("coredns_configmap_data", {}),
            objects=data.get("objects", {}),
        )


class ClusterStateManager:
    """Manages cluster state snapshots and reconciliation for benchmark isolation."""

    def __init__(self, kubectl: KubeCtl):
        self.kubectl = kubectl
        self.baseline: ClusterBaseline | None = None

        # Initialize Kubernetes API clients
        self.core_v1 = client.CoreV1Api()
        self.rbac_v1 = client.RbacAuthorizationV1Api()
        self.storage_v1 = client.StorageV1Api()
        self.apiextensions_v1 = client.ApiextensionsV1Api()
        self.admission_v1 = client.AdmissionregistrationV1Api()
        self.objects = ObjectSnapshotter(_is_preserved_object)

    def capture_baseline(self) -> ClusterBaseline:
        """
        Capture current cluster state as the baseline.
        Should be called after infrastructure is deployed but before any problems run.
        """
        logger.info("Capturing cluster baseline state...")

        self.baseline = ClusterBaseline(
            cluster_uid=self._get_cluster_uid(),
            namespaces=self._get_namespaces(raise_on_error=True),
            cluster_roles=self._get_cluster_roles(raise_on_error=True),
            cluster_role_bindings=self._get_cluster_role_bindings(raise_on_error=True),
            persistent_volumes=self._get_persistent_volumes(raise_on_error=True),
            storage_classes=self._get_storage_classes(raise_on_error=True),
            crds=self._get_crds(raise_on_error=True),
            validating_webhook_configs=self._get_validating_webhook_configs(raise_on_error=True),
            mutating_webhook_configs=self._get_mutating_webhook_configs(raise_on_error=True),
            validating_admission_policies=self._get_admission_policy_names("policies"),
            validating_admission_policy_bindings=self._get_admission_policy_names("bindings"),
            node_labels=self._get_node_labels(raise_on_error=True),
            node_taints=self._get_node_taints(raise_on_error=True),
            node_unschedulable=self._get_node_unschedulable(),
            coredns_configmap_data=self._get_coredns_configmap_data(raise_on_error=True),
            objects=self.objects.capture(),
        )

        return self.baseline

    def save_baseline_state(self, path: Path) -> None:
        """
        Capture the current cluster state and persist it as the baseline state snapshot.
        Should be called on a freshly created cluster (after infrastructure deployment)
        to establish a known-clean reference state.
        """
        self.capture_baseline()
        self._write_baseline(path)
        logger.info(f"Baseline state snapshot saved to {path}")

    def _write_baseline(self, path: Path) -> None:
        assert self.baseline is not None
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as f:
            json.dump(self.baseline.to_json(), f, indent=2)

    def load_baseline_state(self, path: Path) -> bool:
        """
        Load a previously saved baseline state snapshot and use it as the baseline.
        Returns True if the baseline state was loaded successfully, False otherwise.
        """
        if not path.exists():
            logger.debug(f"No baseline state file found at {path}")
            return False

        try:
            with open(path) as f:
                data = json.load(f)
            current_cluster_uid = self._get_cluster_uid()
            saved_cluster_uid = data.get("cluster_uid")
            if not saved_cluster_uid:
                logger.warning(f"Ignoring baseline state at {path}: snapshot has no cluster identity")
                return False
            if saved_cluster_uid != current_cluster_uid:
                logger.warning(
                    "Ignoring baseline state at %s: snapshot belongs to cluster %s, current cluster is %s",
                    path,
                    saved_cluster_uid,
                    current_cluster_uid,
                )
                return False
            # Legacy snapshots did not record these resources. Preserve what
            # exists before this attempt, rather than treating it as unexpected.
            for field_name, resource in (
                ("validating_admission_policies", "policies"),
                ("validating_admission_policy_bindings", "bindings"),
            ):
                if field_name not in data:
                    data[field_name] = sorted(self._get_admission_policy_names(resource))
            legacy = "objects" not in data
            if legacy:
                logger.warning(
                    "Baseline state at %s records only object names. Adopting the current contents of shared "
                    "objects, including anything an earlier run left behind; recreate the cluster to be certain "
                    "that it is clean.",
                    path,
                )
                data["objects"] = self.objects.capture()
                data["node_unschedulable"] = self._get_node_unschedulable()
            self.baseline = ClusterBaseline.from_json(data)
            if legacy:
                # Save it, or every later process would adopt its predecessor's leftovers.
                self._write_baseline(path)
            logger.info(f"Baseline state loaded from {path}")
            return True
        except (json.JSONDecodeError, KeyError) as e:
            logger.warning(f"Failed to load baseline state from {path}: {e}")
            return False

    def reconcile_to_baseline(self) -> dict:
        """
        Reset cluster to baseline state and verify the result.
        Returns a summary of changes made.
        Raises ClusterNotCleanError if the cluster still differs from the baseline.
        """
        if self.baseline is None:
            logger.warning("No baseline captured. Skipping reconciliation.")
            return {"skipped": True, "reason": "no_baseline"}

        logger.info("Reconciling cluster to baseline state...")
        changes = {
            "namespaces_deleted": [],
            "cluster_roles_deleted": [],
            "cluster_role_bindings_deleted": [],
            "persistent_volumes_deleted": [],
            "storage_classes_deleted": [],
            "crds_deleted": [],
            "validating_webhook_configs_deleted": [],
            "mutating_webhook_configs_deleted": [],
            "validating_admission_policies_deleted": [],
            "validating_admission_policy_bindings_deleted": [],
            "nodes_labels_reset": [],
            "nodes_taints_reset": [],
            "nodes_cordon_reset": [],
            "coredns_reset": False,
            "objects_restored": [],
        }

        # Remove bindings before policies or namespaces, since an attempt's
        # policy can otherwise reject resource deletion during cleanup.
        for field_name, resource, delete in (
            (
                "validating_admission_policy_bindings",
                "bindings",
                self.admission_v1.delete_validating_admission_policy_binding,
            ),
            ("validating_admission_policies", "policies", self.admission_v1.delete_validating_admission_policy),
        ):
            for name in sorted(self._get_admission_policy_names(resource) - getattr(self.baseline, field_name)):
                try:
                    delete(name=name)
                except ApiException as error:
                    if error.status != 404:
                        raise
                changes[f"{field_name}_deleted"].append(name)

        # 1. Delete unexpected namespaces
        current_namespaces = self._get_namespaces()
        unexpected_namespaces = current_namespaces - self.baseline.namespaces - PROTECTED_NAMESPACES
        for ns in unexpected_namespaces:
            logger.info(f"Deleting unexpected namespace: {ns}")
            try:
                self.kubectl.delete_namespace(ns)
                changes["namespaces_deleted"].append(ns)
            except Exception as e:
                logger.warning(f"Failed to delete namespace {ns}: {e}")

        # 2. Delete unexpected ClusterRoles
        current_cluster_roles = self._get_cluster_roles()
        unexpected_roles = current_cluster_roles - self.baseline.cluster_roles
        for role in unexpected_roles:
            # Skip system roles that may have been auto-created
            if role.startswith("system:") or role.startswith("kubeadm:"):
                continue
            if _is_chaos_mesh_resource(role) or _is_preserved_infra_resource("ClusterRole", role):
                continue
            logger.info(f"Deleting unexpected ClusterRole: {role}")
            try:
                self.rbac_v1.delete_cluster_role(name=role)
                changes["cluster_roles_deleted"].append(role)
            except ApiException as e:
                if e.status != 404:
                    logger.warning(f"Failed to delete ClusterRole {role}: {e}")

        # 3. Delete unexpected ClusterRoleBindings
        current_bindings = self._get_cluster_role_bindings()
        unexpected_bindings = current_bindings - self.baseline.cluster_role_bindings
        for binding in unexpected_bindings:
            if binding.startswith("system:") or binding.startswith("kubeadm:"):
                continue
            if _is_chaos_mesh_resource(binding) or _is_preserved_infra_resource("ClusterRoleBinding", binding):
                continue
            logger.info(f"Deleting unexpected ClusterRoleBinding: {binding}")
            try:
                self.rbac_v1.delete_cluster_role_binding(name=binding)
                changes["cluster_role_bindings_deleted"].append(binding)
            except ApiException as e:
                if e.status != 404:
                    logger.warning(f"Failed to delete ClusterRoleBinding {binding}: {e}")

        # 4. Delete unexpected PersistentVolumes
        current_pvs = self._get_persistent_volumes()
        unexpected_pvs = current_pvs - self.baseline.persistent_volumes
        for pv in unexpected_pvs:
            logger.info(f"Deleting unexpected PersistentVolume: {pv}")
            try:
                self.core_v1.delete_persistent_volume(name=pv)
                changes["persistent_volumes_deleted"].append(pv)
            except ApiException as e:
                if e.status != 404:
                    logger.warning(f"Failed to delete PersistentVolume {pv}: {e}")

        # 4b. Garbage-collect orphaned OpenEBS LocalPV hostpath dirs.
        # `openebs` is now protected (see PROTECTED_NAMESPACES), so the
        # provisioner survives step 1 and can run its own cleanup helper pods for
        # PVs deleted in step 4 — the main source of leaks is gone. This sweep
        # remains as a backstop: any /var/openebs/local/pvc-* dirs left behind
        # eventually fill the disk and break subsequent deploys.
        # Best-effort.
        try:
            gc_results = self.kubectl.gc_orphan_localpv_dirs()
            total = sum(c for c in gc_results.values() if c > 0)
            if total:
                changes["localpv_dirs_gc"] = {"removed": total, "by_node": gc_results}
                logger.info(f"[gc_localpv] Removed {total} orphan LocalPV dir(s) total")
        except Exception as e:
            logger.warning(f"Failed to GC orphan LocalPV dirs: {e}")

        # 5. Delete unexpected StorageClasses
        current_scs = self._get_storage_classes()
        unexpected_scs = current_scs - self.baseline.storage_classes
        for sc in unexpected_scs:
            if _is_preserved_infra_resource("StorageClass", sc):
                continue
            logger.info(f"Deleting unexpected StorageClass: {sc}")
            try:
                self.storage_v1.delete_storage_class(name=sc)
                changes["storage_classes_deleted"].append(sc)
            except ApiException as e:
                if e.status != 404:
                    logger.warning(f"Failed to delete StorageClass {sc}: {e}")

        # 6. Delete unexpected CRDs (strip finalizers from CRs first to prevent hanging)
        current_crds = self._get_crds()
        unexpected_crds = current_crds - self.baseline.crds
        for crd in unexpected_crds:
            if _is_chaos_mesh_resource(crd) or _is_preserved_infra_resource("CustomResourceDefinition", crd):
                continue
            logger.info(f"Deleting unexpected CRD: {crd}")
            self._strip_cr_finalizers(crd)
            try:
                self.apiextensions_v1.delete_custom_resource_definition(name=crd)
                changes["crds_deleted"].append(crd)
            except ApiException as e:
                if e.status != 404:
                    logger.warning(f"Failed to delete CRD {crd}: {e}")

        # 7. Delete unexpected ValidatingWebhookConfigurations
        current_vwc = self._get_validating_webhook_configs()
        unexpected_vwc = current_vwc - self.baseline.validating_webhook_configs
        for vwc in unexpected_vwc:
            if _is_chaos_mesh_resource(vwc) or _is_preserved_infra_resource("ValidatingWebhookConfiguration", vwc):
                continue
            logger.info(f"Deleting unexpected ValidatingWebhookConfiguration: {vwc}")
            try:
                self.admission_v1.delete_validating_webhook_configuration(name=vwc)
                changes["validating_webhook_configs_deleted"].append(vwc)
            except ApiException as e:
                if e.status != 404:
                    logger.warning(f"Failed to delete ValidatingWebhookConfiguration {vwc}: {e}")

        # 8. Delete unexpected MutatingWebhookConfigurations
        current_mwc = self._get_mutating_webhook_configs()
        unexpected_mwc = current_mwc - self.baseline.mutating_webhook_configs
        for mwc in unexpected_mwc:
            if _is_chaos_mesh_resource(mwc) or _is_preserved_infra_resource("MutatingWebhookConfiguration", mwc):
                continue
            logger.info(f"Deleting unexpected MutatingWebhookConfiguration: {mwc}")
            try:
                self.admission_v1.delete_mutating_webhook_configuration(name=mwc)
                changes["mutating_webhook_configs_deleted"].append(mwc)
            except ApiException as e:
                if e.status != 404:
                    logger.warning(f"Failed to delete MutatingWebhookConfiguration {mwc}: {e}")

        # 9. Reset node labels
        changes["nodes_labels_reset"] = self._reconcile_node_labels()

        # 10. Reset cordons. Before taints, since the node controller keeps an
        # `unschedulable` taint on a cordoned node.
        changes["nodes_cordon_reset"] = self._reconcile_node_cordons()

        # 11. Reset node taints
        changes["nodes_taints_reset"] = self._reconcile_node_taints()

        # 12. Reset CoreDNS ConfigMap if modified
        if self._is_coredns_modified():
            logger.info("Resetting CoreDNS ConfigMap to baseline")
            self._restore_coredns_configmap()
            changes["coredns_reset"] = True

        # 13. Restore the contents of shared objects, then confirm the reset worked.
        changes["objects_restored"] = self.objects.restore(self.baseline.objects)
        self._verify_baseline()

        logger.info(f"Reconciliation complete: {changes}")
        return changes

    def _verify_baseline(self) -> None:
        """Raise unless the cluster matches the baseline before VERIFY_TIMEOUT."""
        assert self.baseline is not None
        deadline = time.monotonic() + VERIFY_TIMEOUT
        while remaining := self.differences_from_baseline():
            if time.monotonic() >= deadline:
                raise ClusterNotCleanError(f"Cluster still differs from its baseline after reset: {remaining}")
            time.sleep(VERIFY_INTERVAL)
            # Recreating an object fails while its predecessor is terminating.
            self.objects.restore(self.baseline.objects)
        logger.info("Verified that the cluster matches its baseline")

    def differences_from_baseline(self) -> list[str]:
        """Describe everything that reconciliation should have undone. Raises if a read fails."""
        baseline = self.baseline
        if baseline is None:
            raise RuntimeError("No baseline captured")
        remaining = [f"{action} {kind} {key}" for action, kind, key in self.objects.differences(baseline.objects)]
        for kind, unexpected in (
            ("Namespace", self._get_namespaces(raise_on_error=True) - baseline.namespaces - PROTECTED_NAMESPACES),
            ("PersistentVolume", self._get_persistent_volumes(raise_on_error=True) - baseline.persistent_volumes),
            ("CustomResourceDefinition", self._get_crds(raise_on_error=True) - baseline.crds),
        ):
            remaining += [f"delete {kind} {n}" for n in sorted(unexpected) if not _is_preserved_object(kind, n)]
        unschedulable = self._get_node_unschedulable()
        for node, expected in baseline.node_unschedulable.items():
            if unschedulable.get(node, expected) != expected:
                remaining.append(f"{'cordon' if expected else 'uncordon'} Node {node}")
        labels = self._get_node_labels(raise_on_error=True)
        for node, expected_labels in baseline.node_labels.items():
            if node in labels and any(self._label_differences(expected_labels, labels[node])):
                remaining.append(f"reset labels on Node {node}")
        taints = self._get_node_taints(raise_on_error=True)
        for node, expected_taints in baseline.node_taints.items():
            # Kubernetes adds and removes node.kubernetes.io taints to report node conditions.
            before, now = (
                {json.dumps(t, sort_keys=True) for t in node_taints if not t["key"].startswith("node.kubernetes.io/")}
                for node_taints in (expected_taints, taints.get(node, expected_taints))
            )
            if before != now:
                remaining.append(f"reset taints on Node {node}")
        return remaining

    def _get_cluster_uid(self) -> str:
        """Return an identity that changes whenever the Kubernetes cluster is recreated."""
        namespace = self.core_v1.read_namespace(name="kube-system")
        uid = getattr(getattr(namespace, "metadata", None), "uid", None)
        if not uid:
            raise RuntimeError("kube-system namespace has no UID; refusing to use a cluster baseline")
        return str(uid)

    def _get_namespaces(self, raise_on_error: bool = False) -> set[str]:
        """Get all namespace names in the cluster."""
        try:
            ns_list = self.core_v1.list_namespace()
            return {ns.metadata.name for ns in ns_list.items}
        except ApiException as e:
            logger.error(f"Failed to list namespaces: {e}")
            if raise_on_error:
                raise
            return set()

    def _get_cluster_roles(self, raise_on_error: bool = False) -> set[str]:
        """Get all ClusterRole names."""
        try:
            roles = self.rbac_v1.list_cluster_role()
            return {role.metadata.name for role in roles.items}
        except ApiException as e:
            logger.error(f"Failed to list ClusterRoles: {e}")
            if raise_on_error:
                raise
            return set()

    def _get_cluster_role_bindings(self, raise_on_error: bool = False) -> set[str]:
        """Get all ClusterRoleBinding names."""
        try:
            bindings = self.rbac_v1.list_cluster_role_binding()
            return {binding.metadata.name for binding in bindings.items}
        except ApiException as e:
            logger.error(f"Failed to list ClusterRoleBindings: {e}")
            if raise_on_error:
                raise
            return set()

    def _get_persistent_volumes(self, raise_on_error: bool = False) -> set[str]:
        """Get all PersistentVolume names."""
        try:
            pvs = self.core_v1.list_persistent_volume()
            return {pv.metadata.name for pv in pvs.items}
        except ApiException as e:
            logger.error(f"Failed to list PersistentVolumes: {e}")
            if raise_on_error:
                raise
            return set()

    def _get_storage_classes(self, raise_on_error: bool = False) -> set[str]:
        """Get all StorageClass names."""
        try:
            scs = self.storage_v1.list_storage_class()
            return {sc.metadata.name for sc in scs.items}
        except ApiException as e:
            logger.error(f"Failed to list StorageClasses: {e}")
            if raise_on_error:
                raise
            return set()

    def _strip_cr_finalizers(self, crd_name: str):
        """Remove finalizers from all custom resources of the given CRD.

        This prevents CRD deletion from hanging when the controller that
        handles the finalizers (e.g. chaos-mesh) is already gone.
        """
        # Extract group and plural from CRD name (e.g. "networkchaos.chaos-mesh.org")
        parts = crd_name.split(".", 1)
        if len(parts) < 2:
            return
        plural, group = parts[0], parts[1]

        try:
            crd_obj = self.apiextensions_v1.read_custom_resource_definition(name=crd_name)
        except ApiException:
            return

        version = crd_obj.spec.versions[0].name if crd_obj.spec.versions else "v1alpha1"
        custom_api = client.CustomObjectsApi()

        try:
            resources = custom_api.list_cluster_custom_object(group=group, version=version, plural=plural)
        except ApiException:
            return

        for item in resources.get("items", []):
            finalizers = (item.get("metadata") or {}).get("finalizers")
            if not finalizers:
                continue
            ns = item["metadata"].get("namespace")
            name = item["metadata"]["name"]
            try:
                if ns:
                    custom_api.patch_namespaced_custom_object(
                        group=group,
                        version=version,
                        namespace=ns,
                        plural=plural,
                        name=name,
                        body={"metadata": {"finalizers": []}},
                    )
                else:
                    custom_api.patch_cluster_custom_object(
                        group=group,
                        version=version,
                        plural=plural,
                        name=name,
                        body={"metadata": {"finalizers": []}},
                    )
                logger.info(f"Stripped finalizers from {crd_name} CR {ns}/{name}")
            except ApiException as e:
                if e.status != 404:
                    logger.warning(f"Failed to strip finalizers from {crd_name} CR {ns}/{name}: {e}")

    def _get_crds(self, raise_on_error: bool = False) -> set[str]:
        """Get all CustomResourceDefinition names."""
        try:
            crds = self.apiextensions_v1.list_custom_resource_definition()
            return {crd.metadata.name for crd in crds.items}
        except ApiException as e:
            logger.error(f"Failed to list CRDs: {e}")
            if raise_on_error:
                raise
            return set()

    def _get_admission_policy_names(self, resource: str) -> set[str]:
        """List policies or bindings; only an unsupported API counts as empty."""
        read = {
            "policies": self.admission_v1.list_validating_admission_policy,
            "bindings": self.admission_v1.list_validating_admission_policy_binding,
        }[resource]
        try:
            return {item.metadata.name for item in read().items}
        except ApiException as error:
            if error.status == 404:
                return set()
            raise

    def _get_validating_webhook_configs(self, raise_on_error: bool = False) -> set[str]:
        """Get all ValidatingWebhookConfiguration names."""
        try:
            configs = self.admission_v1.list_validating_webhook_configuration()
            return {cfg.metadata.name for cfg in configs.items}
        except ApiException as e:
            logger.error(f"Failed to list ValidatingWebhookConfigurations: {e}")
            if raise_on_error:
                raise
            return set()

    def _get_mutating_webhook_configs(self, raise_on_error: bool = False) -> set[str]:
        """Get all MutatingWebhookConfiguration names."""
        try:
            configs = self.admission_v1.list_mutating_webhook_configuration()
            return {cfg.metadata.name for cfg in configs.items}
        except ApiException as e:
            logger.error(f"Failed to list MutatingWebhookConfigurations: {e}")
            if raise_on_error:
                raise
            return set()

    def _get_node_labels(self, raise_on_error: bool = False) -> dict[str, dict[str, str]]:
        """Get labels for all nodes."""
        try:
            nodes = self.core_v1.list_node()
            return {node.metadata.name: dict(node.metadata.labels or {}) for node in nodes.items}
        except ApiException as e:
            logger.error(f"Failed to get node labels: {e}")
            if raise_on_error:
                raise
            return {}

    def _get_node_taints(self, raise_on_error: bool = False) -> dict[str, list]:
        """Get taints for all nodes."""
        try:
            nodes = self.core_v1.list_node()
            result = {}
            for node in nodes.items:
                taints = node.spec.taints or []
                # Convert taint objects to dicts for comparison
                result[node.metadata.name] = [{"key": t.key, "value": t.value, "effect": t.effect} for t in taints]
            return result
        except ApiException as e:
            logger.error(f"Failed to get node taints: {e}")
            if raise_on_error:
                raise
            return {}

    def _get_node_unschedulable(self) -> dict[str, bool]:
        """Get whether each node is cordoned."""
        return {node.metadata.name: bool(node.spec.unschedulable) for node in self.core_v1.list_node().items}

    def _get_coredns_configmap_data(self, raise_on_error: bool = False) -> dict[str, str]:
        """Get CoreDNS ConfigMap data."""
        try:
            cm = self.core_v1.read_namespaced_config_map(name="coredns", namespace="kube-system")
            return dict(cm.data or {})  # type: ignore[union-attr]
        except ApiException as e:
            if e.status == 404:
                logger.warning("CoreDNS ConfigMap not found")
                return {}
            logger.error(f"Failed to get CoreDNS ConfigMap: {e}")
            if raise_on_error:
                raise
            return {}

    def _is_coredns_modified(self) -> bool:
        """Check if CoreDNS ConfigMap has been modified from baseline."""
        if not self.baseline:
            return False
        current_data = self._get_coredns_configmap_data()
        return current_data != self.baseline.coredns_configmap_data

    def _restore_coredns_configmap(self):
        """Restore CoreDNS ConfigMap to baseline state."""
        if not self.baseline or not self.baseline.coredns_configmap_data:
            logger.warning("No baseline CoreDNS data to restore")
            return

        try:
            cm = self.core_v1.read_namespaced_config_map(name="coredns", namespace="kube-system")
            cm.data = self.baseline.coredns_configmap_data  # type: ignore[union-attr]
            self.core_v1.replace_namespaced_config_map(name="coredns", namespace="kube-system", body=cm)
            # Restart CoreDNS pods to pick up the change
            self.kubectl.exec_command(
                "kubectl rollout restart deployment coredns -n kube-system 2>/dev/null || "
                "kubectl rollout restart daemonset coredns -n kube-system 2>/dev/null || true"
            )
            logger.info("CoreDNS ConfigMap restored to baseline")
        except ApiException as e:
            logger.error(f"Failed to restore CoreDNS ConfigMap: {e}")

    @staticmethod
    def _label_differences(baseline: dict[str, str], current: dict[str, str]) -> tuple[set[str], dict[str, str]]:
        """Return the labels to remove from a node and the labels to set on it."""
        # Exclude kubernetes.io labels as they're managed by the system
        system_prefixes = ("kubernetes.io/", "node.kubernetes.io/", "node-role.kubernetes.io/")
        to_remove = {k for k in current.keys() - baseline.keys() if not k.startswith(system_prefixes)}
        to_restore = {k: v for k, v in baseline.items() if k not in current or current[k] != v}
        return to_remove, to_restore

    def _reconcile_node_labels(self) -> list:
        """
        Reconcile node labels to baseline state.
        Returns list of nodes that were modified.
        """
        if not self.baseline:
            return []

        modified_nodes = []
        current_labels = self._get_node_labels()

        for node_name, baseline_labels in self.baseline.node_labels.items():
            if node_name not in current_labels:
                continue  # Node no longer exists

            current = current_labels[node_name]

            labels_to_remove, labels_to_restore = self._label_differences(baseline_labels, current)

            if labels_to_remove or labels_to_restore:
                try:
                    # Build patch body
                    patch_labels = {}
                    for label in labels_to_remove:
                        patch_labels[label] = None  # None removes the label
                    for k, v in labels_to_restore.items():
                        patch_labels[k] = v

                    body = {"metadata": {"labels": patch_labels}}
                    self.core_v1.patch_node(name=node_name, body=body)
                    modified_nodes.append(node_name)
                    logger.info(
                        f"Reset labels on node {node_name}: "
                        f"removed={labels_to_remove}, restored={list(labels_to_restore.keys())}"
                    )
                except ApiException as e:
                    logger.warning(f"Failed to reconcile labels for node {node_name}: {e}")

        return modified_nodes

    def _reconcile_node_cordons(self) -> list:
        """Restore each node's cordon state. Returns list of nodes that were modified."""
        if not self.baseline:
            return []
        modified_nodes = []
        current = self._get_node_unschedulable()
        for node_name, expected in self.baseline.node_unschedulable.items():
            if current.get(node_name, expected) == expected:
                continue
            self.core_v1.patch_node(name=node_name, body={"spec": {"unschedulable": expected or None}})
            modified_nodes.append(node_name)
            logger.info(f"{'Cordoned' if expected else 'Uncordoned'} node {node_name} to match baseline")
        return modified_nodes

    def _reconcile_node_taints(self) -> list:
        """
        Reconcile node taints to baseline state.
        Returns list of nodes that were modified.
        """
        if not self.baseline:
            return []

        modified_nodes = []
        current_taints = self._get_node_taints()

        for node_name, baseline_taints in self.baseline.node_taints.items():
            if node_name not in current_taints:
                continue  # Node no longer exists

            current = current_taints[node_name]

            # Compare taint lists (order-independent)
            baseline_set = {json.dumps(t, sort_keys=True) for t in baseline_taints}
            current_set = {json.dumps(t, sort_keys=True) for t in current}

            if baseline_set != current_set:
                try:
                    # Reconstruct taints from baseline
                    taints = [
                        client.V1Taint(key=t["key"], value=t.get("value"), effect=t["effect"]) for t in baseline_taints
                    ]
                    body = {"spec": {"taints": taints if taints else None}}
                    self.core_v1.patch_node(name=node_name, body=body)
                    modified_nodes.append(node_name)
                    logger.info(f"Reset taints on node {node_name}")
                except ApiException as e:
                    logger.warning(f"Failed to reconcile taints for node {node_name}: {e}")

        return modified_nodes
