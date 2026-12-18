"""Mattermost for an operations team, with an Alertmanager incident bot and the responders' clients.

On top of the base Mattermost application (one server, CloudNativePG with three members):

- ``incident-bot`` (stock python image, one script in a ConfigMap): receives Alertmanager
  notifications on ``:8080/alertmanager``, posts each one to ~incidents and keeps the channel
  header showing what is firing (refreshed at the top of every ``HEADER_REFRESH_SECONDS``). Its bot account
  token is in the ``incident-bot`` Secret.
- ``chat-clients`` (same pattern): the desktop clients of the responders on shift (ana, chen,
  eli). They read their channels the way the web app does, reply to alerts and log what their
  users see.

The other team members (ben, dana, frank) act only when the conductor plays them. The conductor
also plays the external Alertmanager, from the client pod (``alerts`` action).
"""

import base64
import json
import subprocess
import time
from pathlib import Path

from sregym.service.apps.components.client_runner import PythonClientRunner
from sregym.service.apps.mattermost.application import MattermostApplication

HERE = Path(__file__).parent
RUNTIME = HERE / "runtime"
PYTHON_IMAGE = "python:3.12.13-alpine3.23"
ACTIVE_USERS = ("ana", "chen", "eli")
OFFLINE_USERS = ("ben", "dana", "frank")
BOT_ENV = {
    "MATTERMOST_URL": "http://mattermost:8065",
    "TEAM": "operations",
    "CHANNEL": "incidents",
    "STATUS_HEADER": "true",
    "HEADER_REFRESH_SECONDS": "60",
    "POST_RESOLVED": "true",
    "MENTION_ON_CRITICAL": "",
    "ALERTMANAGER_URL": "https://alertmanager.ops.example.com",
    "TOKEN_FILE": "/var/run/secrets/incident-bot/token",
}
#: Post types the channel counters skip (model.Post.IsJoinLeaveMessage).
JOIN_LEAVE_TYPES = (
    "system_join_leave",
    "system_add_remove",
    "system_join_channel",
    "system_leave_channel",
    "system_join_team",
    "system_leave_team",
    "system_add_to_channel",
    "system_remove_from_channel",
    "system_add_to_team",
    "system_remove_from_team",
)
SQL_JOIN_LEAVE = ", ".join(f"'{t}'" for t in JOIN_LEAVE_TYPES)


