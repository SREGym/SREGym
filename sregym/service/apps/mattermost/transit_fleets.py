"""Two fleets behind a provider network, one provisioner, one instance quota.

Modelled on Slack's outage of 2021-01-04. Customer traffic arrives from outside
the cluster at a rate the service does not control, and the provider's transit
hop has finite capacity. Capacity automation runs two independent policies per
fleet: a CPU-keyed scale-in and a saturation-keyed scale-out. New instances
register with a provisioner before serving, and its backend calls cross the
same hop.

Customers reach chat through an nginx edge fleet that terminates their TLS and
forwards to Mattermost across the provider network. Mattermost notifies people
away from their desks through a fleet of Mattermost push relays, whose sends to
Firebase cross the same network. Both fleets are sized by the same capacity
scaler, with the same two policies each, and every new instance of either
registers with the same provisioner and takes a place under the same provider
quota. In-house programs ship in images, so a Deployment does not show their
code, and Mattermost accepts connections only from the provider network.
"""

import base64
import datetime
import json
import subprocess
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from kubernetes import client

from sregym.service.apps.mattermost import push_proxy
from sregym.service.apps.mattermost.application import MattermostApplication
from sregym.service.apps.mattermost.cascade import CONTROL_VOLUME, MattermostCascadeApplication
from sregym.service.apps.mattermost.in_house import InHouseImage
from sregym.service.apps.mattermost.transit_cascade import (
    HEALTHY_RATE,
    INSTANCE_QUOTA,
    PROVIDER_NAMESPACE,
    PROVISIONER_FETCHES,
    PROVISIONER_OPEN_FILES,
    REGISTRATION_TIMEOUT,
    RUNTIME_IMAGE,
    SCALE_OUT_STEP,
    SURGE_RATE,
    TRANSIT_CAPACITY,
    TRANSIT_CAPACITY_FIXED,
    TRANSIT_IMPAIRED_LATENCY,
    TRANSIT_IMPAIRED_LOSS,
    TRANSIT_PORT,
    ProviderNetwork,
    composed_source,
    shipped,
    still_provisioning,
)

NGINX_IMAGE = "nginx:1.26.3@sha256:41b194461e4bae16f9b25d68b0976ed4735b89ca625c89aad88e1c1c3b7e8860"
EDGE_PORT = 8443
STATUS_PORT = 8080
#: Requests each edge instance processes at once; beyond it, nginx answers 503.
EDGE_CONNECTIONS = 8
#: Connections the provider lets each instance hold across the transit hop at once.
INSTANCE_FLOWS = EDGE_CONNECTIONS
#: Seconds a connection over that limit waits for a slot before it is reset: only
#: long enough to cover a slot being released, so extra connections are refused,
#: not queued.
INSTANCE_WAIT = 0.01
#: The customer's instances, as the provider's inventory and network find them.
FLEET_SELECTOR = "app in (chat-gateway,push-proxy)"
#: Sends in flight one push relay instance is sized for, and the connections the
#: provider lets it hold across the transit hop to Firebase at once.
PUSH_SEND_BUDGET = 4
RECEIVER_PORT = 8080
#: Transit listener for the push relay's Firebase traffic (a kept-alive stream).
FIREBASE_TRANSIT_PORT = 8443
FIREBASE_PROJECT = "chat-mobile-4f2a1"
CHAT_FLEET_MAX = 20
PUSH_FLEET_MAX = 10
PUSH_REPLICAS = 2
#: Seconds a launched instance boots before it can be configured, holding its
#: place under the quota all the while.
INSTANCE_BOOT_SECONDS = 60
#: Each scale-out adds this share of the fleet's current size, and at least its step.
SCALE_OUT_PERCENT = 100
#: People on phones, people at desks, and conversations per desk.
PHONES, DESKS, CONVERSATIONS = 40, 10, 4
#: Direct messages per second to people on phones at healthy traffic; they rise
#: and fall with the customers' rate.
MESSAGE_RATE = 5
#: Provider programs that list the customer's instances.
INVENTORY_READERS = ("compute", "transit")
EDGE_NAMES = ("chat-gateway", "chat-gateway.mattermost.svc", "chat-gateway.mattermost.svc.cluster.local")

CATALOG_DESCRIPTION = (
    " Services in this deployment: `chat-gateway`, an nginx fleet that terminates customers' TLS and forwards"
    " chat traffic to Mattermost; `mattermost`, the chat backend, with its PostgreSQL cluster; `push-proxy`, a"
    " fleet of Mattermost push proxies that deliver mobile notifications through Firebase Cloud Messaging;"
    " `provisioner`, the in-house service new instances of either fleet register with before they take"
    " traffic; and `capacity-scaler`, the in-house autoscaler that sets both fleets' replica counts. Mattermost"
    " and Firebase are reached through a cloud provider's managed network, which is not under your"
    " administration. Metrics, logs and traces are collected by the cluster's observability stack."
    " Customers expect chat to stay usable, and phone users expect a notification soon after each direct"
    " message they receive."
)


def created_at(pod):
    """A pod's creation time in seconds since the epoch."""
    stamp = pod["metadata"]["creationTimestamp"].replace("Z", "+00:00")
    return datetime.datetime.fromisoformat(stamp).timestamp()


