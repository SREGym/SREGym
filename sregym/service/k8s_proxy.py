"""
Kubernetes API Filtering Proxy

This proxy sits between agents and the Kubernetes API server, filtering out
chaos engineering namespaces (chaos-mesh, khaos) and load generator resources
from API responses to prevent agents from discovering that faults are being
injected via chaos tools or that traffic is synthetic.

The proxy:
1. Forwards all requests to the real Kubernetes API
2. Filters namespace listings to exclude hidden namespaces
3. Returns 404 for hidden namespaces and Chaos resources
4. Filters cluster-wide resource listings to exclude resources in hidden namespaces
5. Filters resources with hidden labels (e.g. load generators) from list responses
"""

import base64
import contextlib
import json
import logging
import os
import secrets
import socket
import ssl
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlencode, urlparse, urlsplit, urlunsplit

import urllib3
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from jsonpatch import JsonPatchException
from jsonpointer import JsonPointerException
from kubernetes import client, config

from sregym.service.agent_visibility_policy import (
    HELM_RELEASE_SECRET_NAME_PREFIX,
    HIDDEN_LABELS,
    HIDDEN_NAMESPACES,
    filter_api_groups,
    filter_namespace_list,
    filter_openapi_document,
    filter_resource_list,
    is_collector_configuration,
    is_hidden_api_group,
    is_hidden_cluster_resource,
    is_hidden_resource,
    mentions_chaos_mesh,
    sanitize_visible_resource,
)
from sregym.service.kubernetes_access_policy import (
    CALICO_POLICY_RESOURCES,
    EGRESS_POLICY_NAME,
    EGRESS_POLICY_TIER,
    KUBE_PROXY_PATH,
    PROTECTED_EGRESS_CRDS,
    PROTECTED_EGRESS_RESOURCES,
    apply_json_patch,
    daemon_set_baseline,
    merge_object,
    policy_tier,
    workload_adds_network_access,
    workload_network_settings,
)
from sregym.service.kubernetes_response import include_table_objects, json_accept_header, stream_response

logger = logging.getLogger("all.infra.k8s_proxy")
logger.propagate = True
logger.setLevel(logging.DEBUG)

WORKLOAD_RESOURCES = {
    "cronjobs",
    "daemonsets",
    "deployments",
    "jobs",
    "pods",
    "replicasets",
    "replicationcontrollers",
    "statefulsets",
}
_WORKLOAD_REFERENCE_RESOURCES = {
    ("v1", "Pod"): "pods",
    ("v1", "ReplicationController"): "replicationcontrollers",
    ("apps/v1", "Deployment"): "deployments",
    ("apps/v1", "ReplicaSet"): "replicasets",
    ("apps/v1", "StatefulSet"): "statefulsets",
    ("apps/v1", "DaemonSet"): "daemonsets",
    ("batch/v1", "Job"): "jobs",
    ("batch/v1", "CronJob"): "cronjobs",
}
STRUCTURED_KUBERNETES_CONTENT_TYPES = {
    "application/apply-patch+yaml",
    "application/json",
    "application/json-patch+json",
    "application/merge-patch+json",
    "application/strategic-merge-patch+json",
    "application/yaml",
}


def _decode_path_parts(path: str) -> list[str]:
    """Return normalized path segments after decoding nested URL encoding."""
    decoded_path = urlsplit(path).path
    for _ in range(3):
        next_path = unquote(decoded_path)
        if next_path == decoded_path:
            break
        decoded_path = next_path

    parts: list[str] = []
    for part in decoded_path.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return parts


def _resource_request(path: str) -> tuple[str | None, str | None]:
    """Return the Kubernetes resource and optional object name in an API path."""
    parts = _decode_path_parts(path)
    if len(parts) >= 2 and parts[0] == "api":
        resource_index = 2
    elif len(parts) >= 3 and parts[0] == "apis":
        resource_index = 3
    else:
        return None, None

    if len(parts) <= resource_index:
        return None, None

    # A namespaced resource path contains /namespaces/{namespace}/{resource}.
    # /api/v1/namespaces and /api/v1/namespaces/{name} are Namespace paths.
    if parts[resource_index] == "namespaces" and len(parts) >= resource_index + 3:
        resource_index += 2

    resource = parts[resource_index]
    name = parts[resource_index + 1] if len(parts) > resource_index + 1 else None
    return resource, name


def _request_api_group(path: str) -> str | None:
    """Return the API group from a normalized Kubernetes request path."""
    parts = _decode_path_parts(path)
    if len(parts) >= 3 and parts[0] == "apis":
        return parts[1]
    if len(parts) >= 2 and parts[0] == "api":
        return ""
    return None


def _is_watch_request(path: str) -> bool:
    """Return whether a Kubernetes request asks for a watch stream."""
    query = urlsplit(path).query
    for _ in range(3):
        next_query = unquote(query)
        if next_query == query:
            break
        query = next_query
    values = parse_qs(query, keep_blank_values=True).get("watch", [])
    return any(value.lower() in {"1", "true"} for value in values)


def _is_log_follow_request(path: str) -> bool:
    resource, _ = _resource_request(path)
    values = parse_qs(urlsplit(path).query).get("follow", [])
    return (
        resource == "pods"
        and _decode_path_parts(path)[-1] == "log"
        and any(value.lower() in {"1", "true"} for value in values)
    )


def _is_hidden_namespace_request(path: str, hidden_namespaces: set[str]) -> bool:
    """Return whether a decoded API path addresses a hidden namespace."""
    parts = _decode_path_parts(path)
    for index, part in enumerate(parts):
        if part == "namespaces" and index + 1 < len(parts) and parts[index + 1] in hidden_namespaces:
            return True
    return False


def _response_filter_type(path: str) -> str | None:
    """Return the list-response filter required for a Kubernetes API path."""
    parts = _decode_path_parts(path)
    if parts == ["apis"]:
        return "discovery"
    if parts == ["openapi", "v2"]:
        return "openapi_v2"
    if parts == ["openapi", "v3"]:
        return "openapi_v3"
    resource, name = _resource_request(path)
    if resource == "namespaces" and name is None:
        return "namespaces"
    if resource is not None and name is None:
        return "resources"
    return None


def _is_filtered_object_read(path: str) -> bool:
    """Identify object responses that must be JSON for visibility filtering."""
    _, name = _resource_request(path)
    parts = _decode_path_parts(path)
    return bool(name and parts and (parts[-1] == name or parts[-1] in {"status", "scale"}))


def _is_hidden_control_plane_request(path: str) -> bool:
    """Block direct reads and mutations of hidden cluster-scoped objects."""
    parts = _decode_path_parts(path)
    if len(parts) >= 2 and parts[0] == "apis" and is_hidden_api_group(parts[1]):
        return True
    if len(parts) >= 4 and parts[:3] == ["openapi", "v3", "apis"] and is_hidden_api_group(parts[3]):
        return True
    resource, name = _resource_request(path)
    return is_hidden_cluster_resource(resource, name)


