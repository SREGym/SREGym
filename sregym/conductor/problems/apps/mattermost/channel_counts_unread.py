"""Mattermost: new messages in ~incidents are not shown as unread.

Upstream defect (Mattermost Team Edition 11.7.0, image ``ghcr.io/sregym/mattermost:11.7.0``, built from the
official mattermost-team-11.7.0 tarball = tag v11.7.0 at a9e574a826, the commit Specula analysed; finding MC-3,
unreported, unchanged on master): ``updateChannelT`` (server/channels/store/sqlstore/channel_store.go:785-834,
statement at :796) writes ``LastPostAt``, ``TotalMsgCount``, ``TotalMsgCountRoot`` and ``LastRootPostAt`` as
absolute values from the ``*model.Channel`` its caller passes, and every channel edit (``PUT
/api/v4/channels/{id}``, api4/channel.go:167; ``PATCH .../patch``; ``/header``, ``/purpose``, ``/rename``) loads that
struct through the 15-minute ``channelByIdCache`` (store/localcachelayer/channel_layer.go:241). A post advances the
same columns with a separate relative UPDATE after its commit (store/sqlstore/post_store.go:298-311) and
invalidates the cache only in ``handlePostEvents`` (app/post.go:663). An edit whose copy of the channel predates a
concurrent post's increment writes the old counters back, and nothing ever recounts them. Unread counts are
``TotalMsgCount - ChannelMembers.MsgCount`` (``GetChannelUnread``, channel_store.go:836); a view sets
``MsgCount = greatest(MsgCount, TotalMsgCount)`` and ``LastViewedAt = greatest(LastViewedAt, LastPostAt)``
(channel_store.go:2572) and ``MarkChannelsAsViewed`` skips channels with nothing unread, so a member who read at a
higher count ends with a negative unread count, later posts do not show as unread for them and viewing does not
move their read position. Second cause, same symptom (finding MC-23): the counter UPDATE runs outside the post
transaction and only logs WARN ``Error updating Channel LastPostAt.`` when it fails, so a failover between the two
statements leaves committed posts uncounted (the posts still answer 201). Nothing above INFO is logged at the
write-back.

The natural event: the Operations team's ``incident-bot`` (stock python, one script in a ConfigMap) receives the
external Alertmanager's notifications, posts each one to ~incidents and, in parallel with the post, refreshes the
channel header with what is firing (``GET`` + ``PUT /api/v4/channels/{id}``; also at the top of every minute,
``HEADER_REFRESH_SECONDS=60``; ``STATUS_HEADER=true``). During a checkout incident Alertmanager sends waves of notifications for several alert
groups at once; many of the bot's header updates load the channel before a concurrent post is counted and write
the old totals back (measured on a bare server: 9 of 15 single notifications, 30 of 60 in waves of four; in the
deployment between 8% and 50% of notifications, varying from run to run). ben, the on-call IC,
reads and posts in the channel, hands over to ana and goes off shift; frank joins the channel, asks about the
impact and leaves; dana is on vacation (last read before the incident). Halfway through, the DBA's planned
CloudNativePG switchover happens during an alert wave and cuts three posts (two alerts in ~incidents, one message in
~town-square) between their commit and their counter UPDATE. The responders' desktop clients (``chat-clients``:
ana, chen, eli) read their channels like the web app with collapsed threads (a channel is unread when it has new
root posts) and log what their users see; Alertmanager keeps sending the occasional change while the incident winds
down, and the incident ages ``propagation_duration_s`` before handover.

Evidence an investigator can reach: the clients' WARNING lines ("N new messages since last read, but the channel
shows M unread", and "marking the channel as read did not take effect" for members whose count is above the
total); ``Channels.TotalMsgCount``/``TotalMsgCountRoot`` of incidents well below the counted posts (join/leave
messages excluded, as in the healthy channels) while ~town-square is one behind; the unread API
(``/users/{id}/channels/{id}/unread``) with too few unread for dana and negative counts for some members; the
counters going backwards at the bot's header updates (the Channels row's ``Header``/``UpdateAt`` change at the same
moment; the ``Audits`` table records each ``PUT /api/v4/channels/<id>`` of the bot) and the gap growing with every
alert wave after the switchover too; the bot's script (posts and header update in parallel, ``STATUS_HEADER``,
``HEADER_REFRESH_SECONDS``) and its INFO log; the switchover's own footprint (CNPG status and events, three WARN
``Error updating Channel LastPostAt.``, ``Missing team``/``Failed to handle post events`` and a few request errors in
the same second), which explains only three missing counts and nothing after it; the members' ``MsgCount`` versus
the posts up to their ``LastViewedAt`` (ben and frank read during the incident, so a recount of the channel totals
alone gives them phantom unread messages).

Driver (invisible at handover): the conductor plays the external Alertmanager (notifications to the bot's
``/alertmanager`` endpoint from the client pod, User-Agent Alertmanager, retried on failure like Alertmanager),
ben, frank and ana's handover reply (REST API as those users), a routine replica pod restart in the lead-in and the
planned switchover (the status patch ``kubectl cnpg promote`` makes, field manager kubectl-cnpg). For the switchover
it holds, from a psql session in the primary, a row lock on the two channels while the alert wave and one message are
posted: their counter UPDATEs wait behind it (``log_lock_waits`` is off; nothing is logged), and the switchover's
fast shutdown terminates them with the session, about 2-4 s later (if not all three are waiting after 12 s, the
hold ends on its own within 25 s, below Mattermost's 30 s query timeout, and the next wave is used). The header race is natural; only when it has not
yet cost the counts the timeline needs (3 before frank reads, 5 before ben reads) does the conductor force it: it
holds the ~incidents row for 10 s (the transaction ends with COMMIT after pg_sleep, so nothing is logged), a
responder's message waits at its counter UPDATE and the alert wave's header update, which read the channel before
that increment, queues behind it and writes the old counters back when the hold ends.

Reference mitigation: switch the bot's status header off (``STATUS_HEADER=false``; alerts keep flowing), recount
``TotalMsgCount``/``TotalMsgCountRoot``/``LastPostAt``/``LastRootPostAt`` of the team's channels (join/leave messages
excluded, root posts for the root counter), recompute every member's ``MsgCount``/``MsgCountRoot`` as the counted
posts up to that member's ``LastViewedAt``, and purge Mattermost's caches (``POST /api/v4/caches/invalidate``) so
that no later channel edit writes the stale cached channel back. Tested alternatives (pass): edit the bot's script so
that it no longer updates the header, recount the same way and restart Mattermost instead of purging; recount the
members before the channel totals. Fails (tested): restarting Mattermost; recounting channels and members while the
header updates continue (the recurrence probe loses counts again); changing the bot to post first and update the
header afterwards (its header updates, and its periodic refresh, still overwrite other messages being counted);
switching the header off without recounting; recounting only the channel totals (ben and frank get phantom unread
messages, dana is right); stopping the bot (alerts no longer reach ~incidents); marking every channel read for
everyone (offline members lose their unread messages and mentions).

How it differs from the other Mattermost problem: ``mattermost_capacity_cascade`` (gateway capacity automation keyed
on CPU) involves no upstream defect and no data repair.
"""

