import base64
import copy
import http.client
import json
import logging
import socket
import ssl
import threading
import time
from datetime import timedelta
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from cryptography import x509
from kubernetes import config

from sregym.service.agent_visibility_policy import (
    HELM_RELEASE_SECRET_NAME_PREFIX,
    HELM_RELEASE_SECRET_TYPE,
    HIDDEN_LABELS,
    filter_namespace_list,
    filter_resource_list,
    is_helm_release_secret,
    sanitize_visible_resource,
)
from sregym.service.k8s_proxy import (
    KubernetesAPIProxy,
    _inspect_workload_request,
    _is_cluster_egress_control_mutation,
    _is_credential_request,
    _is_filtered_object_read,
    _is_helm_release_secret_request,
    _is_hidden_namespace_request,
    _is_node_proxy_request,
    _is_secret_collection_delete,
    _is_secret_watch_request,
    _repair_preview_path,
    _requires_json_secret_response,
    _response_filter_type,
)
from sregym.service.kubernetes_access_policy import KUBE_PROXY_PATH, daemon_set_baseline

HELM_SECRET_NAME = f"{HELM_RELEASE_SECRET_NAME_PREFIX}astronomy-shop.v1"
HELM_SECRET = {
    "apiVersion": "v1",
    "kind": "Secret",
    "metadata": {
        "name": HELM_SECRET_NAME,
        "namespace": "astronomy-shop",
        "labels": {"owner": "helm"},
    },
    "type": HELM_RELEASE_SECRET_TYPE,
    "data": {"release": "pre-fault-manifest"},
}
ORDINARY_SECRET = {
    "apiVersion": "v1",
    "kind": "Secret",
    "metadata": {"name": "checkout-credentials", "namespace": "astronomy-shop"},
    "type": "Opaque",
    "data": {"password": "runtime-secret"},
}


class FakeResponse:
    def __init__(
        self,
        body: bytes,
        content_type: str = "application/json",
        status: int = 200,
        headers: list[tuple[str, str]] | None = None,
        fp=None,
    ):
        self.status = status
        self._body = body
        self._headers = headers or [("Content-Type", content_type), ("Content-Length", str(len(body)))]
        self.fp = fp

    def read(self) -> bytes:
        return self._body

    def getheader(self, name: str, default: str = "") -> str:
        return dict(self._headers).get(name, default)

    def getheaders(self) -> list[tuple[str, str]]:
        return self._headers

    def close(self):
        if self.fp is not None:
            self.fp.close()