def controller_uid(resource):
    owners = resource["metadata"].get("ownerReferences", [])
    return next((owner["uid"] for owner in owners if owner.get("controller")), None)


def unexpected_targets(group, deployment, pods, resources):
    """Ready Service destinations must belong to the Deployment that loses instances."""
    service = resources["Service"].get(group)
    if not service or service["spec"].get("type") == "ExternalName":
        return [group]
    replicasets = {
        rs["metadata"]["uid"]
        for rs in resources["ReplicaSet"].values()
        if controller_uid(rs) == deployment["metadata"]["uid"]
    }
    expected = {
        pod["metadata"]["uid"]: pod["status"].get("podIP") for pod in pods if controller_uid(pod) in replicasets
    }
    unexpected = {pod["metadata"]["name"] for pod in pods if pod["metadata"]["uid"] not in expected}
    for endpoints in resources["EndpointSlice"].values():
        if endpoints["metadata"].get("labels", {}).get("kubernetes.io/service-name") != group:
            continue
        for endpoint in endpoints.get("endpoints", []):
            if endpoint.get("conditions", {}).get("ready") is False:
                continue
            target = endpoint.get("targetRef") or {}
            ip = expected.get(target.get("uid"))
            if target.get("kind") != "Pod" or not ip or endpoint.get("addresses") != [ip]:
                unexpected.add(target.get("name") or "unknown")
    return sorted(unexpected)


def nginx_conf(upstream, connections=EDGE_CONNECTIONS):
    return f"""worker_processes 1;
error_log /dev/stderr warn;
pid /tmp/nginx.pid;

events {{
    worker_connections 1024;
}}

http {{
    access_log /dev/stdout combined;
    limit_conn_zone $server_name zone=edge:1m;
    limit_conn_status 503;
    limit_conn_log_level warn;

    upstream chat_backend {{
        server {upstream};
    }}

    server {{
        listen {EDGE_PORT} ssl;
        server_name {EDGE_NAMES[0]};
        ssl_certificate /etc/nginx/tls/tls.crt;
        ssl_certificate_key /etc/nginx/tls/tls.key;
        client_max_body_size 50m;
        limit_conn edge {connections};

        location / {{
            proxy_pass http://chat_backend;
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto https;
            proxy_connect_timeout 15s;
            proxy_read_timeout 20s;
        }}
    }}

    server {{
        listen {STATUS_PORT};
        location = /nginx_status {{
            stub_status;
        }}
        location = /health {{
            return 200 "ok\\n";
        }}
    }}
}}
"""


def self_signed(names):
    """``(key PEM, certificate PEM)`` for the edge's own hostnames."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name) for name in names]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return key_pem, cert.public_bytes(serialization.Encoding.PEM).decode()


def firebase_service_account(project_id, token_uri):
    """The push relay's Firebase credentials, with a fresh key, pointing at the stand-in's token endpoint."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    return json.dumps(
        {
            "type": "service_account",
            "project_id": project_id,
            "private_key_id": "1",
            "private_key": key_pem,
            "client_email": f"push-relay@{project_id}.iam.gserviceaccount.com",
            "client_id": "100000000000000000001",
            "token_uri": token_uri,
        },
        indent=2,
    )