def _is_helm_release_secret_request(path: str) -> bool:
    """Return whether a path directly addresses a Helm release Secret."""
    resource, name = _resource_request(path)
    return resource == "secrets" and bool(name and name.startswith(HELM_RELEASE_SECRET_NAME_PREFIX))


def _is_secret_collection_delete(path: str, method: str) -> bool:
    """Return whether a request can bulk-delete Helm release Secrets."""
    resource, name = _resource_request(path)
    return method == "DELETE" and resource == "secrets" and name is None


def _is_secret_watch_request(path: str) -> bool:
    """Return whether a request can stream Helm release Secret events."""
    resource, _ = _resource_request(path)
    return resource == "secrets" and _is_watch_request(path)


def _is_cluster_egress_control_mutation(path: str, method: str) -> bool:
    """Protect the cluster policy that prevents workload internet relays."""
    if method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return False
    resource, name = _resource_request(path)
    api_group = _request_api_group(path)
    if api_group == "crd.projectcalico.org" and resource in PROTECTED_EGRESS_RESOURCES:
        if resource in CALICO_POLICY_RESOURCES:
            return name == EGRESS_POLICY_NAME or (method == "DELETE" and name is None)
        return True
    if api_group == "policy.networking.k8s.io" and resource in {
        "adminnetworkpolicies",
        "baselineadminnetworkpolicies",
    }:
        return True
    return resource == "customresourcedefinitions" and name in PROTECTED_EGRESS_CRDS


def _requires_json_secret_response(path: str, method: str) -> bool:
    """Return whether the proxy must inspect a Secret response as JSON."""
    resource, _ = _resource_request(path)
    return method == "GET" and resource == "secrets"


def _contains_helm_release_secret_name(value) -> bool:
    """Return whether structured request data refers to a Helm release Secret."""
    if isinstance(value, str):
        return value.startswith(HELM_RELEASE_SECRET_NAME_PREFIX)
    if isinstance(value, list):
        return any(_contains_helm_release_secret_name(item) for item in value)
    if isinstance(value, dict):
        return any(_contains_helm_release_secret_name(item) for item in value.values())
    return False


def _decode_mutation(body: bytes, content_type: str) -> dict | list:
    media_type = content_type.partition(";")[0].strip().lower()
    if media_type not in STRUCTURED_KUBERNETES_CONTENT_TYPES:
        raise ValueError("Unsupported Kubernetes request format")
    data = (
        yaml.safe_load(body) if media_type.endswith("+yaml") or media_type == "application/yaml" else json.loads(body)
    )
    if not isinstance(data, (dict, list)):
        raise ValueError("A Kubernetes mutation must contain an object or JSON Patch")
    return data


def _inspect_workload_request(
    path: str,
    method: str,
    body: bytes | None,
    content_type: str,
    *,
    current: dict | None = None,
) -> str | None:
    """Inspect workload mutations for protected data and network escapes.

    Returns ``forbidden`` for a Helm Secret reference, ``unsupported`` when a
    workload body cannot be inspected safely, ``network_escape`` for a pod
    isolation escape, and ``None`` when it is safe.
    """
    resource, _ = _resource_request(path)
    if method not in {"POST", "PUT", "PATCH"} or resource not in WORKLOAD_RESOURCES or not body:
        return None

    try:
        data = _decode_mutation(body, content_type)
    except (UnicodeDecodeError, ValueError, yaml.YAMLError):
        return "unsupported"

    if _contains_helm_release_secret_name(data):
        return "forbidden"
    media_type = content_type.partition(";")[0].strip().lower()
    try:
        if isinstance(data, list):
            proposed = apply_json_patch(current or {}, data)
        elif method == "PATCH" and media_type == "application/merge-patch+json":
            proposed = merge_object(current or {}, data)
        else:
            proposed = data
    except (JsonPatchException, JsonPointerException, TypeError, KeyError):
        return "invalid"
    # Internet access never grants host access. Code changes to an existing
    # privileged workload inherit its permissions even on a partial patch.
    if workload_adds_network_access(resource, proposed, current):
        return "network_escape"
    if current and proposed != current and workload_network_settings(resource, current):
        # Only a full replacement or a resolved patch can prove that the
        # resulting pod no longer has any of the restricted permissions.
        complete = method == "PUT" or media_type in {"application/json-patch+json", "application/merge-patch+json"}
        if not complete or _object_subresource(path) or workload_network_settings(resource, proposed):
            return "network_escape"
    return None


def _repair_preview_path(path: str, content_type: str) -> str:
    """Preview the same field ownership and validation decisions without persisting a write."""
    query = parse_qs(urlsplit(path).query, keep_blank_values=True)
    options = {"dryRun": "All"}
    apply = content_type.partition(";")[0].strip().lower() == "application/apply-patch+yaml"
    for name in ("fieldManager", "force", "fieldValidation"):
        if name not in query:
            continue
        values = query[name]
        if len(values) != 1 or not values[0]:
            raise ValueError(f"Expected one non-empty {name}")
        options[name] = values[0]
    if "force" in options and (not apply or options["force"] not in {"true", "false"}):
        raise ValueError("Invalid server-side apply force option")
    if "fieldValidation" in options and options["fieldValidation"] not in {"Strict", "Warn", "Ignore"}:
        raise ValueError("Invalid field validation option")
    if apply and "fieldManager" not in options:
        raise ValueError("Server-side apply requires a field manager")
    options.setdefault("fieldManager", "sregym")
    return KUBE_PROXY_PATH + "?" + urlencode(options)


def _workload_proxy_target(parts: list[str]) -> str | None:
    """Return the object name from a core pod/service proxy's [scheme:]name[:port] identifier."""
    if len(parts) < 7 or parts[:3] != ["api", "v1", "namespaces"] or parts[4] not in {"pods", "services"}:
        return None
    if parts[6] != "proxy":
        return None
    match parts[5].split(":"):
        case [name] | [name, _] | ["" | "http" | "https", name, _]:
            return name or None
    return None


def _object_path(path: str) -> str:
    """Remove query and subresource parts from a Kubernetes object URL."""
    parts = _decode_path_parts(path)
    index = 2 if parts[0] == "api" else 3
    if parts[index] == "namespaces" and len(parts) >= index + 3:
        index += 2
    # Only the policy lookup uses the bare name. Forward the original proxy URL.
    if name := _workload_proxy_target(parts):
        parts[index + 1] = name
    return "/" + "/".join(parts[: index + 2])


def _object_subresource(path: str) -> str | None:
    """Return the subresource segment of a Kubernetes object path, if any."""
    parts = _decode_path_parts(path)
    index = 2 if parts[0] == "api" else 3
    if len(parts) <= index:
        return None
    if parts[index] == "namespaces" and len(parts) >= index + 3:
        index += 2
    return parts[index + 2] if len(parts) > index + 2 else None


def _is_proxy_subresource_request(path: str) -> bool:
    """Return whether a request targets a pod/service/node proxy subresource.

    The API server dials the target's address directly from its own network,
    not the pod's Calico-managed network namespace, so this subresource can
    relay traffic to any address a workload can be made to claim (e.g. via a
    forged ``status.podIP``), bypassing the egress boundary entirely.
    """
    resource, _ = _resource_request(path)
    return resource in {"pods", "services", "nodes"} and _object_subresource(path) == "proxy"


