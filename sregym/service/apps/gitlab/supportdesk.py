"""GitLab CE for a customer-support engineering team whose notifications go to a hosted-style mail provider.

On top of :class:`GitLabApplication` (gitlab/gitlab-ce:18.11.12-ce.0, one omnibus pod with Puma,
Sidekiq and Gitaly; Redis 7.4.2 with an always-fsynced AOF on its own PVC; CloudNativePG):

- ``notification-mailbox``: the team's SMTP provider (``runtime/support_mail_provider.py``). It scans
  each message for about a second before it answers, defers mail for a mailbox that is over quota
  with 452, stores accepted mail durably and serves a read-only delivery log on port 8080. Its pod,
  script and volume carry the ``network-access: restricted`` label (not visible to the agent); its
  Service is visible, so the delivery log can be read.
- ``mail-digest``: a small standard-library service (``runtime/mail_digest.py``, ConfigMap) that
  files the provider's deliveries per team member and logs a WARNING when somebody receives the
  same notification more than once, or when a notification has not reached every engineer it is
  owed to within the team's delivery window.
- Seed: seven support engineers who watch the ``support`` group (projects ``escalations`` and
  ``runbooks``), and their personal access tokens, kept in a restricted Secret used by the
  conductor's team activity.
- Chaos Mesh (SREGym's chaos tooling; its namespace and objects are hidden from the agent) is
  installed with the application, for the network latency the conductor's scenarios put on Redis.
"""

import base64
import json
import secrets
import time
from pathlib import Path

from sregym.service.apps.components.client_runner import PythonClientRunner
from sregym.service.apps.gitlab.application import GitLabApplication

HERE = Path(__file__).resolve().parent
RUNTIME = HERE / "runtime"
PYTHON_IMAGE = "python:3.12.13-alpine3.23"
GROUP = {"name": "Customer Support", "path": "support"}
PROJECTS = (
    {"name": "Escalations", "path": "escalations", "description": "Customer escalations handed to engineering"},
    {"name": "Runbooks", "path": "runbooks", "description": "Support runbooks and known issues"},
)
TEAM = ("ines", "joao", "kenji", "lena", "marek", "nadia", "omar")
TEAM_NAMES = {
    "ines": "Ines Duarte",
    "joao": "Joao Ferreira",
    "kenji": "Kenji Watanabe",
    "lena": "Lena Brandt",
    "marek": "Marek Nowak",
    "nadia": "Nadia Rahman",
    "omar": "Omar Haddad",
}
DOMAIN = "example.test"
PROVIDER = "notification-mailbox"
DIGEST = "mail-digest"
TEAM_SECRET = "support-team-credentials"
RESTRICTED = {"network-access": "restricted"}
PROVIDER_SCRIPT = "support_mail_provider.py"


def email(username):
    return f"{username}@{DOMAIN}"


