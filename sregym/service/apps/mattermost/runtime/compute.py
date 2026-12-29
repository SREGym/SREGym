"""The provider's instance inventory, with an account-wide instance quota.

Launching an instance takes a place under the quota, and the place is held for
as long as the instance exists, whether or not it ever serves: the provider
neither knows nor cares whether the customer finished configuring it. A new
instance is pending while it boots, and is running only after that. A place
comes back only when the instance is gone, which the inventory learns by
listing the customer's instances (gateway pods) through the Kubernetes API.

The quota is read from a local file that only the provider (the harness,
through ``kubectl exec``) writes, and counters are published the same way.
"""

import json
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

STATE = Path(os.environ.get("COMPUTE_STATE", "/run/compute"))
INITIAL_QUOTA = int(os.environ.get("COMPUTE_QUOTA", "20"))
NAMESPACE = os.environ.get("COMPUTE_NAMESPACE", "mattermost")
FLEETS = os.environ.get("COMPUTE_FLEETS", "chat-gateway,push-proxy").split(",")
RECONCILE_SECONDS = float(os.environ.get("COMPUTE_RECONCILE_SECONDS", "5"))
BOOT_SECONDS = float(os.environ.get("COMPUTE_BOOT_SECONDS", "0"))
API = "https://kubernetes.default.svc"
ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")


class Inventory:
    def __init__(self, quota, boot_seconds=0.0, clock=time.monotonic):
        self.quota = quota
        self.boot_seconds = boot_seconds
        self.clock = clock
        self.instances = {}
        self.uids = {}
        self.refused = 0
        self.lock = threading.Lock()

    def in_use(self):
        with self.lock:
            return len(self.instances)

    def launch(self, instance):
        """None when the instance is running, otherwise why it is not."""
        with self.lock:
            if instance not in self.instances:
                if len(self.instances) >= self.quota:
                    self.refused += 1
                    return f"instance quota exceeded: {len(self.instances)} of {self.quota} instances in use"
                self.instances[instance] = self.clock()
            if self.clock() - self.instances[instance] < self.boot_seconds:
                return f"instance {instance} is pending"
            return None

    def running(self):
        with self.lock:
            now = self.clock()
            return {name for name, started in self.instances.items() if now - started >= self.boot_seconds}

    def reconcile(self, live):
        """Keep quota on lookup failure. A new pod with the same name must boot again."""
        if live is None:
            return
        with self.lock:
            for name in list(self.instances):
                if name not in live or self.uids.get(name, live[name]) != live[name]:
                    del self.instances[name]
            self.uids = live


def credentials():
    token = (ACCOUNT / "token").read_text()
    return token, ssl.create_default_context(cafile=str(ACCOUNT / "ca.crt"))


def live_fleets():
    token, context = credentials()

    def items(path):
        request = Request(f"{API}/{path}", headers={"Authorization": f"Bearer {token}"})
        with urlopen(request, timeout=3, context=context) as response:
            return json.loads(response.read())["items"]

    apps = f"apis/apps/v1/namespaces/{NAMESPACE}"
    query = urllib.parse.urlencode({"labelSelector": f"app in ({','.join(FLEETS)})"})
    return (
        items(f"{apps}/deployments"),
        items(f"{apps}/replicasets"),
        items(f"api/v1/namespaces/{NAMESPACE}/pods?{query}"),
    )


def owner(resource):
    return next((o["uid"] for o in resource["metadata"].get("ownerReferences", []) if o.get("controller")), None)


def fleet_sources(deployments, replicasets, pods, running):
    """Only running instances controlled by the fleet that will undergo instance loss."""
    groups = {d["metadata"]["uid"]: d["metadata"]["name"] for d in deployments}
    controllers = {rs["metadata"]["uid"]: groups.get(owner(rs)) for rs in replicasets}
    sources, unowned = {}, []
    for pod in pods:
        meta, status = pod["metadata"], pod.get("status", {})
        if meta.get("labels", {}).get("app") not in FLEETS:
            continue
        if meta.get("deletionTimestamp") or status.get("phase") != "Running":
            continue
        if not any(c["type"] == "Ready" and c["status"] == "True" for c in status.get("conditions", [])):
            continue
        if controllers.get(owner(pod)) != meta["labels"]["app"]:
            unowned.append(meta["name"])
        elif meta["name"] in running and (address := status.get("podIP")):
            sources[address] = meta["uid"]
    return sources, unowned


inventory = Inventory(INITIAL_QUOTA, BOOT_SECONDS)
sources = {}


def read_quota(default):
    try:
        return int(float((STATE / "quota").read_text().strip()))
    except (OSError, ValueError):
        return default


def maintain():
    global sources
    while True:
        inventory.quota = read_quota(inventory.quota)
        try:
            deployments, replicasets, pods = live_fleets()
        except (OSError, ValueError, KeyError) as exc:
            print(f"inventory unavailable: {exc}", flush=True)
            if not isinstance(exc, urllib.error.HTTPError) or exc.code != 403:
                # Allow brief outages without refreshing stale evidence.
                time.sleep(RECONCILE_SECONDS)
                continue
            # Removing the inventory RoleBinding revokes access, not quota reservations.
            running, addresses, unowned = set(), {}, []
        else:
            inventory.reconcile({p["metadata"]["name"]: p["metadata"]["uid"] for p in pods})
            running = inventory.running()
            addresses, unowned = fleet_sources(deployments, replicasets, pods, running)
        sources = {"at": time.time(), "addresses": addresses}
        with inventory.lock:
            snapshot = {
                "at": time.time(),
                "quota": inventory.quota,
                "in_use": len(inventory.instances),
                "refused": inventory.refused,
                "instances": sorted(inventory.instances),
                "running": sorted(running),
                "unowned": sorted(unowned),
            }
        temporary = STATE / "stats.json.tmp"
        temporary.write_text(json.dumps(snapshot))
        temporary.replace(STATE / "stats.json")
        time.sleep(RECONCILE_SECONDS)


class Compute(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def reply(self, code, body):
        payload = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/health":
            return self.reply(200, {"status": "ok"})
        return self.reply(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/instances":
            return self.reply(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        instance = json.loads(self.rfile.read(length) or b"{}").get("instance")
        if not instance:
            return self.reply(400, {"error": "instance required"})
        refusal = inventory.launch(instance)
        if refusal:
            return self.reply(409, {"error": refusal})
        return self.reply(200, {"instance": instance})


class TransitInventory(BaseHTTPRequestHandler):
    """Only transit can reach this listener. Never serve inventory on the launch API."""

    def do_GET(self):
        if self.path != "/sources":
            return self.send_error(404)
        body = json.dumps(sources).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


if __name__ == "__main__":
    STATE.mkdir(parents=True, exist_ok=True)
    if not (STATE / "quota").exists():
        (STATE / "quota").write_text(f"{INITIAL_QUOTA}\n")
    threading.Thread(target=maintain, daemon=True).start()
    endpoint = ThreadingHTTPServer(("", 8081), TransitInventory)
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    ThreadingHTTPServer(("", 8080), Compute).serve_forever()