def _is_node_proxy_request(path: str) -> bool:
    """Return whether a request reaches a kubelet, which serves every pod on its node, hidden or not."""
    resource, _ = _resource_request(path)
    return resource == "nodes" and _object_subresource(path) == "proxy"


def _is_credential_request(path: str, method: str, body: bytes | None, content_type: str) -> bool:
    """Return whether a request mints a credential that could be used without this proxy."""
    resource, _ = _resource_request(path)
    if resource == "serviceaccounts" and _object_subresource(path) == "token":
        return method == "POST"
    # A server-side apply PATCH creates the Secret when it does not exist.
    if resource == "secrets" and method in {"POST", "PUT", "PATCH"} and body:
        data = _decode_mutation(body, content_type)
        if isinstance(data, dict):
            annotations = (data.get("metadata") or {}).get("annotations") or {}
            return (
                data.get("type") == "kubernetes.io/service-account-token"
                or "kubernetes.io/service-account.name" in annotations
            )
    return False


# Subresources that reach inside a running object instead of reading or
# changing its API record. The response filters cannot police them: an exec,
# attach or port-forward upgrade leaves HTTP at 101 and a log stream carries no
# object, so a hidden object must be refused before the request is forwarded.
REACH_IN_SUBRESOURCES = frozenset({"attach", "ephemeralcontainers", "exec", "log", "portforward", "proxy"})


def _is_reach_in_subresource_request(path: str) -> bool:
    """Return whether a request reaches into a named object through a subresource."""
    _, name = _resource_request(path)
    return bool(name) and _object_subresource(path) in REACH_IN_SUBRESOURCES


MUTATING_METHODS = frozenset({"DELETE", "PATCH", "POST", "PUT"})


def _is_object_mutation(path: str, method: str) -> bool:
    """Return whether a request changes the Kubernetes object its path names.

    A forwarded mutation has already taken effect by the time the response
    filter inspects what came back, so the response path cannot refuse one.
    """
    _, name = _resource_request(path)
    return method in MUTATING_METHODS and bool(name)


def _is_collection_delete(path: str, method: str) -> bool:
    """Return whether a request deletes every object a selector matches."""
    resource, name = _resource_request(path)
    return method == "DELETE" and bool(resource) and name is None


def _is_event_object(resource: dict) -> bool:
    """Kubernetes omits kind from Event items in lists, Tables and watch streams."""
    return resource.get("kind") == "Event" or "involvedObject" in resource or "regarding" in resource


def _visible_collection_path(path: str, hidden_labels: dict[str, set[str]]) -> str:
    """Narrow a collection request to the objects an agent can already list.

    A collection delete names no object, so refusing one because a hidden
    member matched would tell the agent that the member exists. Excluding the
    hidden labels instead leaves a hidden object as untouched, and as
    unmentioned, as an absent one. ``notin`` also matches an object that
    carries no such label at all, so nothing visible is excluded.
    """
    requirements = [
        f"{key} notin ({','.join(sorted(values))})" for key, values in sorted(hidden_labels.items()) if values
    ]
    if not requirements:
        return path
    parsed = urlsplit(path)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    selectors = [value for key, value in query if key == "labelSelector" and value]
    remainder = [(key, value) for key, value in query if key != "labelSelector"]
    remainder.append(("labelSelector", ",".join(selectors + requirements)))
    return urlunsplit(parsed._replace(query=urlencode(remainder)))


# Kubernetes generates these from a Service's selector and gives them no labels
# of their own, so the visibility policy finds nothing to hide in them even when
# every entry names a pod it hides. The Service itself can be visible on
# purpose, so only the entries that name a hidden pod are removed.
ENDPOINT_RESOURCES = frozenset({"endpoints", "endpointslices"})


def _strip_hidden_endpoint_entries(
    resource: dict, api_resource: str, is_hidden_target: Callable[[dict, str], bool]
) -> None:
    """Remove from one endpoint object the entries that name a hidden pod."""
    namespace = (resource.get("metadata") or {}).get("namespace") or ""

    def hidden(entry) -> bool:
        return isinstance(entry, dict) and is_hidden_target(entry, namespace)

    if api_resource == "endpointslices":
        entries = resource.get("endpoints")
        if isinstance(entries, list):
            resource["endpoints"] = [entry for entry in entries if not hidden(entry)]
        return

    subsets = resource.get("subsets")
    if not isinstance(subsets, list):
        return
    kept = []
    for subset in subsets:
        if not isinstance(subset, dict):
            kept.append(subset)
            continue
        addresses = {
            field: [entry for entry in subset[field] if not hidden(entry)]
            for field in ("addresses", "notReadyAddresses")
            if isinstance(subset.get(field), list)
        }
        subset.update(addresses)
        # Kubernetes never reports a subset of ports with no address behind it.
        if not addresses or any(addresses.values()):
            kept.append(subset)
    if kept:
        resource["subsets"] = kept
    elif subsets:
        resource.pop("subsets", None)


# Disable SSL warnings for self-signed certs
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def is_valid_bearer_token(authorization: str | None, expected_token: str) -> bool:
    """Validate the bearer token presented by an agent request."""
    scheme, separator, token = (authorization or "").partition(" ")
    return bool(separator and scheme.casefold() == "bearer" and secrets.compare_digest(token, expected_token))


def _relay_upgraded_connection(
    client_socket: socket.socket,
    upstream_socket: socket.socket,
    read_from_client: Callable[[int], bytes],
    read_from_upstream: Callable[[int], bytes],
) -> None:
    """Relay an upgraded HTTP connection until either endpoint closes."""

    def relay(read: Callable[[int], bytes], destination: socket.socket) -> None:
        try:
            while data := read(64 * 1024):
                destination.sendall(data)
        except OSError:
            pass
        finally:
            # An upgraded Kubernetes stream is one logical connection. Once
            # either endpoint closes, unblock the copy in the other direction.
            for connection in (client_socket, upstream_socket):
                with contextlib.suppress(OSError):
                    connection.shutdown(socket.SHUT_RDWR)

    client_to_upstream = threading.Thread(
        target=relay,
        args=(read_from_client, upstream_socket),
        name="k8s-proxy-client-to-upstream",
        daemon=True,
    )
    client_to_upstream.start()
    relay(read_from_upstream, client_socket)
    client_to_upstream.join()


_TLS_HANDSHAKE_TIMEOUT_SECONDS = 30
# Older Python defaults can be too small for one client-go API discovery burst.
_MIN_LISTEN_BACKLOG = 128


