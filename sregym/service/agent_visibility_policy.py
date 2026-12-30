"""Shared rules for the Kubernetes and observability data shown to agents."""

import base64
import binascii
import json
import re
from collections.abc import Callable, Iterator

HIDDEN_NAMESPACES: set[str] = {"chaos-mesh", "khaos", "provider-network"}
# Where harness-owned workloads run. Anything the agent must not meet belongs
# here rather than beside the application, because the rules below hide the
# whole namespace and nothing else has to remember the object.
HIDDEN_WORKLOAD_NAMESPACE = "khaos"
HIDDEN_OBJECT_PATTERN = rf"(^|[^a-z0-9-])({'|'.join(sorted(HIDDEN_NAMESPACES))})/"
HIDDEN_LABELS: dict[str, set[str]] = {
    "app": {"load-generator", "locust-fetcher"},
    "job": {"workload"},
    "network-access": {"restricted"},
    "opentelemetry.io/name": {"load-generator"},
}
HELM_RELEASE_SECRET_TYPE = "helm.sh/release.v1"
HELM_RELEASE_SECRET_NAME_PREFIX = "sh.helm.release.v1."
CHAOS_API_GROUP = "chaos-mesh.org"
CHAOS_MARKERS = ("chaos-mesh", "chaos-controller-manager", "chaos-daemon")
CLUSTER_CONTROL_PLANE_RESOURCES = {
    "apiservices",
    "clusterrolebindings",
    "clusterroles",
    "customresourcedefinitions",
    "mutatingwebhookconfigurations",
    "validatingwebhookconfigurations",
}


def mentions_chaos_mesh(value: str) -> bool:
    return any(marker in value.casefold() for marker in CHAOS_MARKERS)


def is_hidden_api_group(group: str) -> bool:
    return group == CHAOS_API_GROUP


def is_hidden_cluster_resource(resource: str | None, name: str | None) -> bool:
    return resource in CLUSTER_CONTROL_PLANE_RESOURCES and bool(name and mentions_chaos_mesh(name))


def is_helm_release_secret(resource: dict) -> bool:
    """Identify Helm's stored release record, which contains rendered manifests."""
    metadata = resource.get("metadata") or {}
    name = metadata.get("name") or ""
    return resource.get("type") == HELM_RELEASE_SECRET_TYPE or name.startswith(HELM_RELEASE_SECRET_NAME_PREFIX)


def _data_values(resource: dict) -> Iterator[str]:
    """Yield each value of a ConfigMap or Secret data map, base64 decoded where it is."""
    for field in ("data", "stringData"):
        data = resource.get(field)
        if not isinstance(data, dict):
            continue
        for value in data.values():
            if not isinstance(value, str):
                continue
            yield value
            try:
                yield base64.b64decode(value, validate=True).decode("utf-8", "ignore")
            except (binascii.Error, ValueError):
                continue


def is_collector_configuration(resource: dict) -> bool:
    """Identify config objects that would show the agent the harness's own filter rules.

    Prometheus and promtail keep their scrape and relabel rules in a ConfigMap
    or Secret in ``observe``, which the agent can read. Those rules name the
    namespaces hidden from it and the action taken on them, which says far more
    than the metrics and log lines they drop. Matching on content rather than on
    a list of object names keeps a collector added later from reopening this.
    """
    return any(mentions_chaos_mesh(text) or names_hidden_object(text) for text in _data_values(resource))


def is_chaos_event(resource: dict, hidden_namespaces: set[str]) -> bool:
    # Kubernetes omits kind from items in an EventList, including watch events.
    if resource.get("kind") != "Event" and "involvedObject" not in resource and "regarding" not in resource:
        return False
    references = (resource.get("involvedObject") or {}, resource.get("regarding") or {})
    return any(ref.get("namespace") in hidden_namespaces for ref in references) or mentions_chaos_mesh(
        json.dumps(resource)
    )


def is_hidden_workload_event(resource: dict, is_hidden_reference: Callable[[dict], bool] | None = None) -> bool:
    """Return whether a Kubernetes Event refers to a workload hidden by label policy."""
    if resource.get("kind") != "Event" and "involvedObject" not in resource and "regarding" not in resource:
        return False
    if is_hidden_reference is None:
        return False
    references = (resource.get("involvedObject") or {}, resource.get("regarding") or {})
    return any(is_hidden_reference(ref) for ref in references if ref)