class FakeHTTPSConnection:
    requests: list[tuple[str, str, dict[str, str]]] = []
    #: Request bodies, in step with ``requests``: a mutation that is refused
    #: before it is forwarded must leave nothing here.
    bodies: list[bytes | None] = []
    response = FakeResponse(b"{}")
    responses: dict[str, FakeResponse] = {}
    sock: socket.socket | None = None

    def __init__(self, *args, **kwargs):
        self.sock = None

    def request(self, method: str, path: str, body=None, headers=None):
        self.path = path
        self.requests.append((method, path, headers or {}))
        self.bodies.append(body)

    def getresponse(self) -> FakeResponse:
        response = self.responses.get(self.path, self.response)
        # Only an upgraded response hands its socket to the caller, so a policy
        # read on another connection never closes the relayed one.
        if response.status == 101:
            self.sock = type(self).sock
        return response

    def close(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None


@pytest.fixture
def proxy(monkeypatch):
    FakeHTTPSConnection.requests = []
    FakeHTTPSConnection.bodies = []
    FakeHTTPSConnection.response = FakeResponse(b"{}")
    FakeHTTPSConnection.responses = {}
    FakeHTTPSConnection.sock = None
    monkeypatch.setattr(http.client, "HTTPSConnection", FakeHTTPSConnection)

    instance = object.__new__(KubernetesAPIProxy)
    instance.hidden_namespaces = {"chaos-mesh", "khaos"}
    instance.hidden_labels = {"app": {"load-generator"}}
    instance.listen_port = 0
    instance.listen_host = "127.0.0.1"
    instance.restrict_network_access = False
    instance.server = None
    instance.server_thread = None
    instance._temp_files = []
    instance._bearer_token = None
    instance._agent_token = ""
    instance._agent_kubeconfig_path = None
    instance._server_cert_pem = None
    instance.ca_cert = None
    instance.client_cert = None
    instance.client_key = None
    instance.api_host = "kubernetes.example"
    instance.api_port = 443
    instance.start()
    try:
        yield instance
    finally:
        instance.stop()


def request(
    proxy: KubernetesAPIProxy,
    path: str,
    method: str = "GET",
    headers: dict | None = None,
    body: bytes | None = None,
):
    port = proxy.server.server_address[1]
    request_headers = dict(headers or {})
    request_headers.setdefault("Authorization", f"Bearer {proxy._agent_token}")
    request_headers.setdefault("Host", "127.0.0.1")
    request_headers.setdefault("Connection", "close")
    if body is not None:
        request_headers.setdefault("Content-Length", str(len(body)))

    request_head = f"{method} {path} HTTP/1.1\r\n" + "".join(
        f"{name}: {value}\r\n" for name, value in request_headers.items()
    )
    context = ssl._create_unverified_context()
    with (
        socket.create_connection(("127.0.0.1", port)) as raw_socket,
        context.wrap_socket(raw_socket, server_hostname="localhost") as connection,
    ):
        connection.sendall(request_head.encode() + b"\r\n" + (body or b""))
        response = http.client.HTTPResponse(connection)
        response.begin()
        result = response.status, response.headers, response.read()
    return result


def test_proxy_certificate_outlives_long_benchmark_campaigns(proxy):
    certificate = x509.load_pem_x509_certificate(proxy._server_cert_pem.encode())

    assert certificate.not_valid_after_utc - certificate.not_valid_before_utc >= timedelta(days=30)


@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize("replicas", [None, 0, 2])
def test_preconditioned_scale_is_translated_and_inspected(proxy, filtered, replicas):
    proxy.restrict_network_access = filtered
    scale = {
        "apiVersion": "autoscaling/v1",
        "kind": "Scale",
        "metadata": {"name": "example", "namespace": "default", "resourceVersion": "123"},
        "spec": {} if replicas is None else {"replicas": replicas},
    }
    status, _, _ = request(
        proxy,
        "/apis/apps/v1/namespaces/default/deployments/example/scale",
        method="PUT",
        body=json.dumps(scale).encode(),
    )
    assert status == 200
    headers = FakeHTTPSConnection.requests[-1][2]
    body = FakeHTTPSConnection.bodies[-1]
    assert headers["Content-Type"] == "application/json"
    assert int(headers["Content-Length"]) == len(body)
    assert json.loads(body)["metadata"]["resourceVersion"] == "123"
    assert json.loads(body)["spec"] == scale["spec"]


@pytest.mark.parametrize(
    "body",
    [b"not-json", b"[]", b'{"kind":"Pod"}', b'{"apiVersion":"autoscaling/v1","kind":"Scale","spec":{"replicas":-1}}'],
)
def test_untyped_scale_must_be_valid_json_scale(proxy, body):
    status, _, _ = request(proxy, "/apis/apps/v1/namespaces/default/deployments/example/scale", method="PUT", body=body)
    assert status == 415
    assert not FakeHTTPSConnection.requests


def test_scale_translation_does_not_allow_opaque_deployment_mutations(proxy):
    proxy.restrict_network_access = True
    status, _, _ = request(
        proxy,
        "/apis/apps/v1/namespaces/default/deployments/example",
        method="PUT",
        headers={"Content-Type": "application/vnd.kubernetes.protobuf"},
        body=b"k8s\x00opaque-deployment",
    )
    assert status == 415
    assert not FakeHTTPSConnection.requests


@pytest.mark.parametrize(
    "field,kind,path",
    [
        ("items", "LimitRangeList", "/api/v1/namespaces/default/limitranges"),
        ("rows", "Table", "/api/v1/namespaces/default/limitranges"),
        ("items", "NamespaceList", "/api/v1/namespaces"),
        ("rows", "Table", "/api/v1/namespaces"),
    ],
)
@pytest.mark.parametrize("empty", [None, []])
def test_empty_kubernetes_collections_are_not_proxy_errors(proxy, field, kind, path, empty):
    FakeHTTPSConnection.response = FakeResponse(json.dumps({"apiVersion": "v1", "kind": kind, field: empty}).encode())
    status, _, body = request(proxy, path)
    assert status == 200
    assert json.loads(body)[field] == []


@pytest.mark.parametrize("invalid", [0, "", {}, [None]])
def test_malformed_collection_is_not_treated_as_an_empty_healthy_list(proxy, invalid):
    FakeHTTPSConnection.response = FakeResponse(json.dumps({"kind": "LimitRangeList", "items": invalid}).encode())
    status, _, _ = request(proxy, "/api/v1/namespaces/default/limitranges")
    assert status == 502


def test_helm_release_detection_does_not_depend_on_labels():
    secret = copy.deepcopy(HELM_SECRET)
    secret["metadata"]["labels"] = {}

    assert is_helm_release_secret(secret)
    assert not is_helm_release_secret(ORDINARY_SECRET)


def test_helm_release_type_is_hidden_even_with_an_unexpected_name():
    secret = copy.deepcopy(HELM_SECRET)
    secret["metadata"]["name"] = "unexpected-name"

    assert is_helm_release_secret(secret)


def test_resource_lists_hide_helm_records_but_keep_ordinary_secrets():
    result = filter_resource_list(
        {"items": [copy.deepcopy(HELM_SECRET), copy.deepcopy(ORDINARY_SECRET)]},
        hidden_namespaces=set(),
        hidden_labels={},
    )

    assert result["items"] == [ORDINARY_SECRET]


def test_resource_lists_still_hide_configured_labels_and_namespaces():
    ordinary_pod = {"metadata": {"name": "frontend", "namespace": "astronomy-shop"}}
    load_generator = {
        "metadata": {"name": "load-generator", "namespace": "astronomy-shop", "labels": {"app": "load-generator"}}
    }
    chaos_pod = {"metadata": {"name": "chaos", "namespace": "chaos-mesh"}}

    result = filter_resource_list(
        {"items": [ordinary_pod, load_generator, chaos_pod]},
        hidden_namespaces={"chaos-mesh"},
        hidden_labels={"app": {"load-generator"}},
    )

    assert result["items"] == [ordinary_pod]


def test_chaos_control_plane_and_events_are_hidden_but_normal_events_remain():
    chaos_crd = {"kind": "CustomResourceDefinition", "metadata": {"name": "podchaos.chaos-mesh.org"}}
    chaos_event = {
        "kind": "Event",
        "metadata": {"name": "chaos-event", "namespace": "astronomy-shop"},
        "reportingComponent": "chaos-controller-manager",
    }
    network_chaos_event = {
        "metadata": {
            "name": "network-chaos-event",
            "namespace": "astronomy-shop",
            "annotations": {"chaos-mesh.org/type": "updated"},
        },
        "source": {"component": "podnetworkchaos"},
        "involvedObject": {"apiVersion": "chaos-mesh.org/v1alpha1", "kind": "PodNetworkChaos"},
    }
    kubelet_event = {
        "kind": "Event",
        "metadata": {"name": "pod-restarted", "namespace": "astronomy-shop"},
        "source": {"component": "kubelet"},
        "message": "Container restarted",
    }

    result = filter_resource_list(
        {"items": [chaos_crd, chaos_event, network_chaos_event, kubelet_event]}, {"chaos-mesh"}, {}
    )

    assert result["items"] == [kubelet_event]


def test_visible_pod_keeps_real_image_while_chaos_bookkeeping_is_removed():
    pod = {
        "kind": "Pod",
        "metadata": {
            "name": "checkout",
            "namespace": "astronomy-shop",
            "annotations": {"chaos-mesh.org/injected": "true", "team": "checkout"},
            "managedFields": [{"manager": "chaos-controller-manager"}, {"manager": "kubectl"}],
        },
        "spec": {"containers": [{"name": "checkout", "image": "registry.k8s.io/pause:3.9"}]},
    }

    result = filter_resource_list({"items": [pod]}, {"chaos-mesh"}, {})["items"][0]

    assert result["metadata"]["annotations"] == {"team": "checkout"}
    assert result["metadata"]["managedFields"] == [{"manager": "kubectl"}]
    assert result["spec"]["containers"][0]["image"] == "registry.k8s.io/pause:3.9"


def test_direct_objects_require_json_but_streaming_subresources_do_not():
    assert _is_filtered_object_read("/api/v1/namespaces/app/pods/frontend")
    assert _is_filtered_object_read("/api/v1/namespaces/app/pods/frontend/status")
    assert not _is_filtered_object_read("/api/v1/namespaces/app/pods/frontend/log")
    assert not _is_filtered_object_read("/api/v1/namespaces/app/pods/frontend/exec")


def test_direct_pod_read_sanitizes_metadata_without_changing_image(proxy):
    FakeHTTPSConnection.response = FakeResponse(
        json.dumps(
            {
                "kind": "Pod",
                "metadata": {
                    "name": "checkout",
                    "namespace": "astronomy-shop",
                    "annotations": {"chaos-mesh.org/injected": "true", "team": "checkout"},
                },
                "spec": {"containers": [{"image": "registry.k8s.io/pause:3.9"}]},
            }
        ).encode()
    )

    status, _, body = request(proxy, "/api/v1/namespaces/astronomy-shop/pods/checkout")
    pod = json.loads(body)

    assert status == 200
    assert pod["metadata"]["annotations"] == {"team": "checkout"}
    assert pod["spec"]["containers"][0]["image"] == "registry.k8s.io/pause:3.9"


def test_table_responses_hide_helm_records():
    result = filter_resource_list(
        {"rows": [{"object": copy.deepcopy(HELM_SECRET)}, {"object": copy.deepcopy(ORDINARY_SECRET)}]},
        hidden_namespaces=set(),
        hidden_labels={},
    )

    assert result["rows"] == [{"object": ORDINARY_SECRET}]


def test_table_responses_hide_chaos_objects_and_preserve_ordinary_rows():
    table = {
        "rows": [
            {"cells": ["podchaos.chaos-mesh.org"], "object": {"metadata": {"name": "podchaos.chaos-mesh.org"}}},
            {"cells": ["checkout"], "object": {"metadata": {"name": "checkout", "namespace": "app"}}},
        ]
    }

    result = filter_resource_list(table, {"chaos-mesh"}, {})

    assert result["rows"] == [{"cells": ["checkout"], "object": {"metadata": {"name": "checkout", "namespace": "app"}}}]


def test_uninspectable_table_rows_fail_closed():
    result = filter_resource_list(
        {"rows": [{"cells": [HELM_SECRET_NAME], "object": None}]},
        hidden_namespaces=set(),
        hidden_labels={},
    )

    assert result["rows"] == []


@pytest.mark.parametrize("field", ["rows", "items"])
def test_null_list_field_is_treated_as_empty_in_resource_lists(field):
    # Kubernetes answers some empty lists, such as LimitRanges, with a Table whose rows are null.
    result = filter_resource_list({"kind": "Table", field: None}, set(), {})

    assert result[field] == []


@pytest.mark.parametrize("field", ["rows", "items"])
def test_null_list_field_is_treated_as_empty_in_namespace_lists(field):
    result = filter_namespace_list({"kind": "Table", field: None}, set())

    assert result[field] == []


@pytest.mark.parametrize(
    "path",
    [
        f"/api/v1/namespaces/astronomy-shop/secrets/{HELM_SECRET_NAME}",
        f"/api/v1/namespaces/astronomy-shop/secrets/{HELM_SECRET_NAME}/status",
        f"/api/v1/%6eamespaces/astronomy-shop/secrets/{HELM_SECRET_NAME}",
        f"/api/v1/%256eamespaces/astronomy-shop/secrets/{HELM_SECRET_NAME}",
        f"/api/v1/namespaces/astronomy-shop/%73ecrets/{HELM_SECRET_NAME}",
    ],
)
def test_direct_helm_release_paths_are_recognized_after_decoding(path):
    assert _is_helm_release_secret_request(path)


def test_namespaced_and_encoded_lists_are_filtered():
    assert _response_filter_type("/api/v1/namespaces/astronomy-shop/secrets") == "resources"
    assert _response_filter_type("/api/v1/%6eamespaces/astronomy-shop/secrets") == "resources"
    assert _response_filter_type("/apis/apps/v1/namespaces/default/deployments") == "resources"


def test_encoded_hidden_namespace_path_is_blocked():
    path = "/api/v1/%6eamespaces/chaos-mesh/pods"
    assert _is_hidden_namespace_request(path, {"chaos-mesh"})


def test_hidden_namespace_looks_absent_to_agent(proxy):
    status, _, body = request(proxy, "/api/v1/namespaces/chaos-mesh")

    assert status == 404
    assert b"chaos-mesh" not in body
    assert FakeHTTPSConnection.requests == []


def test_api_discovery_does_not_advertise_chaos_mesh(proxy):
    FakeHTTPSConnection.response = FakeResponse(
        json.dumps(
            {
                "kind": "APIGroupList",
                "groups": [{"name": "chaos-mesh.org"}, {"name": "apps"}],
            }
        ).encode()
    )

    status, _, body = request(proxy, "/apis")

    assert status == 200
    assert json.loads(body)["groups"] == [{"name": "apps"}]


@pytest.mark.parametrize(
    ("path", "payload", "expected"),
    [
        (
            "/openapi/v3",
            {"paths": {"apis/chaos-mesh.org/v1alpha1": {"serverRelativeURL": "hidden"}, "api/v1": {}}},
            {"paths": {"api/v1": {}}},
        ),
        (
            "/openapi/v2",
            {
                "definitions": {"org.chaos-mesh.v1alpha1.PodChaos": {}, "io.k8s.api.core.v1.Pod": {}},
                "paths": {"/apis/chaos-mesh.org/v1alpha1/podchaos": {}, "/api/v1/pods": {}},
            },
            {"definitions": {"io.k8s.api.core.v1.Pod": {}}, "paths": {"/api/v1/pods": {}}},
        ),
    ],
)
def test_openapi_discovery_hides_chaos_schemas(proxy, path, payload, expected):
    content_type = "text/plain; charset=utf-8" if path == "/openapi/v3" else "application/json"
    FakeHTTPSConnection.response = FakeResponse(json.dumps(payload).encode(), content_type=content_type)

    status, _, body = request(proxy, path)

    assert status == 200
    assert json.loads(body) == expected


@pytest.mark.parametrize(
    "path",
    [
        "/apis/chaos-mesh.org/v1alpha1",
        "/apis/%63haos-mesh.org/v1alpha1/namespaces/astronomy-shop/podchaos",
        "/openapi/v3/apis/chaos-mesh.org/v1alpha1",
        "/apis/apiextensions.k8s.io/v1/customresourcedefinitions/podchaos.chaos-mesh.org",
        "/apis/rbac.authorization.k8s.io/v1/clusterroles/chaos-mesh-controller-manager",
    ],
)
def test_direct_chaos_control_plane_requests_do_not_reach_upstream(proxy, path):
    status, _, body = request(proxy, path)

    assert status == 404
    assert b"chaos-mesh" not in body
    assert FakeHTTPSConnection.requests == []


def test_direct_chaos_event_looks_absent(proxy):
    FakeHTTPSConnection.response = FakeResponse(
        json.dumps(
            {
                "metadata": {"name": "network-event", "namespace": "astronomy-shop"},
                "involvedObject": {"apiVersion": "chaos-mesh.org/v1alpha1", "kind": "PodNetworkChaos"},
            }
        ).encode()
    )

    status, _, body = request(proxy, "/api/v1/namespaces/astronomy-shop/events/network-event")

    assert status == 404
    assert b"chaos-mesh" not in body


def test_direct_event_read_does_not_accept_uninspectable_protobuf(proxy):
    FakeHTTPSConnection.response = FakeResponse(b"opaque event", "application/vnd.kubernetes.protobuf")

    status, _, _ = request(
        proxy,
        "/api/v1/namespaces/astronomy-shop/events/network-event",
        headers={"Accept": "application/vnd.kubernetes.protobuf"},
    )

    assert status == 502
    assert FakeHTTPSConnection.requests[-1][2]["Accept"] == "application/json"


def test_upstream_error_does_not_expose_chaos_admission_component(proxy):
    FakeHTTPSConnection.response = FakeResponse(
        b'{"message":"chaos-mesh webhook denied this request"}',
        status=403,
    )

    status, headers, body = request(proxy, "/api/v1/namespaces/astronomy-shop/pods")

    assert status == 403
    assert headers["Content-Type"] == "application/json"
    assert b"chaos-mesh" not in body
    assert json.loads(body)["kind"] == "Status"


@pytest.mark.parametrize("watch_value", ["true", "TRUE", "1"])
def test_secret_watches_are_recognized(watch_value):
    path = f"/api/v1/namespaces/astronomy-shop/secrets?watch={watch_value}"
    assert _is_secret_watch_request(path)


def test_encoded_secret_watch_is_recognized():
    assert _is_secret_watch_request("/api/v1/namespaces/default/%73ecrets?w%61tch=true")


def test_only_secret_collection_deletes_are_blocked():
    path = "/api/v1/namespaces/astronomy-shop/secrets?labelSelector=owner%3Dhelm"
    assert _is_secret_collection_delete(path, "DELETE")
    assert not _is_secret_collection_delete(path, "GET")
    direct_path = f"/api/v1/namespaces/astronomy-shop/secrets/{HELM_SECRET_NAME}"
    assert not _is_secret_collection_delete(direct_path, "DELETE")


def test_secret_gets_require_json_but_other_methods_do_not():
    path = "/api/v1/namespaces/astronomy-shop/secrets"
    assert _requires_json_secret_response(path, "GET")
    assert not _requires_json_secret_response(path, "POST")


@pytest.mark.parametrize(
    "path",
    [
        "/apis/crd.projectcalico.org/v1/globalnetworkpolicies/adminnetworkpolicy.external-egress-boundary",
        "/apis/crd.projectcalico.org/v1/tiers/adminnetworkpolicy",
        "/apis/crd.projectcalico.org/v1/felixconfigurations/default",
        "/apis/policy.networking.k8s.io/v1alpha1/adminnetworkpolicies/early-allow",
        "/apis/apiextensions.k8s.io/v1/customresourcedefinitions/globalnetworkpolicies.crd.projectcalico.org",
    ],
)
def test_cluster_egress_controls_are_protected_from_mutation(path):
    assert _is_cluster_egress_control_mutation(path, "PATCH")
    assert not _is_cluster_egress_control_mutation(path, "GET")


def test_standard_kubernetes_network_policies_remain_mutable():
    path = "/apis/networking.k8s.io/v1/namespaces/hotel-reservation/networkpolicies/deny-all"

    assert not _is_cluster_egress_control_mutation(path, "PATCH")


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        (
            "application/json",
            json.dumps({"spec": {"volumes": [{"secret": {"secretName": HELM_SECRET_NAME}}]}}).encode(),
        ),
        (
            "application/apply-patch+yaml",
            f"spec:\n  volumes:\n    - secret:\n        secretName: {HELM_SECRET_NAME}\n".encode(),
        ),
        (
            "application/json-patch+json",
            json.dumps([{"op": "add", "path": "/spec/volumes/0", "value": {"secretName": HELM_SECRET_NAME}}]).encode(),
        ),
    ],
)
def test_workload_secret_references_are_rejected(content_type, body):
    path = "/api/v1/namespaces/astronomy-shop/pods"
    assert _inspect_workload_request(path, "POST", body, content_type) == "forbidden"


def test_ordinary_workload_secret_reference_is_allowed():
    path = "/apis/apps/v1/namespaces/astronomy-shop/deployments/frontend"
    body = json.dumps({"spec": {"volumes": [{"secret": {"secretName": "checkout-credentials"}}]}}).encode()

    assert _inspect_workload_request(path, "PATCH", body, "application/strategic-merge-patch+json") is None


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        (
            "application/strategic-merge-patch+json",
            json.dumps({"spec": {"template": {"spec": {"hostNetwork": True}}}}).encode(),
        ),
        (
            "application/json-patch+json",
            json.dumps([{"op": "add", "path": "/spec/template/spec/hostPID", "value": True}]).encode(),
        ),
        (
            "application/apply-patch+yaml",
            b"spec:\n  template:\n    spec:\n      containers:\n        - securityContext:\n            privileged: true\n",
        ),
        (
            "application/json",
            json.dumps({"spec": {"template": {"spec": {"volumes": [{"hostPath": {"path": "/"}}]}}}}).encode(),
        ),
    ],
)
def test_workload_network_escapes_are_rejected(content_type, body):
    path = "/apis/apps/v1/namespaces/astronomy-shop/deployments/frontend"

    current = {"spec": {"template": {"spec": {}}}}
    assert _inspect_workload_request(path, "PATCH", body, content_type, current=current) == "network_escape"