class GitLabSupportDeskApplication(GitLabApplication):
    metadata_file = HERE / "metadata_supportdesk.json"
    data_volumes = (*GitLabApplication.data_volumes, PROVIDER)
    auxiliary_deployments = (*GitLabApplication.auxiliary_deployments, PROVIDER, DIGEST)
    smtp_enabled = True

    def __init__(self, tier="single", storage_class="openebs-hostpath"):
        super().__init__(tier, storage_class)
        self.team_tokens = {}
        self.project_ids = {}
        self.user_ids = {}
        self.group_id = None

    # ------------------------------------------------------------------ manifests
    def omnibus_config(self):
        settings = {
            "smtp_address": f"'{PROVIDER}'",
            "smtp_port": "1025",
            "smtp_domain": "'example.test'",
            "smtp_enable_starttls_auto": "false",
            "smtp_tls": "false",
            "smtp_open_timeout": "10",
            "smtp_read_timeout": "30",
            "gitlab_email_from": "'gitlab@example.test'",
            "gitlab_email_display_name": "'GitLab Support'",
            "gitlab_email_reply_to": "'noreply@example.test'",
        }
        return super().omnibus_config() + "\n" + "\n".join(f"gitlab_rails['{k}'] = {v}" for k, v in settings.items())

    def provider_documents(self):
        provider = self.deployment(
            PROVIDER,
            {
                "name": "provider",
                "image": PYTHON_IMAGE,
                "command": ["python", "-u", f"/runtime/{PROVIDER_SCRIPT}"],
                "volumeMounts": [
                    {"name": "data", "mountPath": "/data"},
                    {"name": "runtime", "mountPath": "/runtime", "readOnly": True},
                ],
                "readinessProbe": {"httpGet": {"path": "/health", "port": 8080}},
                "resources": {"requests": {"cpu": "20m", "memory": "48Mi"}, "limits": {"memory": "192Mi"}},
            },
            [
                {"name": "data", "persistentVolumeClaim": {"claimName": PROVIDER}},
                {"name": "runtime", "configMap": {"name": f"{PROVIDER}-runtime"}},
            ],
        )
        provider["metadata"]["labels"] = dict(RESTRICTED)
        provider["spec"]["template"]["metadata"]["labels"].update(RESTRICTED)
        service = self.service(PROVIDER, 1025)
        service["spec"]["ports"] = [
            {"name": "smtp", "port": 1025, "targetPort": 1025},
            {"name": "http", "port": 8080, "targetPort": 8080},
        ]
        runtime = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": f"{PROVIDER}-runtime", "labels": dict(RESTRICTED)},
            "data": {PROVIDER_SCRIPT: (RUNTIME / PROVIDER_SCRIPT).read_text()},
        }
        return [service, runtime, provider]

    def digest_documents(self):
        config = {
            "provider_url": f"http://{PROVIDER}:8080",
            "team": list(TEAM),
            "domain": DOMAIN,
            "interval_seconds": 60,
            "summary_seconds": 600,
            "complete_within_seconds": 300,
        }
        deployment = self.deployment(
            DIGEST,
            {
                "name": "digest",
                "image": PYTHON_IMAGE,
                "command": ["python", "-u", "/app/mail_digest.py"],
                "env": [{"name": "MAIL_DIGEST_CONFIG", "value": json.dumps(config)}],
                "volumeMounts": [{"name": "app", "mountPath": "/app", "readOnly": True}],
                "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}},
            },
            [{"name": "app", "configMap": {"name": DIGEST}}],
        )
        return [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": DIGEST},
                "data": {"mail_digest.py": (RUNTIME / "mail_digest.py").read_text()},
            },
            deployment,
        ]

    def application_documents(self):
        return [*super().application_documents(), *self.provider_documents(), *self.digest_documents()]

    def render(self):
        docs = super().render()
        for doc in docs:
            if doc["kind"] == "PersistentVolumeClaim" and doc["metadata"]["name"] == PROVIDER:
                doc["metadata"]["labels"] = dict(RESTRICTED)
        return docs

    # ------------------------------------------------------------------ lifecycle
    def deploy(self):
        super().deploy()
        if not self.command("get", "secret", TEAM_SECRET, "--ignore-not-found", "-o", "name").strip():
            self.seed_team()
        self.load_team()
        self.ensure_network_tooling()

    def seed_team(self):
        password = "Support-" + secrets.token_hex(12)
        result = self.client(
            "seed",
            team=[{"username": u, "name": TEAM_NAMES[u], "email": email(u)} for u in TEAM],
            group=GROUP,
            projects=list(PROJECTS),
            password=password,
        )
        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": TEAM_SECRET, "labels": dict(RESTRICTED)},
            "type": "Opaque",
            "stringData": {
                "tokens": json.dumps(result["tokens"]),
                "password": password,
                "projects": json.dumps(result["projects"]),
                "group": str(result["group"]),
                "users": json.dumps(result["users"]),
            },
        }
        self.apply([secret])

    def load_team(self):
        data = json.loads(self.command("get", "secret", TEAM_SECRET, "-o", "json"))["data"]

        def decode(key):
            return base64.b64decode(data[key]).decode()

        self.team_tokens = json.loads(decode("tokens"))
        self.project_ids = json.loads(decode("projects"))
        self.group_id = int(decode("group"))
        self.user_ids = json.loads(decode("users"))

    # ------------------------------------------------------------------ clients
    def client(self, mode, timeout=600, **arguments):
        call = (
            f"print(json.dumps(support_client(Client('http://gitlab-ce'), {mode!r}, "
            f"**json.loads({json.dumps(arguments)!r}))))"
        )
        return PythonClientRunner(self.command).run(
            [HERE.parent / "components" / "http_client.py", HERE / "supportdesk_client.py"], call, timeout=timeout
        )

    def team_call(self, mode, user, timeout=120, **arguments):
        """A team member's own API call (their personal access token), from the client pod."""
        return self.client(mode, timeout=timeout, token=self.team_tokens[user], **arguments)

    def rails(self, ruby, timeout=300):
        output = self.command(
            "exec",
            "-i",
            f"deployment/{self.slug}",
            "--",
            "gitlab-rails",
            "runner",
            "-",
            input_text=ruby,
            timeout=timeout,
        )
        return json.loads(next(line[7:] for line in reversed(output.splitlines()) if line.startswith("RESULT:")))

    def redis(self, *args, timeout=60):
        return self.command("exec", "deployment/gitlab-redis", "--", "redis-cli", "--raw", *args, timeout=timeout)

    def provider_ctl(self, *args, timeout=60):
        output = self.command(
            "exec",
            f"deployment/{PROVIDER}",
            "--",
            "python",
            f"/runtime/{PROVIDER_SCRIPT}",
            "ctl",
            *args,
            timeout=timeout,
        )
        return json.loads(output)

    def deliveries(self, since=0):
        """Every accepted message (the provider's own records, independent of routing)."""
        return self.provider_ctl("deliveries", str(since), timeout=120)

    def wait_for_api(self, timeout=900):
        deadline = time.monotonic() + timeout
        while True:
            try:
                return self.client("ping", timeout=60)
            except Exception:  # noqa: BLE001
                if time.monotonic() >= deadline:
                    raise
                time.sleep(5)

    # ------------------------------------------------------------------ Redis network latency (Chaos Mesh)
    def ensure_network_tooling(self):
        """Chaos Mesh, as SREGym's other network faults use it (installed once per cluster)."""
        from sregym.generators.noise.impl.stress_injector import ChaosInjector

        ChaosInjector(self.namespace)

    def redis_selector(self):
        service = json.loads(self.command("get", "service", "gitlab-redis", "-o", "json"))
        return service["spec"].get("selector") or {"app": "gitlab-redis"}

    def redis_latency(self, latency_ms, seconds, name):
        """Delay every reply of the pods behind the gitlab-redis Service by ``latency_ms`` for ``seconds``."""
        self.apply(
            [
                {
                    "apiVersion": "chaos-mesh.org/v1alpha1",
                    "kind": "NetworkChaos",
                    "metadata": {"name": name},
                    "spec": {
                        "action": "delay",
                        "mode": "all",
                        "selector": {"namespaces": [self.namespace], "labelSelectors": self.redis_selector()},
                        "delay": {"latency": f"{latency_ms}ms", "correlation": "0", "jitter": "0ms"},
                        "direction": "to",
                        "duration": f"{seconds}s",
                    },
                }
            ]
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            if self._chaos_conditions(name).get("AllInjected") == "True":
                return time.time()
            time.sleep(0.2)
        self.end_redis_latency(name)
        raise RuntimeError(f"network latency {name} was not injected")

    def _chaos_conditions(self, name):
        found = self.command("get", "networkchaos", name, "--ignore-not-found", "-o", "json")
        status = json.loads(found).get("status", {}) if found.strip() else {}
        return {c["type"]: c["status"] for c in status.get("conditions", [])}

    def end_redis_latency(self, name, timeout=60):
        """Wait until the latency is recovered, then remove the experiment."""
        deadline = time.time() + timeout
        while time.time() < deadline and self._chaos_conditions(name).get("AllRecovered") not in ("True", None):
            time.sleep(0.5)
        self.command("delete", "networkchaos", name, "--ignore-not-found", "--wait=true", timeout=120)

    def sidekiq_uptime(self):
        """Seconds since the youngest registered Sidekiq process started (0 when none is registered)."""
        started = []
        for identity in self.redis("SMEMBERS", "processes").split():
            info = self.redis("HGET", identity, "info").strip()
            try:
                started.append(float(json.loads(info)["started_at"]))
            except (ValueError, KeyError, TypeError):
                continue
        return time.time() - max(started) if started else 0.0


GitLabSupportDesk = GitLabSupportDeskApplication
