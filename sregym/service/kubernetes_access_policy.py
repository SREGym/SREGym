"""Shared Kubernetes restrictions, independent of proxy HTTP handling."""

import hashlib
import json
from copy import deepcopy

import jsonpatch

KUBE_PROXY_PATH = "/apis/apps/v1/namespaces/kube-system/daemonsets/kube-proxy"
EGRESS_POLICY_TIER = "adminnetworkpolicy"
EGRESS_POLICY_NAME = f"{EGRESS_POLICY_TIER}.external-egress-boundary"
CALICO_POLICY_RESOURCES = {"globalnetworkpolicies", "networkpolicies"}

PROTECTED_EGRESS_RESOURCES = {
    "felixconfigurations",
    "globalnetworkpolicies",
    "networkpolicies",
    "tiers",
}
PROTECTED_EGRESS_CRDS = {
    "adminnetworkpolicies.policy.networking.k8s.io",
    "baselineadminnetworkpolicies.policy.networking.k8s.io",
} | {f"{resource}.crd.projectcalico.org" for resource in PROTECTED_EGRESS_RESOURCES}


def restricted_cluster_role(role: dict) -> dict:
    """Protect global controls; the proxy validates individual policy writes."""
    result = deepcopy(role)
    read_only = PROTECTED_EGRESS_RESOURCES - CALICO_POLICY_RESOURCES
    for rule in result["rules"]:
        if "crd.projectcalico.org" in rule["apiGroups"]:
            rule["resources"] = [r for r in rule["resources"] if r not in read_only]
    result["rules"] = [rule for rule in result["rules"] if rule["resources"]]
    result["rules"].append(
        {
            "apiGroups": ["crd.projectcalico.org"],
            "resources": sorted(read_only),
            "verbs": ["get", "list", "watch"],
        }
    )
    return result


def daemon_set_baseline(daemon_set: dict) -> str:
    """Identify the original pod template on this specific DaemonSet without exporting its contents."""
    uid = daemon_set["metadata"]["uid"]
    template = daemon_set["spec"]["template"]
    if not uid or not template.get("spec", {}).get("containers"):
        raise ValueError("Incomplete DaemonSet baseline")
    return hashlib.sha256(json.dumps([uid, template], sort_keys=True).encode()).hexdigest()


def pod_policy_id(filtered: bool, baseline: str, revision: str) -> str:
    """Confirm the active policy and code revision without exposing them on the health route."""
    return hashlib.sha256(f"pod-policy-v3:{filtered}:{baseline}:{revision}".encode()).hexdigest()


def workload_network_settings(resource: str, value: dict) -> dict:
    """Extract restricted PodSpec fields, ignoring similarly named user data.

    Container and volume names identify existing permissions. An update cannot
    transfer a privileged setting or host path to a newly named container or volume.
    """
    path = ("spec",)
    if resource == "cronjobs":
        path = ("spec", "jobTemplate", "spec", "template", "spec")
    elif resource != "pods":
        path = ("spec", "template", "spec")
    spec = value
    for key in path:
        if not isinstance(spec, dict):
            return {}
        spec = spec.get(key) or {}
    if not isinstance(spec, dict):
        return {}
    settings = {key: True for key in ("hostNetwork", "hostPID", "hostIPC") if spec.get(key) is True}
    for category in ("containers", "initContainers", "ephemeralContainers"):
        for container in spec.get(category) or []:
            context = container.get("securityContext") or {}
            if context.get("privileged") is True:
                settings[f"{category}/{container.get('name')}/privileged"] = True
            added = (context.get("capabilities") or {}).get("add") or []
            if not isinstance(added, list) or not all(isinstance(item, str) for item in added):
                raise ValueError("Invalid container capability list")
            for capability in added:
                if capability.upper().removeprefix("CAP_") in {"ALL", "NET_ADMIN", "SYS_ADMIN"}:
                    settings[f"{category}/{container.get('name')}/{capability}"] = True
    for volume in spec.get("volumes") or []:
        if volume.get("hostPath") is not None:
            settings[f"volumes/{volume.get('name')}/hostPath"] = volume["hostPath"]
    return settings


def workload_adds_network_access(resource: str, proposed: dict, current: dict | None = None) -> bool:
    """Allow unchanged restrictions and removals, but reject new permissions."""
    before = workload_network_settings(resource, current or {})
    after = workload_network_settings(resource, proposed)
    return any(key not in before or before[key] != value for key, value in after.items())


def apply_json_patch(current: dict, patch: list) -> dict:
    """Resolve JSON Patch copy/move/test operations against the stored object."""
    result = jsonpatch.apply_patch(current, patch, in_place=False)
    if not isinstance(result, dict):
        raise ValueError("A Kubernetes resource must be an object")
    return result


def merge_object(current: dict, patch: dict) -> dict:
    """Resolve a JSON merge patch for policy fields (RFC 7396)."""
    result = deepcopy(current)
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        elif isinstance(value, dict):
            result[key] = merge_object(result.get(key) if isinstance(result.get(key), dict) else {}, value)
        else:
            result[key] = deepcopy(value)
    return result


def policy_tier(value: dict) -> str:
    return (value.get("spec") or {}).get("tier") or "default"