def is_hidden_resource(
    resource: dict,
    hidden_namespaces: set[str],
    hidden_labels: dict[str, set[str]],
    *,
    is_hidden_reference: Callable[[dict], bool] | None = None,
) -> bool:
    """Return whether a Kubernetes object must not be visible to an agent."""
    metadata = resource.get("metadata") or {}
    labels = metadata.get("labels") or {}
    has_hidden_label = any(labels.get(key) in values for key, values in hidden_labels.items())
    return (
        metadata.get("namespace") in hidden_namespaces
        or has_hidden_label
        or is_helm_release_secret(resource)
        or is_collector_configuration(resource)
        or is_chaos_event(resource, hidden_namespaces)
        or is_hidden_workload_event(resource, is_hidden_reference)
        or (not metadata.get("namespace") and mentions_chaos_mesh(str(metadata.get("name", ""))))
    )


def sanitize_visible_resource(resource: dict) -> dict:
    """Remove Chaos controller bookkeeping, but preserve real workload state."""
    metadata = resource.get("metadata")
    if not isinstance(metadata, dict):
        return resource
    for field in ("annotations", "labels"):
        values = metadata.get(field)
        if isinstance(values, dict):
            metadata[field] = {
                key: value
                for key, value in values.items()
                if not mentions_chaos_mesh(key) and not (isinstance(value, str) and mentions_chaos_mesh(value))
            }
    fields = metadata.get("managedFields")
    if isinstance(fields, list):
        metadata["managedFields"] = [field for field in fields if not mentions_chaos_mesh(json.dumps(field))]
    # Calico IPAM blocks name the pod behind each address, including pods in hidden namespaces.
    spec = resource.get("spec")
    attributes = spec.get("attributes") if isinstance(spec, dict) else None
    if isinstance(attributes, list):
        for attribute in attributes:
            secondary = attribute.get("secondary") if isinstance(attribute, dict) else None
            if isinstance(secondary, dict) and secondary.get("namespace") in HIDDEN_NAMESPACES:
                attribute["secondary"] = {}
    return resource


def _list_entries(data: dict, field: str) -> list[dict]:
    """Kubernetes can encode an empty collection as null, including Table rows."""
    entries = data[field]
    if entries is None:
        return []
    if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
        raise ValueError(f"Kubernetes returned invalid {field}")
    return entries


def filter_namespace_list(data: dict, hidden_namespaces: set[str]) -> dict:
    """Remove hidden namespaces from standard and Table list responses."""
    if "items" in data:
        data["items"] = [
            item for item in _list_entries(data, "items") if item.get("metadata", {}).get("name") not in hidden_namespaces
        ]
    if "rows" in data:
        data["rows"] = [
            row
            for row in _list_entries(data, "rows")
            if isinstance(row.get("object"), dict)
            and row["object"].get("metadata", {}).get("name") not in hidden_namespaces
        ]
    return data


def filter_resource_list(
    data: dict,
    hidden_namespaces: set[str],
    hidden_labels: dict[str, set[str]],
    *,
    is_hidden: Callable[[dict], bool] | None = None,
) -> dict:
    """Remove hidden objects from standard and Table list responses."""
    if is_hidden is None:

        def is_hidden(item):
            return is_hidden_resource(item, hidden_namespaces, hidden_labels)

    if "items" in data:
        data["items"] = [sanitize_visible_resource(item) for item in _list_entries(data, "items") if not is_hidden(item)]
    if "rows" in data:
        data["rows"] = [
            row for row in _list_entries(data, "rows") if isinstance(row.get("object"), dict) and not is_hidden(row["object"])
        ]
        for row in data["rows"]:
            sanitize_visible_resource(row["object"])
    return data


def filter_api_groups(data: dict) -> dict:
    """Hide the Chaos Mesh API group from Kubernetes discovery."""
    if isinstance(data.get("groups"), list):
        data["groups"] = [group for group in data["groups"] if not is_hidden_api_group(group.get("name"))]
    return data


def filter_openapi_document(data: dict, version: str) -> dict:
    """Remove Chaos API schemas without changing unrelated Kubernetes schemas."""
    if version == "openapi_v2":
        for field in ("definitions", "paths"):
            if isinstance(data.get(field), dict):
                data[field] = {key: value for key, value in data[field].items() if not mentions_chaos_mesh(key)}
    elif version == "openapi_v3" and isinstance(data.get("paths"), dict):
        data["paths"] = {key: value for key, value in data["paths"].items() if not mentions_chaos_mesh(key)}
    return data


def names_hidden_object(value: str) -> bool:
    """Return whether text names an object in a hidden namespace, as cluster components log namespace/name."""
    return re.search(HIDDEN_OBJECT_PATTERN, value) is not None


def visible_log_value(value: str) -> bool:
    return value not in HIDDEN_NAMESPACES and not mentions_chaos_mesh(value) and not names_hidden_object(value)


def visible_observability_record(value: object) -> bool:
    """Hide a metric or alert if any of its labels or text reveal noise infrastructure."""
    if isinstance(value, str):
        return visible_log_value(value)
    if isinstance(value, dict):
        return all(
            visible_observability_record(key) and visible_observability_record(item) for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return all(visible_observability_record(item) for item in value)
    return True