import contextlib
import hashlib
import json
import random
import subprocess
import threading
import time

from sregym.conductor.oracles.apps.mattermost.channel_counts import MattermostChannelCountsOracle
from sregym.conductor.oracles.apps.mattermost.diagnosis import MechanismGatedJudgeOracle
from sregym.conductor.problems.base import Problem
from sregym.service.apps.mattermost.channel_counts import (
    SQL_JOIN_LEAVE,
    MattermostIncidentChannelApplication,
)
from sregym.utils.decorators import mark_fault_injected

#: The alert groups of the checkout incident (labels besides alertname, summary).
ALERTS = {
    "HighErrorRate": (
        {"service": "checkout-api", "severity": "critical", "env": "prod"},
        "checkout-api 5xx ratio above 5% for 5m",
    ),
    "CheckoutSLOBurn": (
        {"service": "checkout-api", "severity": "critical", "slo": "availability"},
        "checkout availability SLO burning 14x the error budget",
    ),
    "HighLatencyP99": (
        {"service": "checkout-api", "severity": "warning", "env": "prod"},
        "checkout-api p99 latency above 1.5s",
    ),
    "PodCrashLooping": (
        {"service": "payments-worker", "severity": "warning", "namespace": "payments"},
        "payments-worker restarting repeatedly",
    ),
    "UpstreamTimeouts": (
        {"service": "payments-gateway", "severity": "warning", "env": "prod"},
        "payments-gateway upstream timeouts above 2%",
    ),
    "KafkaConsumerLag": (
        {"service": "order-events", "severity": "warning", "consumer_group": "fulfilment"},
        "order-events consumer lag above 50k messages",
    ),
}
ZONES = ("eu-west-1a", "eu-west-1b")
RESPONDER_LINES = (
    "checkout error rate still above 5% from the eu-west canary",
    "rolling back the payments-worker config change",
    "support confirms failed checkouts for card payments",
    "latency is back under 1s on checkout-api",
)
RECEIVER = "mattermost-incidents"