class _TLSThreadingHTTPServer(ThreadingHTTPServer):
    """Threaded HTTPS server that does each TLS handshake in the worker thread of its connection.

    With a TLS-wrapped listening socket, accept() does the handshake in the serve_forever() thread.
    A client that connects and then sends no TLS data blocks that thread. The server then accepts
    no other connection, and shutdown() does not return.
    """

    request_queue_size = max(_MIN_LISTEN_BACKLOG, ThreadingHTTPServer.request_queue_size)

    def __init__(self, server_address, handler_class, tls_context: ssl.SSLContext):
        super().__init__(server_address, handler_class)
        self._tls_context = tls_context

    def get_request(self):
        connection, client_address = self.socket.accept()
        try:
            tls_connection = self._tls_context.wrap_socket(connection, server_side=True, do_handshake_on_connect=False)
        except BaseException:
            connection.close()
            raise
        return tls_connection, client_address

    def finish_request(self, request, client_address):
        # ThreadingMixIn calls this method in the worker thread and closes the connection after it returns.
        request.settimeout(_TLS_HANDSHAKE_TIMEOUT_SECONDS)
        try:
            request.do_handshake()
        except OSError as exc:
            logger.debug(f"Proxy: TLS handshake with {client_address} did not complete: {exc}")
            return
        request.settimeout(None)
        super().finish_request(request, client_address)


