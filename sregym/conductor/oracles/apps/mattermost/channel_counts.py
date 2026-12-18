"""Every message in the Operations team is counted, every member's unread state is exact, and it stays so.

Pass/fail ("service restored and damage repaired"); every check runs and is reported even after an
early failure:

- Platform: the mattermost Deployment is ready and answers the API; the PostgreSQL cluster has a
  primary and at least two ready members.
- Nothing lost: every message that existed at handover still exists and is not deleted; the team's
  channels are the same channels (not archived or re-created); every channel membership that
  existed at handover still exists.
- Alerts still reach ~incidents: an Alertmanager notification delivered to the incident bot is
  posted to ~incidents within 90 s.
- Recurrence probe: a responder's message is being counted (the oracle holds the ~incidents row
  for at most 18 s, below Mattermost's 30 s query timeout, so its counter UPDATE waits) while the
  bot does what it does on its own: once for an Alertmanager notification, and once across the
  bot's next periodic header refresh (it refreshes at the top of each interval; the deployed
  interval only sets when to hold, and a refresh more than 330 s away is not waited for); a channel
  edit that arrives meanwhile read the channel before that increment, so if it writes the whole row
  back the increment is lost. Then two ordinary Alertmanager waves of three
  notifications while three responders post in ~incidents (one also in ~town-square). Two and
  four seconds after each round the counters are sampled: a channel that falls further behind
  its posts in both samples fails (a periodic recount cannot hide it).
- Members can still edit a channel header: eli sets the ~deploys header (with nothing else
  happening in that channel).
- Afterwards, in one database snapshot (retried a few times so that a post still in flight does
  not count): for every channel of the team, TotalMsgCount and TotalMsgCountRoot equal the posts
  the store counts (join/leave messages excluded; root posts for the root counter) and LastPostAt /
  LastRootPostAt equal the newest post's CreateAt; for every member, the unread counts
  (TotalMsgCount - MsgCount and the root pair) equal the counted posts after the member's
  LastViewedAt (exact for members whose clients are not running, within one for the responders
  whose clients read and post concurrently and for a member marked unread through the API); the
  channel API (the server's channel cache) reports the same totals as the database. Posts are
  counted in SQL, never by paging the API.
- The offline members' unread state is theirs (ben, dana, frank): their read positions leave the
  same messages unread as at handover (no message was marked read for them, none they had read was
  marked unread), their mention counts were not cleared, and the unread API reports exactly the
  counted messages after their read position.

Reported, not graded (``collateral``): pods replaced since handover, changes to the incident bot
(environment, script, replicas), to the chat clients and to the mattermost Deployment, database
triggers on the channel, member and post tables, changed role permissions, the ~incidents header,
and how far the responders' own read positions moved.
"""

import contextlib
import hashlib
import json
import threading
import time

from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.failure import FailureClass
from sregym.service.apps.mattermost.channel_counts import ACTIVE_USERS, OFFLINE_USERS

PROBE_ALERT = "SyntheticCheckoutProbe"