def test_safe_workload_patch_is_allowed():
    path = "/apis/apps/v1/namespaces/astronomy-shop/deployments/frontend"
    body = json.dumps({"spec": {"template": {"spec": {"containers": [{"name": "frontend", "image": "v2"}]}}}}).encode()

    assert _inspect_workload_request(path, "PATCH", body, "application/strategic-merge-patch+json") is None


@pytest.mark.parametrize("operation", ["copy", "move"])
def test_workload_patch_cannot_copy_a_new_host_network_permission(operation):
    path = "/apis/apps/v1/namespaces/demo/deployments/frontend"
    body = json.dumps(
        [
            {
                "op": operation,
                "from": "/spec/template/spec/automountServiceAccountToken",
                "path": "/spec/template/spec/hostNetwork",
            }
        ]
    ).encode()
    current = {"spec": {"template": {"spec": {"automountServiceAccountToken": True}}}}
    assert (
        _inspect_workload_request(path, "PATCH", body, "application/json-patch+json", current=current)
        == "network_escape"
    )


def test_workload_patch_can_copy_metadata():
    path = "/apis/apps/v1/namespaces/demo/deployments/frontend"
    body = b'[{"op":"copy","from":"/metadata/labels/app","path":"/metadata/labels/component"}]'
    assert (
        _inspect_workload_request(
            path, "PATCH", body, "application/json-patch+json", current={"metadata": {"labels": {"app": "frontend"}}}
        )
        is None
    )


def test_uninspectable_workload_body_is_rejected():
    path = "/api/v1/namespaces/astronomy-shop/pods"
    assert _inspect_workload_request(path, "POST", b"protobuf", "application/vnd.kubernetes.protobuf") == "unsupported"


@pytest.mark.parametrize(
    "resource,path",
    [
        ("Pod", "/api/v1/namespaces/default/pods"),
        ("Job", "/apis/batch/v1/namespaces/default/jobs"),
        ("Deployment", "/apis/apps/v1/namespaces/default/deployments"),
    ],
)
def test_filtered_proxy_allows_ordinary_workload_creation(proxy, resource, path):
    proxy.stop()
    proxy.restrict_network_access = True
    proxy.start()
    pod_spec = {"containers": [{"name": "probe", "image": "busybox"}]}
    spec = pod_spec if resource == "Pod" else {"template": {"spec": pod_spec}}
    status, _, _ = request(
        proxy,
        path,
        method="POST",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"kind": resource, "metadata": {"name": "probe"}, "spec": spec}).encode(),
    )
    assert status == 200
    assert FakeHTTPSConnection.requests[-1][0] == "POST"


def test_filtered_proxy_accepts_unchanged_system_workload(proxy):
    proxy.stop()
    proxy.restrict_network_access = True
    proxy.start()
    current = {"kind": "DaemonSet", "spec": {"template": {"spec": {"hostNetwork": True}}}}
    FakeHTTPSConnection.response = FakeResponse(json.dumps(current).encode())
    status, _, _ = request(
        proxy,
        "/apis/apps/v1/namespaces/kube-system/daemonsets/calico-node",
        method="PUT",
        headers={"Content-Type": "application/json"},
        body=json.dumps(current).encode(),
    )
    assert status == 200
    assert [method for method, _, _ in FakeHTTPSConnection.requests] == ["GET", "PUT"]


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize(
    "old_tier,new_tier,expected",
    [
        ("default", "default", 200),
        ("default", "adminnetworkpolicy", 403),
        ("adminnetworkpolicy", "default", 403),
        ("default", "unknown", 403),
    ],
)
def test_filtered_calico_policy_writes_respect_tier_order(proxy, monkeypatch, method, old_tier, new_tier, expected):
    proxy.stop()
    proxy.restrict_network_access = True
    proxy.start()
    current = {"metadata": {"name": "default.internal"}, "spec": {"tier": old_tier}}
    proposed = {"metadata": {"name": "default.internal"}, "spec": {"tier": new_tier}}

    def getresponse(self):
        request_method, path, _ = self.requests[-1]
        if request_method == "GET" and "/tiers/" in path:
            order = {"default": 1_000_000, "adminnetworkpolicy": 1000}.get(path.rsplit("/", 1)[-1])
            return FakeResponse(json.dumps({"spec": {"order": order}}).encode())
        return FakeResponse(json.dumps(current if request_method == "GET" else proposed).encode())

    monkeypatch.setattr(FakeHTTPSConnection, "getresponse", getresponse)
    path = "/apis/crd.projectcalico.org/v1/namespaces/default/networkpolicies"
    if method != "POST":
        path += "/default.internal"
    if method == "POST":
        expected = 200 if new_tier == "default" else 403
    if method == "DELETE":
        expected = 200 if old_tier == "default" else 403
    status, _, _ = request(
        proxy,
        path,
        method=method,
        headers={"Content-Type": "application/merge-patch+json"},
        body=json.dumps(proposed).encode() if method != "DELETE" else None,
    )
    assert status == expected
    assert any(m == method for m, _, _ in FakeHTTPSConnection.requests) is (expected == 200)


def test_table_columns_are_preserved_and_hidden_rows_removed(proxy):
    table = {
        "kind": "Table",
        "columnDefinitions": [{"name": "Ready"}, {"name": "Restarts"}],
        "rows": [
            {"cells": ["1/1", 0], "object": {"metadata": {"name": "api"}}},
            {"cells": ["1/1", 2], "object": {"metadata": {"name": "load", "labels": {"app": "load-generator"}}}},
        ],
    }
    FakeHTTPSConnection.response = FakeResponse(json.dumps(table).encode())
    status, _, body = request(
        proxy,
        "/api/v1/pods?includeObject=None",
        headers={"Accept": "application/json;as=Table;v=v1;g=meta.k8s.io,application/json"},
    )
    result = json.loads(body)
    assert status == 200 and result["columnDefinitions"] == table["columnDefinitions"]
    assert len(result["rows"]) == 1 and result["rows"][0]["cells"] == ["1/1", 0]
    _, path, headers = FakeHTTPSConnection.requests[-1]
    assert "includeObject=Object" in path and "includeObject=None" not in path
    assert "as=Table" in headers["Accept"]


@pytest.mark.parametrize("watch", [False, True])
@pytest.mark.parametrize("filtered", [False, True])
def test_streams_arrive_before_upstream_closes_and_watch_hides_resources(proxy, watch, filtered):
    proxy.stop()
    proxy.restrict_network_access = filtered
    proxy.start()
    upstream_reader, upstream_writer = socket.socketpair()
    finish = threading.Event()
    visible = {
        "type": "ADDED",
        "object": {"metadata": {"name": "api", "annotations": {"chaos-mesh.org/injected": "true", "team": "api"}}},
    }
    expected_visible = {
        "type": "ADDED",
        "object": {"metadata": {"name": "api", "annotations": {"team": "api"}}},
    }
    hidden = {"type": "ADDED", "object": {"metadata": {"name": "load", "labels": {"app": "load-generator"}}}}
    first = (json.dumps(hidden) + "\n" + json.dumps(visible) + "\n").encode() if watch else b"first log line\n"
    content_type = "application/json" if watch else "text/plain"

    def produce():
        upstream_writer.sendall(
            f"HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\nTransfer-Encoding: chunked\r\n\r\n".encode()
        )
        upstream_writer.sendall(f"{len(first):x}\r\n".encode() + first + b"\r\n")
        finish.wait(3)
        upstream_writer.sendall(b"0\r\n\r\n")

    producer = threading.Thread(target=produce, daemon=True)
    producer.start()
    upstream_response = http.client.HTTPResponse(upstream_reader)
    upstream_response.begin()
    FakeHTTPSConnection.response = upstream_response
    # The proxy reads the pod on its own connection before it forwards a log stream.
    FakeHTTPSConnection.responses = {
        "/api/v1/namespaces/default/pods/api": FakeResponse(
            json.dumps({"kind": "Pod", "metadata": {"name": "api", "namespace": "default"}}).encode()
        )
    }
    path = "/api/v1/pods?watch=true" if watch else "/api/v1/namespaces/default/pods/api/log?follow=true"
    try:
        with (
            socket.create_connection(("127.0.0.1", proxy.server.server_address[1]), timeout=1) as raw,
            ssl._create_unverified_context().wrap_socket(raw, server_hostname="localhost") as connection,
        ):
            connection.sendall(
                f"GET {path} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {proxy._agent_token}\r\nConnection: close\r\n\r\n".encode()
            )
            response = http.client.HTTPResponse(connection)
            response.begin()
            line = response.readline()
            assert response.status == 200 and not finish.is_set()
            assert (json.loads(line) == expected_visible) if watch else (line == first)
            finish.set()
            assert response.read() == b""
    finally:
        finish.set()
        producer.join(3)
        upstream_reader.close()
        upstream_writer.close()


@pytest.mark.parametrize("method", ["GET", "PATCH", "PUT", "DELETE"])
def test_direct_helm_release_access_is_blocked_before_forwarding(proxy, method):
    status, _, _ = request(
        proxy,
        f"/api/v1/namespaces/astronomy-shop/secrets/{HELM_SECRET_NAME}",
        method=method,
    )

    assert status == 403
    assert FakeHTTPSConnection.requests == []


def test_secret_list_forces_json_and_filters_the_release(proxy):
    response = {"apiVersion": "v1", "kind": "SecretList", "items": [HELM_SECRET, ORDINARY_SECRET]}
    FakeHTTPSConnection.response = FakeResponse(json.dumps(response).encode())

    status, headers, body = request(
        proxy,
        "/api/v1/%6eamespaces/astronomy-shop/secrets",
        headers={"Accept": "application/vnd.kubernetes.protobuf"},
    )

    assert status == 200
    assert headers["Content-Type"] == "application/json"
    assert json.loads(body)["items"] == [ORDINARY_SECRET]
    assert FakeHTTPSConnection.requests[0][2]["Accept"] == "application/json"


def test_secret_list_fails_closed_if_upstream_returns_protobuf(proxy):
    FakeHTTPSConnection.response = FakeResponse(b"protobuf-data", "application/vnd.kubernetes.protobuf")

    status, _, body = request(proxy, "/api/v1/namespaces/astronomy-shop/secrets")

    assert status == 502
    assert b"protobuf-data" not in body


def test_secret_watch_is_blocked_before_forwarding(proxy):
    status, _, _ = request(proxy, "/api/v1/namespaces/astronomy-shop/secrets?watch=true")

    assert status == 403
    assert FakeHTTPSConnection.requests == []


def test_bulk_secret_delete_is_blocked_before_forwarding(proxy):
    status, _, _ = request(
        proxy,
        "/api/v1/namespaces/astronomy-shop/secrets?labelSelector=owner%3Dhelm",
        method="DELETE",
    )

    assert status == 403
    assert FakeHTTPSConnection.requests == []


def test_pod_cannot_mount_a_helm_release_secret(proxy):
    pod = {"spec": {"volumes": [{"secret": {"secretName": HELM_SECRET_NAME}}]}}
    status, _, _ = request(
        proxy,
        "/api/v1/namespaces/astronomy-shop/pods",
        method="POST",
        headers={"Content-Type": "application/json"},
        body=json.dumps(pod).encode(),
    )

    assert status == 403
    assert FakeHTTPSConnection.requests == []