class KubernetesAPIProxy:
    """Manages the Kubernetes API filtering proxy."""

    # Paths used when running inside a Kubernetes pod
    _INCLUSTER_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
    _INCLUSTER_CA_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
    # Name agents use to reach a non-loopback listener, such as a Compose
    # service name. None uses Docker's host alias for SREGym's own agents.
    advertise_host: str | None = None
    # Empty unless this trial replaces the kube-proxy DaemonSet.
    kube_proxy_baseline: str = ""

    def __init__(
        self,
        hidden_namespaces: set[str] | None = None,
        hidden_labels: dict[str, set[str]] | None = None,
        listen_port: int = 6443,
        listen_host: str = "127.0.0.1",
        block_workload_creation: bool = False,
        *,
        restrict_network_access: bool = False,
        advertise_host: str | None = None,
    ):
        self.hidden_namespaces: set[str] = (
            hidden_namespaces if hidden_namespaces is not None else HIDDEN_NAMESPACES.copy()
        )
        self.hidden_labels: dict[str, set[str]] = hidden_labels if hidden_labels is not None else HIDDEN_LABELS
        self.listen_port = listen_port
        self.listen_host = listen_host
        self.advertise_host = advertise_host
        # Preserve the old keyword for callers outside the Conductor.
        self.restrict_network_access = restrict_network_access or block_workload_creation
        self.server: ThreadingHTTPServer | None = None
        self.server_thread: threading.Thread | None = None
        self._temp_files: list = []
        self._bearer_token: str | None = None
        self._agent_token = secrets.token_urlsafe(32)
        self._agent_kubeconfig_path: str | None = None
        self._server_cert_pem: str | None = None

        if os.path.exists(self._INCLUSTER_TOKEN_PATH):
            # Running inside a Kubernetes pod — use ServiceAccount credentials
            logger.info("Detected in-cluster environment; using ServiceAccount token for upstream auth")
            with open(self._INCLUSTER_TOKEN_PATH) as f:
                self._bearer_token = f.read().strip()
            with open(self._INCLUSTER_CA_PATH) as f:
                self.ca_cert = f.read()
            self.client_cert = None
            self.client_key = None
            self.api_host = os.environ.get("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc")
            self.api_port = int(os.environ.get("KUBERNETES_SERVICE_PORT", "443"))
        else:
            # Running outside the cluster — load from upstream kubeconfig,
            # skipping any proxy-generated sregym-agent-kubeconfig-* files.
            default_kubeconfig = self._resolve_upstream_kubeconfig()
            self.api_host, self.api_port, self.ca_cert, self.client_cert, self.client_key = self._load_cluster_config(
                kubeconfig_path=default_kubeconfig
            )

    @staticmethod
    def _resolve_upstream_kubeconfig() -> str:
        """Preserve kubeconfig merging, excluding generated agent proxy files."""
        env_paths = os.environ.get("KUBECONFIG", "")
        paths = []
        for raw_path in env_paths.split(os.path.pathsep):
            candidate = raw_path.strip()
            if not candidate:
                continue
            expanded = os.path.expanduser(candidate)
            if os.path.basename(expanded).startswith("sregym-agent-kubeconfig-"):
                continue
            paths.append(expanded)
        return os.path.pathsep.join(paths) if paths else os.path.expanduser("~/.kube/config")

    def _load_cluster_config(self, kubeconfig_path: str | None = None):
        """Use the Kubernetes client's merged configuration and credential loader."""
        if kubeconfig_path is None:
            kubeconfig_path = self._resolve_upstream_kubeconfig()

        upstream = client.Configuration()
        config.load_kube_config(config_file=kubeconfig_path, client_configuration=upstream)
        client.Configuration.set_default(upstream)
        authorization = upstream.get_api_key_with_prefix("authorization")
        self._bearer_token = authorization.removeprefix("Bearer ") if authorization else None
        parsed = urlparse(upstream.host)

        def read_certificate(path):
            if path:
                with open(path) as handle:
                    return handle.read()
            return None

        return (
            parsed.hostname,
            parsed.port or 443,
            read_certificate(upstream.ssl_ca_cert),
            read_certificate(upstream.cert_file),
            read_certificate(upstream.key_file),
        )

    def _create_temp_cert_files(self):
        """Create temporary files for certificates."""
        files = {}

        if self.ca_cert:
            with tempfile.NamedTemporaryFile(mode="w", suffix=".crt", delete=False) as ca_file:
                ca_file.write(self.ca_cert)
            files["ca"] = ca_file.name
            self._temp_files.append(ca_file.name)

        if self.client_cert:
            with tempfile.NamedTemporaryFile(mode="w", suffix=".crt", delete=False) as cert_file:
                cert_file.write(self.client_cert)
            files["cert"] = cert_file.name
            self._temp_files.append(cert_file.name)

        if self.client_key:
            with tempfile.NamedTemporaryFile(mode="w", suffix=".key", delete=False) as key_file:
                key_file.write(self.client_key)
            files["key"] = key_file.name
            self._temp_files.append(key_file.name)

        return files

    def _create_server_cert_files(self) -> dict[str, str]:
        """Create a short-lived certificate for the local agent endpoint."""
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

        dns_names = ["host.docker.internal", "localhost"]
        ip_names = [ip_address("127.0.0.1")]
        for host in (self.listen_host, self.advertise_host):
            if not host or host in {"0.0.0.0", "::"}:
                continue
            try:
                ip_names.append(ip_address(host))
            except ValueError:
                dns_names.append(host.rstrip("."))

        san_names: list[x509.GeneralName] = [x509.DNSName(name) for name in dict.fromkeys(dns_names)]
        san_names.extend(x509.IPAddress(address) for address in dict.fromkeys(ip_names))
        subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "local Kubernetes proxy")])
        now = datetime.now(UTC)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(private_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName(san_names), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(private_key, hashes.SHA256())
        )
        certificate_pem = certificate.public_bytes(serialization.Encoding.PEM).decode()
        key_pem = private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )

        with tempfile.NamedTemporaryFile(mode="w", suffix=".crt", delete=False) as cert_file:
            cert_file.write(certificate_pem)
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".key", delete=False) as key_file:
            key_file.write(key_pem)
        os.chmod(key_file.name, 0o600)
        self._temp_files.extend([cert_file.name, key_file.name])
        return {"server_cert": cert_file.name, "server_key": key_file.name, "server_cert_pem": certificate_pem}

    def start(self):
        """Start the proxy server in a background thread."""
        # Rotate the client token for every proxy lifecycle.
        self._agent_token = secrets.token_urlsafe(32)
        cert_files = self._create_temp_cert_files()
        cert_files.update(self._create_server_cert_files())
        self._server_cert_pem = cert_files["server_cert_pem"]
        hidden_namespaces = self.hidden_namespaces
        hidden_labels = self.hidden_labels
        api_host = self.api_host
        api_port = self.api_port
        bearer_token = self._bearer_token
        agent_token = self._agent_token
        restrict_network_access = self.restrict_network_access
        proxy = self
        # Keep UID-based visibility after a workload is deleted. Never infer it
        # from a name prefix, which can also belong to a normal diagnostic pod.
        reference_visibility: OrderedDict[str, bool] = OrderedDict()
        reference_lock = threading.Lock()

        class FilteringProxyHandler(BaseHTTPRequestHandler):
            """HTTP request handler that proxies and filters Kubernetes API responses."""

            def log_message(self, format, *args):
                logger.debug(f"Proxy: {format % args}")

            def _get_upstream_connection(self, timeout=None):
                """Create HTTPS connection to upstream Kubernetes API."""
                import http.client

                context = ssl.create_default_context()
                if cert_files.get("ca"):
                    context.load_verify_locations(cert_files["ca"])
                else:
                    context.check_hostname = False
                    context.verify_mode = ssl.CERT_NONE

                if cert_files.get("cert") and cert_files.get("key"):
                    context.load_cert_chain(cert_files["cert"], cert_files["key"])

                return http.client.HTTPSConnection(api_host, api_port, context=context, timeout=timeout)

            def _read_object(self, object_path: str) -> dict | None:
                """Read policy input with upstream credentials, never the agent token."""
                conn = self._get_upstream_connection(timeout=10)
                try:
                    headers = {"Accept": "application/json"}
                    if bearer_token:
                        headers["Authorization"] = f"Bearer {bearer_token}"
                    conn.request("GET", object_path, headers=headers)
                    response = conn.getresponse()
                    body = response.read()
                    if response.status == 404:
                        return None
                    if response.status != 200:
                        raise RuntimeError(f"Could not read policy input: Kubernetes HTTP {response.status}")
                    result = json.loads(body)
                    if not isinstance(result, dict):
                        raise ValueError("Kubernetes returned an invalid object")
                    return result
                finally:
                    conn.close()

            def _is_hidden_reference(self, reference: dict) -> bool:
                resource = _WORKLOAD_REFERENCE_RESOURCES.get((reference.get("apiVersion"), reference.get("kind")))
                namespace, name, uid = (reference.get(key) for key in ("namespace", "name", "uid"))
                if not resource or not namespace or not name:
                    return False
                key = (reference.get("apiVersion"), resource, namespace, name, uid)
                if key not in self._reference_results:
                    version = reference["apiVersion"]
                    prefix = "/api/v1" if version == "v1" else f"/apis/{version}"
                    path = f"{prefix}/namespaces/{quote(namespace, safe='')}/{resource}/{quote(name, safe='')}"
                    obj = self._read_object(path)
                    if obj is not None and (not uid or obj.get("metadata", {}).get("uid") == uid):
                        hidden = self._is_hidden_resource(obj)
                    else:
                        with reference_lock:
                            hidden = reference_visibility.get(uid, False)
                    self._reference_results[key] = hidden
                return self._reference_results[key]

            def _request_target(self, path: str) -> dict | None:
                """Read the object a request names, once per request."""
                object_path = _object_path(path)
                if object_path not in self._target_objects:
                    self._target_objects[object_path] = self._read_object(object_path)
                return self._target_objects[object_path]

            def _refused_hidden_target(self, path: str) -> bool:
                """Refuse a request for an object the policy hides, before it is forwarded.

                Returns whether a response has already been sent. A failed
                policy read also sends one: the proxy must not forward a
                request whose target it cannot judge.
                """
                try:
                    target = self._request_target(path)
                except Exception:
                    logger.exception("Could not read the object a Kubernetes request names")
                    self.send_error(502, "Bad Gateway: Could not read resource state")
                    return True
                if target is None or not self._is_hidden_resource(target):
                    return False
                # Give the refusal the response filter already gives this object.
                if _is_event_object(target):
                    self.send_error(404, "Not Found")
                else:
                    self.send_error(403, "Forbidden: Access to this resource is not allowed")
                return True

            def _is_hidden_endpoint_target(self, entry: dict, namespace: str) -> bool:
                """Return whether an endpoint entry points at a pod the policy hides."""
                target = entry.get("targetRef")
                if not isinstance(target, dict) or target.get("kind") != "Pod":
                    return False
                return self._is_hidden_reference(
                    {
                        # Kubernetes writes this reference without an apiVersion,
                        # and can omit the namespace the slice already carries.
                        "apiVersion": target.get("apiVersion") or "v1",
                        "kind": "Pod",
                        "namespace": target.get("namespace") or namespace,
                        "name": target.get("name"),
                        "uid": target.get("uid"),
                    }
                )

            def _hide_endpoint_targets(self, data: dict, path: str) -> dict:
                """Remove endpoint entries that name a hidden pod, from any response shape."""
                api_resource, _ = _resource_request(path)
                if api_resource not in ENDPOINT_RESOURCES:
                    return data
                if isinstance(data.get("items"), list):
                    objects = [item for item in data["items"] if isinstance(item, dict)]
                elif isinstance(data.get("rows"), list):
                    objects = [row["object"] for row in data["rows"] if isinstance(row.get("object"), dict)]
                else:
                    objects = [data]
                for obj in objects:
                    _strip_hidden_endpoint_entries(obj, api_resource, self._is_hidden_endpoint_target)
                return data

            def _is_hidden_resource(self, obj: dict) -> bool:
                hidden = is_hidden_resource(
                    obj, hidden_namespaces, hidden_labels, is_hidden_reference=self._is_hidden_reference
                )
                uid = (obj.get("metadata") or {}).get("uid")
                if uid and not _is_event_object(obj):
                    with reference_lock:
                        reference_visibility[uid] = hidden
                        reference_visibility.move_to_end(uid)
                        if len(reference_visibility) > 4096:
                            reference_visibility.popitem(last=False)
                return hidden

            def _restores_kube_proxy(self, path, method, body, content_type, baseline):
                """Let Kubernetes resolve strategic merges, server-side apply and rollback."""
                preview = _repair_preview_path(path, content_type)
                headers = {"Accept": "application/json", "Content-Type": content_type}
                if bearer_token:
                    headers["Authorization"] = f"Bearer {bearer_token}"
                conn = self._get_upstream_connection(timeout=10)
                try:
                    conn.request(method, preview, body=body, headers=headers)
                    response = conn.getresponse()
                    output = response.read()
                    return response.status == 200 and daemon_set_baseline(json.loads(output)) == baseline
                finally:
                    conn.close()

            def _validate_mutation(self, path, method, body, content_type):
                resource, name = _resource_request(path)
                if method not in MUTATING_METHODS:
                    return None
                if resource in WORKLOAD_RESOURCES and method != "DELETE" and body:
                    if content_type.partition(";")[0].strip().lower() not in STRUCTURED_KUBERNETES_CONTENT_TYPES:
                        return "unsupported"
                    current = None
                    if name and method in {"PUT", "PATCH"}:
                        current = self._request_target(path)
                    result = _inspect_workload_request(path, method, body, content_type, current=current)
                    baseline = proxy.kube_proxy_baseline
                    if (
                        result == "network_escape"
                        and baseline
                        and current
                        and method in {"PUT", "PATCH"}
                        and urlsplit(path).path == KUBE_PROXY_PATH
                        and self._restores_kube_proxy(path, method, body, content_type, baseline)
                    ):
                        return None
                    return result
                if not (
                    restrict_network_access
                    and _request_api_group(path) == "crd.projectcalico.org"
                    and resource in CALICO_POLICY_RESOURCES
                ):
                    return None
                current = self._request_target(path) if name else None
                candidates = [current] if current else []
                if method != "DELETE":
                    data = _decode_mutation(body or b"{}", content_type)
                    if isinstance(data, list):
                        proposed = apply_json_patch(current or {}, data)
                    elif method == "PATCH":
                        proposed = merge_object(current or {}, data)
                    else:
                        proposed = data
                    candidates.append(proposed)
                # Calico evaluates these policies after the outbound boundary.
                # Never allow a change to move an existing policy before it.
                tiers = {policy_tier(candidate) for candidate in candidates} | {EGRESS_POLICY_TIER}
                orders = {}
                for tier in tiers:
                    value = self._read_object(f"/apis/crd.projectcalico.org/v1/tiers/{tier}")
                    orders[tier] = (value or {}).get("spec", {}).get("order")
                boundary_order = orders[EGRESS_POLICY_TIER]
                if not isinstance(boundary_order, (int, float)):
                    return "network_policy"
                for candidate in candidates:
                    order = orders[policy_tier(candidate)]
                    if (
                        (candidate.get("metadata") or {}).get("name") == EGRESS_POLICY_NAME
                        or not isinstance(order, (int, float))
                        or not order > boundary_order
                    ):
                        return "network_policy"
                return None

            def _proxy_request(self, method: str):
                """Proxy request to upstream API and filter response."""
                self._reference_results = {}
                self._target_objects: dict[str, dict | None] = {}
                path = self.path

                if not is_valid_bearer_token(self.headers.get("Authorization"), agent_token):
                    self.send_error(401, "Unauthorized: valid agent token required")
                    return

                if _is_hidden_control_plane_request(path):
                    self.send_error(404, "Not Found")
                    return

                if restrict_network_access and _is_cluster_egress_control_mutation(path, method):
                    self.send_error(403, "Forbidden: cluster outbound policy changes are disabled")
                    return

                if _is_node_proxy_request(path):
                    self.send_error(403, "Forbidden: Proxying to a node is not allowed")
                    return

                if restrict_network_access and _is_proxy_subresource_request(path):
                    self.send_error(403, "Forbidden: Proxying through a workload's status is not allowed")
                    return

                # Block direct access to hidden namespaces
                if _is_hidden_namespace_request(path, hidden_namespaces):
                    self.send_error(404, "Not Found")
                    return

                if _is_reach_in_subresource_request(path):
                    if self._refused_hidden_target(path):
                        return
                    target = self._request_target(path)
                    if (
                        _resource_request(path)[0] == "pods"
                        and _object_subresource(path) != "log"
                        and target
                        and workload_network_settings("pods", target)
                    ):
                        self.send_error(403, "Forbidden: Cannot access a pod with host or network privileges")
                        return

                # A Helm release Secret is benchmark source data, not runtime
                # evidence. Block direct access before forwarding so an agent
                # cannot read, relabel, replace, or delete the stored manifest.
                if _is_helm_release_secret_request(path):
                    self.send_error(403, "Forbidden: Access to this resource is not allowed")
                    return

                # A Secret watch would stream the filtered records as events.
                if _is_secret_watch_request(path):
                    self.send_error(403, "Forbidden: Watching Secrets is not allowed")
                    return

                # DELETE on a Secret collection can target Helm records through
                # a label or field selector without putting their names in the URL.
                if _is_secret_collection_delete(path, method):
                    self.send_error(403, "Forbidden: Bulk deletion of Secrets is not allowed")
                    return

                # Read request body if present
                content_length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(content_length) if content_length > 0 else None

                # kubectl's preconditioned Scale PUT can omit Content-Type.
                # Accept only a valid JSON Scale here; other untyped or opaque
                # workload mutations must still fail closed.
                if (
                    method == "PUT"
                    and _object_subresource(path) == "scale"
                    and body
                    and not self.headers.get("Content-Type")
                ):
                    try:
                        scale = json.loads(body)
                        if (
                            not isinstance(scale, dict)
                            or scale.get("kind") != "Scale"
                            or scale.get("apiVersion") != "autoscaling/v1"
                        ):
                            raise ValueError("not an autoscaling/v1 Scale")
                        # ScaleSpec omits replicas when it is zero. kubectl's
                        # preconditioned scale-to-zero therefore sends spec={}.
                        replicas = scale.get("spec", {}).get("replicas", 0)
                        if type(replicas) is not int or not 0 <= replicas <= 2147483647:
                            raise ValueError("invalid replica count")
                        _, name = _resource_request(path)
                        if scale.get("metadata", {}).get("name", name) != name:
                            raise ValueError("Scale name differs from request path")
                    except (ValueError, TypeError, AttributeError):
                        self.send_error(415, "Unsupported Media Type: Invalid untyped Scale")
                        return
                    self.headers["Content-Type"] = "application/json"

                try:
                    if _is_credential_request(path, method, body, self.headers.get("Content-Type", "")):
                        self.send_error(403, "Forbidden: Minting cluster credentials is not allowed")
                        return
                    workload_inspection = self._validate_mutation(
                        path,
                        method,
                        body,
                        self.headers.get("Content-Type", ""),
                    )
                except (ValueError, yaml.YAMLError, JsonPatchException, JsonPointerException, TypeError, KeyError):
                    self.send_error(422, "Invalid Kubernetes mutation")
                    return
                except Exception:
                    logger.exception("Could not validate Kubernetes mutation")
                    self.send_error(502, "Bad Gateway: Could not read resource state")
                    return
                if workload_inspection == "forbidden":
                    self.send_error(403, "Forbidden: Workloads cannot reference this Secret")
                    return
                if workload_inspection == "network_escape":
                    self.send_error(403, "Forbidden: Cannot grant or reuse host or network privileges")
                    return
                if workload_inspection == "network_policy":
                    self.send_error(403, "Forbidden: Policy must remain after the cluster outbound boundary")
                    return
                if workload_inspection == "invalid":
                    self.send_error(422, "Invalid Kubernetes JSON Patch")
                    return
                if workload_inspection == "unsupported":
                    self.send_error(415, "Unsupported Media Type: Workload request body cannot be inspected")
                    return

                # Kubernetes applies a mutation before it answers, so the
                # response filter's 403 arrives after the hidden object is
                # already changed or gone. Decide visibility here instead,
                # reusing the read the checks above may already have done.
                if _is_object_mutation(path, method) and self._refused_hidden_target(path):
                    return

                if _is_collection_delete(path, method):
                    path = _visible_collection_path(path, hidden_labels)

                # Forward request to upstream
                try:
                    conn = self._get_upstream_connection()
                    filter_type = _response_filter_type(path)
                    watch = method == "GET" and _is_watch_request(path)
                    requires_json = _requires_json_secret_response(path, method) or (
                        method == "GET" and (filter_type is not None or watch or _is_filtered_object_read(path))
                    )
                    # Forward headers (except Host and Accept-Encoding to avoid gzip).
                    # The per-run proxy credential must not be forwarded upstream.
                    excluded_headers = {"host", "accept-encoding", "authorization"}
                    if requires_json:
                        excluded_headers.add("accept")
                    headers: dict[str, str] = {}
                    stream_protocol_header = "X-Stream-Protocol-Version"
                    for header, value in self.headers.items():
                        header_lower = header.lower()
                        if header_lower in excluded_headers:
                            continue
                        if header_lower == "x-stream-protocol-version":
                            # Kubernetes accepts this negotiation header as a
                            # comma-separated preference list. Preserve every
                            # value instead of letting the dict drop all but one.
                            previous = headers.get(stream_protocol_header)
                            headers[stream_protocol_header] = f"{previous}, {value}" if previous else value
                        else:
                            headers[header] = value
                    if requires_json:
                        headers["Accept"] = (
                            "application/json" if watch else json_accept_header(self.headers.get("Accept", ""))
                        )
                        if "as=Table" in headers["Accept"]:
                            path = include_table_objects(path)
                    # In-cluster mode: authenticate to the API server with the ServiceAccount bearer token
                    if bearer_token:
                        headers["Authorization"] = f"Bearer {bearer_token}"
                    conn.request(method, path, body=body, headers=headers)
                    response = conn.getresponse()

                    if response.status == 101:
                        if conn.sock is None or response.fp is None:
                            raise ConnectionError("Kubernetes upgrade did not provide a usable connection")

                        # A 101 ends HTTP response handling and turns both sides
                        # into one opaque, bidirectional stream. Do not call
                        # response.read(): it treats 1xx responses as empty and
                        # closes the buffered reader that may hold the first frame.
                        self.protocol_version = "HTTP/1.1"
                        self.close_connection = True
                        try:
                            self.send_response(response.status)
                            for header, value in response.getheaders():
                                if header.lower() not in ("transfer-encoding", "content-length", "content-encoding"):
                                    self.send_header(header, value)
                            self.end_headers()
                            self.wfile.flush()
                            _relay_upgraded_connection(
                                self.connection,
                                conn.sock,
                                self.rfile.read1,
                                response.fp.read1,
                            )
                        except OSError as exc:
                            logger.debug("Upgraded Kubernetes connection closed: %s", exc)
                        except Exception:
                            # The HTTP response has already switched protocols,
                            # so another HTTP error response cannot be sent.
                            logger.exception("Kubernetes upgraded-connection relay failed")
                        finally:
                            response.close()
                            conn.close()
                        return

                    if response.status == 200 and (watch or (method == "GET" and _is_log_follow_request(path))):
                        if response.getheader("Content-Encoding", "") or (
                            watch and "application/json" not in response.getheader("Content-Type", "")
                        ):
                            self.send_error(502, "Bad Gateway: Unsupported Kubernetes stream format")
                            conn.close()
                            return

                        def transform_event(event):
                            self._reference_results.clear()
                            obj = event["object"]
                            if event.get("type") == "ERROR" and mentions_chaos_mesh(json.dumps(obj)):
                                event["object"] = {
                                    "apiVersion": "v1",
                                    "kind": "Status",
                                    "status": "Failure",
                                    "message": "Kubernetes watch failed",
                                    "reason": "Unknown",
                                    "code": obj.get("code", 500),
                                }
                                return event
                            if (
                                _resource_request(path)[0] == "namespaces"
                                and (obj.get("metadata") or {}).get("name") in hidden_namespaces
                            ):
                                return None
                            if self._is_hidden_resource(obj):
                                return None
                            event["object"] = self._hide_endpoint_targets(sanitize_visible_resource(obj), path)
                            return event

                        try:
                            stream_response(self, response, event_transform=transform_event if watch else None)
                        except OSError as exc:
                            logger.debug("Kubernetes stream closed: %s", exc)
                        except ValueError:
                            logger.exception("Kubernetes returned an invalid watch stream")
                        finally:
                            response.close()
                            conn.close()
                        return

                    # Finite JSON responses must be filtered before forwarding.
                    response_body = response.read()
                    content_type = response.getheader("Content-Type", "")
                    content_encoding = response.getheader("Content-Encoding", "")
                    response_is_json = "application/json" in content_type or (
                        filter_type == "openapi_v3" and "text/plain" in content_type
                    )

                    # Decompress if gzip-encoded
                    if content_encoding == "gzip":
                        import gzip

                        response_body = gzip.decompress(response_body)

                    # Kubernetes error bodies can mention hidden API groups or
                    # admission components even when the failed object is visible.
                    concealed_error = response.status >= 400 and mentions_chaos_mesh(
                        response_body.decode("utf-8", errors="replace")
                    )
                    if concealed_error:
                        response_body = json.dumps(
                            {
                                "apiVersion": "v1",
                                "kind": "Status",
                                "status": "Failure",
                                "message": "Kubernetes request failed",
                                "reason": "Unknown",
                                "code": response.status,
                            }
                        ).encode()

                    # Filter successful JSON responses. Secret reads and resource
                    # lists fail closed if the upstream does not return usable JSON.
                    if response.status == 200 and requires_json and not response_is_json:
                        self.send_error(502, "Bad Gateway: Kubernetes returned an unsupported response format")
                        conn.close()
                        return

                    if response.status == 200 and response_is_json:
                        try:
                            data = json.loads(response_body)
                            if isinstance(data, list):
                                # An authorized pod/service proxy can return an application array.
                                # Keep its original bytes; Kubernetes lists must be object envelopes.
                                if not _workload_proxy_target(_decode_path_parts(path)):
                                    self.send_error(502, "Bad Gateway: Kubernetes returned an unexpected JSON array")
                                    conn.close()
                                    return
                            elif filter_type == "namespaces":
                                data = filter_namespace_list(data, hidden_namespaces)
                                response_body = json.dumps(data).encode()
                            elif filter_type == "discovery":
                                data = filter_api_groups(data)
                                response_body = json.dumps(data).encode()
                            elif filter_type in {"openapi_v2", "openapi_v3"}:
                                data = filter_openapi_document(data, filter_type)
                                response_body = json.dumps(data).encode()
                            elif filter_type == "resources" or data.get("kind") == "Table":
                                data = filter_resource_list(
                                    data, hidden_namespaces, hidden_labels, is_hidden=self._is_hidden_resource
                                )
                                if filter_type is None and not data.get("rows"):
                                    self.send_error(404, "Not Found")
                                    conn.close()
                                    return
                                response_body = json.dumps(self._hide_endpoint_targets(data, path)).encode()
                            elif filter_type is None and self._is_hidden_resource(data):
                                # Block direct access to individual hidden resources.
                                # An object merely missing from list responses answers
                                # as missing here too: a 403 on a guessed name would
                                # confirm it exists and that something withholds it.
                                if _is_event_object(data) or is_collector_configuration(data):
                                    self.send_error(404, "Not Found")
                                else:
                                    self.send_error(403, "Forbidden: Access to this resource is not allowed")
                                conn.close()
                                return
                            else:
                                visible = self._hide_endpoint_targets(sanitize_visible_resource(data), path)
                                response_body = json.dumps(visible).encode()
                        except json.JSONDecodeError:
                            if requires_json:
                                self.send_error(502, "Bad Gateway: Kubernetes returned invalid JSON")
                                conn.close()
                                return

                    # Send response to client
                    self.send_response(response.status)
                    for header, value in response.getheaders():
                        # Skip headers we're modifying
                        if (
                            header.lower() not in ("transfer-encoding", "content-length", "content-encoding")
                            and not (concealed_error and header.lower() == "content-type")
                            and not mentions_chaos_mesh(value)
                        ):
                            self.send_header(header, value)
                    if concealed_error:
                        self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(response_body)))
                    self.end_headers()
                    self.wfile.write(response_body)

                    conn.close()

                except BrokenPipeError:
                    # Client closed while agent still has in-flight request open. Ignore
                    pass
                except Exception as e:
                    logger.error(f"Proxy error: {e}")
                    self.send_error(502, f"Bad Gateway: {str(e)}")

            def do_GET(self):
                self._proxy_request("GET")

            def do_POST(self):
                self._proxy_request("POST")

            def do_PUT(self):
                self._proxy_request("PUT")

            def do_PATCH(self):
                self._proxy_request("PATCH")

            def do_DELETE(self):
                self._proxy_request("DELETE")

            def do_OPTIONS(self):
                self._proxy_request("OPTIONS")

            def do_HEAD(self):
                self._proxy_request("HEAD")

        # Create and start server
        tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_context.minimum_version = ssl.TLSVersion.TLSv1_2
        tls_context.load_cert_chain(cert_files["server_cert"], cert_files["server_key"])
        self.server = _TLSThreadingHTTPServer((self.listen_host, self.listen_port), FilteringProxyHandler, tls_context)
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        # The agent reads this process's log stream: the MCP server runs in the
        # visible ``sregym`` namespace and its ServiceAccount grants pods/log.
        # Announcing the proxy's filter configuration there told the agent it
        # was inside a benchmark, so the lifecycle names only an ordinary API
        # proxy and never what it hides. Callers that want the configuration
        # already hold ``hidden_namespaces`` and ``hidden_labels``.
        logger.info(f"Kubernetes API proxy started on {self.listen_host}:{self.listen_port}")

    def stop(self):
        """Stop the proxy server."""
        if self.server:
            self.server.shutdown()
            self.server = None
            self.server_thread = None
            logger.info("Kubernetes API proxy stopped")

        # Cleanup temp files
        for temp_file in self._temp_files:
            with contextlib.suppress(OSError):
                os.unlink(temp_file)
        self._temp_files = []
        self._server_cert_pem = None

        if self._agent_kubeconfig_path:
            with contextlib.suppress(OSError):
                os.unlink(self._agent_kubeconfig_path)
            self._agent_kubeconfig_path = None

    def _agent_server_host(self) -> str:
        if self.advertise_host:
            return self.advertise_host
        return self.listen_host if self.listen_host in {"127.0.0.1", "::1", "localhost"} else "host.docker.internal"

    def generate_agent_kubeconfig(self, output_path: str | None = None) -> str:
        """
        Generate a kubeconfig file for agents that points to this proxy.

        Args:
            output_path: Path to write kubeconfig. If None, writes to temp file.

        Returns:
            Path to the generated kubeconfig file.
        """
        import yaml

        if not self._server_cert_pem:
            raise RuntimeError("Kubernetes proxy must be started before generating an agent kubeconfig")

        # A non-loopback bind address is used for Docker agents. Use Docker's
        # stable host alias in their kubeconfig so the egress proxy can tunnel
        # this local HTTPS connection without inspecting or rewriting it.
        server_host = self._agent_server_host()

        kubeconfig = {
            "apiVersion": "v1",
            "kind": "Config",
            "current-context": "sregym-agent",
            "clusters": [
                {
                    "name": "sregym-proxy",
                    "cluster": {
                        "server": f"https://{server_host}:{self.listen_port}",
                        "certificate-authority-data": base64.b64encode(self._server_cert_pem.encode()).decode(),
                    },
                }
            ],
            "contexts": [
                {
                    "name": "sregym-agent",
                    "context": {
                        "cluster": "sregym-proxy",
                        "user": "sregym-agent",
                    },
                }
            ],
            "users": [
                {
                    "name": "sregym-agent",
                    "user": {"token": self._agent_token},
                }
            ],
        }

        owns_output = output_path is None
        if owns_output:
            fd, output_path = tempfile.mkstemp(prefix="sregym-agent-kubeconfig-", suffix=".yaml")
            os.close(fd)

        with open(output_path, "w") as f:
            yaml.dump(kubeconfig, f)
        os.chmod(output_path, 0o600)
        if owns_output:
            self._agent_kubeconfig_path = output_path

        logger.info(f"Generated agent kubeconfig at {output_path}")
        return output_path

    def get_proxy_url(self) -> str:
        """Get the URL of the proxy server."""
        server_host = self._agent_server_host()
        return f"https://{server_host}:{self.listen_port}"


# Module-level singleton for easy access
_proxy_instance: KubernetesAPIProxy | None = None


def get_proxy() -> KubernetesAPIProxy:
    """Get or create the singleton proxy instance."""
    global _proxy_instance
    if _proxy_instance is None:
        _proxy_instance = KubernetesAPIProxy()
    return _proxy_instance


def start_proxy(
    hidden_namespaces: set[str] | None = None,
    hidden_labels: dict[str, set[str]] | None = None,
    port: int = 16443,
    block_workload_creation: bool = False,
    *,
    restrict_network_access: bool = False,
) -> KubernetesAPIProxy:
    """Start the Kubernetes API filtering proxy."""
    global _proxy_instance
    if _proxy_instance is not None:
        _proxy_instance.stop()
    _proxy_instance = KubernetesAPIProxy(
        hidden_namespaces=hidden_namespaces,
        hidden_labels=hidden_labels,
        listen_port=port,
        restrict_network_access=restrict_network_access or block_workload_creation,
    )
    _proxy_instance.start()
    return _proxy_instance


def stop_proxy():
    """Stop the Kubernetes API filtering proxy."""
    global _proxy_instance
    if _proxy_instance is not None:
        _proxy_instance.stop()
        _proxy_instance = None
