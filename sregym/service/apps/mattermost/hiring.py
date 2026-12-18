"""Mattermost for the Larkspur Labs hiring team.

Recruiters post each candidate to ~candidates (team ``larkspur``) with the CV attached and the
interview loop; interviewers reply in the candidate's thread with their feedback and a scorecard;
the hiring manager reads the threads and the debrief packets and records decisions; requisition
updates go to ~recruiting, urgent ones marked Important (message priority). When a candidate
withdraws, the recruiter removes the candidate's post from chat. An outgoing webhook sends every
message of ~candidates to ``ats-bridge`` (stock python image, one script in a ConfigMap, SQLite on a
volume), the applicant tracking system, which records candidates and interview feedback and
assembles each candidate's debrief packet from chat on request. ``hiring-team`` runs the team's web
app clients (``runtime/hiring_team.py``).
"""

import base64
import json
import secrets
import subprocess
import time
from pathlib import Path

from sregym.service.apps.components.client_runner import PythonClientRunner
from sregym.service.apps.mattermost.application import MattermostApplication

HERE = Path(__file__).parent
RUNTIME = HERE / "runtime"
PYTHON_IMAGE = "python:3.12.13-alpine3.23"
HOOK_URL = "http://ats-bridge/hooks/mattermost"
TEAM = "larkspur"
RECRUITERS = ("rita", "samuel")
INTERVIEWERS = ("priya", "tomas", "jonas", "lena", "mira", "omar")
MANAGER = "hannah"
MEMBERS = (*RECRUITERS, *INTERVIEWERS, MANAGER)
ATS_USER = "ats-bridge"
ATS_VOLUME = "ats-data"