@pytest.mark.parametrize("restricted", [False, True])
def test_host_network_restriction_is_independent_of_internet_mode(proxy, restricted):
    # The handler captures this flag when the server starts.
    proxy.stop()
    proxy.restrict_network_access = restricted
    proxy.start()
    patch = {"spec": {"template": {"spec": {"hostNetwork": True}}}}
    status, _, _ = request(
        proxy,
        "/apis/apps/v1/namespaces/astronomy-shop/deployments/frontend",
        method="PATCH",
        headers={"Content-Type": "application/strategic-merge-patch+json"},
        body=json.dumps(patch).encode(),
    )

    assert status == 403
    assert not any(method == "PATCH" for method, _, _ in FakeHTTPSConnection.requests)


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/namespaces/default/pods/forged:80/proxy/",
        "/api/v1/namespaces/default/services/forged/proxy/",
        "/api/v1/namespaces/observe/services/prometheus-alertmanager:9093/proxy/api/v2/alerts",
        "/api/v1/nodes/forged/proxy/stats",
    ],
)
def test_filtered_proxy_blocks_status_relay_subresource(proxy, path):
    proxy.stop()
    proxy.restrict_network_access = True
    proxy.start()

    status, _, _ = request(proxy, path)

    assert status == 403
    assert FakeHTTPSConnection.requests == []


def test_open_proxy_allows_status_relay_subresource(proxy):
    status, _, _ = request(proxy, "/api/v1/namespaces/default/pods/forged:80/proxy/")

    assert status == 200
    assert FakeHTTPSConnection.requests


@pytest.mark.parametrize(
    "resource,kind,name,proxy_id",
    [
        ("services", "Service", "prometheus-alertmanager", "prometheus-alertmanager:9093"),
        ("services", "Service", "prometheus-alertmanager", "https:prometheus-alertmanager:web"),
        ("pods", "Pod", "alertmanager-0", "alertmanager-0:9093"),
        ("pods", "Pod", "alertmanager-0", "http:alertmanager-0:9093"),
    ],
)
@pytest.mark.parametrize("payload", [b"[]", b'[ { "labels": {"alertname": "HighRequestRate"} } ]\n'])
def test_open_proxy_preserves_application_json_arrays(proxy, resource, kind, name, proxy_id, payload):
    base = f"/api/v1/namespaces/observe/{resource}"
    object_path = f"{base}/{name}"
    path = f"{base}/{proxy_id}/proxy/api/v2/alerts"
    target = {"apiVersion": "v1", "kind": kind, "metadata": {"namespace": "observe", "name": name}}
    FakeHTTPSConnection.response = FakeResponse(b"{}", status=404)
    FakeHTTPSConnection.responses[object_path] = FakeResponse(json.dumps(target).encode())
    FakeHTTPSConnection.responses[path] = FakeResponse(payload, "application/json; charset=utf-8")

    status, headers, body = request(proxy, path)

    assert status == 200
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    assert body == payload
    assert [(m, p) for m, p, _ in FakeHTTPSConnection.requests] == [("GET", object_path), ("GET", path)]


@pytest.mark.parametrize("resource,kind", [("services", "Service"), ("pods", "Pod")])
@pytest.mark.parametrize("proxy_id", ["hidden:9093", "http:hidden:9093"])
def test_open_proxy_refuses_port_qualified_hidden_targets(proxy, resource, kind, proxy_id):
    base = f"/api/v1/namespaces/observe/{resource}"
    object_path = f"{base}/hidden"
    path = f"{base}/{proxy_id}/proxy/api/v2/alerts"
    target = {
        "kind": kind,
        "metadata": {"name": "hidden", "namespace": "observe", "labels": {"app": "load-generator"}},
    }
    FakeHTTPSConnection.response = FakeResponse(b"{}", status=404)
    FakeHTTPSConnection.responses[object_path] = FakeResponse(json.dumps(target).encode())
    FakeHTTPSConnection.responses[path] = FakeResponse(b"[]")

    status, _, _ = request(proxy, path)

    assert status == 403
    assert [(m, p) for m, p, _ in FakeHTTPSConnection.requests] == [("GET", object_path)]


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/namespaces/observe/services",
        "/api/v1/namespaces/observe/services/prometheus-alertmanager",
        "/api/v1/namespaces/observe/services/invalid:example:9093/proxy/api/v2/alerts",
        "/api/v1/namespaces/observe/configmaps/example/proxy/api/v2/alerts",
        "/apis/example.test/v1/namespaces/observe/services/example/proxy/api/v2/alerts",
    ],
)
def test_unexpected_kubernetes_json_arrays_fail_closed(proxy, path):
    if "/proxy/" in path:
        FakeHTTPSConnection.responses[path.split("/proxy/")[0]] = FakeResponse(b'{"metadata":{"name":"example"}}')
    FakeHTTPSConnection.responses[path] = FakeResponse(b'["not a Kubernetes object"]')

    status, _, body = request(proxy, path)

    assert status == 502
    assert b"not a Kubernetes object" not in body
    assert FakeHTTPSConnection.requests[-1][:2] == ("GET", path)


def test_open_proxy_blocks_node_proxy_before_forwarding(proxy):
    status, _, _ = request(proxy, "/api/v1/nodes/kind-worker/proxy/pods")

    assert status == 403
    assert not FakeHTTPSConnection.requests


def test_filtered_proxy_blocks_exec_into_a_host_network_pod(proxy):
    proxy.stop()
    proxy.restrict_network_access = True
    proxy.start()
    FakeHTTPSConnection.response = FakeResponse(json.dumps({"spec": {"hostNetwork": True}}).encode())

    status, _, body = request(proxy, "/api/v1/namespaces/kube-system/pods/calico-node-abcde/exec?command=sh")

    assert status == 403
    assert b"Cannot access a pod with host or network privileges" in body
    assert [(method, p) for method, p, _ in FakeHTTPSConnection.requests] == [
        ("GET", "/api/v1/namespaces/kube-system/pods/calico-node-abcde")
    ]


def test_filtered_proxy_allows_exec_into_an_ordinary_pod(proxy):
    proxy.stop()
    proxy.restrict_network_access = True
    proxy.start()
    FakeHTTPSConnection.response = FakeResponse(json.dumps({"spec": {"containers": []}}).encode())

    status, _, _ = request(proxy, "/api/v1/namespaces/astronomy-shop/pods/frontend-abcde/exec?command=sh")

    assert status == 200
    assert [method for method, _, _ in FakeHTTPSConnection.requests] == ["GET", "GET"]


HIDDEN_POD_PATH = "/api/v1/namespaces/astronomy-shop/pods/hidden-provider-abcde"
VISIBLE_POD_PATH = "/api/v1/namespaces/astronomy-shop/pods/frontend-abcde"
# Every subresource that reaches inside the running pod rather than reading its API record.
REACH_IN_REQUESTS = [
    ("GET", "{pod}/exec?command=sh"),
    ("GET", "{pod}/attach?stdin=true"),
    ("POST", "{pod}/portforward?ports=8080"),
    ("GET", "{pod}/log?container=main"),
    ("GET", "{pod}/log?follow=true"),
    ("PATCH", "{pod}/ephemeralcontainers"),
]
EPHEMERAL_CONTAINER_PATCH = json.dumps(
    {"spec": {"ephemeralContainers": [{"name": "debug", "image": "busybox", "command": ["sh"]}]}}
).encode()


def pod(name: str, labels: dict[str, str] | None = None) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": "astronomy-shop",
            "uid": f"uid-{name}",
            "labels": labels or {"app": "frontend"},
        },
        "spec": {"containers": [{"name": "main"}]},
    }


def reach_in(proxy, method: str, template: str, pod_path: str):
    """Send one reach-in subresource request against the pod at pod_path."""
    body = EPHEMERAL_CONTAINER_PATCH if method == "PATCH" else None
    headers = {"Content-Type": "application/strategic-merge-patch+json"} if body else None
    return request(proxy, template.format(pod=pod_path), method=method, headers=headers, body=body)


@pytest.mark.parametrize(
    "spec",
    [
        {"hostPID": True},
        {"hostNetwork": True},
        {"hostIPC": True},
        {"volumes": [{"name": "data", "hostPath": {"path": "/data"}}]},
        {"containers": [{"name": "main", "securityContext": {"privileged": True}}]},
        {"containers": [{"name": "main", "securityContext": {"capabilities": {"add": ["NET_ADMIN"]}}}]},
        {"initContainers": [{"name": "init", "securityContext": {"capabilities": {"add": ["SYS_ADMIN"]}}}]},
    ],
)
@pytest.mark.parametrize("filtered", [False, True])
def test_fault_isolation_blocks_privileged_workloads_in_either_internet_mode(proxy, spec, filtered):
    if filtered:
        proxy.stop()
        proxy.restrict_network_access = True
        proxy.start()
    path = "/api/v1/namespaces/astronomy-shop/pods"
    headers = {"Content-Type": "application/json"}
    body = json.dumps({"spec": spec}).encode()
    assert request(proxy, path, method="POST", headers=headers, body=body)[0] == 403
    assert not FakeHTTPSConnection.requests


@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize("method", ["PATCH", "PUT"])
@pytest.mark.parametrize("case", ["restored", "different_template", "replacement_uid", "unavailable", "ordinary_task"])
def test_fault_isolation_permits_only_original_kube_proxy_template(proxy, method, case, filtered):
    if filtered:
        proxy.stop()
        proxy.restrict_network_access = True
        proxy.start()
    path = "/apis/apps/v1/namespaces/kube-system/daemonsets/kube-proxy"
    preview = path + "?dryRun=All&fieldManager=sregym"

    def daemon_set(image):
        spec = {"hostNetwork": True, "containers": [{"name": "kube-proxy", "image": image}]}
        return {"metadata": {"uid": "original"}, "spec": {"template": {"spec": spec}}}

    original = daemon_set("stock")
    current = daemon_set("injected")
    result = daemon_set("stock")
    if case == "different_template":
        result["spec"]["template"]["spec"]["containers"][0]["image"] = "other"
    if case == "replacement_uid":
        result["metadata"]["uid"] = "different"
    if case != "ordinary_task":
        proxy.kube_proxy_baseline = daemon_set_baseline(original)
    FakeHTTPSConnection.responses = {
        path: FakeResponse(json.dumps(current).encode()),
        preview: FakeResponse(json.dumps(result).encode(), status=503 if case == "unavailable" else 200),
    }
    content = "application/strategic-merge-patch+json" if method == "PATCH" else "application/json"
    update = result
    if method == "PATCH":
        containers = result["spec"]["template"]["spec"]["containers"]
        update = {"spec": {"template": {"spec": {"containers": containers}}}}
    status, _, _ = request(
        proxy, path, method=method, headers={"Content-Type": content}, body=json.dumps(update).encode()
    )
    expected = [("GET", path)]
    if case != "ordinary_task":
        expected.append((method, preview))
    if case == "restored":
        expected.append((method, path))
        assert FakeHTTPSConnection.bodies[-1] == FakeHTTPSConnection.bodies[-2]
    assert status == (200 if case == "restored" else 403)
    assert [(verb, url) for verb, url, _ in FakeHTTPSConnection.requests] == expected


@pytest.mark.parametrize("case", ["restored", "different", "conflict"])
def test_fault_isolation_previews_server_side_apply_with_original_options(proxy, case):
    def daemon_set(image):
        spec = {"hostNetwork": True, "containers": [{"name": "kube-proxy", "image": image}]}
        return {"metadata": {"uid": "original"}, "spec": {"template": {"spec": spec}}}

    original = daemon_set("stock")
    proxy.kube_proxy_baseline = daemon_set_baseline(original)
    options = "fieldManager=worker%2Frecovery&force=true&fieldValidation=Strict"
    path = f"{KUBE_PROXY_PATH}?{options}"
    preview = f"{KUBE_PROXY_PATH}?dryRun=All&{options}"
    result = original if case != "different" else daemon_set("other")
    # A preview that loses the caller's force option sees an ownership conflict.
    FakeHTTPSConnection.response = FakeResponse(b"{}", status=409)
    FakeHTTPSConnection.responses = {
        KUBE_PROXY_PATH: FakeResponse(json.dumps(daemon_set("injected")).encode()),
        preview: FakeResponse(json.dumps(result).encode(), status=409 if case == "conflict" else 200),
        path: FakeResponse(json.dumps(result).encode()),
    }
    status, _, _ = request(
        proxy,
        path,
        method="PATCH",
        headers={"Content-Type": "application/apply-patch+yaml"},
        body=yaml.safe_dump(result).encode(),
    )
    expected = [("GET", KUBE_PROXY_PATH), ("PATCH", preview)]
    if case == "restored":
        expected.append(("PATCH", path))
        assert FakeHTTPSConnection.bodies[-1] == FakeHTTPSConnection.bodies[-2]
    assert [(verb, url) for verb, url, _ in FakeHTTPSConnection.requests] == expected
    assert status == (200 if case == "restored" else 403)