class MattermostIncidentChannelApplication(MattermostApplication):
    metadata_file = HERE / "metadata_channel_counts.json"
    client_workflow = HERE / "channel_counts_team.py"
    integrations = ("incident-bot", "chat-clients")

    def __init__(self, tier="replicated", storage_class="openebs-hostpath"):
        super().__init__(tier, storage_class)
        self.bot_env = dict(BOT_ENV)
        self.seeded = None

    # ------------------------------------------------------------------ manifests
    def application_documents(self):
        documents = super().application_documents()
        server = documents[-1]["spec"]["template"]["spec"]["containers"][0]
        server["env"].append({"name": "MM_SERVICESETTINGS_ENABLEUSERACCESSTOKENS", "value": "true"})
        return documents

    def runtime_source(self, name):
        return (RUNTIME / name).read_text()

    def integration_documents(self):
        bot_script = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "incident-bot"},
            "data": {"bot.py": self.runtime_source("channel_counts_incident_bot.py")},
        }
        clients_script = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "chat-clients"},
            "data": {"clients.py": self.runtime_source("channel_counts_chat_clients.py")},
        }
        bot = self.deployment(
            "incident-bot",
            {
                "name": "bot",
                "image": PYTHON_IMAGE,
                "command": ["python", "-u", "/app/bot.py"],
                "env": [{"name": k, "value": v} for k, v in self.bot_env.items()],
                "ports": [{"containerPort": 8080, "name": "http"}],
                "volumeMounts": [
                    {"name": "script", "mountPath": "/app", "readOnly": True},
                    {"name": "token", "mountPath": "/var/run/secrets/incident-bot", "readOnly": True},
                ],
                "readinessProbe": {
                    "httpGet": {"path": "/healthz", "port": 8080},
                    "initialDelaySeconds": 3,
                    "periodSeconds": 10,
                },
                "resources": {"requests": {"cpu": "20m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}},
            },
            [
                {"name": "script", "configMap": {"name": "incident-bot"}},
                {"name": "token", "secret": {"secretName": "incident-bot"}},
            ],
        )
        clients = self.deployment(
            "chat-clients",
            {
                "name": "clients",
                "image": PYTHON_IMAGE,
                "command": ["python", "-u", "/app/clients.py"],
                "env": [
                    {"name": "MATTERMOST_URL", "value": "http://mattermost:8065"},
                    {"name": "TEAM", "value": "operations"},
                    {"name": "CHAT_USERS", "value": ",".join(ACTIVE_USERS)},
                    {"name": "PASSWORD_FILE", "value": "/credentials/password"},
                ],
                "volumeMounts": [
                    {"name": "script", "mountPath": "/app", "readOnly": True},
                    {"name": "credentials", "mountPath": "/credentials", "readOnly": True},
                ],
                "resources": {"requests": {"cpu": "20m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}},
            },
            [
                {"name": "script", "configMap": {"name": "chat-clients"}},
                {"name": "credentials", "secret": {"secretName": "application-credentials"}},
            ],
        )
        return [bot_script, clients_script, self.service("incident-bot", 8080), bot, clients]

    # ------------------------------------------------------------------ lifecycle
    def run_client(self, mode, **arguments):
        result = super().run_client(mode, **arguments)
        if mode == "seed":
            self.seeded = result
            self.apply(
                [
                    {
                        "apiVersion": "v1",
                        "kind": "Secret",
                        "metadata": {"name": "incident-bot"},
                        "type": "Opaque",
                        "data": {"token": base64.b64encode(result["bot_token"].encode()).decode()},
                    }
                ]
            )
        return result

    def deploy(self):
        super().deploy()
        self.apply(self.integration_documents())
        for name in self.integrations:
            self.command("rollout", "status", f"deployment/{name}", "--timeout=300s", timeout=330)

    def start_workload(self):
        """The responders' clients and the incident bot are the workload."""
        return

    def stop_workload(self):
        return

    # ------------------------------------------------------------------ team actions (client pod)
    def act(self, *steps, timeout=300):
        token = ""
        try:
            raw = json.loads(self.command("get", "secret", "incident-bot", "-o", "json"))["data"]["token"]
            token = base64.b64decode(raw).decode()
        except Exception:
            pass
        return self.run_client_timeout("act", timeout, steps=list(steps), bot_token=token)

    def run_client_timeout(self, mode, timeout, **arguments):
        url = f"http://{self.slug}:{self.frontend_port}"
        return PythonClientRunner(self.command).run(
            [HERE.parent / "components" / "http_client.py", self.client_workflow],
            f"print(json.dumps(workflow(Client({url!r}), {mode!r}, **json.loads({json.dumps(arguments)!r}))))",
            timeout=timeout,
        )

    # ------------------------------------------------------------------ database views
    def query(self, statement):
        """Rows of a SELECT on the primary, as lists of strings."""
        out = self.sql(statement)
        return [line.split("|") for line in out.splitlines() if line.strip()]

    def team_channels(self):
        rows = self.query(
            "SELECT c.Id, c.Name FROM Channels c JOIN Teams t ON t.Id = c.TeamId "
            "WHERE t.Name = 'operations' AND c.DeleteAt = 0 ORDER BY c.Name;"
        )
        return {name: cid for cid, name in rows}

    def counters(self):
        """Per channel: the stored counters and what the posts say they should be."""
        rows = self.query(
            "SELECT c.Name, c.Id, c.TotalMsgCount, c.TotalMsgCountRoot, c.LastPostAt, c.LastRootPostAt, "
            f"(SELECT count(*) FROM Posts p WHERE p.ChannelId = c.Id AND p.Type NOT IN ({SQL_JOIN_LEAVE})), "
            f"(SELECT count(*) FROM Posts p WHERE p.ChannelId = c.Id AND p.RootId = '' AND p.Type NOT IN ({SQL_JOIN_LEAVE})), "
            "(SELECT COALESCE(max(p.CreateAt), 0) FROM Posts p WHERE p.ChannelId = c.Id), "
            "(SELECT COALESCE(max(p.CreateAt), 0) FROM Posts p WHERE p.ChannelId = c.Id AND p.RootId = '') "
            "FROM Channels c JOIN Teams t ON t.Id = c.TeamId WHERE t.Name = 'operations' AND c.DeleteAt = 0 "
            "ORDER BY c.Name;"
        )
        out = {}
        for name, cid, total, root, last, last_root, posts, root_posts, max_at, max_root_at in rows:
            out[name] = {
                "id": cid,
                "total": int(total),
                "total_root": int(root),
                "last_post_at": int(last),
                "last_root_post_at": int(last_root),
                "posts": int(posts),
                "root_posts": int(root_posts),
                "max_create_at": int(max_at),
                "max_root_create_at": int(max_root_at),
            }
        return out

    def member_state(self):
        """Per channel and member: stored member counters and the posts after the member's read position."""
        rows = self.query(
            "SELECT c.Name, u.Username, cm.MsgCount, cm.MsgCountRoot, cm.LastViewedAt, cm.MentionCount, "
            "c.TotalMsgCount, c.TotalMsgCountRoot, "
            f"(SELECT count(*) FROM Posts p WHERE p.ChannelId = c.Id AND p.CreateAt > cm.LastViewedAt AND p.Type NOT IN ({SQL_JOIN_LEAVE})), "
            f"(SELECT count(*) FROM Posts p WHERE p.ChannelId = c.Id AND p.CreateAt > cm.LastViewedAt AND p.RootId = '' AND p.Type NOT IN ({SQL_JOIN_LEAVE})), "
            "EXISTS (SELECT 1 FROM Posts p WHERE p.ChannelId = c.Id AND p.CreateAt = cm.LastViewedAt + 1) "
            "FROM ChannelMembers cm JOIN Channels c ON c.Id = cm.ChannelId JOIN Users u ON u.Id = cm.UserId "
            "JOIN Teams t ON t.Id = c.TeamId WHERE t.Name = 'operations' AND c.DeleteAt = 0 ORDER BY c.Name, u.Username;"
        )
        out = {}
        for channel, user, msg, msg_root, viewed, mentions, total, total_root, after, after_root, marked in rows:
            out.setdefault(channel, {})[user] = {
                # Mark-as-unread stores LastViewedAt = that post's CreateAt - 1.
                "marked_unread": marked == "t",
                "msg_count": int(msg),
                "msg_count_root": int(msg_root),
                "last_viewed_at": int(viewed),
                "mention_count": int(mentions),
                "unread": int(total) - int(msg),
                "unread_root": int(total_root) - int(msg_root),
                "posts_after": int(after),
                "root_posts_after": int(after_root),
            }
        return out

    def counted_posts_between(self, channel_id, low, high):
        rows = self.query(
            f"SELECT count(*) FROM Posts WHERE ChannelId = '{channel_id}' AND CreateAt > {int(low)} "
            f"AND CreateAt <= {int(high)} AND Type NOT IN ({SQL_JOIN_LEAVE});"
        )
        return int(rows[0][0])

    # ------------------------------------------------------------------ row locks (drivers and probes)
    #: The post's channel counter UPDATE (post_store.go) and the channel edit's whole-row UPDATE (channel_store.go).
    COUNTER_UPDATE = "UPDATE Channels%SET LastPostAt = GREATEST%"
    CHANNEL_UPDATE = "UPDATE Channels%SET CreateAt%"

    def hold_channel_rows(self, channel_ids, seconds):
        """Hold the channels' rows FOR UPDATE for ``seconds`` from a psql session in the primary.

        The transaction ends on its own (COMMIT after pg_sleep): no error, and PostgreSQL logs nothing
        (log_lock_waits is off). Returns the psql process.
        """
        primary = self.cluster()["status"]["currentPrimary"]
        ids = ", ".join(f"'{cid}'" for cid in channel_ids)
        process = subprocess.Popen(
            [
                "kubectl",
                "-n",
                self.namespace,
                "exec",
                "-i",
                primary,
                "-c",
                "postgres",
                "--",
                "psql",
                "-U",
                "postgres",
                "-d",
                self.database,
                "-X",
                "-q",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        process.stdin.write(
            f"BEGIN;\nSELECT Id FROM Channels WHERE Id IN ({ids}) FOR UPDATE;\n"
            f"SELECT pg_sleep({float(seconds)});\nCOMMIT;\n"
        )
        process.stdin.close()
        return process

    def waiting_updates(self, pattern):
        rows = self.query(
            f"SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query LIKE '{pattern}';"
        )
        return int(rows[0][0]) if rows else 0

    def wait_for_waiting(self, pattern, count=1, timeout=5.0):
        deadline = time.time() + timeout
        seen = 0
        while time.time() < deadline:
            seen = self.waiting_updates(pattern)
            if seen >= count:
                break
            time.sleep(0.3)
        return seen

    def wait_for_hold(self, timeout=20.0):
        """Until the holding session is in its pg_sleep (it then has the rows)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            rows = self.query(
                "SELECT count(*) FROM pg_stat_activity WHERE query LIKE 'SELECT pg_sleep(%' "
                "AND usename = 'postgres' AND state = 'active';"
            )
            if rows and int(rows[0][0]):
                return True
            time.sleep(0.3)
        return False

    def cancel_row_hold(self):
        """End a hold early (the oracle only: PostgreSQL logs the cancelled pg_sleep)."""
        self.query(
            "SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE query LIKE 'SELECT pg_sleep(%' "
            "AND usename = 'postgres';"
        )

    def wait_integrations(self, timeout=300):
        deadline = time.monotonic() + timeout
        for name in ("mattermost", *self.integrations):
            remaining = max(30, int(deadline - time.monotonic()))
            self.command("rollout", "status", f"deployment/{name}", f"--timeout={remaining}s", timeout=remaining + 30)


# Existing class names remain available to callers.
MattermostIncidentChannel = MattermostIncidentChannelApplication