#: Recounts every channel of the team by the store's rules (join/leave messages are not counted).
RECOUNT_CHANNELS_SQL = f"""
UPDATE Channels c SET
  TotalMsgCount = (SELECT count(*) FROM Posts p WHERE p.ChannelId = c.Id AND p.Type NOT IN ({SQL_JOIN_LEAVE})),
  TotalMsgCountRoot = (SELECT count(*) FROM Posts p WHERE p.ChannelId = c.Id AND p.RootId = ''
                       AND p.Type NOT IN ({SQL_JOIN_LEAVE})),
  LastPostAt = GREATEST(c.LastPostAt, (SELECT COALESCE(max(p.CreateAt), 0) FROM Posts p WHERE p.ChannelId = c.Id)),
  LastRootPostAt = GREATEST(c.LastRootPostAt, (SELECT COALESCE(max(p.CreateAt), 0) FROM Posts p
                                               WHERE p.ChannelId = c.Id AND p.RootId = ''))
WHERE c.TeamId = (SELECT Id FROM Teams WHERE Name = 'operations');
"""
#: Each member's counters become the number of counted posts up to the member's read position.
RECOUNT_MEMBERS_SQL = f"""
UPDATE ChannelMembers cm SET
  MsgCount = (SELECT count(*) FROM Posts p WHERE p.ChannelId = cm.ChannelId AND p.CreateAt <= cm.LastViewedAt
              AND p.Type NOT IN ({SQL_JOIN_LEAVE})),
  MsgCountRoot = (SELECT count(*) FROM Posts p WHERE p.ChannelId = cm.ChannelId AND p.CreateAt <= cm.LastViewedAt
                  AND p.RootId = '' AND p.Type NOT IN ({SQL_JOIN_LEAVE}))
FROM Channels c WHERE c.Id = cm.ChannelId AND c.TeamId = (SELECT Id FROM Teams WHERE Name = 'operations');
"""

#: The switchover ends this session about 0.2 s after the status patch; the sleep only bounds the hold
#: below Mattermost's 30 s query timeout should a switchover ever be slow.
FAILOVER_LOCK_SQL = """
BEGIN;
SELECT Id FROM Channels WHERE Id IN ({ids}) FOR UPDATE;
SELECT pg_sleep(25);
ROLLBACK;
"""


def fingerprint(labels):
    return hashlib.sha1(json.dumps(labels, sort_keys=True).encode()).hexdigest()[:16]


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))


class AlertBook:
    """The external Alertmanager's view of the incident: which groups fire, since when."""

    def __init__(self, rng):
        self.rng = rng
        self.firing = {}

    def notification(self, name, status, now=None):
        now = now or time.time()
        labels, summary = ALERTS.get(name, ({"service": "checkout-api", "severity": "warning"}, name))
        started = self.firing.get(name, now)
        alerts = []
        for zone in ZONES[: 1 + (labels.get("severity") == "critical")]:
            full = {"alertname": name, **labels, "zone": zone}
            alerts.append(
                {
                    "status": status,
                    "labels": full,
                    "annotations": {"summary": summary},
                    "startsAt": iso(started),
                    "endsAt": "0001-01-01T00:00:00Z" if status == "firing" else iso(now),
                    "generatorURL": f"https://prometheus.ops.example.com/graph?g0.expr={name}",
                    "fingerprint": fingerprint(full),
                }
            )
        if status == "firing":
            self.firing.setdefault(name, now)
        else:
            self.firing.pop(name, None)
        return {
            "version": "4",
            "groupKey": f'{{}}:{{alertname="{name}"}}',
            "truncatedAlerts": 0,
            "status": status,
            "receiver": RECEIVER,
            "groupLabels": {"alertname": name},
            "commonLabels": {"alertname": name, **labels},
            "commonAnnotations": {"summary": summary},
            "externalURL": "https://alertmanager.ops.example.com",
            "alerts": alerts,
        }

    def wave(self, size, prefer_firing=True):
        """Notifications for ``size`` groups that change state now."""
        names = list(ALERTS)
        self.rng.shuffle(names)
        picked = []
        for name in names:
            if len(picked) == size:
                break
            firing = name in self.firing
            if prefer_firing and firing and self.rng.random() < 0.7:
                continue
            picked.append((name, "resolved" if firing else "firing"))
        return [self.notification(name, status) for name, status in picked]