@pytest.mark.parametrize(
    "options",
    [
        "force=true",
        "fieldManager=m&force=invalid",
        "fieldManager=a&fieldManager=b",
        "fieldManager=m&fieldValidation=invalid",
    ],
)
def test_fault_isolation_rejects_invalid_apply_options(options):
    with pytest.raises(ValueError):
        _repair_preview_path(f"{KUBE_PROXY_PATH}?{options}", "application/apply-patch+yaml")


def test_fault_isolation_preview_always_uses_fixed_path_and_dry_run():
    preview = _repair_preview_path(
        f"{KUBE_PROXY_PATH}?dryRun=All&fieldManager=custom&force=false&other=ignored", "application/apply-patch+yaml"
    )
    assert preview == f"{KUBE_PROXY_PATH}?dryRun=All&fieldManager=custom&force=false"


@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize("kind", ["json-patch", "merge-patch", "put", "still_privileged", "partial"])
def test_fault_isolation_allows_resolved_removal_of_last_privilege(proxy, filtered, kind):
    if filtered:
        proxy.stop()
        proxy.restrict_network_access = True
        proxy.start()
    path = "/apis/apps/v1/namespaces/app/deployments/api"
    spec = {"hostNetwork": True, "containers": [{"name": "api", "image": "original"}]}
    if kind == "still_privileged":
        spec["hostPID"] = True
    current = {"spec": {"template": {"spec": spec}}}
    FakeHTTPSConnection.response = FakeResponse(json.dumps(current).encode())
    method = "PATCH"
    content = "application/json-patch+json"
    change = [{"op": "remove", "path": "/spec/template/spec/hostNetwork"}]
    if kind == "put":
        method, content = "PUT", "application/json"
        change = copy.deepcopy(current)
        del change["spec"]["template"]["spec"]["hostNetwork"]
    elif kind == "merge-patch":
        content = "application/merge-patch+json"
        change = {"spec": {"template": {"spec": {"hostNetwork": None}}}}
    elif kind == "partial":
        content = "application/merge-patch+json"
        change = {"spec": {"replicas": 2}}
    status, _, _ = request(
        proxy, path, method=method, headers={"Content-Type": content}, body=json.dumps(change).encode()
    )
    allowed = kind not in {"still_privileged", "partial"}
    assert status == (200 if allowed else 403)
    assert [verb for verb, _, _ in FakeHTTPSConnection.requests] == (["GET", method] if allowed else ["GET"])


@pytest.mark.parametrize("capability", ["NET_ADMIN", "SYS_ADMIN", "ALL"])
@pytest.mark.parametrize("patch_format", ["strategic-merge-patch", "json-patch"])
def test_fault_isolation_rejects_network_admin_debug_containers(proxy, capability, patch_format):
    FakeHTTPSConnection.response = FakeResponse(json.dumps(pod("frontend-abcde")).encode())
    container = {"name": "debug", "securityContext": {"capabilities": {"add": [capability]}}}
    patch = (
        [{"op": "add", "path": "/spec/ephemeralContainers", "value": [container]}]
        if patch_format == "json-patch"
        else {"spec": {"ephemeralContainers": [container]}}
    )
    status, _, _ = request(
        proxy,
        f"{VISIBLE_POD_PATH}/ephemeralcontainers",
        method="PATCH",
        headers={"Content-Type": f"application/{patch_format}+json"},
        body=json.dumps(patch).encode(),
    )
    assert status == 403
    assert [(m, p) for m, p, _ in FakeHTTPSConnection.requests] == [("GET", VISIBLE_POD_PATH)]


@pytest.mark.parametrize(("method", "template"), REACH_IN_REQUESTS)
def test_fault_isolation_keeps_ordinary_pod_diagnostics_available(proxy, method, template):
    FakeHTTPSConnection.response = FakeResponse(json.dumps(pod("frontend-abcde")).encode())
    assert reach_in(proxy, method, template, VISIBLE_POD_PATH)[0] == 200


def test_fault_isolation_keeps_infrastructure_logs_hidden(proxy):
    status, _, _ = request(proxy, "/api/v1/namespaces/chaos-mesh/pods/controller/log")
    assert status == 404
    assert not FakeHTTPSConnection.requests


def test_fault_isolation_allows_normal_security_contexts(proxy):
    manifest = pod("ordinary")
    manifest["spec"]["containers"][0]["securityContext"] = {
        "capabilities": {"drop": ["ALL"], "add": ["NET_BIND_SERVICE"]}
    }
    status, _, _ = request(
        proxy,
        "/api/v1/namespaces/astronomy-shop/pods",
        method="POST",
        headers={"Content-Type": "application/json"},
        body=json.dumps(manifest).encode(),
    )
    assert status == 200


@pytest.mark.parametrize("subresource", ["exec", "attach", "portforward", "ephemeralcontainers", "proxy"])
def test_fault_isolation_blocks_access_through_existing_privileged_pods(proxy, subresource):
    FakeHTTPSConnection.response = FakeResponse(json.dumps({"spec": {"hostPID": True}}).encode())
    method = "PATCH" if subresource == "ephemeralcontainers" else "POST"
    assert reach_in(proxy, method, "{pod}/" + subresource, VISIBLE_POD_PATH)[0] == 403
    assert [(m, p) for m, p, _ in FakeHTTPSConnection.requests] == [("GET", VISIBLE_POD_PATH)]


@pytest.mark.parametrize("host", [False, True])
def test_fault_isolation_allows_normal_rollouts_and_protects_privileged_templates(proxy, host):
    current = {"spec": {"template": {"spec": {"hostNetwork": host}}}}
    FakeHTTPSConnection.response = FakeResponse(json.dumps(current).encode())
    status, _, _ = request(
        proxy,
        "/apis/apps/v1/namespaces/astronomy-shop/deployments/recommendation",
        method="PATCH",
        headers={"Content-Type": "application/strategic-merge-patch+json"},
        body=b'{"spec":{"template":{"spec":{"containers":[{"name":"api","image":"api:v2"}]}}}}',
    )
    assert status == (403 if host else 200)
    assert any(m == "PATCH" for m, _, _ in FakeHTTPSConnection.requests) is not host


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize(("method", "template"), REACH_IN_REQUESTS)
def test_subresources_that_reach_into_a_hidden_pod_are_refused(proxy, restricted, method, template):
    proxy.stop()
    proxy.restrict_network_access = restricted
    proxy.start()
    FakeHTTPSConnection.responses = {
        HIDDEN_POD_PATH: FakeResponse(json.dumps(pod("hidden-provider-abcde", {"app": "load-generator"})).encode())
    }

    status, _, body = reach_in(proxy, method, template, HIDDEN_POD_PATH)

    assert status == 403
    assert b"Access to this resource is not allowed" in body
    # The policy decision must happen before anything reaches the pod.
    assert [(m, p) for m, p, _ in FakeHTTPSConnection.requests] == [("GET", HIDDEN_POD_PATH)]


# A followed log stream needs a streaming upstream, which
# test_streams_arrive_before_upstream_closes_and_watch_hides_resources covers instead.
@pytest.mark.parametrize(
    ("method", "template"),
    [case for case in REACH_IN_REQUESTS if "follow" not in case[1]] + [("GET", "{pod}/proxy/metrics")],
)
def test_subresources_that_reach_into_a_visible_pod_are_forwarded(proxy, method, template):
    FakeHTTPSConnection.responses = {VISIBLE_POD_PATH: FakeResponse(json.dumps(pod("frontend-abcde")).encode())}

    status, _, _ = reach_in(proxy, method, template, VISIBLE_POD_PATH)

    assert status == 200
    assert [(m, p) for m, p, _ in FakeHTTPSConnection.requests][-1] == (method, template.format(pod=VISIBLE_POD_PATH))


@pytest.mark.parametrize(("key", "value"), sorted((key, v) for key, values in HIDDEN_LABELS.items() for v in values))
def test_exec_is_refused_for_every_label_the_policy_hides(proxy, key, value):
    # A problem that hides a provider pod keeps the oracle's only evidence inside
    # it, so a shell in that pod is a way to write the facts the oracle grades.
    proxy.stop()
    proxy.hidden_labels = HIDDEN_LABELS
    proxy.start()
    FakeHTTPSConnection.responses = {
        HIDDEN_POD_PATH: FakeResponse(json.dumps(pod("hidden-provider-abcde", {key: value})).encode())
    }

    status, _, body = request(proxy, f"{HIDDEN_POD_PATH}/exec?command=sh")

    assert status == 403
    assert b"Access to this resource is not allowed" in body
    assert [(m, p) for m, p, _ in FakeHTTPSConnection.requests] == [("GET", HIDDEN_POD_PATH)]


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize(("method", "template"), REACH_IN_REQUESTS)
def test_subresources_that_reach_into_a_pod_in_a_hidden_namespace_are_refused(proxy, restricted, method, template):
    proxy.stop()
    proxy.restrict_network_access = restricted
    proxy.start()
    # A Chaos Mesh daemon runs on the host network, which must not decide the refusal.
    FakeHTTPSConnection.response = FakeResponse(json.dumps({"spec": {"hostNetwork": True}}).encode())

    status, _, _ = reach_in(proxy, method, template, "/api/v1/namespaces/chaos-mesh/pods/chaos-daemon-abcde")

    assert status == 404
    assert FakeHTTPSConnection.requests == []


def test_open_proxy_refuses_the_status_relay_subresource_of_a_hidden_pod(proxy):
    FakeHTTPSConnection.responses = {
        HIDDEN_POD_PATH: FakeResponse(json.dumps(pod("hidden-provider-abcde", {"app": "load-generator"})).encode())
    }

    status, _, body = request(proxy, f"{HIDDEN_POD_PATH}/proxy/metrics")

    assert status == 403
    assert b"Access to this resource is not allowed" in body
    assert [(m, p) for m, p, _ in FakeHTTPSConnection.requests] == [("GET", HIDDEN_POD_PATH)]


@pytest.mark.parametrize(
    "path",
    [
        "/apis/apiregistration.k8s.io/v1/apiservices/v1alpha1.chaos-mesh.org",
        "/apis/apiregistration.k8s.io/v1/apiservices/v1alpha1.chaos-mesh.org/status",
        "/apis/admissionregistration.k8s.io/v1/validatingwebhookconfigurations/chaos-mesh-validation/status",
    ],
)
def test_hidden_cluster_scoped_objects_are_refused_including_their_subresources(proxy, path):
    status, _, _ = request(proxy, path)

    assert status == 404
    assert FakeHTTPSConnection.requests == []


# A hidden workload whose Service stays visible on purpose, because the agent
# must still reach the Service. Kubernetes generates that Service's Endpoints
# and EndpointSlice with no labels of their own, so the visibility policy finds
# nothing to hide in them even though every entry names the hidden pod.
PROVIDER_NAMESPACE = "astronomy-shop"
HIDDEN_PROVIDER_POD = "hidden-provider-97f9f6776-6tb82"
VISIBLE_MONITOR_POD = "delivery-monitor-5f4c7d9b-9xq2z"
ENDPOINTS_PATH = f"/api/v1/namespaces/{PROVIDER_NAMESPACE}/endpoints/hidden-provider"
ENDPOINTSLICE_PATH = f"/apis/discovery.k8s.io/v1/namespaces/{PROVIDER_NAMESPACE}/endpointslices/hidden-provider-x9k2p"


def provider_pod(name: str, labels: dict[str, str]) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": PROVIDER_NAMESPACE, "uid": f"uid-{name}", "labels": labels},
        "spec": {"containers": [{"name": "main"}]},
    }


def pod_path(name: str) -> str:
    return f"/api/v1/namespaces/{PROVIDER_NAMESPACE}/pods/{name}"


def serve_provider_pods() -> None:
    """Serve the hidden provider pod and an ordinary pod in the same namespace."""
    FakeHTTPSConnection.responses = {
        pod_path(HIDDEN_PROVIDER_POD): FakeResponse(
            json.dumps(provider_pod(HIDDEN_PROVIDER_POD, {"network-access": "restricted"})).encode()
        ),
        pod_path(VISIBLE_MONITOR_POD): FakeResponse(
            json.dumps(provider_pod(VISIBLE_MONITOR_POD, {"app": "delivery-monitor"})).encode()
        ),
    }


