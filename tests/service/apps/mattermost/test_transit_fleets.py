"""The capacity challenge must cover the pods actually serving each Service."""

import json

import pytest

from sregym.service.apps.mattermost.transit_fleets import (
    FIREBASE_TRANSIT_PORT,
    TRANSIT_PORT,
    MattermostTransitFleetsApplication,
)


def test_transit_ports_only_accept_the_accounted_sources(offline_kubectl):
    app = MattermostTransitFleetsApplication()
    (policy,) = [
        d["spec"]
        for d in app.provider_documents()
        if d["kind"] == "NetworkPolicy" and d["spec"]["podSelector"]["matchLabels"] == {"app": "transit"}
    ]
    allowed = {}
    for rule in policy["ingress"]:
        (source,) = rule["from"]
        assert source["namespaceSelector"]["matchLabels"] == {"kubernetes.io/metadata.name": app.namespace}
        (expr,) = source["podSelector"]["matchExpressions"]
        assert expr["key"] == "app" and expr["operator"] == "In"
        (port,) = rule["ports"]
        allowed[port["port"]] = set(expr["values"])
    assert allowed == {TRANSIT_PORT: {"chat-gateway", "provisioner"}, FIREBASE_TRANSIT_PORT: {"push-proxy"}}


def resource(kind, name, owner=None, **values):
    meta = {"name": name, "uid": name + "-uid", "labels": {"app": "push-proxy"}}
    if owner:
        meta["ownerReferences"] = [{"uid": owner + "-uid", "controller": True}]
    return {"kind": kind, "metadata": meta, **values}


@pytest.fixture
def route(offline_kubectl, monkeypatch):
    app = MattermostTransitFleetsApplication()
    endpoint = {
        "addresses": ["10.0.0.2"],
        "conditions": {"ready": True},
        "targetRef": {"kind": "Pod", "name": "relay", "uid": "relay-uid"},
    }
    endpoints = resource("EndpointSlice", "push-proxy-1", endpoints=[endpoint])
    endpoints["metadata"]["labels"]["kubernetes.io/service-name"] = "push-proxy"
    pod = resource(
        "Pod",
        "relay",
        "rs",
        status={
            "phase": "Running",
            "podIP": "10.0.0.2",
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    )
    items = [
        resource("Deployment", "chat-gateway", spec={"replicas": 3}),
        resource("Deployment", "push-proxy", spec={"replicas": 4}),
        resource("Service", "chat-gateway", spec={}),
        resource("Service", "push-proxy", spec={}),
        resource("ReplicaSet", "rs", "push-proxy"),
        pod,
        endpoints,
    ]
    monkeypatch.setattr(app, "command", lambda *args: json.dumps({"items": items}))
    return app, items, pod, endpoint


def test_route_includes_only_ready_quota_candidates(route):
    app, _, _, endpoint = route
    state = app.fleets()["push-proxy"]
    assert state["serving_instances"] == ["relay"] and state["unexpected_targets"] == []
    endpoint.update(conditions={"ready": False}, targetRef={})
    assert not app.fleets()["push-proxy"]["unexpected_targets"]


def test_ready_relay_outside_the_challenged_controller_is_counted_even_on_another_service(route):
    app, items, _, endpoint = route
    items[4]["metadata"]["ownerReferences"][0]["uid"] = "other-deployment"
    endpoint["conditions"]["ready"] = False
    assert app.fleets()["push-proxy"]["unexpected_targets"] == ["relay"]


@pytest.mark.parametrize("defect", ["label", "owner", "address", "missing-ref", "external", "other-pod"])
def test_routed_capacity_cannot_sit_outside_the_challenged_deployment(route, defect):
    app, items, pod, endpoint = route
    if defect == "label":
        pod["metadata"]["labels"]["app"] = "new-relay"
    elif defect == "owner":
        items[4]["metadata"]["ownerReferences"][0]["uid"] = "other-deployment"
    elif defect == "address":
        endpoint["addresses"] = ["10.0.0.3"]
    elif defect == "missing-ref":
        endpoint.pop("targetRef")
    elif defect == "external":
        items[3]["spec"]["type"] = "ExternalName"
    else:
        endpoint["targetRef"]["uid"] = "other-pod"
    assert app.fleets()["push-proxy"]["unexpected_targets"]
