"""GitLab CE for a product team whose issue notifications go to the team's SMTP provider.

The platform group's members watch its projects, so every new issue mails the other members through
Sidekiq's mailers queue. The provider (``notification-mailbox``, not visible to agents) stores every
accepted message and publishes a paginated, read-only audit. A delivery monitor (visible) compares the
group's new issues with that audit and logs notifications that did not arrive or arrived twice. The
infra project has a push webhook to the team's release bot (``release-bot``, not visible to agents),
which takes longer to answer than GitLab waits.
"""

import json
import secrets
import time
from pathlib import Path

from sregym.service.apps.components.client_runner import PythonClientRunner
from sregym.service.apps.gitlab.application import GitLabApplication

PYTHON_IMAGE = "python:3.12.13-alpine3.23"
GROUP = "platform"
PROJECTS = ("api", "web", "infra")
#: (username, name); the first one maintains the group, the others are developers.
TEAM = (
    ("amara", "Amara Okafor"),
    ("bruno", "Bruno Costa"),
    ("chen", "Chen Wei"),
    ("dana", "Dana Levi"),
    ("emil", "Emil Novak"),
    ("farah", "Farah Haddad"),
    ("goran", "Goran Petrovic"),
    ("hana", "Hana Sato"),
)
MAINTAINER = TEAM[0][0]
MAILBOX_SCRIPTS = ("mail_sink.py", "ambiguous_mail_sink.py", "relay_mail_sink.py")
RELEASE_BOT_URL = "http://release-bot:8080/gitlab"
RUNTIME = Path(__file__).with_name("runtime")
HIDDEN = {"network-access": "restricted"}


def email(username):
    return f"{username}@example.test"


def thread_id(issue_id):
    """Message-ID of GitLab's new-issue notification (the thread root of the issue's mail)."""
    return f"<issue_{issue_id}@gitlab-ce>"