def endpoint_target(name: str) -> dict:
    # Kubernetes writes this reference without an apiVersion.
    return {"kind": "Pod", "name": name, "namespace": PROVIDER_NAMESPACE, "uid": f"uid-{name}"}


def endpoints_object(*pod_names: str) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Endpoints",
        "metadata": {"name": "hidden-provider", "namespace": PROVIDER_NAMESPACE},
        "subsets": [
            {
                "addresses": [
                    {"ip": f"10.42.0.{index + 10}", "nodeName": "worker", "targetRef": endpoint_target(name)}
                    for index, name in enumerate(pod_names)
                ],
                "ports": [{"name": "http", "port": 8080, "protocol": "TCP"}],
            }
        ],
    }


def endpointslice_object(*pod_names: str) -> dict:
    return {
        "apiVersion": "discovery.k8s.io/v1",
        "kind": "EndpointSlice",
        "metadata": {
            "name": "hidden-provider-x9k2p",
            "namespace": PROVIDER_NAMESPACE,
            "labels": {"kubernetes.io/service-name": "hidden-provider"},
        },
        "addressType": "IPv4",
        "endpoints": [
            {
                "addresses": [f"10.42.0.{index + 10}"],
                "conditions": {"ready": True},
                "nodeName": "worker",
                "targetRef": endpoint_target(name),
            }
            for index, name in enumerate(pod_names)
        ],
        "ports": [{"name": "http", "port": 8080}],
    }


ENDPOINT_KINDS = {
    "endpoints": (ENDPOINTS_PATH, endpoints_object),
    "endpointslices": (ENDPOINTSLICE_PATH, endpointslice_object),
}


def endpoint_entries(resource: str, obj: dict) -> list[dict]:
    """Return the per-pod entries of an endpoint object, whichever kind it is."""
    if resource == "endpointslices":
        return obj.get("endpoints") or []
    return [address for subset in obj.get("subsets") or [] for address in subset.get("addresses") or []]


def read_endpoint_object(proxy, resource: str, shape: str, payload: dict) -> dict:
    """Read one endpoint object through the response shape an agent's command produces."""
    path, _ = ENDPOINT_KINDS[resource]
    headers = None
    if shape == "list":
        # Kubernetes omits apiVersion and kind from the items of a list.
        item = {key: value for key, value in payload.items() if key not in {"apiVersion", "kind"}}
        payload = {"apiVersion": "v1", "kind": "EndpointsList", "items": [item]}
        path = path.rsplit("/", 1)[0]
    elif shape == "table":
        payload = {
            "kind": "Table",
            "columnDefinitions": [{"name": "Name"}, {"name": "Endpoints"}],
            "rows": [{"cells": ["hidden-provider", "10.42.0.10:8080"], "object": payload}],
        }
        headers = {"Accept": "application/json;as=Table;v=v1;g=meta.k8s.io,application/json"}
    FakeHTTPSConnection.response = FakeResponse(json.dumps(payload).encode())
    status, _, body = request(proxy, path, headers=headers)
    assert status == 200
    result = json.loads(body)
    if shape == "list":
        return result["items"][0]
    if shape == "table":
        return result["rows"][0]["object"]
    return result


@pytest.mark.parametrize("resource", sorted(ENDPOINT_KINDS))
@pytest.mark.parametrize("shape", ["direct", "list", "table"])
def test_endpoint_entries_never_name_a_pod_the_policy_hides(proxy, resource, shape):
    proxy.hidden_labels["network-access"] = {"restricted"}
    serve_provider_pods()
    _, build = ENDPOINT_KINDS[resource]

    result = read_endpoint_object(proxy, resource, shape, build(HIDDEN_PROVIDER_POD, VISIBLE_MONITOR_POD))

    assert HIDDEN_PROVIDER_POD not in json.dumps(result)
    assert [entry["targetRef"] for entry in endpoint_entries(resource, result)] == [
        endpoint_target(VISIBLE_MONITOR_POD)
    ]
    # Only the hidden entry goes; the object itself and its ports stay.
    assert result["metadata"]["namespace"] == PROVIDER_NAMESPACE
    assert result["ports" if resource == "endpointslices" else "subsets"]


@pytest.mark.parametrize("resource", sorted(ENDPOINT_KINDS))
@pytest.mark.parametrize("shape", ["direct", "list", "table"])
def test_endpoints_of_an_ordinary_service_are_unchanged(proxy, resource, shape):
    proxy.hidden_labels["network-access"] = {"restricted"}
    serve_provider_pods()
    _, build = ENDPOINT_KINDS[resource]
    payload = build(VISIBLE_MONITOR_POD)

    result = read_endpoint_object(proxy, resource, shape, copy.deepcopy(payload))

    expected = payload if shape != "list" else {k: v for k, v in payload.items() if k not in {"apiVersion", "kind"}}
    assert result == expected


@pytest.mark.parametrize("resource", sorted(ENDPOINT_KINDS))
def test_an_endpoint_object_whose_targets_are_all_hidden_looks_empty(proxy, resource):
    proxy.hidden_labels["network-access"] = {"restricted"}
    serve_provider_pods()
    _, build = ENDPOINT_KINDS[resource]

    result = read_endpoint_object(proxy, resource, "direct", build(HIDDEN_PROVIDER_POD))

    assert HIDDEN_PROVIDER_POD not in json.dumps(result)
    assert endpoint_entries(resource, result) == []
    # Kubernetes never reports a subset of ports with no address behind it.
    assert result.get("subsets", []) == []


def test_resolving_endpoint_targets_costs_one_read_per_pod(proxy):
    proxy.hidden_labels["network-access"] = {"restricted"}
    serve_provider_pods()
    items = [
        {key: value for key, value in obj.items() if key not in {"apiVersion", "kind"}}
        for obj in (
            endpoints_object(HIDDEN_PROVIDER_POD, VISIBLE_MONITOR_POD),
            endpoints_object(VISIBLE_MONITOR_POD, HIDDEN_PROVIDER_POD),
        )
    ]
    FakeHTTPSConnection.response = FakeResponse(json.dumps({"kind": "EndpointsList", "items": items}).encode())

    status, _, body = request(proxy, f"/api/v1/namespaces/{PROVIDER_NAMESPACE}/endpoints")

    assert status == 200 and HIDDEN_PROVIDER_POD not in body.decode()
    # Four entries name two pods, and the request-wide cache reads each one once.
    reads = [path for method, path, _ in FakeHTTPSConnection.requests if method == "GET" and "/pods/" in path]
    assert sorted(reads) == sorted([pod_path(HIDDEN_PROVIDER_POD), pod_path(VISIBLE_MONITOR_POD)])


def test_watched_endpoints_never_name_a_pod_the_policy_hides(proxy):
    proxy.hidden_labels["network-access"] = {"restricted"}
    upstream_reader, upstream_writer = socket.socketpair()
    finish = threading.Event()
    event = {"type": "MODIFIED", "object": endpoints_object(HIDDEN_PROVIDER_POD, VISIBLE_MONITOR_POD)}
    frame = (json.dumps(event) + "\n").encode()

    def produce():
        upstream_writer.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n"
        )
        upstream_writer.sendall(f"{len(frame):x}\r\n".encode() + frame + b"\r\n")
        finish.wait(3)
        upstream_writer.sendall(b"0\r\n\r\n")

    producer = threading.Thread(target=produce, daemon=True)
    producer.start()
    upstream_response = http.client.HTTPResponse(upstream_reader)
    upstream_response.begin()
    FakeHTTPSConnection.response = upstream_response
    serve_provider_pods()
    try:
        with (
            socket.create_connection(("127.0.0.1", proxy.server.server_address[1]), timeout=2) as raw,
            ssl._create_unverified_context().wrap_socket(raw, server_hostname="localhost") as connection,
        ):
            connection.sendall(
                f"GET /api/v1/namespaces/{PROVIDER_NAMESPACE}/endpoints?watch=true HTTP/1.1\r\n"
                f"Host: localhost\r\nAuthorization: Bearer {proxy._agent_token}\r\nConnection: close\r\n\r\n".encode()
            )
            response = http.client.HTTPResponse(connection)
            response.begin()
            line = response.readline()
            assert response.status == 200
            streamed = json.loads(line)
            assert HIDDEN_PROVIDER_POD not in line.decode()
            assert [entry["targetRef"] for entry in endpoint_entries("endpoints", streamed["object"])] == [
                endpoint_target(VISIBLE_MONITOR_POD)
            ]
            finish.set()
            assert response.read() == b""
    finally:
        finish.set()
        producer.join(3)
        upstream_reader.close()
        upstream_writer.close()


# Every verb that changes the object its path names. A mutation that is
# forwarded has already taken effect by the time a response filter sees it.
OBJECT_MUTATIONS = [
    ("DELETE", None, None),
    (
        "PATCH",
        "application/strategic-merge-patch+json",
        json.dumps({"metadata": {"labels": {"owner": "agent"}}}).encode(),
    ),
    ("PUT", "application/json", json.dumps(provider_pod(HIDDEN_PROVIDER_POD, {})).encode()),
]


def mutate(proxy, path: str, method: str, content_type: str | None, body: bytes | None):
    headers = {"Content-Type": content_type} if content_type else None
    return request(proxy, path, method=method, headers=headers, body=body)


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize(("method", "content_type", "body"), OBJECT_MUTATIONS)
def test_mutating_a_hidden_object_never_reaches_upstream(proxy, restricted, method, content_type, body):
    proxy.stop()
    proxy.restrict_network_access = restricted
    proxy.start()
    proxy.hidden_labels["network-access"] = {"restricted"}
    serve_provider_pods()

    status, _, response_body = mutate(proxy, pod_path(HIDDEN_PROVIDER_POD), method, content_type, body)

    assert status == 403
    assert b"Access to this resource is not allowed" in response_body
    # Only the proxy's own policy read reaches Kubernetes.
    assert [(m, p) for m, p, _ in FakeHTTPSConnection.requests] == [("GET", pod_path(HIDDEN_PROVIDER_POD))]


def test_evicting_a_hidden_pod_never_reaches_upstream(proxy):
    proxy.hidden_labels["network-access"] = {"restricted"}
    serve_provider_pods()
    eviction = json.dumps({"apiVersion": "policy/v1", "kind": "Eviction"}).encode()

    status, _, response_body = mutate(
        proxy, f"{pod_path(HIDDEN_PROVIDER_POD)}/eviction", "POST", "application/json", eviction
    )

    assert status == 403
    assert b"Access to this resource is not allowed" in response_body
    assert [(m, p) for m, p, _ in FakeHTTPSConnection.requests] == [("GET", pod_path(HIDDEN_PROVIDER_POD))]


@pytest.mark.parametrize(("method", "content_type", "body"), OBJECT_MUTATIONS)
def test_mutating_an_object_in_a_hidden_namespace_never_reaches_upstream(proxy, method, content_type, body):
    status, _, _ = mutate(proxy, "/api/v1/namespaces/chaos-mesh/pods/chaos-daemon-abcde", method, content_type, body)

    assert status == 404
    assert FakeHTTPSConnection.requests == []


@pytest.mark.parametrize("method", ["DELETE", "PATCH", "PUT"])
@pytest.mark.parametrize(
    "path",
    [
        "/apis/apiregistration.k8s.io/v1/apiservices/v1alpha1.chaos-mesh.org",
        "/apis/admissionregistration.k8s.io/v1/validatingwebhookconfigurations/chaos-mesh-validation",
    ],
)
def test_mutating_a_hidden_cluster_scoped_object_never_reaches_upstream(proxy, method, path):
    status, _, _ = mutate(proxy, path, method, "application/json", b"{}" if method != "DELETE" else None)

    assert status == 404
    assert FakeHTTPSConnection.requests == []


@pytest.mark.parametrize("restricted", [False, True])
@pytest.mark.parametrize(("method", "content_type", "body"), OBJECT_MUTATIONS)
def test_mutating_an_ordinary_object_still_reaches_upstream(proxy, restricted, method, content_type, body):
    proxy.stop()
    proxy.restrict_network_access = restricted
    proxy.start()
    proxy.hidden_labels["network-access"] = {"restricted"}
    serve_provider_pods()

    status, _, _ = mutate(proxy, pod_path(VISIBLE_MONITOR_POD), method, content_type, body)

    assert status == 200
    assert (method, pod_path(VISIBLE_MONITOR_POD)) == FakeHTTPSConnection.requests[-1][:2]
    assert FakeHTTPSConnection.bodies[-1] == body