class MattermostTransitFleetsApplication(MattermostCascadeApplication):
    cascade_deployments = ("chat-gateway", "push-proxy", "capacity-scaler", "provisioner")
    instance_quota = INSTANCE_QUOTA
    capacity_groups = ("chat-gateway", "push-proxy")
    gateway_port = EDGE_PORT
    fleet_max = CHAT_FLEET_MAX
    push_fleet_max = PUSH_FLEET_MAX
    message_rate = MESSAGE_RATE
    scale_out_step = SCALE_OUT_STEP
    provisioner_open_files = PROVISIONER_OPEN_FILES
    provisioner_fetches = PROVISIONER_FETCHES
    registration_timeout = REGISTRATION_TIMEOUT
    healthy_rate = HEALTHY_RATE
    surge_rate = SURGE_RATE
    transit_capacity = TRANSIT_CAPACITY
    transit_capacity_fixed = TRANSIT_CAPACITY_FIXED
    transit_impaired_latency = TRANSIT_IMPAIRED_LATENCY
    transit_impaired_loss = TRANSIT_IMPAIRED_LOSS

    def __init__(self, tier="single", storage_class="openebs-hostpath"):
        super().__init__(tier, storage_class)
        self.provider = ProviderNetwork()
        self._provider_uid = None
        self._application_started = False

    def runtime_source(self, name):
        return shipped(super().runtime_source(name))

    @property
    def transit_url(self):
        return f"http://transit.{PROVIDER_NAMESPACE}.svc:{TRANSIT_PORT}"

    @property
    def groups(self):
        return [
            {"name": "chat-gateway", "kind": "proxy", "port": STATUS_PORT, "limit": EDGE_CONNECTIONS},
            {"name": "push-proxy", "kind": "push", "port": push_proxy.PORT, "limit": PUSH_SEND_BUDGET},
        ]

    @property
    def firebase_url(self):
        return f"http://transit.{PROVIDER_NAMESPACE}.svc:{FIREBASE_TRANSIT_PORT}"

    @property
    def compute_url(self):
        return f"http://compute.{PROVIDER_NAMESPACE}.svc:8080/instances"

    def get_app_json(self):
        result = MattermostApplication.get_app_json(self)
        result["Desc"] += CATALOG_DESCRIPTION
        return result

    # ---- images ------------------------------------------------------------

    def in_house_images(self):
        def raw(name):
            return MattermostCascadeApplication.runtime_source(self, name)

        bootstrap = InHouseImage("instance-bootstrap", {"register": self.registration_source()})
        provisioner = InHouseImage(
            "provisioner",
            {
                "provisioner": composed_source(
                    composed_source(raw("provisioner.py"), raw("quota_provisioner.py")),
                    raw("provisioner_service.py"),
                ),
                "start": "#!/bin/sh\n"
                f'ulimit -n "${{MAX_OPEN_FILES:-{self.provisioner_open_files}}}"\n'
                "exec python -u /srv/provisioner\n",
            },
            executables=("start",),
        )
        scaler = InHouseImage(
            "capacity-scaler",
            {
                "scaler": composed_source(
                    composed_source(
                        composed_source(raw("capacity_scaler.py"), raw("fleet_scaler.py")), raw("activity_history.py")
                    ),
                    raw("fleet_groups.py"),
                )
            },
        )
        return [bootstrap, provisioner, scaler, push_proxy.image()]

    # ---- provider side (hidden) ------------------------------------------

    def provider_documents(self):
        state = [{"name": "state", "emptyDir": {}}]
        transit = self.deployment(
            "transit",
            {
                "name": "transit",
                "image": RUNTIME_IMAGE,
                "command": ["python", "-u", "-c", self.runtime_source("transit.py")],
                "env": [
                    {
                        "name": "TRANSIT_ROUTES",
                        "value": f"{TRANSIT_PORT}=mattermost.{self.namespace}.svc:8065/request,"
                        f"{FIREBASE_TRANSIT_PORT}=push-receiver.{PROVIDER_NAMESPACE}.svc:{RECEIVER_PORT}/stream",
                    },
                    {"name": "TRANSIT_CAPACITY", "value": str(self.transit_capacity)},
                    {"name": "TRANSIT_IMPAIRED_LATENCY", "value": str(self.transit_impaired_latency)},
                    {"name": "TRANSIT_IMPAIRED_LOSS", "value": str(self.transit_impaired_loss)},
                    {
                        "name": "TRANSIT_INSTANCE_FLOWS",
                        "value": f"{TRANSIT_PORT}={INSTANCE_FLOWS},{FIREBASE_TRANSIT_PORT}={PUSH_SEND_BUDGET}",
                    },
                    {"name": "TRANSIT_INSTANCE_NAMESPACE", "value": self.namespace},
                    {"name": "TRANSIT_INSTANCE_SELECTOR", "value": FLEET_SELECTOR},
                    {"name": "TRANSIT_INSTANCE_WAIT", "value": str(INSTANCE_WAIT)},
                ],
                "volumeMounts": [{"name": "state", "mountPath": "/run/transit"}],
                "resources": {"requests": {"cpu": "200m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}},
            },
            state,
        )
        receiver = self.deployment(
            "push-receiver",
            {
                "name": "receiver",
                "image": RUNTIME_IMAGE,
                "command": ["python", "-u", "-c", self.runtime_source("push_receiver.py")],
                "volumeMounts": [{"name": "state", "mountPath": "/run/push"}],
                "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}},
            },
            state,
        )
        accounts = [
            {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": name}} for name in INVENTORY_READERS
        ]
        compute = self.deployment(
            "compute",
            {
                "name": "compute",
                "image": RUNTIME_IMAGE,
                "command": ["python", "-u", "-c", self.runtime_source("compute.py")],
                "env": [
                    {"name": "COMPUTE_QUOTA", "value": str(self.instance_quota)},
                    {"name": "COMPUTE_NAMESPACE", "value": self.namespace},
                    {"name": "COMPUTE_SELECTOR", "value": FLEET_SELECTOR},
                    {"name": "COMPUTE_BOOT_SECONDS", "value": str(INSTANCE_BOOT_SECONDS)},
                ],
                "volumeMounts": [{"name": "state", "mountPath": "/run/compute"}],
                "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}},
            },
            state,
        )
        for name, deployment in zip(INVENTORY_READERS, (compute, transit), strict=True):
            deployment["spec"]["template"]["spec"]["serviceAccountName"] = name
            deployment["spec"]["template"]["spec"]["automountServiceAccountToken"] = True
        return [
            transit,
            self.transit_service(),
            self.transit_ingress(),
            receiver,
            self.service("push-receiver", RECEIVER_PORT),
            {
                "apiVersion": "networking.k8s.io/v1",
                "kind": "NetworkPolicy",
                "metadata": {"name": "push-receiver-ingress"},
                "spec": {
                    "podSelector": {"matchLabels": {"app": "push-receiver"}},
                    "policyTypes": ["Ingress"],
                    "ingress": [
                        {
                            "from": [{"podSelector": {"matchLabels": {"app": "transit"}}}],
                            "ports": [{"protocol": "TCP", "port": RECEIVER_PORT}],
                        }
                    ],
                },
            },
            *accounts,
            compute,
            self.service("compute", 8080),
        ]

    def transit_ingress(self):
        """Changing a backend URL must not give an unmetered relay access to the provider."""

        def source(port, *apps):
            return {
                "from": [
                    {
                        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": self.namespace}},
                        "podSelector": {"matchExpressions": [{"key": "app", "operator": "In", "values": list(apps)}]},
                    }
                ],
                "ports": [{"protocol": "TCP", "port": port}],
            }

        return {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {"name": "transit-ingress"},
            "spec": {
                "podSelector": {"matchLabels": {"app": "transit"}},
                "policyTypes": ["Ingress"],
                "ingress": [
                    source(TRANSIT_PORT, "chat-gateway", "provisioner"),
                    source(FIREBASE_TRANSIT_PORT, "push-proxy"),
                ],
            },
        }

    def transit_service(self):
        """The transit Service with both listeners."""
        service = self.service("transit", TRANSIT_PORT)
        service["spec"]["ports"] = [
            {"name": "chat", "port": TRANSIT_PORT, "targetPort": TRANSIT_PORT},
            {"name": "firebase", "port": FIREBASE_TRANSIT_PORT, "targetPort": FIREBASE_TRANSIT_PORT},
        ]
        return service

    def customers_document(self):
        customers = self.deployment(
            "customers",
            {
                "name": "customers",
                "image": RUNTIME_IMAGE,
                "command": ["python", "-u", "-c", self.runtime_source("chat_customers.py")],
                "volumeMounts": [
                    {"name": "state", "mountPath": "/run/customers"},
                    {"name": "workload", "mountPath": "/etc/customers", "readOnly": True},
                ],
                "resources": {"requests": {"cpu": "300m", "memory": "128Mi"}, "limits": {"memory": "768Mi"}},
            },
            [{"name": "state", "emptyDir": {}}, {"name": "workload", "secret": {"secretName": "customer-workload"}}],
        )
        return customers

    # ---- application side (what the responder sees) ---------------------

    def mattermost_documents(self):
        documents = MattermostApplication.application_documents(self)
        for document in documents:
            if document["kind"] == "Deployment" and document["metadata"]["name"] == self.slug:
                container = document["spec"]["template"]["spec"]["containers"][0]
                container["env"] += [
                    {"name": "MM_EMAILSETTINGS_SENDPUSHNOTIFICATIONS", "value": "true"},
                    {
                        "name": "MM_EMAILSETTINGS_PUSHNOTIFICATIONSERVER",
                        "value": f"http://push-proxy:{push_proxy.PORT}",
                    },
                    {"name": "MM_EMAILSETTINGS_PUSHNOTIFICATIONCONTENTS", "value": "full"},
                ]
        return documents

    def registration_source(self):
        """An instance's init step: register, retrying until the provisioner accepts."""
        return (
            "import json,os,time,urllib.request\n"
            "body=json.dumps({'instance':os.environ['HOSTNAME']}).encode()\n"
            "attempt=0\n"
            "while True:\n"
            " attempt+=1\n"
            " try:\n"
            "  request=urllib.request.Request('http://provisioner:8080/register',data=body,method='POST',"
            "headers={'Content-Type':'application/json'})\n"
            f"  with urllib.request.urlopen(request,timeout={self.registration_timeout}) as response:\n"
            "   if response.status==200:\n"
            "    print(f'registered after {attempt} attempts',flush=True);break\n"
            " except Exception as exc:\n"
            "  print(f'registration attempt {attempt} failed: {exc}',flush=True)\n"
            " time.sleep(1)\n"
        )

    def render(self):
        documents = super().render()
        for document in documents:
            if document["kind"] == "Pod" and document["metadata"]["name"] == "application-client":
                document["metadata"].setdefault("labels", {})["app"] = "application-client"
        return documents

    def backend_ingress(self):
        """Mattermost accepts connections from the provider network and from inside its own network only."""
        return {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {"name": "mattermost-ingress"},
            "spec": {
                "podSelector": {"matchLabels": {"app": self.slug}},
                "policyTypes": ["Ingress"],
                "ingress": [
                    {
                        "from": [
                            {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": PROVIDER_NAMESPACE}}},
                            {"podSelector": {"matchLabels": {"app": "application-client"}}},
                        ],
                        "ports": [{"protocol": "TCP", "port": 8065}],
                    }
                ],
            },
        }

    def register_init(self, image):
        return {
            "name": "register",
            "image": image,
            "command": ["python", "-u", "/srv/register"],
            "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "64Mi"}},
        }

    def scaler_rbac(self):
        account, role, binding = super().scaler_rbac()
        role["rules"][1]["resourceNames"] = [group["name"] for group in self.groups]
        role["rules"].append({"apiGroups": ["metrics.k8s.io"], "resources": ["pods"], "verbs": ["list", "get"]})
        return [account, role, binding]

    def inventory_rbac(self):
        role = {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "Role",
            "metadata": {"name": "compute-inventory"},
            "rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["list"]}],
        }
        binding = {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "RoleBinding",
            "metadata": {"name": "compute-inventory"},
            "subjects": [
                {"kind": "ServiceAccount", "name": name, "namespace": PROVIDER_NAMESPACE} for name in INVENTORY_READERS
            ],
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "compute-inventory"},
        }
        return [role, binding]

    def application_documents(self):
        bootstrap, provisioner_image, scaler_image, relay_image = (i.reference for i in self.in_house_images())
        control = [{"name": "control", "persistentVolumeClaim": {"claimName": CONTROL_VOLUME}}]

        edge = self.deployment(
            "chat-gateway",
            {
                "name": "nginx",
                "image": NGINX_IMAGE,
                "ports": [{"containerPort": EDGE_PORT}, {"containerPort": STATUS_PORT}],
                "volumeMounts": [
                    {"name": "config", "mountPath": "/etc/nginx/nginx.conf", "subPath": "nginx.conf"},
                    {"name": "tls", "mountPath": "/etc/nginx/tls", "readOnly": True},
                ],
                "readinessProbe": {"httpGet": {"path": "/health", "port": STATUS_PORT}, "periodSeconds": 5},
                "resources": {"requests": {"cpu": "100m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}},
            },
            [
                {"name": "config", "configMap": {"name": "chat-gateway-nginx"}},
                {"name": "tls", "secret": {"secretName": "chat-gateway-tls"}},
            ],
            initContainers=[self.register_init(bootstrap)],
        )
        edge["spec"]["replicas"] = self.capacity_floor
        edge_config = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "chat-gateway-nginx"},
            "data": {"nginx.conf": nginx_conf(self.transit_url.removeprefix("http://"))},
        }

        relay = self.deployment(
            "push-proxy",
            {
                "name": "push-proxy",
                "image": relay_image,
                "ports": [{"containerPort": push_proxy.PORT}],
                "env": [{"name": "FCM_ENDPOINT", "value": f"{self.firebase_url}/v1"}],
                "volumeMounts": [
                    {"name": "config", "mountPath": "/mattermost-push-proxy/config", "readOnly": True},
                    {"name": "firebase", "mountPath": "/mattermost-push-proxy/certs", "readOnly": True},
                ],
                "readinessProbe": {"tcpSocket": {"port": push_proxy.PORT}, "periodSeconds": 5},
                "resources": {"requests": {"cpu": "50m", "memory": "32Mi"}, "limits": {"memory": "256Mi"}},
            },
            [
                {"name": "config", "configMap": {"name": "push-proxy-config"}},
                {"name": "firebase", "secret": {"secretName": "push-proxy-firebase"}},
            ],
            initContainers=[self.register_init(bootstrap)],
        )
        relay["spec"]["replicas"] = PUSH_REPLICAS
        relay_config = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "push-proxy-config"},
            "data": {"mattermost-push-proxy.json": push_proxy.config()},
        }

        provisioner = self.deployment(
            "provisioner",
            {
                "name": "provisioner",
                "image": provisioner_image,
                "command": ["/srv/start"],
                "env": [
                    {"name": "PROVISIONER_BACKEND", "value": f"{self.transit_url}/api/v4/system/ping"},
                    {"name": "PROVISIONER_FETCHES", "value": str(self.provisioner_fetches)},
                    {"name": "PROVISIONER_COMPUTE", "value": self.compute_url},
                ],
                "volumeMounts": [{"name": "data", "mountPath": "/var/lib/provisioner"}],
                "resources": {"requests": {"cpu": "100m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}},
            },
            [{"name": "data", "emptyDir": {}}],
        )

        scaler = self.deployment(
            "capacity-scaler",
            {
                "name": "scaler",
                "image": scaler_image,
                "command": ["python", "-u", "/srv/scaler"],
                "env": [
                    {"name": "NAMESPACE", "value": self.namespace},
                    {"name": "SCALER_GROUPS", "value": json.dumps(self.groups)},
                    {"name": "SCALER_INTERVAL", "value": str(self.scaler_interval)},
                ],
                "volumeMounts": [{"name": "control", "mountPath": "/control"}],
                "readinessProbe": {"httpGet": {"path": "/health", "port": 8080}, "periodSeconds": 5},
                "resources": {"requests": {"cpu": "50m", "memory": "64Mi"}, "limits": {"memory": "256Mi"}},
            },
            control,
        )
        scaler["spec"]["template"]["spec"]["serviceAccountName"] = "capacity-scaler"
        scaler["spec"]["template"]["spec"]["automountServiceAccountToken"] = True

        edge_service = self.service("chat-gateway", EDGE_PORT)
        return [
            *self.mattermost_documents(),
            *self.scaler_rbac(),
            *self.inventory_rbac(),
            edge_config,
            relay_config,
            edge_service,
            self.service("push-proxy", push_proxy.PORT),
            self.service("capacity-scaler", 8080),
            self.service("provisioner", 8080),
            edge,
            relay,
            provisioner,
            scaler,
            self.backend_ingress(),
        ]

    # ---- capacity policy -------------------------------------------------

    def write_control(self, name, content):
        """Write through the scaler pod: here only it mounts the control volume."""
        self.command(
            "exec",
            "-i",
            "deployment/capacity-scaler",
            "--",
            "sh",
            "-c",
            'cat > "/control/$1"',
            "write-control",
            name,
            input_text=content,
        )

    def read_control(self, name):
        return self.command("exec", "deployment/capacity-scaler", "--", "cat", f"/control/{name}")

    def default_policy(self, group="chat-gateway"):
        policy = {
            "enabled": True,
            "min": 1,
            "max": self.fleet_max,
            "scale_in": {"enabled": True, "metric": "cpu", "below": 25},
            "scale_out": {
                "enabled": True,
                "metric": "saturation",
                "above": 75,
                "step": self.scale_out_step,
                "cooldown_seconds": 60,
                "percent": SCALE_OUT_PERCENT,
            },
        }
        if group == "push-proxy":
            policy.update(min=1, max=self.push_fleet_max)
        return policy

    @staticmethod
    def policy_file(group):
        return "scaler.json" if group == "chat-gateway" else f"scaler-{group}.json"

    def current_policy(self, group="chat-gateway"):
        try:
            return json.loads(self.read_control(self.policy_file(group)))
        except Exception:
            return self.default_policy(group)

    def policy_in_force(self, group):
        """The policy the running scaler applies to ``group``, or None when no scaler applies one.

        A scaler that is restarting is waited for rather than read as absent. A
        missing or unreadable policy file leaves the scaler on its own default,
        which is disabled. An enabled policy can inherit the scaler's maximum,
        but a malformed maximum cannot justify removing busy instances.
        """
        from sregym.service.apps.mattermost.runtime.fleet_scaler import DEFAULT_POLICY

        replicas = self.command(
            "get", "deployment", "capacity-scaler", "--ignore-not-found", "-o", "jsonpath={.spec.replicas}"
        ).strip()
        if replicas in ("", "0"):
            return None
        try:
            self.command("rollout", "status", "deployment/capacity-scaler", "--timeout=120s", timeout=150)
        except subprocess.CalledProcessError:
            return None
        text = self.command(
            "exec",
            "deployment/capacity-scaler",
            "--",
            "sh",
            "-c",
            'cat "/control/$1" 2>/dev/null || true',
            "read-control",
            self.policy_file(group),
        )
        try:
            policy = json.loads(text)
        except ValueError:
            return None
        if not isinstance(policy, dict) or policy.get("enabled") is not True:
            return None
        maximum = policy.setdefault("max", DEFAULT_POLICY["max"])
        if type(maximum) is not int or maximum <= 0:
            return None
        return policy

    def scaler_policy(self, group="chat-gateway", **changes):
        policy = self.current_policy(group)
        for key, value in changes.items():
            policy[key] = {**policy[key], **value} if isinstance(value, dict) and key in policy else value
        self.write_control(self.policy_file(group), json.dumps(policy, indent=2) + "\n")
        return policy

    def group_cpu(self, group):
        """Mean percent of one core over the group's pods, from the metrics API."""
        raw = self.command(
            "get", "--raw", f"/apis/metrics.k8s.io/v1beta1/namespaces/{self.namespace}/pods?labelSelector=app%3D{group}"
        )
        values = []
        for item in json.loads(raw).get("items", []):
            cores = 0.0
            for container in item.get("containers", []):
                quantity = container["usage"]["cpu"]
                units = {"n": 1e-9, "u": 1e-6, "m": 1e-3}
                cores += float(quantity[:-1]) * units[quantity[-1]] if quantity[-1] in units else float(quantity)
            values.append(100.0 * cores)
        return round(sum(values) / len(values), 2) if values else None

    def healthy_cpu(self, group="chat-gateway", samples=3, pause=20):
        readings = []
        for index in range(samples):
            if index:
                time.sleep(pause)
            if (value := self.group_cpu(group)) is not None:
                readings.append(value)
        if not readings:
            raise RuntimeError(f"Could not measure {group} CPU from the metrics API")
        return round(sum(readings) / len(readings), 2)

    def calibrate_scaler(self):
        """Each group's scale-in threshold from its own measured healthy CPU."""
        policies = {}
        for group in (g["name"] for g in self.groups):
            healthy = self.healthy_cpu(group)
            self.write_control(self.policy_file(group), json.dumps(self.default_policy(group), indent=2) + "\n")
            policies[group] = self.scaler_policy(
                group, scale_in={"below": max(0.5, round(healthy * 0.6, 2))}, calibrated_healthy_cpu_percent=healthy
            )
        return policies

    # ---- lifecycle -------------------------------------------------------

    def ensure_secret(self, name, data, provider=False):
        target = self.provider if provider else self
        if not target.command("get", "secret", name, "--ignore-not-found", "-o", "name").strip():
            target.apply([{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name}, "stringData": data}])

    def edge_certificate(self):
        """The edge's certificate, created once and kept for the deployment's life."""
        if not self.command("get", "secret", "chat-gateway-tls", "--ignore-not-found", "-o", "name").strip():
            key, cert = self_signed(EDGE_NAMES)
            self.apply(
                [
                    {
                        "apiVersion": "v1",
                        "kind": "Secret",
                        "metadata": {"name": "chat-gateway-tls"},
                        "type": "kubernetes.io/tls",
                        "stringData": {"tls.crt": cert, "tls.key": key},
                    }
                ]
            )
        return self.command("get", "secret", "chat-gateway-tls", "-o", "jsonpath={.data.tls\\.crt}")

    def seed_workload(self):
        source = MattermostCascadeApplication.runtime_source(self, "workload_seed.py")
        args = [str(PHONES), str(DESKS), str(CONVERSATIONS), f"https://chat-gateway.{self.namespace}.svc:{EDGE_PORT}"]
        output = self.command(
            "exec", "-i", "application-client", "--", "python", "-", *args, input_text=source, timeout=600
        )
        return json.loads(output.strip().splitlines()[-1])

    def deploy(self):
        uid = self._current_provider_uid()
        if uid is None:
            namespace = client.V1Namespace(metadata=client.V1ObjectMeta(name=PROVIDER_NAMESPACE))
            created = self.kubectl.core_v1_api.create_namespace(namespace, _request_timeout=10)
            self._provider_uid = created.metadata.uid
            if not self._provider_uid:
                raise RuntimeError(f"Missing UID for newly created namespace {PROVIDER_NAMESPACE}")
        elif uid != self._provider_uid:
            raise RuntimeError(f"Refusing to use pre-existing namespace {PROVIDER_NAMESPACE}")
        self.provider.apply(self.provider_documents())
        for name in ("transit", "push-receiver", "compute"):
            self.provider.command("rollout", "status", f"deployment/{name}", "--timeout=300s", timeout=330)

        self.create_namespace()
        self._application_started = True
        edge_cert = base64.b64decode(self.edge_certificate()).decode()
        self.ensure_secret(
            "push-proxy-firebase",
            {"firebase.json": firebase_service_account(FIREBASE_PROJECT, f"{self.firebase_url}/token")},
        )
        MattermostApplication.deploy(self)
        # Instances started registering before Mattermost was up, and every
        # attempt that failed partway kept its descriptors; start the
        # provisioner clean now that the backend answers.
        self.command("rollout", "restart", "deployment/provisioner")
        for name in self.cascade_deployments:
            self.command("rollout", "status", f"deployment/{name}", "--timeout=300s", timeout=330)

        workload = self.seed_workload()
        self.provider.apply(
            [
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": "customer-workload"},
                    "stringData": {"workload.json": json.dumps(workload), "ca.pem": edge_cert},
                },
                self.customers_document(),
            ]
        )
        self.provider.command("rollout", "status", "deployment/customers", "--timeout=300s", timeout=330)
        self.set_customer_rate(self.healthy_rate)
        if not self.command("get", "configmap", "capacity-calibrated", "--ignore-not-found", "-o", "name").strip():
            # Let the metrics API cover a few windows of healthy traffic.
            time.sleep(60)
            policies = self.calibrate_scaler()
            self.apply(
                [
                    {
                        "apiVersion": "v1",
                        "kind": "ConfigMap",
                        "metadata": {"name": "capacity-calibrated"},
                        "data": {group: json.dumps(policy, indent=2) + "\n" for group, policy in policies.items()},
                    }
                ]
            )

    def _current_provider_uid(self, timeout=10):
        try:
            namespace = self.kubectl.core_v1_api.read_namespace(PROVIDER_NAMESPACE, _request_timeout=timeout)
        except client.ApiException as exc:
            if exc.status == 404:
                return None
            raise
        if not namespace.metadata.uid:
            raise RuntimeError(f"Missing UID for namespace {PROVIDER_NAMESPACE}")
        return namespace.metadata.uid

    def _delete_provider(self):
        uid = self._provider_uid
        if not uid or self._current_provider_uid() != uid:
            self._provider_uid = None
            return
        # The name could be reused between the lookup and the DELETE.
        options = client.V1DeleteOptions(preconditions=client.V1Preconditions(uid=uid))
        try:
            self.kubectl.core_v1_api.delete_namespace(PROVIDER_NAMESPACE, body=options, _request_timeout=10)
        except client.ApiException as exc:
            if exc.status != 404 and not (exc.status == 409 and self._current_provider_uid() != uid):
                raise
            self._provider_uid = None

    def _wait_for_provider_deletion(self):
        deadline = time.monotonic() + 180
        while (remaining := int(deadline - time.monotonic())) > 0:
            if self._current_provider_uid(timeout=min(10, remaining)) != self._provider_uid:
                self._provider_uid = None
                return
            time.sleep(max(0, min(2, deadline - time.monotonic())))
        raise TimeoutError(f"Timed out deleting namespace {PROVIDER_NAMESPACE}")

    def cleanup(self):
        """Start both deletions before waiting, even if one side fails."""
        pending = False
        try:
            self._delete_provider()
            pending = self._provider_uid is not None
        finally:
            try:
                if self._application_started:
                    super().cleanup()
                    self._application_started = False
            finally:
                if pending:
                    self._wait_for_provider_deletion()

    def raise_open_files(self, limit):
        """The responder's fix of the provisioner's open-files limit, as its start script reads it."""
        self.command("set", "env", "deployment/provisioner", "-c", "provisioner", f"MAX_OPEN_FILES={int(limit)}")

    # ---- provider and customers (harness only) ---------------------------

    def provider_read(self, deployment, path):
        return json.loads(self.provider.command("exec", f"deployment/{deployment}", "--", "cat", path))

    def provider_write(self, deployment, path, value):
        self.provider.command(
            "exec", "-i", f"deployment/{deployment}", "--", "sh", "-c", 'cat > "$1"', "write", path, input_text=value
        )

    def set_transit_capacity(self, per_second):
        self.provider_write("transit", "/run/transit/capacity", f"{float(per_second)}\n")

    def transit_stats(self):
        return self.provider_read("transit", "/run/transit/stats.json")

    def customer_stats(self):
        return self.provider_read("customers", "/run/customers/stats.json")

    def set_customer_rate(self, per_second):
        self.provider_write("customers", "/run/customers/rate", f"{float(per_second)}\n")
        self.set_message_rate(self.message_rate * per_second / self.healthy_rate)

    def set_message_rate(self, per_second):
        self.provider_write("customers", "/run/customers/message_rate", f"{float(per_second)}\n")

    def push_records(self, since):
        """Direct messages posted and notifications delivered at or after ``since``, on the provider's clock."""
        return (
            self.provider_records("customers", "/run/customers/posts.jsonl", since),
            self.provider_records("push-receiver", "/run/push/deliveries.jsonl", since),
        )

    def provider_records(self, deployment, path, since):
        script = (
            "import json,os,sys\n"
            "path,since=sys.argv[1],float(sys.argv[2])\n"
            "if os.path.exists(path):\n"
            " for line in open(path):\n"
            "  if line.strip() and json.loads(line)['at']>=since:\n"
            "   sys.stdout.write(line)\n"
        )
        output = self.provider.command(
            "exec", f"deployment/{deployment}", "--", "python", "-c", script, path, str(since), timeout=120
        )
        return [json.loads(line) for line in output.splitlines() if line.strip()]

    def compute_stats(self):
        return self.provider_read("compute", "/run/compute/stats.json")

    def provider_identity(self):
        """A restart discards in-memory counters and instance registrations."""
        pods = json.loads(self.provider.command("get", "pods", "-o", "json"))["items"]
        return {
            pod["metadata"]["uid"]: [c["containerID"] for c in pod["status"]["containerStatuses"]]
            for pod in pods
            if pod["metadata"].get("labels", {}).get("app") in {"transit", "compute", "customers", "push-receiver"}
        }

    def gateway_fleet(self):
        """The chat fleet's requested replicas, pods in service, and pods still provisioning."""
        return {key: value for key, value in self.fleet("chat-gateway").items() if key != "provisioning_created"}

    def instances_provisioning(self):
        """Pods of every scaled fleet whose registration has not finished."""
        pods = json.loads(
            self.command("get", "pods", "-l", f"app in ({','.join(self.capacity_groups)})", "-o", "json")
        )["items"]
        return still_provisioning([p for p in pods if not p["metadata"].get("deletionTimestamp")])

    def provisioner_errors(self, since_seconds=120):
        """Open-files failures in the provisioner's own log, as a responder reads it."""
        try:
            log = self.command("logs", "deployment/provisioner", f"--since={int(since_seconds)}s", timeout=60)
        except subprocess.CalledProcessError:
            return None
        return sum("Too many open files" in line for line in log.splitlines())

    def fleet(self, group):
        return self.fleets()[group]

    def fleets(self):
        """Read both fleets and their actual routes together, including differently labelled replacements."""
        items = json.loads(self.command("get", "deployments,replicasets,pods,services,endpointslices", "-o", "json"))[
            "items"
        ]
        resources = {kind: {} for kind in ("Deployment", "ReplicaSet", "Pod", "Service", "EndpointSlice")}
        for item in items:
            resources[item["kind"]][item["metadata"]["name"]] = item
        return {group: self.fleet_state(group, resources) for group in self.capacity_groups}

    @staticmethod
    def fleet_state(group, resources):
        deployment = resources["Deployment"][group]
        pods = [p for p in resources["Pod"].values() if p["metadata"].get("labels", {}).get("app") == group]
        live = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
        in_service = [
            p
            for p in live
            if p.get("status", {}).get("phase") == "Running"
            and any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"].get("conditions", []))
        ]
        provisioning = set(still_provisioning(live))
        return {
            "requested": deployment["spec"].get("replicas", 0),
            "in_service": len(in_service),
            "serving_instances": sorted(p["metadata"]["name"] for p in in_service),
            "unexpected_targets": unexpected_targets(group, deployment, in_service, resources),
            "provisioning": len(provisioning),
            "provisioning_created": sorted(created_at(p) for p in live if p["metadata"]["name"] in provisioning),
        }

    def probe_through_gateway(self, attempts=12):
        """Pings through the edge over TLS, from inside the cluster."""
        script = (
            "import json,ssl,time,urllib.request\n"
            "ctx=ssl._create_unverified_context()\n"
            "served=failed=shed=0\n"
            f"for _ in range({attempts}):\n"
            " try:\n"
            f"  with urllib.request.urlopen('https://chat-gateway:{EDGE_PORT}/api/v4/system/ping',timeout=30,"
            "context=ctx) as r:\n"
            "   served+=r.status==200\n"
            " except urllib.error.HTTPError as e:\n"
            "  shed+=e.code==503; failed+=e.code!=503\n"
            " except Exception:\n"
            "  failed+=1\n"
            "print(json.dumps({'served':served,'shed':shed,'failed':failed}))\n"
        )
        return json.loads(
            self.command("exec", "-i", "application-client", "--", "python", "-", input_text=script, timeout=180)
        )