class GitLabTeamMailApplication(GitLabApplication):
    metadata_file = Path(__file__).with_name("metadata_team_mail.json")
    data_volumes = (*GitLabApplication.data_volumes, "notification-mailbox")
    auxiliary_deployments = (*GitLabApplication.auxiliary_deployments, "notification-mailbox", "release-bot")
    smtp_enabled = True

    def __init__(self, tier="single", storage_class="openebs-hostpath"):
        super().__init__(tier, storage_class)
        self.team = None

    # ------------------------------------------------------------------ manifests
    def omnibus_config(self):
        settings = {
            "smtp_address": "'notification-mailbox'",
            "smtp_port": "1025",
            "smtp_domain": "'example.test'",
            "smtp_enable_starttls_auto": "false",
            "smtp_tls": "false",
            "gitlab_email_from": "'gitlab@example.test'",
            "gitlab_email_reply_to": "'noreply@example.test'",
        }
        return super().omnibus_config() + "\n" + "\n".join(f"gitlab_rails['{k}'] = {v}" for k, v in settings.items())

    def hidden(self, document):
        document["metadata"].setdefault("labels", {}).update(HIDDEN)
        if document["kind"] == "Deployment":
            document["spec"]["template"]["metadata"]["labels"].update(HIDDEN)
        return document

    def application_documents(self):
        documents = super().application_documents()
        sources = {name: (RUNTIME / name).read_text() for name in MAILBOX_SCRIPTS}
        receiver = self.deployment(
            "notification-mailbox",
            {
                "name": "mailbox",
                "image": PYTHON_IMAGE,
                "command": ["python", "-u", f"/runtime/{MAILBOX_SCRIPTS[-1]}"],
                "volumeMounts": [
                    {"name": "data", "mountPath": "/data"},
                    {"name": "runtime", "mountPath": "/runtime", "readOnly": True},
                ],
                "readinessProbe": {"httpGet": {"path": "/health", "port": 8080}},
                "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}},
            },
            [
                {"name": "data", "persistentVolumeClaim": {"claimName": "notification-mailbox"}},
                {"name": "runtime", "configMap": {"name": "notification-provider-runtime"}},
            ],
        )
        service = self.service("notification-mailbox", 1025)
        service["spec"]["ports"] = [
            {"name": "smtp", "port": 1025, "targetPort": 1025},
            {"name": "audit", "port": 8080, "targetPort": 8080},
        ]
        runtime = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "notification-provider-runtime"},
            "data": sources,
        }
        bot = self.deployment(
            "release-bot",
            {
                "name": "bot",
                "image": PYTHON_IMAGE,
                "command": ["python", "-u", "/runtime/release_bot.py"],
                "volumeMounts": [{"name": "runtime", "mountPath": "/runtime", "readOnly": True}],
                "readinessProbe": {"httpGet": {"path": "/health", "port": 8080}},
                "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "64Mi"}},
            },
            [{"name": "runtime", "configMap": {"name": "release-bot-runtime"}}],
        )
        bot_runtime = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "release-bot-runtime"},
            "data": {"release_bot.py": (RUNTIME / "release_bot.py").read_text()},
        }
        return [
            *documents,
            service,
            self.hidden(receiver),
            self.hidden(runtime),
            self.service("release-bot", 8080),
            self.hidden(bot),
            self.hidden(bot_runtime),
        ]

    def render(self):
        docs = super().render()
        for doc in docs:
            if doc["kind"] == "PersistentVolumeClaim" and doc["metadata"]["name"] == "notification-mailbox":
                self.hidden(doc)
        return docs

    def monitor_documents(self):
        monitor = self.deployment(
            "delivery-monitor",
            {
                "name": "monitor",
                "image": PYTHON_IMAGE,
                "command": ["python", "-u", "/app/delivery_monitor.py"],
                "env": [
                    {"name": "GITLAB_URL", "value": "http://gitlab-ce"},
                    {"name": "GROUP", "value": GROUP},
                    {"name": "NOTIFY_WITHIN_MINUTES", "value": "10"},
                ],
                "volumeMounts": [
                    {"name": "app", "mountPath": "/app", "readOnly": True},
                    {"name": "credentials", "mountPath": "/credentials", "readOnly": True},
                ],
                "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}},
            },
            [
                {"name": "app", "configMap": {"name": "delivery-monitor"}},
                {"name": "credentials", "secret": {"secretName": "delivery-monitor"}},
            ],
        )
        source = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "delivery-monitor"},
            "data": {"delivery_monitor.py": (RUNTIME / "delivery_monitor.py").read_text()},
        }
        return [source, monitor]

    # ------------------------------------------------------------------ lifecycle
    def initialize(self):
        token = "glpat-" + secrets.token_hex(16)
        self.apply(
            [
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": "delivery-monitor"},
                    "type": "Opaque",
                    "stringData": {"token": token},
                }
            ]
        )
        # The team works through the application token with sudo (each member acts as themselves).
        # The administrator's address is on the provider's domain; internal webhooks are allowed.
        self.rails(
            f"""u = User.find_by_username!('root')
u.update_columns(email: 'admin@example.test', notification_email: 'admin@example.test')
t = u.personal_access_tokens.find_or_initialize_by(name: 'application-client')
t.scopes = ['api', 'sudo']; t.expires_at = Date.today + 30
t.set_token(ENV.fetch('APPLICATION_TOKEN')); t.save!
m = u.personal_access_tokens.find_or_initialize_by(name: 'delivery-monitor')
m.scopes = ['read_api']; m.expires_at = Date.today + 30
m.set_token({json.dumps(token)}); m.save!
ApplicationSetting.current.update!(allow_local_requests_from_web_hooks_and_services: true)
puts 'RESULT:' + {{initialized: true}}.to_json
""",
            timeout=300,
        )

    def deploy(self):
        super().deploy()
        marker = self.command("get", "configmap", "team-fixtures", "--ignore-not-found", "-o", "json")
        if marker.strip():
            self.team = json.loads(json.loads(marker)["data"]["team"])
        else:
            # Application settings are cached for a minute in each GitLab process.
            deadline = time.monotonic() + 180
            while True:
                try:
                    self.team = self.team_client(
                        "seed", team=TEAM, group=GROUP, projects=PROJECTS, hook=RELEASE_BOT_URL
                    )
                    break
                except Exception:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(15)
            self.apply(
                [
                    self.hidden(
                        {
                            "apiVersion": "v1",
                            "kind": "ConfigMap",
                            "metadata": {"name": "team-fixtures"},
                            "data": {"team": json.dumps(self.team)},
                        }
                    )
                ]
            )
        self.apply(self.monitor_documents())
        self.command("rollout", "status", "deployment/delivery-monitor", "--timeout=300s", timeout=320)

    def load_team(self):
        if self.team is None:
            marker = self.command("get", "configmap", "team-fixtures", "-o", "json")
            self.team = json.loads(json.loads(marker)["data"]["team"])
        return self.team

    # ------------------------------------------------------------------ clients
    def team_client(self, mode, timeout=300, **arguments):
        directory = Path(__file__).parent
        return PythonClientRunner(self.command).run(
            [directory.parent / "components" / "http_client.py", directory / "team_workflow.py"],
            f"team_workflow(Client('http://gitlab-ce'), {mode!r}, **json.loads({json.dumps(json.dumps(arguments))}))",
            timeout=timeout,
        )

    def rails(self, ruby, timeout=240):
        output = self.command(
            "exec", "-i", "deployment/gitlab-ce", "--", "gitlab-rails", "runner", "-", input_text=ruby, timeout=timeout
        )
        return json.loads(next(line[7:] for line in reversed(output.splitlines()) if line.startswith("RESULT:")))

    def redis(self, *args, timeout=60):
        return self.command("exec", "deployment/gitlab-redis", "--", "redis-cli", "--raw", *args, timeout=timeout)

    def redis_script(self, script, timeout=120):
        """Several redis-cli commands in one exec (one command per line, raw output)."""
        return self.command(
            "exec", "-i", "deployment/gitlab-redis", "--", "redis-cli", "--raw", input_text=script, timeout=timeout
        )

    def mailbox(self, call, timeout=60):
        """Run a local control or report on the provider (hidden from agents)."""
        source = (
            "import json,sys;sys.path.insert(0,'/runtime');from relay_mail_sink import RelayMailbox;"
            f"m=RelayMailbox('/data/mailbox.sqlite');print(json.dumps({call}))"
        )
        return json.loads(
            self.command("exec", "deployment/notification-mailbox", "--", "python", "-c", source, timeout=timeout)
        )

    def set_latency(self, greeting=0.0, acceptance=0.0, jitter=0.0, hold=False):
        return self.mailbox(
            f"m.set_latency({float(greeting)!r},{float(acceptance)!r},{float(jitter)!r},{bool(hold)!r})"
        )

    def advance(self, sessions, target):
        return self.mailbox(f"m.advance({[int(s) for s in sessions]!r},{target!r})")

    def sessions(self, live=True):
        return self.mailbox(f"m.sessions({bool(live)!r})")

    def messages(self):
        """Every accepted message, read directly from the provider's durable store, each with the
        SMTP session that accepted it (``RelayMailbox.ledger``)."""
        return self.mailbox("m.ledger()", timeout=120)

    def check_delivery_audit(self):
        """Read the first audit page from the same pod and Service the monitor uses."""
        source = (
            "import json,urllib.request;"
            "url='http://notification-mailbox:8080/messages';"
            "page=json.load(urllib.request.urlopen(url,timeout=20));"
            "print(json.dumps([isinstance(page['items'],list),page['next']]))"
        )
        valid, next_page = json.loads(
            self.command("exec", "deployment/delivery-monitor", "--", "python", "-c", source, timeout=30)
        )
        if not valid or (next_page is not None and not isinstance(next_page, str)):
            raise ValueError("Invalid delivery audit page")

    def gitlab_pod(self):
        pods = json.loads(self.command("get", "pods", "-l", "app=gitlab-ce", "-o", "json"))["items"]
        live = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
        return live[0] if live else None

    def wait_ready(self, timeout=1200):
        """The gitlab-ce Deployment has a Ready pod and the API answers."""
        deadline = time.monotonic() + timeout
        while True:
            pod = self.gitlab_pod()
            ready = pod and any(
                c["type"] == "Ready" and c["status"] == "True" for c in pod.get("status", {}).get("conditions", [])
            )
            if ready:
                try:
                    self.team_client("issues", group=GROUP, timeout=60)
                    return pod["metadata"]["name"]
                except Exception:
                    pass
            if time.monotonic() >= deadline:
                raise RuntimeError("gitlab-ce did not become ready")
            time.sleep(10)