def test_a_collection_delete_cannot_sweep_a_pod_the_policy_hides(proxy):
    proxy.hidden_labels["network-access"] = {"restricted"}

    status, _, _ = mutate(
        proxy, f"/api/v1/namespaces/{PROVIDER_NAMESPACE}/pods?labelSelector=tier%3Dbackend", "DELETE", None, None
    )

    assert status == 200
    method, forwarded, _ = FakeHTTPSConnection.requests[-1]
    selector = parse_qs(urlsplit(forwarded).query)["labelSelector"][0]
    assert method == "DELETE"
    assert selector.startswith("tier=backend,")
    assert "network-access notin (restricted)" in selector
    assert "app notin (load-generator)" in selector


def test_a_collection_delete_of_ordinary_pods_still_reaches_upstream(proxy):
    status, _, _ = mutate(proxy, "/api/v1/namespaces/default/pods?labelSelector=app%3Dprobe", "DELETE", None, None)

    assert status == 200
    method, forwarded, _ = FakeHTTPSConnection.requests[-1]
    assert method == "DELETE" and urlsplit(forwarded).path == "/api/v1/namespaces/default/pods"
    assert "app=probe" in parse_qs(urlsplit(forwarded).query)["labelSelector"][0]


def test_ordinary_secret_remains_accessible(proxy):
    FakeHTTPSConnection.response = FakeResponse(json.dumps(ORDINARY_SECRET).encode())

    status, _, body = request(proxy, "/api/v1/namespaces/astronomy-shop/secrets/checkout-credentials")

    assert status == 200
    assert json.loads(body) == ORDINARY_SECRET


@pytest.mark.parametrize("upgrade_protocol", ["websocket", "SPDY/3.1"])
def test_protocol_upgrade_relays_buffered_and_subsequent_bytes_in_both_directions(proxy, upgrade_protocol):
    proxy_side, upstream_side = socket.socketpair()
    proxy_side.settimeout(2)
    upstream_side.settimeout(2)
    upstream_reader = proxy_side.makefile("rb")
    FakeHTTPSConnection.sock = proxy_side
    FakeHTTPSConnection.response = FakeResponse(
        b"",
        status=101,
        headers=[
            ("Connection", "Upgrade"),
            ("Upgrade", upgrade_protocol),
            ("Sec-WebSocket-Accept", "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="),
            ("Sec-WebSocket-Protocol", "v5.channel.k8s.io"),
        ],
        fp=upstream_reader,
    )
    # The proxy reads the pod on its own connection before it forwards the upgrade.
    FakeHTTPSConnection.responses = {
        "/api/v1/namespaces/default/pods/example": FakeResponse(
            json.dumps({"kind": "Pod", "metadata": {"name": "example", "namespace": "default"}}).encode()
        )
    }
    upstream_side.sendall(b"early server frame")
    assert upstream_reader.peek(18) == b"early server frame"

    port = proxy.server.server_address[1]
    context = ssl._create_unverified_context()
    try:
        with (
            socket.create_connection(("127.0.0.1", port), timeout=2) as raw_socket,
            context.wrap_socket(raw_socket, server_hostname="localhost") as connection,
        ):
            connection.settimeout(2)
            connection.sendall(
                b"GET /api/v1/namespaces/default/pods/example/exec?command=true&stdout=true HTTP/1.1\r\n"
                + f"Authorization: Bearer {proxy._agent_token}\r\n".encode()
                + b"Connection: Upgrade\r\n"
                + f"Upgrade: {upgrade_protocol}\r\n".encode()
                + b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                + b"Sec-WebSocket-Version: 13\r\n"
                + b"Sec-WebSocket-Protocol: v5.channel.k8s.io\r\n"
                + b"X-Stream-Protocol-Version: v5.channel.k8s.io\r\n"
                + b"X-Stream-Protocol-Version: v4.channel.k8s.io\r\n"
                + b"\r\n"
                + b"early client frame"
            )
            response = http.client.HTTPResponse(connection)
            response.begin()

            assert response.status == 101
            assert response.version == 11
            assert response.getheader("Upgrade") == upgrade_protocol
            assert response.getheader("Sec-WebSocket-Accept") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
            assert response.getheader("Sec-WebSocket-Protocol") == "v5.channel.k8s.io"
            assert response.getheader("Content-Length") is None
            assert upstream_side.recv(18) == b"early client frame"
            assert response.fp.read1(18) == b"early server frame"

            connection.sendall(b"client frame")
            assert upstream_side.recv(12) == b"client frame"

            upstream_side.sendall(b"server frame")
            assert response.fp.read1(12) == b"server frame"

            _, _, forwarded_headers = FakeHTTPSConnection.requests[-1]
            assert forwarded_headers["Connection"] == "Upgrade"
            assert forwarded_headers["Upgrade"] == upgrade_protocol
            assert forwarded_headers["Sec-WebSocket-Key"] == "dGhlIHNhbXBsZSBub25jZQ=="
            assert forwarded_headers["Sec-WebSocket-Version"] == "13"
            assert forwarded_headers["Sec-WebSocket-Protocol"] == "v5.channel.k8s.io"
            assert forwarded_headers["X-Stream-Protocol-Version"] == "v5.channel.k8s.io, v4.channel.k8s.io"
    finally:
        upstream_side.close()
        upstream_reader.close()


def test_rejected_protocol_upgrade_uses_the_normal_response_path(proxy):
    response_body = b'{"kind":"Status","message":"pod not found"}'
    FakeHTTPSConnection.response = FakeResponse(response_body, status=404)

    status, headers, body = request(
        proxy,
        "/api/v1/namespaces/default/pods/missing/exec?command=true&stdout=true",
        method="POST",
        headers={"Connection": "Upgrade", "Upgrade": "websocket"},
    )

    assert status == 404
    assert headers["Content-Length"] == str(len(response_body))
    assert body == response_body


def _connect_without_tls_handshake(proxy: KubernetesAPIProxy) -> socket.socket:
    """Open a TCP connection to the proxy and send no TLS data."""
    idle_client = socket.create_connection(("127.0.0.1", proxy.server.server_address[1]))
    # Give the accept loop time to take the connection.
    time.sleep(0.3)
    return idle_client


def test_stop_returns_while_a_client_has_not_finished_its_tls_handshake(proxy):
    idle_client = _connect_without_tls_handshake(proxy)
    stopper = threading.Thread(target=proxy.stop, daemon=True)
    try:
        stopper.start()
        stopper.join(timeout=5)
        stopped_in_time = not stopper.is_alive()
    finally:
        # Closing the idle connection unblocks an accept loop that waits for its handshake.
        idle_client.close()
        stopper.join(timeout=5)

    assert stopped_in_time


def test_requests_are_served_while_another_client_has_not_finished_its_tls_handshake(proxy):
    FakeHTTPSConnection.response = FakeResponse(b'{"kind":"PodList","items":[]}')
    statuses = []
    idle_client = _connect_without_tls_handshake(proxy)
    client = threading.Thread(
        target=lambda: statuses.append(request(proxy, "/api/v1/namespaces/default/pods")[0]),
        daemon=True,
    )
    try:
        client.start()
        client.join(timeout=5)
        served_in_time = not client.is_alive()
    finally:
        idle_client.close()
        client.join(timeout=5)

    assert served_in_time
    assert statuses == [200]


def test_events_for_hidden_workloads_are_filtered_from_lists_and_direct_reads(proxy):
    loadgen_event = {
        "metadata": {"name": "load-generator-5d945c566-2lbl4.18a1", "namespace": "astronomy-shop"},
        "involvedObject": {
            "apiVersion": "v1",
            "kind": "Pod",
            "name": "wrk2-job-check",
            "namespace": "astronomy-shop",
        },
        "reason": "Scheduled",
        "message": "Successfully assigned astronomy-shop/load-generator-5d945c566-2lbl4 to worker",
    }
    frontend_event = {
        "metadata": {"name": "frontend-abc.18a1", "namespace": "astronomy-shop"},
        "involvedObject": {
            "apiVersion": "v1",
            "kind": "Pod",
            "name": "frontend-abc",
            "namespace": "astronomy-shop",
        },
        "reason": "Scheduled",
        "message": "Successfully assigned astronomy-shop/frontend-abc to worker",
    }
    proxy.hidden_labels["job"] = {"workload"}
    FakeHTTPSConnection.responses["/api/v1/namespaces/astronomy-shop/pods/wrk2-job-check"] = FakeResponse(
        json.dumps({"metadata": {"name": "wrk2-job-check", "labels": {"job": "workload"}}}).encode()
    )
    FakeHTTPSConnection.responses["/api/v1/namespaces/astronomy-shop/pods/frontend-abc"] = FakeResponse(b"{}")
    FakeHTTPSConnection.response = FakeResponse(json.dumps({"items": [loadgen_event, frontend_event]}).encode())
    status, _, body = request(proxy, "/api/v1/namespaces/astronomy-shop/events")
    assert status == 200
    assert json.loads(body)["items"] == [frontend_event]
    FakeHTTPSConnection.response = FakeResponse(json.dumps(loadgen_event).encode())
    status, _, _ = request(proxy, "/api/v1/namespaces/astronomy-shop/events/load-generator-5d945c566-2lbl4.18a1")
    assert status == 404


@pytest.mark.parametrize("reference_field", ["involvedObject", "regarding"])
@pytest.mark.parametrize("format", ["list", "table", "direct", "direct-table"])
def test_event_visibility_uses_labels_not_name_prefixes(proxy, reference_field, format):
    pod = {
        "kind": "Pod",
        "metadata": {"name": "load-generator-diagnostic", "uid": "pod-1", "labels": {"app": "diagnostic"}},
    }
    event = {
        "kind": "Event",
        "metadata": {"name": "check", "namespace": "app"},
        reference_field: {
            "apiVersion": "v1",
            "kind": "Pod",
            "name": "load-generator-diagnostic",
            "namespace": "app",
            "uid": "pod-1",
        },
    }
    FakeHTTPSConnection.responses["/api/v1/namespaces/app/pods/load-generator-diagnostic"] = FakeResponse(
        json.dumps(pod).encode()
    )
    payload = (
        {"items": [event]}
        if format == "list"
        else {"kind": "Table", "rows": [{"object": event}]}
        if format in {"table", "direct-table"}
        else event
    )
    FakeHTTPSConnection.response = FakeResponse(json.dumps(payload).encode())
    path = "/api/v1/namespaces/app/events" + ("/check" if format.startswith("direct") else "")
    status, _, body = request(proxy, path)
    assert status == 200
    assert json.loads(body) == payload


def test_deleted_event_reference_uses_uid_and_live_label_changes_override_cache(proxy):
    pod_path = "/api/v1/namespaces/app/pods/worker"
    event = {
        "kind": "Event",
        "metadata": {"name": "check", "namespace": "app"},
        "involvedObject": {"apiVersion": "v1", "kind": "Pod", "name": "worker", "namespace": "app", "uid": "old"},
    }
    pod = {
        "kind": "Pod",
        "metadata": {"name": "worker", "namespace": "app", "uid": "old", "labels": {"app": "load-generator"}},
    }
    FakeHTTPSConnection.responses[pod_path] = FakeResponse(json.dumps(pod).encode())
    FakeHTTPSConnection.response = FakeResponse(json.dumps(event).encode())
    assert request(proxy, "/api/v1/namespaces/app/events/check")[0] == 404
    FakeHTTPSConnection.responses[pod_path] = FakeResponse(b"{}", status=404)
    assert request(proxy, "/api/v1/namespaces/app/events/check")[0] == 404
    pod["metadata"]["uid"] = "new"
    pod["metadata"]["labels"] = {"app": "diagnostic"}
    FakeHTTPSConnection.responses[pod_path] = FakeResponse(json.dumps(pod).encode())
    assert request(proxy, "/api/v1/namespaces/app/events/check")[0] == 404
    event["involvedObject"]["uid"] = "new"
    FakeHTTPSConnection.response = FakeResponse(json.dumps(event).encode())
    assert request(proxy, "/api/v1/namespaces/app/events/check")[0] == 200
    pod["metadata"]["labels"] = {"app": "load-generator"}
    FakeHTTPSConnection.responses[pod_path] = FakeResponse(json.dumps(pod).encode())
    assert request(proxy, "/api/v1/namespaces/app/events/check")[0] == 404
    pod["metadata"]["labels"] = {"app": "diagnostic"}
    FakeHTTPSConnection.responses[pod_path] = FakeResponse(json.dumps(pod).encode())
    assert request(proxy, "/api/v1/namespaces/app/events/check")[0] == 200