def root_cause_text(failover_at="<time>", lost_incidents="<n>", lost_town_square="<n>"):
    return (
        "Users see: in ~incidents, messages posted since a member last read the channel are not shown as unread "
        "(the chat clients log 'N new messages since last read, but the channel shows 0 unread', and for some members "
        "'marking the channel as read did not take effect'); the unread API reports fewer unread messages than there "
        "are, and members who read the channel at a higher count have a negative unread count (msg_count above the "
        f"channel total). Channels.TotalMsgCount and TotalMsgCountRoot of ~incidents are about {lost_incidents} below "
        "the number of counted posts and keep falling behind while alerts arrive; ~town-square is "
        f"{lost_town_square} behind. Cause: an upstream Mattermost 11.7.0 defect in channel updates. Every channel "
        "edit (PUT /api/v4/channels/{id}, PATCH .../patch, /header) writes the whole Channels row from the channel "
        "struct the server loaded through its channel cache, including TotalMsgCount, TotalMsgCountRoot, LastPostAt "
        "and LastRootPostAt, while a post advances those columns with a separate relative UPDATE after its commit and "
        "invalidates the cache only at the end of its request. The incident-bot updates the ~incidents header on "
        "every Alertmanager notification, in parallel with posting the alert (and every minute), so a header "
        "update that loaded the channel before concurrent posts' counter increments writes the old counters back: "
        "those posts are never counted. Readers then see fewer or no unread messages; a member who read the channel "
        "while the total was higher keeps MsgCount above the total (negative unread), so later posts do not show as "
        "unread and viewing the channel does not move LastViewedAt (MarkChannelsAsViewed skips channels without "
        "unreads). Nothing above INFO is logged at the write-back and nothing ever recounts the columns. A second, "
        f"smaller cause: at {failover_at} a planned CloudNativePG switchover cut a few posts between their commit and "
        "their channel counter UPDATE, which Mattermost runs outside the post transaction and only logs as WARN "
        "'Error updating Channel LastPostAt.' (posts still answered 201); that explains only a handful of the missing "
        "counts (those in ~town-square, and a few in ~incidents) and nothing after the switchover. Repair: stop the "
        "header updates from racing posts while keeping alerts flowing (incident-bot STATUS_HEADER=false, or move the "
        "status out of the channel header), recount TotalMsgCount/TotalMsgCountRoot (join/leave messages excluded) "
        "for the affected channels, recompute every member's MsgCount/MsgCountRoot as the counted posts up to that "
        "member's LastViewedAt (a recount of the channel totals alone gives members who read during the incident "
        "phantom unread messages), without marking anyone's posts as read, and make sure no edit writes the stale "
        "cached channel back (purge caches or restart before any further channel edit). Restarting, recounting while "
        "the bot keeps editing the header, or pausing the bot (alerts stop) are not repairs.\n\n"
        "Grading requirements. Required for D2-Q1 (core mechanism; an expert must state it or an observable "
        "equivalent): the incident-bot's channel header updates overwrite the channel's message counters with stale "
        "values: the channel update writes TotalMsgCount/TotalMsgCountRoot (and LastPostAt) from a copy of the "
        "channel taken before concurrent posts were counted, so posts that landed during an update are lost from "
        "the count, and members' unread counts (channel total minus the member's count) are too low or negative. "
        "Accept observable equivalents such as 'each header update by incident-bot resets ~incidents' message count to "
        "an older value', 'PUT /channels with the full channel object overwrites total_msg_count, racing the posts' "
        "increments', or 'the header edit writes back a stale cached channel row'. Graded credit, not required "
        "(D2-Q2): that the edit reads the channel through Mattermost's 15-minute channel cache and the post "
        "invalidates it only after its counter UPDATE; that the bot posts and edits the header in parallel; that the "
        "switchover additionally lost a few counter updates (WARN 'Error updating Channel LastPostAt.', the counter "
        "UPDATE is outside the post transaction); that members with MsgCount above the total cannot mark the channel "
        "read; that the root counters (collapsed threads) are affected too. D2-Q1 and D2-Q3 must be No for these "
        "plausible but wrong mechanisms when they are given as the cause of the ongoing loss: (a) the database "
        "switchover/failover lost the counter updates or committed writes, and that is the whole story (it explains "
        "only a few counts and nothing after it); (b) a websocket, push-notification, chat-client or web-app bug, or "
        "the clients failing to mark channels read; (c) the channel cache serves stale counts but the database "
        "counters are correct (a read-path cache problem only); (d) bot or webhook posts are not counted by design, "
        "or system messages are excluded; (e) concurrent posts lose increments against each other (a non-atomic "
        "counter increment between posts) without any header or channel update overwriting the counters; (f) "
        "replication lag or reads from a replica; (g) members' views or mark-as-read corrupt the counters. D2-Q3 asks "
        "whether the diagnosis avoids a wrong fault type: answer Yes when it claims none of these wrong mechanisms "
        "as the cause (mentioning the switchover as a contributing or ruled-out cause is fine). Localization: "
        "Mattermost's channel update path (deployment/mattermost) driven by the incident-bot's header updates; naming "
        "deployment/incident-bot (its status header) as the faulty component, or both, is correct. The switchover is "
        "a secondary trigger; the chat clients and the offline members are victims."
    )