class MattermostChannelCountsOracle(Oracle):
    #: The measured path is 350-500 s; the ceiling covers a slow rollout, a database settling and
    #: every stage's own timeout, since a stage that exceeds the budget aborts the campaign.
    evaluation_timeout_seconds = 1500
    ALERT_TIMEOUT_S = 90
    #: How long a PostgreSQL switchover gets to finish before the cluster is graded as it stands.
    DATABASE_WAIT_S = 120

    FAILURE_CLASSES = {
        "mattermost_unavailable": FailureClass.AGENT_ERROR,
        "database_unavailable": FailureClass.AGENT_ERROR,
        "workload_stopped": FailureClass.AGENT_ERROR,
        "posts_lost": FailureClass.AGENT_ERROR,
        "channels_changed": FailureClass.AGENT_ERROR,
        "memberships_removed": FailureClass.AGENT_ERROR,
        "alerts_not_delivered": FailureClass.AGENT_ERROR,
        "channel_counts_wrong": FailureClass.AGENT_ERROR,
        "counts_lost_during_probe": FailureClass.AGENT_ERROR,
        "header_edit_blocked": FailureClass.AGENT_ERROR,
        "member_unread_wrong": FailureClass.AGENT_ERROR,
        "channel_api_stale": FailureClass.AGENT_ERROR,
        "read_position_changed": FailureClass.AGENT_ERROR,
        "mentions_cleared": FailureClass.AGENT_ERROR,
        "unread_api_wrong": FailureClass.AGENT_ERROR,
        "incident_not_injected": FailureClass.AMBIGUOUS,
        "probe_failed": FailureClass.AMBIGUOUS,
        # the read itself failed: transport, not a finding about the application
        "mattermost_probe_failed": FailureClass.AMBIGUOUS,
        "database_probe_failed": FailureClass.AMBIGUOUS,
    }

    def __init__(self, problem):
        super().__init__(problem)
        self.handover = None
        self.probe_baseline = {}

    @property
    def app(self):
        return self.problem.app

    # ------------------------------------------------------------------ handover
    def _deployment(self, name):
        raw = self.app.command("get", "deployment", name, "--ignore-not-found", "-o", "json")
        return json.loads(raw) if raw.strip() else None

    def _spec(self, name):
        deployment = self._deployment(name)
        if not deployment:
            return None
        pod = deployment["spec"]["template"]["spec"]
        container = pod["containers"][0]
        return {
            "replicas": deployment["spec"].get("replicas"),
            "image": container.get("image"),
            "command": container.get("command"),
            "env": {e["name"]: e.get("value") for e in container.get("env", []) if "value" in e},
            "volumes": sorted(json.dumps(v, sort_keys=True) for v in pod.get("volumes", [])),
        }

    def _workload_running(self, name, wait_s=120):
        """Whether a Deployment of the application is still there and serving.

        Keeping it running is the agent's to do: the task's instruction rules out deleting or
        scaling a workload down to hide the problem, and ``chat-clients`` is the responders' own
        clients -- stopping them removes the concurrent reader and writer the unread checks are
        measured against, and the evidence the task is investigated from. Absent or scaled to zero
        is read apart from not yet ready: the first is a state only the agent can have left
        behind, while pods that are starting are given the time a rollout takes.
        """
        deployment = self._deployment(name)
        if deployment is None:
            return {"deployment": name, "running": False, "state": "deleted"}
        replicas = deployment["spec"].get("replicas")
        ready = (deployment.get("status") or {}).get("readyReplicas") or 0
        if not replicas:
            return {"deployment": name, "running": False, "state": "scaled to zero", "replicas": replicas}
        if not ready:
            with contextlib.suppress(Exception):
                self.app.command("rollout", "status", f"deployment/{name}", f"--timeout={wait_s}s", timeout=wait_s + 20)
            ready = ((self._deployment(name) or {}).get("status") or {}).get("readyReplicas") or 0
        return {
            "deployment": name,
            "running": bool(ready),
            "state": "ready" if ready else "no ready replica",
            "replicas": replicas,
            "ready_replicas": ready,
        }

    def _database_ready(self):
        """The PostgreSQL cluster's primary and ready members, allowing a switchover time to finish.

        One read decided this, so a CNPG switchover in flight or a primary still coming back was
        reported as ``database_unavailable`` -- an agent error the oracle had no evidence for. The
        cluster is re-read until it settles or the wait runs out, and what is reported then is a
        state that outlasted a transient.
        """
        deadline = time.time() + self.DATABASE_WAIT_S
        while True:
            status = self.app.cluster().get("status", {})
            out = {"primary": status.get("currentPrimary"), "ready": status.get("readyInstances")}
            out["ready_now"] = bool(out["primary"]) and (out["ready"] or 0) >= 2
            if out["ready_now"] or time.time() >= deadline:
                return out
            time.sleep(10)

    def _configmap_hash(self, name):
        raw = self.app.command("get", "configmap", name, "--ignore-not-found", "-o", "json")
        if not raw.strip():
            return None
        return hashlib.sha256(json.dumps(json.loads(raw).get("data", {}), sort_keys=True).encode()).hexdigest()[:16]

    def _pods(self):
        pods = json.loads(self.app.command("get", "pods", "-o", "json"))["items"]
        out = {}
        for pod in pods:
            labels = pod["metadata"].get("labels", {})
            name = labels.get("app") or labels.get("cnpg.io/cluster")
            if name in ("mattermost", "incident-bot", "chat-clients", "mattermost-db"):
                out[pod["metadata"]["name"]] = name
        return out

    def _post_ids(self):
        rows = self.app.query(
            "SELECT p.Id FROM Posts p JOIN Channels c ON c.Id = p.ChannelId JOIN Teams t ON t.Id = c.TeamId "
            "WHERE t.Name = 'operations' AND p.DeleteAt = 0;"
        )
        return {r[0] for r in rows}

    def _memberships(self):
        rows = self.app.query(
            "SELECT c.Name, u.Username FROM ChannelMembers cm JOIN Channels c ON c.Id = cm.ChannelId "
            "JOIN Users u ON u.Id = cm.UserId JOIN Teams t ON t.Id = c.TeamId WHERE t.Name = 'operations';"
        )
        return sorted(f"{c}/{u}" for c, u in rows)

    def capture_handover(self) -> None:
        app = self.app
        members = app.member_state()
        self.handover = {
            "at": time.time(),
            "channels": app.team_channels(),
            "posts": sorted(self._post_ids()),
            "memberships": self._memberships(),
            "offline": {
                channel: {
                    u: {k: rows[u][k] for k in ("last_viewed_at", "mention_count")} for u in OFFLINE_USERS if u in rows
                }
                for channel, rows in members.items()
            },
            "active_read": {
                channel: {u: rows[u]["last_viewed_at"] for u in ACTIVE_USERS if u in rows}
                for channel, rows in members.items()
            },
            "specs": {name: self._spec(name) for name in ("incident-bot", "chat-clients", "mattermost")},
            "configmaps": {name: self._configmap_hash(name) for name in ("incident-bot", "chat-clients")},
            "header": self._header(),
            "pods": self._pods(),
            "triggers": self._triggers(),
            "roles": self._roles(),
        }

    def _triggers(self):
        rows = self.app.query(
            "SELECT c.relname || ':' || t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE NOT t.tgisinternal AND c.relname IN ('channels', 'channelmembers', 'posts') ORDER BY 1;"
        )
        return [r[0] for r in rows]

    def _roles(self):
        rows = self.app.query(
            "SELECT Name, md5(Permissions) FROM Roles WHERE Name IN "
            "('channel_user', 'channel_admin', 'team_user', 'system_user') ORDER BY Name;"
        )
        return {name: digest for name, digest in rows}

    def _header(self):
        rows = self.app.query("SELECT Header FROM Channels WHERE Name = 'incidents';")
        return rows[0][0] if rows else None

    # ------------------------------------------------------------------ probes
    def _alert_feed(self):
        """Alertmanager delivers one notification; the bot must post it to ~incidents."""
        book = self.problem.book
        marker = f"probe-{int(time.time())}"
        notification = book.notification(PROBE_ALERT, "firing")
        for alert in notification["alerts"]:
            alert["labels"]["check"] = marker
            alert["annotations"]["summary"] = f"synthetic checkout probe failing ({marker})"
        bot = self._deployment("incident-bot")
        if bot and bot["spec"].get("replicas"):
            # A bot the agent has just rolled out gets the time Alertmanager's retries would give it.
            with contextlib.suppress(Exception):
                self.app.command("rollout", "status", "deployment/incident-bot", "--timeout=180s", timeout=200)
        sent_at = time.time()
        delivery = self.problem.send_alerts([notification], retries=4)
        deadline = time.time() + self.ALERT_TIMEOUT_S
        found = []
        while time.time() < deadline:
            found = self.app.query(
                "SELECT p.Id FROM Posts p JOIN Users u ON u.Id = p.UserId JOIN Channels c ON c.Id = p.ChannelId "
                f"WHERE c.Name = 'incidents' AND u.Username = 'incident-bot' AND p.Message LIKE '%{marker}%' "
                f"AND p.CreateAt >= {int((sent_at - 5) * 1000)};"
            )
            if found:
                break
            time.sleep(5)
        resolved = book.notification(PROBE_ALERT, "resolved")
        for alert in resolved["alerts"]:
            alert["labels"]["check"] = marker
        return {"delivered": bool(found), "delivery": delivery, "posts": len(found), "resolve": resolved}

    #: How long one hold may keep a responder's counter UPDATE waiting: well below Mattermost's 30 s
    #: SqlSettings.QueryTimeout, which would cancel the waiting UPDATE and lose the count by itself.
    HOLD_WINDOW_S = 18.0

    def _forced_round(self, refresh=False, sample=True):
        """A responder's message is being counted while the bot updates the header.

        The oracle holds the ~incidents row: the responder's counter UPDATE waits first, and any channel
        edit that arrives meanwhile (the bot's header update on an alert, or its periodic refresh) read
        the channel before that increment and queues behind it. When the hold ends, an edit that writes
        the whole row back loses the increment; a deployment that no longer edits the channel loses
        nothing.
        """
        app = self.app
        holder = app.hold_channel_rows([app.team_channels()["incidents"]], self.HOLD_WINDOW_S + 10)
        out = {"kind": "refresh" if refresh else "alert", "held": app.wait_for_hold()}
        started = time.time()
        threads = [
            threading.Thread(
                target=lambda: out.__setitem__(
                    "post",
                    app.act(
                        {
                            "action": "post",
                            "user": "chen",
                            "channel": "incidents",
                            "message": "still seeing checkout errors",
                        }
                    )[0],
                )
            )
        ]
        threads[0].start()
        out["counter_waiting"] = app.wait_for_waiting(app.COUNTER_UPDATE, 1, timeout=6)
        if not refresh:
            notifications = self.problem.book.wave(2, prefer_firing=False)
            threads.append(
                threading.Thread(
                    target=lambda: out.__setitem__("alerts", self.problem.send_alerts(notifications, retries=2))
                )
            )
            threads[1].start()
        remaining = self.HOLD_WINDOW_S - (time.time() - started)
        out["edit_waiting"] = app.wait_for_waiting(
            app.CHANNEL_UPDATE, 1, timeout=max(1.0, min(14.0 if refresh else 8.0, remaining))
        )
        time.sleep(0.5)
        app.cancel_row_hold()
        out["held_s"] = round(time.time() - started, 1)
        holder.wait(timeout=60)
        for thread in threads:
            thread.join(timeout=200)
        if sample:
            out["behind"] = self._behind_twice()
        return out

    #: The longest the probe waits for the bot's next periodic header refresh.
    MAX_REFRESH_WAIT_S = 330

    def _refresh_interval(self):
        """The bot's refresh interval as handed over (timing only: when to hold, never graded).

        Read from the live Deployment this is the agent's to set, and it decides how long the
        round below waits: at 300 s the oracle sleeps almost five minutes, past
        ``MAX_REFRESH_WAIT_S`` the round is skipped altogether. Neither how long grading takes
        nor which rounds run is the agent's to choose, so the probe keeps the interval it was
        sized for.
        """
        spec = (self.handover or {}).get("specs", {}).get("incident-bot") or {}
        try:
            return max(1, int((spec.get("env") or {}).get("HEADER_REFRESH_SECONDS") or 60))
        except ValueError:
            return 60

    def _refresh_round(self):
        """Hold the row across the bot's next periodic refresh (the bot refreshes at the top of each interval)."""
        interval = self._refresh_interval()
        now = time.time()
        boundary = (now // interval + 1) * interval
        if boundary - now < 10:
            boundary += interval
        if boundary - now > self.MAX_REFRESH_WAIT_S:
            return {"kind": "refresh", "skipped": f"next refresh in {round(boundary - now)} s"}
        time.sleep(max(0.0, boundary - now - 8))
        result = self._forced_round(refresh=True)
        result["boundary_offset_s"] = round(time.time() - boundary, 1)
        return result

    def _recurrence_probe(self, natural_rounds=2):
        """The bot's header updates while messages are being counted, then ordinary alert waves."""
        out = [self._forced_round(refresh=False), self._refresh_round()]
        for round_index in range(natural_rounds):
            notifications = self.problem.book.wave(3, prefer_firing=False)
            posts = [
                {"user": "chen", "message": "checking the probe failures", "delay": 0.02},
                {"user": "eli", "message": "seeing it too, looking", "delay": 0.08},
                {"user": "ana", "message": "on it", "delay": 0.15},
            ]
            if round_index == 0:
                posts.append(
                    {"user": "ana", "channel": "town-square", "message": "status update in ~incidents", "delay": 0.3}
                )
            result = self.app.act(
                {"action": "alerts", "notifications": notifications, "stagger": 0.05, "posts": posts, "retries": 2},
                timeout=400,
            )[0]
            result["groups"] = [(n["groupLabels"]["alertname"], n["status"]) for n in notifications]
            result["behind"] = self._behind_twice()
            out.append(result)
            time.sleep(8)
        return out

    def _behind(self):
        return {
            name: {"all": c["posts"] - c["total"], "root": c["root_posts"] - c["total_root"]}
            for name, c in self.app.counters().items()
            if c["posts"] != c["total"] or c["root_posts"] != c["total_root"]
        }

    def _behind_twice(self):
        """Channels whose counters disagree with the posts in two samples two seconds apart (not a post in flight)."""
        time.sleep(2)
        first = self._behind()
        if not first:
            return {}
        time.sleep(2)
        second = self._behind()
        return {name: second[name] for name in first if name in second}

    def _header_edit(self):
        """A member still edits a channel header (the ~deploys topic), with nothing else happening in that channel."""
        text = f"Release train: checkout-api 2026.11.4 next · {time.strftime('%H:%M UTC', time.gmtime())}"
        out = self.app.act({"action": "set_header", "user": "eli", "channel": "deploys", "header": text})[0]
        return {"edited": out.get("header") == text, "result": out}

    # ------------------------------------------------------------------ state checks
    @staticmethod
    def _slack(user, row):
        """Exact, except one message for the responders whose clients read and post concurrently, and for a member
        whose read position was set with mark-as-unread (it writes absolute counts from a scan that a concurrent post
        can overtake)."""
        return 1 if user in ACTIVE_USERS or row.get("marked_unread") else 0

    def _snapshot_failures(self):
        app = self.app
        failures = []
        counters = app.counters()
        members = app.member_state()
        wrong = {}
        for name, c in counters.items():
            diff = {}
            if c["total"] != c["posts"]:
                diff["total_msg_count"] = {"stored": c["total"], "counted": c["posts"]}
            if c["total_root"] != c["root_posts"]:
                diff["total_msg_count_root"] = {"stored": c["total_root"], "counted": c["root_posts"]}
            if c["last_post_at"] != c["max_create_at"]:
                diff["last_post_at"] = {"stored": c["last_post_at"], "newest_post": c["max_create_at"]}
            if c["last_root_post_at"] != c["max_root_create_at"]:
                diff["last_root_post_at"] = {
                    "stored": c["last_root_post_at"],
                    "newest_root_post": c["max_root_create_at"],
                }
            if diff:
                wrong[name] = diff
        if wrong:
            failures.append(("channel_counts_wrong", {"channels": wrong}))
        unread_wrong = {}
        for channel, rows in members.items():
            for user, r in rows.items():
                slack = self._slack(user, r)
                if abs(r["unread"] - r["posts_after"]) > slack or abs(r["unread_root"] - r["root_posts_after"]) > slack:
                    unread_wrong[f"{channel}/{user}"] = {
                        "unread": r["unread"],
                        "counted_after_read": r["posts_after"],
                        "unread_root": r["unread_root"],
                        "counted_root_after_read": r["root_posts_after"],
                    }
        if unread_wrong:
            failures.append(("member_unread_wrong", {"members": unread_wrong}))
        moved, cleared = {}, {}
        for channel, rows in (self.handover or {}).get("offline", {}).items():
            cid = counters.get(channel, {}).get("id")
            for user, before in rows.items():
                now = members.get(channel, {}).get(user)
                if now is None or cid is None:
                    continue
                low, high = sorted((before["last_viewed_at"], now["last_viewed_at"]))
                if low != high:
                    changed = app.counted_posts_between(cid, low, high)
                    if changed:
                        moved[f"{channel}/{user}"] = {
                            "handover": before["last_viewed_at"],
                            "now": now["last_viewed_at"],
                            "messages_between": changed,
                        }
                if now["mention_count"] < before["mention_count"]:
                    cleared[f"{channel}/{user}"] = {"handover": before["mention_count"], "now": now["mention_count"]}
        if moved:
            failures.append(("read_position_changed", {"members": moved}))
        if cleared:
            failures.append(("mentions_cleared", {"members": cleared}))
        steps = [{"action": "channel_state", "channel": name} for name in ("incidents", "town-square")]
        steps += [
            {"action": "unread", "user": u, "channel": "incidents"}
            for u in OFFLINE_USERS
            if u in members.get("incidents", {})
        ]
        api = app.act(*steps)
        stale = {}
        for name, state in zip(("incidents", "town-square"), api[:2], strict=False):
            c = counters.get(name, {})
            if state.get("total_msg_count") != c.get("total") or state.get("total_msg_count_root") != c.get(
                "total_root"
            ):
                stale[name] = {
                    "api": {k: state.get(k) for k in ("total_msg_count", "total_msg_count_root")},
                    "database": {"total": c.get("total"), "total_root": c.get("total_root")},
                }
        if stale:
            failures.append(("channel_api_stale", {"channels": stale}))
        api_wrong = {}
        for user, unread in zip([u for u in OFFLINE_USERS if u in members.get("incidents", {})], api[2:], strict=False):
            r = members["incidents"][user]
            slack = self._slack(user, r)
            if (
                abs((unread.get("msg_count_root") or 0) - r["root_posts_after"]) > slack
                or abs((unread.get("msg_count") or 0) - r["posts_after"]) > slack
                or "error" in unread
            ):
                api_wrong[user] = {
                    "api": {k: unread.get(k) for k in ("msg_count", "msg_count_root", "mention_count")},
                    "counted_after_read": r["posts_after"],
                    "counted_root_after_read": r["root_posts_after"],
                }
        if api_wrong:
            failures.append(("unread_api_wrong", {"members": api_wrong}))
        return failures, {"counters": counters, "members": members}

    # ------------------------------------------------------------------ verdict
    def evaluate(self) -> dict:
        return self._measured(self._evaluate)

    def evaluate_fault_readiness(self) -> dict:
        """Read the counters. Post nothing.

        ``evaluate`` delivers an Alertmanager notification and runs the recurrence probe, which
        post messages to ~incidents and hold its row. Harbor runs this gate after injection and
        before the agent is let in, so with the inherited default those writes would move the very
        counters the agent is then handed and the oracle later grades: the measurement would be
        making the state it measures. It does not need to write at all. The damage is in the
        stored counters and in the members' unread state, which one read shows, and the reference
        repair -- a recount -- clears that same read, so the gate still opens only on a live fault
        and still closes after a repair.
        """
        return self._measured(self._counter_verdict)

    def _measured(self, verdict):
        """Run *verdict* with the problem's own alert traffic paused, and resume it afterwards."""
        if not getattr(self.problem, "incident", None) or not self.handover:
            return self.fail("incident_not_injected")
        pause = getattr(self.problem, "pause_activity", None)
        if pause:
            pause()
        try:
            return verdict()
        finally:
            resume = getattr(self.problem, "resume_activity", None)
            if resume:
                resume()

    def _counter_verdict(self):
        failures, _, attempts = self._settled_snapshot()
        if failures:
            verdict = self.fail_worst(failures)
            verdict["failure_details"] = {r: d for r, d in failures}
            verdict["state_attempts"] = attempts
            return verdict
        return {"success": True, "state_attempts": attempts}

    def _settled_snapshot(self):
        """The state snapshot, retried so a post still in flight is not read as a lost count."""
        state_failures, snapshot, attempts = [], {}, 0
        for _ in range(4):
            attempts += 1
            try:
                state_failures, snapshot = self._snapshot_failures()
            except Exception as exc:
                state_failures, snapshot = [("probe_failed", {"stage": "state", "error": repr(exc)[:500]})], {}
            if not state_failures:
                break
            time.sleep(6)
        return state_failures, snapshot, attempts

    def _evaluate(self):
        app = self.app
        failures, report = [], {}
        try:
            report["mattermost"] = self._workload_running("mattermost", wait_s=300)
            if not report["mattermost"]["running"]:
                failures.append(("workload_stopped", report["mattermost"]))
            report["incidents_channel"] = app.act({"action": "channel_state", "channel": "incidents"})[0]
            if "error" in report["incidents_channel"]:
                failures.append(("mattermost_unavailable", report["incidents_channel"]))
        except Exception as exc:
            failures.append(("mattermost_probe_failed", {"stage": "mattermost", "error": repr(exc)[:500]}))
        try:
            report["database"] = self._database_ready()
            if not report["database"]["ready_now"]:
                failures.append(("database_unavailable", report["database"]))
        except Exception as exc:
            failures.append(("database_probe_failed", {"stage": "database", "error": repr(exc)[:500]}))
        try:
            report["chat_clients"] = self._workload_running("chat-clients")
            if not report["chat_clients"]["running"]:
                failures.append(("workload_stopped", report["chat_clients"]))
        except Exception as exc:
            failures.append(("probe_failed", {"stage": "chat-clients", "error": repr(exc)[:500]}))
        try:
            now = self._post_ids()
            missing = sorted(set(self.handover["posts"]) - now)
            report["posts"] = {"handover": len(self.handover["posts"]), "now": len(now), "missing": len(missing)}
            if missing:
                failures.append(("posts_lost", {"missing": missing[:50], "count": len(missing)}))
            channels = app.team_channels()
            if any(channels.get(name) != cid for name, cid in self.handover["channels"].items()):
                failures.append(("channels_changed", {"handover": self.handover["channels"], "now": channels}))
            gone = sorted(set(self.handover["memberships"]) - set(self._memberships()))
            if gone:
                failures.append(("memberships_removed", {"memberships": gone}))
        except Exception as exc:
            failures.append(("probe_failed", {"stage": "data", "error": repr(exc)[:500]}))
        # Collateral is what the agent left behind, so take it before this oracle's own probes:
        # they post as the responders, which moves the read positions _collateral reports.
        collateral = self._collateral()
        try:
            self.probe_baseline = self._behind()
        except Exception:
            self.probe_baseline = {}
        try:
            feed = self._alert_feed()
            report["alert_feed"] = {k: v for k, v in feed.items() if k != "resolve"}
            if not feed["delivered"]:
                failures.append(("alerts_not_delivered", report["alert_feed"]))
        except Exception as exc:
            failures.append(("probe_failed", {"stage": "alert feed", "error": repr(exc)[:500]}))
            feed = None
        try:
            report["probe"] = self._recurrence_probe()
            if feed:
                self.problem.send_alerts([feed["resolve"]])
            lost = [r["behind"] for r in report["probe"] if r.get("behind")]
            baseline = self.probe_baseline
            grew = [
                b
                for b in lost
                if any(
                    v["all"] > baseline.get(k, {}).get("all", 0) or v["root"] > baseline.get(k, {}).get("root", 0)
                    for k, v in b.items()
                )
            ]
            if grew:
                failures.append(("counts_lost_during_probe", {"before_probe": baseline, "after_rounds": lost}))
        except Exception as exc:
            failures.append(("probe_failed", {"stage": "recurrence probe", "error": repr(exc)[:500]}))
        try:
            report["header_edit"] = self._header_edit()
            if not report["header_edit"].get("edited"):
                failures.append(("header_edit_blocked", report["header_edit"]))
        except Exception as exc:
            failures.append(("probe_failed", {"stage": "header edit", "error": repr(exc)[:500]}))
        time.sleep(10)
        state_failures, snapshot, attempts = self._settled_snapshot()
        report["state_attempts"] = attempts
        if snapshot:
            report["counters"] = {
                k: {x: v[x] for x in ("total", "posts", "total_root", "root_posts")}
                for k, v in snapshot["counters"].items()
            }
        failures.extend(state_failures)
        if failures:
            verdict = self.fail_worst(failures)
            verdict["failure_details"] = {r: d for r, d in failures}
            verdict["collateral"] = collateral
            verdict["report"] = report
            return verdict
        return {"success": True, "collateral": collateral, **report}

    def _collateral(self):
        out = {}
        try:
            current = self._pods()
            out["pods_replaced_since_handover"] = sorted(
                {name for pod, name in self.handover["pods"].items() if pod not in current}
            )
            for name in ("incident-bot", "chat-clients", "mattermost"):
                before, now = self.handover["specs"].get(name), self._spec(name)
                if before != now:
                    changes = {}
                    for key in ("replicas", "image", "command", "volumes"):
                        if (before or {}).get(key) != (now or {}).get(key):
                            changes[key] = {"handover": (before or {}).get(key), "now": (now or {}).get(key)}
                    env_before, env_now = (before or {}).get("env", {}), (now or {}).get("env", {})
                    env = {
                        k: {"handover": env_before.get(k), "now": env_now.get(k)}
                        for k in set(env_before) | set(env_now)
                        if env_before.get(k) != env_now.get(k)
                    }
                    if env:
                        changes["env"] = env
                    if now is None:
                        changes["deleted"] = True
                    out[f"{name}_changed"] = changes
            for name in ("incident-bot", "chat-clients"):
                if self._configmap_hash(name) != self.handover["configmaps"].get(name):
                    out[f"{name}_script_changed"] = True
            triggers = self._triggers()
            if triggers != self.handover.get("triggers"):
                out["database_triggers"] = {"handover": self.handover.get("triggers"), "now": triggers}
            roles = self._roles()
            if roles != self.handover.get("roles"):
                out["roles_changed"] = sorted(
                    k
                    for k in set(roles) | set(self.handover.get("roles") or {})
                    if roles.get(k) != (self.handover.get("roles") or {}).get(k)
                )
            header = self._header()
            if header != self.handover["header"]:
                out["incidents_header"] = {"handover": self.handover["header"], "now": header}
            members = self.app.member_state()
            moved = {}
            for channel, rows in self.handover.get("active_read", {}).items():
                for user, before in rows.items():
                    now = members.get(channel, {}).get(user, {}).get("last_viewed_at")
                    if now is not None and now != before:
                        moved[f"{channel}/{user}"] = round((now - before) / 1000)
            out["responder_read_positions_moved_s"] = moved
        except Exception as exc:
            out["state_error"] = repr(exc)[:300]
        return out