class MattermostHiringApplication(MattermostApplication):
    metadata_file = HERE / "metadata_hiring.json"
    data_volumes = (*MattermostApplication.data_volumes, ATS_VOLUME)

    def __init__(self, tier="replicated", storage_class="openebs-hostpath"):
        super().__init__(tier=tier, storage_class=storage_class)
        self.seed = None

    # ------------------------------------------------------------------ manifests
    def application_documents(self):
        documents = super().application_documents()
        for document in documents:
            if document["kind"] == "Deployment" and document["metadata"]["name"] == self.slug:
                container = document["spec"]["template"]["spec"]["containers"][0]
                # the outgoing webhook reaches the in-cluster applicant tracking system
                container["env"].append(
                    {"name": "MM_SERVICESETTINGS_ALLOWEDUNTRUSTEDINTERNALCONNECTIONS", "value": "ats-bridge"}
                )
        return documents

    def _python_service(self, name, script, env=(), volumes=(), mounts=(), resources=None):
        config = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": name},
            "data": {script: (RUNTIME / script).read_text()},
        }
        container = {
            "name": name,
            "image": PYTHON_IMAGE,
            "command": ["python", "-u", f"/app/{script}"],
            "env": list(env),
            "volumeMounts": [{"name": "app", "mountPath": "/app", "readOnly": True}, *mounts],
            "resources": resources or {"requests": {"cpu": "20m", "memory": "48Mi"}, "limits": {"memory": "192Mi"}},
        }
        deployment = self.deployment(
            name, container, [{"name": "app", "configMap": {"name": name}}, *volumes], enableServiceLinks=False
        )
        return config, deployment, container

    def ats_documents(self):
        config, deployment, container = self._python_service(
            "ats-bridge",
            "hiring_ats.py",
            env=[
                {
                    "name": "WEBHOOK_TOKEN",
                    "valueFrom": {"secretKeyRef": {"name": "ats-bridge", "key": "webhook-token"}},
                },
                {
                    "name": "CHAT_PASSWORD",
                    "valueFrom": {"secretKeyRef": {"name": "ats-bridge", "key": "chat-password"}},
                },
                {"name": "DATA_FILE", "value": "/data/ats.db"},
            ],
            volumes=[{"name": "data", "persistentVolumeClaim": {"claimName": ATS_VOLUME}}],
            mounts=[{"name": "data", "mountPath": "/data"}],
        )
        container["ports"] = [{"containerPort": 8080}]
        container["readinessProbe"] = {"httpGet": {"path": "/healthz", "port": 8080}, "periodSeconds": 10}
        service = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "ats-bridge"},
            "spec": {"selector": {"app": "ats-bridge"}, "ports": [{"port": 80, "targetPort": 8080}]},
        }
        return [config, service, deployment]

    def team_documents(self):
        config, deployment, _ = self._python_service(
            "hiring-team",
            "hiring_team.py",
            volumes=[{"name": "credentials", "secret": {"secretName": "team-credentials"}}],
            mounts=[{"name": "credentials", "mountPath": "/credentials", "readOnly": True}],
            resources={"requests": {"cpu": "30m", "memory": "48Mi"}, "limits": {"memory": "192Mi"}},
        )
        return [config, deployment]

    # ------------------------------------------------------------------ deployment
    def deploy(self):
        super().deploy()
        if not self.command("get", "configmap", "hiring-seeded", "--ignore-not-found", "-o", "name").strip():
            passwords = {name: secrets.token_hex(12) for name in (*MEMBERS, ATS_USER)}
            seed = self.client("seed", passwords=passwords, hook_url=HOOK_URL, timeout=300)
            self.apply(
                [
                    {
                        "apiVersion": "v1",
                        "kind": "Secret",
                        "metadata": {"name": "team-credentials"},
                        "stringData": {"team.json": json.dumps({k: v for k, v in passwords.items() if k in MEMBERS})},
                    },
                    {
                        "apiVersion": "v1",
                        "kind": "Secret",
                        "metadata": {"name": "ats-bridge"},
                        "stringData": {"webhook-token": seed["token"], "chat-password": passwords[ATS_USER]},
                    },
                    {
                        "apiVersion": "v1",
                        "kind": "ConfigMap",
                        "metadata": {"name": "hiring-seeded"},
                        "data": {"version": "1"},
                    },
                ]
            )
        self.apply(self.ats_documents())
        self.command("rollout", "status", "deployment/ats-bridge", "--timeout=300s", timeout=330)
        self.seed = self.client("ids")

    def start_workload(self):
        self.apply(self.team_documents())
        self.command("rollout", "status", "deployment/hiring-team", "--timeout=300s", timeout=330)

    def stop_workload(self):
        self.command("delete", "deployment", "hiring-team", "--ignore-not-found", "--wait=true")

    # ------------------------------------------------------------------ helpers
    #: Client actions that must not run twice.
    ONCE = ("copy_file_to_post", "attach_upload", "seed", "create_post", "probe_setup")

    def client(self, mode, timeout=180, retries=None, **arguments):
        error = None
        retries = retries or (1 if mode in self.ONCE else 4)
        for attempt in range(retries):
            try:
                return PythonClientRunner(self.command).run(
                    [HERE.parent / "components" / "http_client.py", HERE / "hiring_client.py"],
                    f"print(json.dumps(hiring(Client('http://{self.slug}:{self.frontend_port}'), {mode!r}, "
                    f"**json.loads({json.dumps(arguments)!r}))))",
                    timeout=timeout,
                )
            except subprocess.CalledProcessError as exc:
                error = RuntimeError(f"client {mode} failed: {(exc.stderr or exc.output or '').strip()[-600:]}")
                if attempt + 1 < retries:
                    time.sleep(5 * (attempt + 1))
        raise error

    def ats(self, method, path, data=None):
        """The ATS API, as the hiring team's tools call it (from the client pod)."""
        return self.client("ats", method=method, path=path, data=data, retries=3)

    def team_passwords(self):
        out = self.command("get", "secret", "team-credentials", "-o", "jsonpath={.data.team\\.json}")
        return json.loads(base64.b64decode(out))

    def query_json(self, statement):
        """Run a query that returns one JSON value (``SELECT coalesce(json_agg(...), '[]')``)."""
        out = self.sql(statement).strip()
        return json.loads(out) if out else None

    def posts_where(self, where):
        """Current posts (not the edit-history rows Mattermost keeps for edited posts), from SQL."""
        return (
            self.query_json(
                "SELECT coalesce(json_agg(json_build_object('id', id, 'user_id', userid, 'root_id', rootid, "
                "'channel_id', channelid, 'message', message, 'create_at', createat, 'update_at', updateat, "
                "'edit_at', editat, 'delete_at', deleteat, 'file_ids', CASE WHEN fileids IS NULL OR fileids IN ('', 'null') "
                "THEN '[]'::json ELSE fileids::json END) ORDER BY createat, id), '[]') "
                f"FROM posts WHERE originalid = '' AND ({where});"
            )
            or []
        )

    def file_infos(self, where):
        return (
            self.query_json(
                "SELECT coalesce(json_agg(json_build_object('id', id, 'post_id', postid, 'creator_id', creatorid, "
                "'name', name, 'size', size, 'create_at', createat, 'delete_at', deleteat, 'path', path) "
                f"ORDER BY createat), '[]') FROM fileinfo WHERE {where};"
            )
            or []
        )

    def users(self):
        rows = self.query_json("SELECT coalesce(json_object_agg(username, id), '{}') FROM users;")
        return rows or {}

    def mmctl(self, *args, timeout=120):
        return self.command(
            "exec", f"deployment/{self.slug}", "-c", self.slug, "--", "mmctl", "--local", *args, timeout=timeout
        )

    def team_exec(self, script, *args):
        """Run a script with the team's client library inside the hiring-team pod."""
        return subprocess.Popen(
            [
                "kubectl",
                "-n",
                self.namespace,
                "exec",
                "-i",
                "deployment/hiring-team",
                "--",
                "python",
                "-u",
                "-c",
                script,
                *args,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )


# Existing class names remain available to callers.
MattermostHiring = MattermostHiringApplication
