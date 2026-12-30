"""Check the instances that reach the provider, not the first hop of a Service."""

import json

import pytest

from sregym.service.apps.mattermost.runtime import compute
from sregym.service.apps.mattermost.transit_fleets import (
    FIREBASE_TRANSIT_PORT,
    REGISTRATION_PORT,
    TRANSIT_PORT,
    MattermostTransitFleetsApplication,
)


def test_transit_ports_only_accept_the_accounted_sources(offline_kubectl):
    app = MattermostTransitFleetsApplication()
    policies = {d["metadata"]["name"]: d["spec"] for d in app.provider_documents() if d["kind"] == "NetworkPolicy"}
    allowed = {}
    for rule in policies["transit-ingress"]["ingress"]:
        (source,) = rule["from"]
        assert source["namespaceSelector"]["matchLabels"] == {"kubernetes.io/metadata.name": app.namespace}
        (expr,) = source["podSelector"]["matchExpressions"]
        assert expr["key"] == "app" and expr["operator"] == "In"
        (port,) = rule["ports"]
        allowed[port["port"]] = set(expr["values"])
    assert allowed == {
        TRANSIT_PORT: {"chat-gateway"},
        FIREBASE_TRANSIT_PORT: {"push-proxy"},
        REGISTRATION_PORT: {"provisioner"},
    }
    ingress = policies["compute-ingress"]["ingress"]
    assert {r["ports"][0]["port"]: r["from"] for r in ingress if r["ports"][0]["port"] != 8080} == {
        8081: [{"podSelector": {"matchLabels": {"app": "transit"}}}]
    }


def resource(kind, name, owner=None, **values):
    meta = {"name": name, "uid": name + "-uid", "labels": {"app": "push-proxy"}}
    if owner:
        meta["ownerReferences"] = [{"uid": owner + "-uid", "controller": True}]
    return {"kind": kind, "metadata": meta, **values}


@pytest.fixture
def fleet():
    pod = resource(
        "Pod",
        "relay",
        "rs",
        status={"phase": "Running", "podIP": "10.0.0.2", "conditions": [{"type": "Ready", "status": "True"}]},
    )
    deployments = [resource("Deployment", group, spec={"replicas": 3}) for group in ("chat-gateway", "push-proxy")]
    replicasets = [resource("ReplicaSet", "rs", "push-proxy")]
    return deployments, replicasets, [pod]


def test_service_can_route_through_an_intermediary(fleet, offline_kubectl, monkeypatch):
    app = MattermostTransitFleetsApplication()
    deployments, replicasets, pods = fleet
    router = resource("Pod", "router", "other-rs", status={**pods[0]["status"], "podIP": "10.0.0.3"})
    router["metadata"]["labels"]["app"] = "router"
    pods.append(router)
    service = resource("Service", "push-proxy", spec={"selector": {"app": "router"}})
    endpoints = resource(
        "EndpointSlice",
        "push-proxy-1",
        endpoints=[{"addresses": ["10.0.0.3"], "targetRef": {"kind": "Pod", "name": "router", "uid": "router-uid"}}],
    )
    endpoints["metadata"]["labels"]["kubernetes.io/service-name"] = "push-proxy"

    def get(_, kinds, *args):
        items = [*deployments, *replicasets, *pods, service, endpoints]
        return json.dumps({"items": [item for item in items if item["kind"].lower() + "s" in kinds.split(",")]})

    monkeypatch.setattr(app, "command", get)
    assert app.fleets()["push-proxy"]["serving_instances"] == ["relay"]
    assert compute.fleet_sources(deployments, replicasets, pods, {"relay"}) == ({"10.0.0.2": "relay-uid"}, [])


@pytest.mark.parametrize(
    "defect", ["unregistered", "wrong-controller", "wrong-group", "terminating", "unready", "no-ip"]
)
def test_only_challenged_running_capacity_can_reach_transit(fleet, defect):
    deployments, replicasets, pods = fleet
    running = {"relay"}
    if defect == "unregistered":
        running.clear()
    elif defect == "wrong-controller":
        replicasets[0]["metadata"]["ownerReferences"][0]["uid"] = "other-deployment"
    elif defect == "wrong-group":
        pods[0]["metadata"]["labels"]["app"] = "chat-gateway"
    elif defect == "terminating":
        pods[0]["metadata"]["deletionTimestamp"] = "now"
    elif defect == "unready":
        pods[0]["status"]["conditions"][0]["status"] = "False"
    else:
        pods[0]["status"].pop("podIP")
    addresses, unowned = compute.fleet_sources(deployments, replicasets, pods, running)
    assert not addresses
    assert unowned == (["relay"] if defect in {"wrong-controller", "wrong-group"} else [])


def test_booting_instance_uses_quota_but_cannot_carry_traffic():
    now = [0]
    inventory = compute.Inventory(1, boot_seconds=60, clock=lambda: now[0])
    assert inventory.launch("relay") and inventory.launch("extra")
    assert inventory.running() == set()
    now[0] = 60
    assert inventory.running() == {"relay"}
    inventory.reconcile({})
    assert not inventory.running()


def test_reused_name_does_not_transfer_a_running_slot_to_a_different_pod():
    now = [0]
    inventory = compute.Inventory(1, boot_seconds=60, clock=lambda: now[0])
    inventory.launch("relay")
    inventory.reconcile({"relay": "old"})
    now[0] = 60
    inventory.reconcile(None)
    assert inventory.running() == {"relay"}
    assert inventory.launch("another")
    inventory.reconcile({"relay": "new"})
    assert not inventory.running()
    assert "pending" in inventory.launch("relay")


def test_replica_sets_from_a_rolling_update_share_one_deployment(fleet):
    deployments, replicasets, pods = fleet
    replicasets.append(resource("ReplicaSet", "next", "push-proxy"))
    pods.append(resource("Pod", "new", "next", status={**pods[0]["status"], "podIP": "10.0.0.9"}))
    sources, unowned = compute.fleet_sources(deployments, replicasets, pods, {"relay", "new"})
    assert sources == {"10.0.0.2": "relay-uid", "10.0.0.9": "new-uid"}
    assert not unowned


def test_transit_uses_private_inventory_without_a_kubernetes_token(offline_kubectl):
    app = MattermostTransitFleetsApplication()
    pods = {
        d["metadata"]["name"]: d["spec"]["template"]["spec"]
        for d in app.provider_documents()
        if d["kind"] == "Deployment"
    }
    assert pods["transit"]["automountServiceAccountToken"] is False
    assert pods["compute"]["serviceAccountName"] == "compute"
    role, binding = app.inventory_rbac()
    assert [s["name"] for s in binding["subjects"]] == ["compute"]
    assert all(rule["verbs"] == ["list"] for rule in role["rules"])
    assert {resource for rule in role["rules"] for resource in rule["resources"]} == {
        "pods",
        "replicasets",
        "deployments",
    }