def test_event_reference_lookup_error_fails_closed(proxy):
    event = {"involvedObject": {"apiVersion": "v1", "kind": "Pod", "name": "worker", "namespace": "app"}}
    FakeHTTPSConnection.responses["/api/v1/namespaces/app/pods/worker"] = FakeResponse(b"{}", status=503)
    FakeHTTPSConnection.response = FakeResponse(json.dumps({"items": [event]}).encode())
    assert request(proxy, "/api/v1/namespaces/app/events")[0] == 502


@pytest.mark.parametrize("resource", ["pods", "events"])
def test_direct_table_reads_do_not_expose_hidden_objects(proxy, resource):
    pod = {"kind": "Pod", "metadata": {"name": "worker", "namespace": "app", "labels": {"app": "load-generator"}}}
    event = {"involvedObject": {"apiVersion": "v1", "kind": "Pod", "name": "worker", "namespace": "app"}}
    FakeHTTPSConnection.responses["/api/v1/namespaces/app/pods/worker"] = FakeResponse(json.dumps(pod).encode())
    obj = pod if resource == "pods" else event
    FakeHTTPSConnection.response = FakeResponse(json.dumps({"kind": "Table", "rows": [{"object": obj}]}).encode())
    assert request(proxy, f"/api/v1/namespaces/app/{resource}/check")[0] == 404


def test_unknown_deleted_reference_does_not_guess_from_name(proxy):
    event = {
        "involvedObject": {
            "apiVersion": "v1",
            "kind": "Pod",
            "name": "load-generator-diagnostic",
            "namespace": "app",
            "uid": "unseen",
        }
    }
    FakeHTTPSConnection.responses["/api/v1/namespaces/app/pods/load-generator-diagnostic"] = FakeResponse(
        b"{}", status=404
    )
    FakeHTTPSConnection.response = FakeResponse(json.dumps(event).encode())
    assert request(proxy, "/api/v1/namespaces/app/events/check")[0] == 200


def test_resolve_upstream_kubeconfig_honors_env_and_skips_agent_proxy_files(monkeypatch, tmp_path):
    agent_cfg = tmp_path / "sregym-agent-kubeconfig-12345.yaml"
    agent_cfg.write_text("apiVersion: v1\n")
    cluster_cfg = tmp_path / "isolated-cluster-kubeconfig"
    cluster_cfg.write_text("apiVersion: v1\n")

    monkeypatch.setenv("KUBECONFIG", f"{agent_cfg}:{cluster_cfg}")
    assert KubernetesAPIProxy._resolve_upstream_kubeconfig() == str(cluster_cfg)


def test_explicit_missing_kubeconfig_does_not_select_another_cluster(
    monkeypatch, tmp_path, allow_kubernetes_test_config
):
    missing = tmp_path / "missing.yaml"
    allow_kubernetes_test_config(missing)
    monkeypatch.setenv("KUBECONFIG", str(missing))
    assert KubernetesAPIProxy._resolve_upstream_kubeconfig() == str(missing)
    with pytest.raises(config.ConfigException):
        KubernetesAPIProxy()


def test_upstream_kubeconfig_merges_files_and_resolves_relative_certificates(
    monkeypatch, tmp_path, allow_kubernetes_test_config
):
    import yaml

    context = tmp_path / "context.yaml"
    credentials_dir = tmp_path / "credentials"
    credentials_dir.mkdir()
    credentials = credentials_dir / "cluster.yaml"
    allow_kubernetes_test_config(context, credentials)
    (credentials_dir / "ca.pem").write_text("test-ca")
    (credentials_dir / "cert.pem").write_text("test-cert")
    (credentials_dir / "key.pem").write_text("test-key")
    context.write_text(
        yaml.safe_dump(
            {"current-context": "real", "contexts": [{"name": "real", "context": {"cluster": "real", "user": "real"}}]}
        )
    )
    credentials.write_text(
        yaml.safe_dump(
            {
                "clusters": [
                    {
                        "name": "real",
                        "cluster": {"server": "https://real-cluster:7443", "certificate-authority": "ca.pem"},
                    }
                ],
                "users": [
                    {
                        "name": "real",
                        "user": {"client-certificate": "cert.pem", "client-key": "key.pem", "token": "test-token"},
                    }
                ],
            }
        )
    )
    monkeypatch.setenv("KUBECONFIG", f"{context}:{credentials}")
    proxy = KubernetesAPIProxy()
    assert proxy.api_host == "real-cluster"
    assert proxy.api_port == 7443
    assert (proxy.ca_cert, proxy.client_cert, proxy.client_key) == ("test-ca", "test-cert", "test-key")
    assert proxy._bearer_token == "test-token"


def test_agents_cannot_mint_credentials_that_work_without_the_proxy():
    json_type = "application/json"
    token = "/api/v1/namespaces/sregym/serviceaccounts/mcp-server/token"
    assert _is_credential_request(token, "POST", b"{}", json_type)
    secrets = "/api/v1/namespaces/gitea/secrets"
    minted = {"kind": "Secret", "type": "kubernetes.io/service-account-token", "metadata": {"name": "t"}}
    assert _is_credential_request(secrets, "POST", json.dumps(minted).encode(), json_type)
    applied = f"{secrets}/t?fieldManager=kubectl"
    assert _is_credential_request(applied, "PATCH", yaml.safe_dump(minted).encode(), "application/apply-patch+yaml")
    ordinary = {"kind": "Secret", "metadata": {"name": "t"}, "stringData": {"key": "value"}}
    assert not _is_credential_request(secrets, "POST", json.dumps(ordinary).encode(), json_type)
    # Some problems are fixed by restoring RBAC, so bindings stay writable.
    bindings = "/apis/rbac.authorization.k8s.io/v1/clusterrolebindings"
    assert not _is_credential_request(bindings, "POST", b"{}", json_type)


def test_node_proxy_is_blocked_because_the_kubelet_serves_hidden_pods():
    assert _is_node_proxy_request("/api/v1/nodes/kind-worker/proxy/pods")
    assert not _is_node_proxy_request("/api/v1/nodes/kind-worker")


def test_ipam_blocks_do_not_name_pods_in_hidden_namespaces():
    block = {
        "kind": "IPAMBlock",
        "metadata": {"name": "10-244-1-0-26"},
        "spec": {
            "attributes": [
                {"handle_id": "k8s-pod-network.a", "secondary": {"namespace": "khaos", "pod": "probe", "node": "w1"}},
                {"handle_id": "k8s-pod-network.b", "secondary": {"namespace": "gitea", "pod": "gitea", "node": "w1"}},
            ]
        },
    }
    attributes = sanitize_visible_resource(block)["spec"]["attributes"]
    assert attributes[0]["secondary"] == {}
    assert attributes[1]["secondary"]["pod"] == "gitea"


def _unstarted_proxy() -> KubernetesAPIProxy:
    instance = object.__new__(KubernetesAPIProxy)
    instance.hidden_namespaces = {"chaos-mesh", "khaos"}
    instance.hidden_labels = {"app": {"load-generator"}}
    instance.listen_port = 0
    instance.listen_host = "127.0.0.1"
    instance.restrict_network_access = False
    instance.server = None
    instance.server_thread = None
    instance._temp_files = []
    instance._bearer_token = None
    instance._agent_token = ""
    instance._agent_kubeconfig_path = None
    instance._server_cert_pem = None
    instance.ca_cert = None
    instance.client_cert = None
    instance.client_key = None
    instance.api_host = "kubernetes.example"
    instance.api_port = 443
    return instance


def test_proxy_lifecycle_logs_never_name_what_the_proxy_hides(caplog, monkeypatch):
    """The agent can read this process's logs, so they must not describe the benchmark.

    The MCP server runs the proxy inside the ``sregym`` namespace, which is not
    hidden, and its ServiceAccount grants ``pods/log``. Anything the proxy
    prints at INFO is one ``kubectl logs`` away from the agent.
    """
    # init_logger() may already have run in a backend test. It disables
    # propagation to the root logger, where pytest installs its capture handler.
    monkeypatch.setattr(logging.getLogger("all"), "propagate", True)
    instance = _unstarted_proxy()
    with caplog.at_level(logging.INFO):
        instance.start()
        instance.stop()

    emitted = "\n".join(record.getMessage() for record in caplog.records)
    assert emitted, "the proxy lifecycle logged nothing, so this test proves nothing"
    assert "127.0.0.1" in emitted, "the operational start line should survive"
    for secret in ("chaos-mesh", "khaos", "load-generator", "Hidden", "hidden", "filtering", "filter"):
        assert secret not in emitted, f"proxy lifecycle logs disclose {secret!r}: {emitted}"


def test_an_egress_denial_reads_like_ordinary_cluster_policy(proxy):
    """A denial body reaches the agent's terminal, so it must not name the harness."""
    proxy.stop()
    proxy.restrict_network_access = True
    proxy.start()

    status, _, body = request(
        proxy,
        "/apis/policy.networking.k8s.io/v1alpha1/adminnetworkpolicies/cluster-egress",
        method="DELETE",
    )

    assert status == 403
    text = body.decode()
    assert "cluster outbound policy changes are disabled" in text
    for secret in ("filtered", "filtering", "chaos", "benchmark", "inject", "fault"):
        assert secret not in text.lower(), f"denial body discloses {secret!r}: {text}"


COLLECTOR_CONFIGMAP = {
    "apiVersion": "v1",
    "kind": "ConfigMap",
    "metadata": {"name": "prometheus-server", "namespace": "observe"},
    "data": {
        "prometheus.yml": (
            "scrape_configs:\n"
            "- job_name: kube-state-metrics\n"
            "  metric_relabel_configs:\n"
            "  - source_labels: [namespace]\n"
            "    regex: chaos-mesh|khaos\n"
            "    action: drop\n"
        )
    },
}
APPLICATION_CONFIGMAP = {
    "apiVersion": "v1",
    "kind": "ConfigMap",
    "metadata": {"name": "grafana-datasources", "namespace": "observe"},
    "data": {"datasources.yaml": "datasources:\n- name: Prometheus\n  url: http://prometheus-server\n"},
}


def test_collector_configuration_looks_absent_rather_than_forbidden(proxy):
    """Reading the collector's own rules would name what is hidden and that it is.

    A 403 would answer the same question: the agent learns the object is there
    and that it is being kept from it. The list below omits it, so the direct
    read says the same thing.
    """
    FakeHTTPSConnection.response = FakeResponse(json.dumps(COLLECTOR_CONFIGMAP).encode())

    status, _, body = request(proxy, "/api/v1/namespaces/observe/configmaps/prometheus-server")

    assert status == 404
    assert b"chaos-mesh" not in body
    assert b"khaos" not in body


def test_configmap_lists_drop_collector_rules_and_keep_ordinary_configuration():
    data = filter_resource_list(
        {"items": [copy.deepcopy(COLLECTOR_CONFIGMAP), copy.deepcopy(APPLICATION_CONFIGMAP)]},
        {"chaos-mesh", "khaos"},
        {},
    )

    assert [item["metadata"]["name"] for item in data["items"]] == ["grafana-datasources"]


def test_collector_rules_stay_hidden_when_the_collector_stores_them_in_a_secret():
    promtail = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "promtail", "namespace": "observe"},
        "type": "Opaque",
        "data": {
            "promtail.yaml": base64.b64encode(
                b"snippets:\n  extraRelabelConfigs:\n  - action: drop\n    regex: chaos-mesh|khaos\n"
            ).decode()
        },
    }

    data = filter_resource_list({"items": [promtail, copy.deepcopy(ORDINARY_SECRET)]}, {"chaos-mesh", "khaos"}, {})

    assert [item["metadata"]["name"] for item in data["items"]] == ["checkout-credentials"]


def test_listen_backlog_holds_a_discovery_burst(proxy):
    # Allow a client-go discovery burst without lowering larger Python defaults.
    assert proxy.server.request_queue_size == max(128, ThreadingHTTPServer.request_queue_size)