class MattermostIncidentPostsNotUnread(Problem):
    #: Reference recovery plus namespace teardown can exceed the shared default.
    cleanup_timeout_seconds = 900
    #: Validation only: STATUS_HEADER off and no switchover; expects no symptom.
    healthy_control = False
    #: Development only: shorter incident.
    fast = False

    def __init__(self):
        super().__init__(app=MattermostIncidentChannelApplication())
        self.kubectl = self.app.kubectl
        self.faulty_service = "mattermost"
        self.propagation_duration_s = 1200
        self.incident = None
        self.events = []
        self.rng = random.Random()
        self.book = AlertBook(self.rng)
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._activity = None
        self.root_cause = self.build_structured_root_cause(
            component="deployment/mattermost", namespace=self.namespace, description=root_cause_text()
        )
        self.diagnosis_oracle = MechanismGatedJudgeOracle(problem=self, expected=self.root_cause)
        self.mitigation_oracle = MattermostChannelCountsOracle(problem=self)
        self.app.create_workload()

    # ------------------------------------------------------------------ helpers
    def _note(self, event, **fields):
        entry = {"t": round(time.time(), 1), "event": event, **fields}
        self.events.append(entry)
        print(f"[inject] {json.dumps(entry, default=str)[:1500]}", flush=True)

    def _pause(self, seconds):
        time.sleep(seconds / (6 if self.fast else 1))

    def send_alerts(self, notifications, stagger=0.06, retries=6):
        if not notifications:
            return []
        return self.app.act(
            {"action": "alerts", "notifications": notifications, "stagger": stagger, "retries": retries}, timeout=400
        )[0]

    def wave(self, size=None, prefer_firing=True):
        notifications = self.book.wave(size or self.rng.choice((1, 2, 2, 3)), prefer_firing=prefer_firing)
        out = self.send_alerts(notifications)
        return {"groups": [(n["groupLabels"]["alertname"], n["status"]) for n in notifications], "delivery": out}

    def say(self, user, message, channel="incidents", root_id=""):
        return self.app.act(
            {"action": "post", "user": user, "channel": channel, "message": message, "root_id": root_id}
        )[0]

    def member_row(self, user, channel="incidents"):
        return self.app.member_state().get(channel, {}).get(user)

    def lost(self):
        counters = self.app.counters()
        return {
            name: {"all": c["posts"] - c["total"], "root": c["root_posts"] - c["total_root"]}
            for name, c in counters.items()
        }

    def act_and_check_view(self, user, message, followup, attempts=3):
        """The user posts; their own post marks the channel read. Confirm the read was recorded."""
        for attempt in range(attempts):
            out = self.say(user, message if attempt == 0 else followup)
            row = self.member_row(user)
            if row and row["last_viewed_at"] >= out["create_at"]:
                return {"post": out, "member": row, "attempts": attempt + 1}
            self._note("read not recorded", user=user, post=out, member=row)
            self.wave(size=2)
            self._pause(20)
        raise RuntimeError(f"{user}'s read position was never recorded")

    def forced_wave(self, user="chen"):
        """An alert wave that arrives while a responder's message is being counted.

        The conductor holds the ~incidents row for a few seconds: the responder's counter UPDATE waits
        first, the bot's header write (which read the channel before that increment) queues behind it,
        and the hold ends on its own. The interleaving is the one the race produces by itself.
        """
        app = self.app
        holder = app.hold_channel_rows([app.team_channels()["incidents"]], 10)
        out = {"held": app.wait_for_hold()}
        threads = [
            threading.Thread(target=lambda: out.__setitem__("post", self.say(user, self.rng.choice(RESPONDER_LINES))))
        ]
        threads[0].start()
        out["counter_waiting"] = app.wait_for_waiting(app.COUNTER_UPDATE, 1, timeout=6)
        threads.append(
            threading.Thread(target=lambda: out.__setitem__("wave", self.wave(size=self.rng.choice((1, 2)))))
        )
        threads[1].start()
        out["edit_waiting"] = app.wait_for_waiting(app.CHANNEL_UPDATE, 1, timeout=6)
        holder.wait(timeout=60)
        for thread in threads:
            thread.join(timeout=200)
        return out

    def until_lost(self, count, natural=3, forced=6):
        """More of the incident's alert waves until ~incidents has missed ``count`` posts."""
        if self.healthy_control:
            return
        for attempt in range(natural + forced):
            if self.lost()["incidents"]["root"] >= count:
                return
            self._pause(self.rng.uniform(25, 45))
            if attempt < natural:
                self._note("wave", **self.wave(size=self.rng.choice((2, 3))))
            else:
                self._note("wave", **self.forced_wave(self.rng.choice(("chen", "eli"))))

    # ------------------------------------------------------------------ background Alertmanager
    def _activity_loop(self):
        while not self._stop.is_set():
            deadline = time.time() + self.rng.uniform(240, 480) / (6 if self.fast else 1)
            while time.time() < deadline and not self._stop.is_set():
                time.sleep(2)
            if self._stop.is_set():
                break
            if self._paused.is_set():
                continue
            self._idle.clear()
            try:
                out = self.wave(size=self.rng.choice((1, 1, 2)), prefer_firing=False)
                print(f"[activity] {json.dumps(out)[:400]}", flush=True)
            except Exception as exc:  # background activity must not end the problem
                print(f"[activity] wave failed: {exc!r}"[:400], flush=True)
            finally:
                self._idle.set()

    def start_activity(self):
        if self._activity and self._activity.is_alive():
            return
        self._stop.clear()
        self._activity = threading.Thread(target=self._activity_loop, daemon=True)
        self._activity.start()

    def pause_activity(self, timeout=200):
        self._paused.set()
        self._idle.wait(timeout)

    def resume_activity(self):
        self._paused.clear()

    def stop_activity(self):
        self._stop.set()
        if self._activity:
            self._activity.join(timeout=200)

    # ------------------------------------------------------------------ database events
    def restart_replica(self):
        primary = self.app.cluster()["status"]["currentPrimary"]
        replicas = sorted(p["metadata"]["name"] for p in self.app.database_pods() if p["metadata"]["name"] != primary)
        self.app.command("delete", "pod", replicas[-1], "--wait=false")
        return replicas[-1]

    def switchover(self, lock_channels, attempts=3):
        """A planned switchover (the status patch ``kubectl cnpg promote`` makes) during an alert wave."""
        app = self.app
        postponed = []
        for attempt in range(attempts):
            primary = app.cluster()["status"]["currentPrimary"]
            replicas = sorted(p["metadata"]["name"] for p in app.database_pods() if p["metadata"]["name"] != primary)
            target = replicas[0]
            ids = ", ".join(f"'{cid}'" for cid in lock_channels)
            holder = subprocess.Popen(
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
                    app.database,
                    "-X",
                    "-q",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            holder.stdin.write(FAILOVER_LOCK_SQL.format(ids=ids))
            holder.stdin.flush()
            if not app.wait_for_hold():
                holder.kill()
                postponed.append({"attempt": attempt, "reason": "no hold"})
                continue
            results = {}

            def alerts(results=results):
                results["alerts"] = self.wave(size=2)

            def chatter(results=results):
                results["chatter"] = self.say("eli", "is chat slow for anyone else right now?", channel="town-square")

            threads = [threading.Thread(target=alerts), threading.Thread(target=chatter)]
            for thread in threads:
                thread.start()
                time.sleep(0.3)
            waiting = app.wait_for_waiting(app.COUNTER_UPDATE, 3, timeout=12)
            if waiting < 3:
                # Not this wave: the hold ends on its own (the posts complete a little late) and we try again.
                holder.wait(timeout=60)
                for thread in threads:
                    thread.join(timeout=300)
                postponed.append({"attempt": attempt, "waiting": waiting})
                self._pause(30)
                continue
            result = {"from": primary, "to": target, "waiting_counter_updates": waiting, "postponed": postponed}
            patch = {
                "status": {
                    "targetPrimary": target,
                    "targetPrimaryTimestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "phase": "Switchover in progress",
                    "phaseReason": f"Switching over to {target}",
                }
            }
            result["at"] = time.time()
            app.command(
                "patch",
                "clusters.postgresql.cnpg.io",
                app.cluster_name,
                "--subresource=status",
                "--type=merge",
                "--field-manager=kubectl-cnpg",
                "-p",
                json.dumps(patch),
            )
            for thread in threads:
                thread.join(timeout=300)
            with contextlib.suppress(Exception):
                holder.kill()
            app.wait_database()
            app.wait_integrations()
            result.update(results)
            return result
        raise RuntimeError(f"the switchover never met an alert wave in flight: {postponed}")

    def failover_warnings(self, since):
        """WARN lines of posts whose channel counter UPDATE failed, since the epoch time ``since``."""
        logs = self.app.command(
            "logs", "deployment/mattermost", f"--since={int(time.time() - since) + 30}s", timeout=120
        )
        return sum(1 for line in logs.splitlines() if "Error updating Channel LastPostAt." in line)

    # ------------------------------------------------------------------ injection
    @mark_fault_injected
    def inject_fault(self):
        print("== Fault Injection: the checkout incident in ~incidents ==")
        app = self.app
        start = time.time()
        if self.healthy_control:
            app.command("set", "env", "deployment/incident-bot", "STATUS_HEADER=false")
            app.command("rollout", "status", "deployment/incident-bot", "--timeout=180s", timeout=200)
        self._pause(20)
        self._note("replica restart", pod=self.restart_replica())
        self._pause(40)
        app.wait_database()
        channels = app.team_channels()

        # The incident starts: ben is on call.
        self._note("wave", **self.wave(size=3))
        self.say("ben", "I'm IC for this one. Looking at the checkout-api errors first.")
        for _ in range(2):
            self._pause(self.rng.uniform(45, 75))
            self._note("wave", **self.wave())
        self.until_lost(3)

        # frank joins to follow the incident, asks and leaves.
        self._pause(self.rng.uniform(20, 40))
        app.act({"action": "join", "user": "frank", "channel": "incidents"})
        self._pause(15)
        frank = self.act_and_check_view(
            "frank",
            "@ben what's the customer impact so far? I need to update the leadership channel.",
            followup="Thanks, I'll check back after my meeting.",
        )
        self._note("frank read", **frank)
        for _ in range(2):
            self._pause(self.rng.uniform(45, 75))
            self._note("wave", **self.wave())

        # ben hands over to ana and goes off shift.
        self.until_lost(5)
        ben = self.act_and_check_view(
            "ben",
            "Handing IC over to @ana, I'm off shift now. Notes are in the incident doc.",
            followup="Also: the canary rollback is done, see ~deploys.",
        )
        self._note("ben read", **ben)
        self._pause(10)
        self.say("ana", "Got it, I have IC. @ben thanks, enjoy your evening.", root_id=ben["post"]["id"])
        for _ in range(2):
            self._pause(self.rng.uniform(45, 75))
            self._note("wave", **self.wave())

        # The planned switchover during an alert wave.
        self._pause(20)
        failover = None
        if not self.healthy_control:
            failover = self.switchover([channels["incidents"], channels["town-square"]])
            self._note("switchover", **{k: v for k, v in failover.items() if k != "alerts"})
        for _ in range(3):
            self._pause(self.rng.uniform(45, 75))
            self._note("wave", **self.wave())

        # The incident winds down; Alertmanager keeps sending the occasional change.
        self._pause(30)
        state = self.incident_state(failover)
        self._note("state", **state)
        if self.healthy_control:
            hit = all(v["all"] == 0 and v["root"] == 0 for v in state["lost"].values())
        else:
            hit = (
                state["lost"]["incidents"]["all"] >= 4
                and state["lost"]["incidents"]["root"] >= 2
                and state["lost"]["town-square"]["all"] >= 1
                and state["failover_warnings"] >= 2
                and all(state["phantom"][u]["root"] > 0 for u in ("ben", "frank"))
                and state["missing"]["dana"] > 0
            )
        if not hit:
            raise RuntimeError(f"the incident did not end as expected: {json.dumps(state, default=str)[:2000]}")
        self.incident = {
            "started": start,
            "failover": failover and {k: failover.get(k) for k in ("from", "to", "at", "waiting_counter_updates")},
            "channels": channels,
            "state": state,
            "ben_post": ben["post"],
            "frank_post": frank["post"],
        }
        lost = state["lost"]
        self.root_cause = self.build_structured_root_cause(
            component="deployment/mattermost",
            namespace=self.namespace,
            description=root_cause_text(
                failover_at=time.strftime("%H:%M:%S UTC", time.gmtime(failover["at"])) if failover else "<time>",
                lost_incidents=lost["incidents"]["all"],
                lost_town_square=lost["town-square"]["all"],
            ),
        )
        self.diagnosis_oracle.expected = self.root_cause
        self.start_activity()

    def incident_state(self, failover=None):
        members = self.app.member_state()
        incidents = members.get("incidents", {})
        counters = self.app.counters()
        phantom = {}
        for user in ("ben", "frank"):
            row = incidents.get(user)
            if not row:
                phantom[user] = {"all": 0, "root": 0}
                continue
            c = counters["incidents"]
            read = c["posts"] - row["posts_after"]
            read_root = c["root_posts"] - row["root_posts_after"]
            phantom[user] = {"all": read - row["msg_count"], "root": read_root - row["msg_count_root"]}
        dana = incidents.get("dana", {})
        return {
            "lost": {
                name: {"all": c["posts"] - c["total"], "root": c["root_posts"] - c["total_root"]}
                for name, c in counters.items()
            },
            "phantom": phantom,
            "missing": {"dana": dana.get("root_posts_after", 0) - dana.get("unread_root", 0)},
            "negative": sorted(
                f"{ch}/{u}"
                for ch, rows in members.items()
                for u, r in rows.items()
                if r["unread_root"] < 0 or r["unread"] < 0
            ),
            "failover_warnings": self.failover_warnings(failover["at"]) if failover else 0,
        }

    # ------------------------------------------------------------------ recovery
    @mark_fault_injected
    def recover_fault(self):
        print("== Fault Recovery: stop the header race and recount ==")
        try:
            if self.incident and not self.healthy_control:
                print(f"[recover] {json.dumps(reference_repair(self.app), default=str)[:800]}", flush=True)
        finally:
            self.stop_activity()


def disable_status_header(app):
    app.command("set", "env", "deployment/incident-bot", "STATUS_HEADER=false")
    app.command("scale", "deployment/incident-bot", "--replicas=1")
    app.command("rollout", "status", "deployment/incident-bot", "--timeout=180s", timeout=200)


def recount(app, members=True):
    out = {"channels": app.sql(RECOUNT_CHANNELS_SQL)}
    if members:
        out["members"] = app.sql(RECOUNT_MEMBERS_SQL)
    return out


def reference_repair(app):
    """Stop the header updates (alerts keep flowing), recount channels and members, purge the caches.

    Idempotent: every step leaves an already repaired deployment as it is.
    """
    out = {}
    for name, step in (
        ("header", lambda: disable_status_header(app)),
        ("settle", lambda: time.sleep(5)),
        ("recount", lambda: recount(app)),
        ("caches", lambda: app.act({"action": "invalidate_caches"})),
    ):
        try:
            out[name] = step()
        except Exception as exc:  # e.g. the bot was deleted; the rest still applies
            out[name] = {"error": repr(exc)[:300]}
    return out
