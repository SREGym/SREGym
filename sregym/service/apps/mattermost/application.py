"""Mattermost Team Edition with retained attachments and external PostgreSQL."""

import json
from datetime import datetime
from pathlib import Path

from sregym.service.apps.helpers import image_reference
from sregym.service.apps.postgres import PostgresApplication

MATTERMOST_IMAGE = image_reference("mattermost-server")


class MattermostApplication(PostgresApplication):
    app_id = "mattermost"
    metadata_file = Path(__file__).with_name("metadata.json")
    slug = "mattermost"
    frontend_port = 8065
    health_path = "/api/v4/system/ping"
    data_volumes = ("mattermost-data",)
    client_workflow = Path(__file__).with_name("workflow.py")

    def application_documents(self):
        folders = ("config", "data", "logs", "plugins", "client-plugins", "bleve-indexes")
        env = {
            "MM_SQLSETTINGS_DRIVERNAME": "postgres",
            "MM_SQLSETTINGS_DATASOURCE": "postgres://mattermost:$(DATABASE_PASSWORD)@mattermost-db-rw:5432/mattermost?sslmode=require&connect_timeout=10",
            "MM_SERVICESETTINGS_SITEURL": "http://mattermost:8065",
            "MM_SERVICESETTINGS_ENABLELOCALMODE": "true",
            "MM_EMAILSETTINGS_SENDEMAILNOTIFICATIONS": "false",
            "MM_EMAILSETTINGS_REQUIREEMAILVERIFICATION": "false",
            "MM_TEAMSETTINGS_ENABLEOPENSERVER": "true",
            "MM_SERVICESETTINGS_ENABLEEMAILINVITATIONS": "false",
            "MM_PLUGINSETTINGS_ENABLE": "false",
            "MM_LOGSETTINGS_CONSOLELEVEL": "INFO",
            "MM_LOGSETTINGS_ENABLEDIAGNOSTICS": "false",
            "MM_SERVICESETTINGS_ENABLEBOTACCOUNTCREATION": "true",
            "MM_SERVICESETTINGS_ENABLEOUTGOINGWEBHOOKS": "true",
        }
        volume = [{"name": "data", "persistentVolumeClaim": {"claimName": "mattermost-data"}}]
        init = {
            "name": "prepare-storage",
            "image": "busybox:1.36.1",
            "command": [
                "sh",
                "-c",
                "mkdir -p " + " ".join(f"/storage/{p}" for p in folders) + " && chown -R 2000:2000 /storage",
            ],
            "volumeMounts": [{"name": "data", "mountPath": "/storage"}],
        }
        app = {
            "name": "mattermost",
            "image": MATTERMOST_IMAGE,
            "env": [self.secret_env("DATABASE_PASSWORD", "password", "application-database")]
            + [{"name": k, "value": v} for k, v in env.items()],
            "volumeMounts": [
                {
                    "name": "data",
                    "mountPath": "/mattermost/" + ("client/plugins" if p == "client-plugins" else p),
                    "subPath": p,
                }
                for p in folders
            ],
            "resources": {"requests": {"cpu": "200m", "memory": "512Mi"}, "limits": {"memory": "2Gi"}},
            **self.probes(),
        }
        return [self.deployment(self.slug, app, volume, initContainers=[init], securityContext={"fsGroup": 2000})]

    def record_query(self, token):
        return f"SELECT count(*) FROM posts WHERE message = 'change-{token}' AND deleteat = 0;"

    def mattermost_pods(self):
        return list(self.mattermost_pod_starts())

    def mattermost_pod_starts(self):
        """Each Mattermost pod's creation time in epoch milliseconds, to date a restart.

        An oracle that compares the pods it saw at handover with the pods running now learns
        *that* one was replaced; the times say *when*, which is what tells a side effect of the
        agent's own rollout apart from damage the agent left behind.
        """
        pods = json.loads(self.command("get", "pods", "-l", f"app={self.slug}", "-o", "json"))["items"]
        out = {}
        for pod in pods:
            created = pod["metadata"].get("creationTimestamp")
            moment = datetime.fromisoformat(created.replace("Z", "+00:00")) if created else None
            out[pod["metadata"]["name"]] = int(moment.timestamp() * 1000) if moment else None
        return out


# Existing class names remain available to callers.
Mattermost = MattermostApplication
