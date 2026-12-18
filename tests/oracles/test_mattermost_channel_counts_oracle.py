"""Pure-logic checks of the Mattermost channel-counts oracle (no cluster).

``FakeMattermost`` keeps channels, posts and members with Mattermost's counter semantics: a post
advances the channel totals (join/leave messages excluded) and LastPostAt; a view sets the member's
counts to the channel totals and LastViewedAt to LastPostAt, and is skipped when nothing is unread.
While the incident bot's status header is on, each alert it posts is lost from the totals (the
header update writes the old counters back).
"""

import json
import random
import threading
from types import SimpleNamespace

import pytest

from sregym.conductor.oracles.apps.mattermost import channel_counts as oracle_module
from sregym.conductor.oracles.apps.mattermost.channel_counts import MattermostChannelCountsOracle
from sregym.conductor.problems.apps.mattermost.channel_counts_unread import AlertBook
from sregym.service.apps.mattermost.channel_counts import JOIN_LEAVE_TYPES

CHANNELS = {"deploys": "c-dep", "incidents": "c-inc", "off-topic": "c-off", "town-square": "c-ts"}
HUMANS = ("ana", "ben", "chen", "dana", "eli", "frank")


class _Hold:
    def wait(self, timeout=None):
        return 0


class FakeMattermost:
    COUNTER_UPDATE = "counter"
    CHANNEL_UPDATE = "channel"

    def __init__(self):
        self.lock = threading.RLock()
        self.clock = 1_000_000
        self.posts = []
        self.stored = {n: {"total": 0, "total_root": 0, "last_post_at": 0, "last_root_post_at": 0} for n in CHANNELS}
        self.members = {n: {} for n in CHANNELS}
        self.header = "No alerts firing"
        self.header_on = True
        self.bot_replicas = 1
        self.stale_api = {}
        self.pods = {
            "mattermost-a": "mattermost",
            "incident-bot-a": "incident-bot",
            "chat-clients-a": "chat-clients",
            "mattermost-db-1": "mattermost-db",
        }
        self.bot_env = {"STATUS_HEADER": "true"}
        self.replicas = {}
        self.deleted = set()
        self.cluster_states = []
        self.cluster_error = None
        self.header_permission = True
        self.reconcile_on_snapshot = False

    # ------------------------------------------------------------------ Mattermost semantics
    def add_member(self, channel, user):
        self.members[channel][user] = {"msg_count": 0, "msg_count_root": 0, "last_viewed_at": 0, "mention_count": 0}
        self.post(channel, "admin", type_="system_add_to_channel", message=f"{user} added")

    def post(self, channel, user, root="", type_="", message="", lose=False, mentions=()):
        with self.lock:
            self.clock += 10
            post = {
                "id": f"p{len(self.posts)}",
                "channel": channel,
                "user": user,
                "root": root,
                "type": type_,
                "create_at": self.clock,
                "deleted": False,
                "message": message,
            }
            self.posts.append(post)
            stored = self.stored[channel]
            stored["last_post_at"] = max(stored["last_post_at"], post["create_at"])
            if not root:
                stored["last_root_post_at"] = max(stored["last_root_post_at"], post["create_at"])
            if type_ not in JOIN_LEAVE_TYPES and not lose:
                stored["total"] += 1
                stored["total_root"] += 0 if root else 1
            for name in mentions:
                self.members[channel][name]["mention_count"] += 1
            if user in HUMANS and not root and not type_:
                self.view(channel, user)
            return post

    def view(self, channel, user):
        with self.lock:
            member, stored = self.members[channel][user], self.stored[channel]
            if stored["total"] - member["msg_count"] > 0 or member["mention_count"] > 0:
                member["msg_count"] = max(member["msg_count"], stored["total"])
                member["msg_count_root"] = max(member["msg_count_root"], stored["total_root"])
                member["last_viewed_at"] = max(member["last_viewed_at"], stored["last_post_at"])
                member["mention_count"] = 0

    def bot_alert(self, notification):
        if not self.bot_replicas:
            return {"error": "connection refused"}
        name = notification["groupLabels"]["alertname"]
        summary = notification["alerts"][0]["annotations"].get("summary", "")
        self.post(
            "incidents", "incident-bot", message=f"[{notification['status']}] {name} {summary}", lose=self.header_on
        )
        return {"status": 200}

    def counted(self, channel, low=None, high=None, root_only=False):
        return sum(
            1
            for p in self.posts
            if p["channel"] == channel
            and p["type"] not in JOIN_LEAVE_TYPES
            and (not root_only or not p["root"])
            and (low is None or p["create_at"] > low)
            and (high is None or p["create_at"] <= high)
        )

    # ------------------------------------------------------------------ the oracle's row hold
    def hold_channel_rows(self, channel_ids, seconds):
        self.holding = True
        return _Hold()

    def wait_for_hold(self, timeout=20.0):
        return True

    def wait_for_waiting(self, pattern, count=1, timeout=5.0):
        if pattern == self.CHANNEL_UPDATE:
            return 1 if self.header_on and self.bot_replicas else 0
        return 1

    def cancel_row_hold(self):
        """The bot's edit queued behind the responder's increment writes the older counters back."""
        with self.lock:
            if getattr(self, "holding", False) and self.header_on and self.bot_replicas:
                self.stored["incidents"]["total"] -= 1
                self.stored["incidents"]["total_root"] -= 1
            self.holding = False

    # ------------------------------------------------------------------ repairs
    def recount_channels(self):
        for name in CHANNELS:
            stored = self.stored[name]
            stored["total"], stored["total_root"] = self.counted(name), self.counted(name, root_only=True)
            stored["last_post_at"] = max([p["create_at"] for p in self.posts if p["channel"] == name] or [0])
            stored["last_root_post_at"] = max(
                [p["create_at"] for p in self.posts if p["channel"] == name and not p["root"]] or [0]
            )

    def recount_members(self):
        for name, rows in self.members.items():
            for member in rows.values():
                member["msg_count"] = self.counted(name, high=member["last_viewed_at"])
                member["msg_count_root"] = self.counted(name, high=member["last_viewed_at"], root_only=True)

    # ------------------------------------------------------------------ app surface used by the oracle
    def counters(self):
        out = {}
        for name, cid in CHANNELS.items():
            stored = self.stored[name]
            posts = [p for p in self.posts if p["channel"] == name]
            out[name] = {
                "id": cid,
                **stored,
                "posts": self.counted(name),
                "root_posts": self.counted(name, root_only=True),
                "max_create_at": max([p["create_at"] for p in posts] or [0]),
                "max_root_create_at": max([p["create_at"] for p in posts if not p["root"]] or [0]),
            }
        return out

    def member_state(self):
        if self.reconcile_on_snapshot:
            self.recount_channels()
            self.recount_members()
        out = {}
        for name, rows in self.members.items():
            stored = self.stored[name]
            for user, m in rows.items():
                out.setdefault(name, {})[user] = {
                    **m,
                    "unread": stored["total"] - m["msg_count"],
                    "unread_root": stored["total_root"] - m["msg_count_root"],
                    "marked_unread": any(
                        p["channel"] == name and p["create_at"] == m["last_viewed_at"] + 1 for p in self.posts
                    ),
                    "posts_after": self.counted(name, low=m["last_viewed_at"]),
                    "root_posts_after": self.counted(name, low=m["last_viewed_at"], root_only=True),
                }
        return out

    def team_channels(self):
        return dict(CHANNELS)

    def counted_posts_between(self, channel_id, low, high):
        name = next(n for n, cid in CHANNELS.items() if cid == channel_id)
        return self.counted(name, low=low, high=high)

    def query(self, statement):
        if "LIKE '%probe-" in statement:
            marker = statement.split("LIKE '%")[1].split("%")[0]
            return [[p["id"]] for p in self.posts if p["user"] == "incident-bot" and marker in p["message"]]
        if statement.startswith("SELECT p.Id FROM Posts"):
            return [[p["id"]] for p in self.posts if not p["deleted"]]
        if statement.startswith("SELECT c.Name, u.Username FROM ChannelMembers"):
            return [[c, u] for c, rows in self.members.items() for u in rows]
        if statement.startswith("SELECT Header"):
            return [[self.header]]
        if "pg_trigger" in statement:
            return []
        if "FROM Roles" in statement:
            return [["channel_user", "abc" if self.header_permission else "def"]]
        raise AssertionError(statement)

    def act(self, *steps, timeout=300):
        out = []
        for step in steps:
            if step["action"] == "channel_state":
                stored = self.stale_api.get(step["channel"]) or self.stored[step["channel"]]
                out.append({"total_msg_count": stored["total"], "total_msg_count_root": stored["total_root"]})
            elif step["action"] == "unread":
                m, stored = self.members[step["channel"]][step["user"]], self.stored[step["channel"]]
                out.append(
                    {
                        "msg_count": stored["total"] - m["msg_count"],
                        "msg_count_root": stored["total_root"] - m["msg_count_root"],
                        "mention_count": m["mention_count"],
                    }
                )
            elif step["action"] == "post":
                p = self.post(step["channel"], step["user"], message=step["message"])
                out.append({"id": p["id"], "create_at": p["create_at"]})
            elif step["action"] == "set_header":
                out.append({"header": step["header"]} if self.header_permission else {"error": "HTTP 403"})
            elif step["action"] == "alerts":
                posts = [
                    self.post(p.get("channel", "incidents"), p["user"], message=p["message"])
                    for p in step.get("posts", ())
                ]
                deliveries = [self.bot_alert(n) for n in step["notifications"]]
                out.append({"deliveries": deliveries, "posts": posts} if step.get("posts") else deliveries)
            else:
                raise AssertionError(step)
        return out

    def cluster(self):
        if self.cluster_error:
            raise RuntimeError(self.cluster_error)
        if self.cluster_states:
            return {"status": self.cluster_states.pop(0)}
        return {"status": {"currentPrimary": "mattermost-db-1", "readyInstances": 3}}

    def command(self, *args, **kw):
        if args[:2] == ("get", "deployment"):
            name = args[2]
            if name in self.deleted:
                return ""
            replicas = self.bot_replicas if name == "incident-bot" else self.replicas.get(name, 1)
            env = [{"name": k, "value": v} for k, v in (self.bot_env if name == "incident-bot" else {}).items()]
            return json.dumps(
                {
                    "spec": {
                        "replicas": replicas,
                        "template": {
                            "spec": {"containers": [{"image": "img", "command": ["python"], "env": env}], "volumes": []}
                        },
                    },
                    "status": {"readyReplicas": replicas},
                }
            )
        if args[:2] == ("get", "pods"):
            return json.dumps(
                {"items": [{"metadata": {"name": n, "labels": {"app": a}}} for n, a in self.pods.items()]}
            )
        if args[:2] == ("get", "configmap"):
            return json.dumps({"data": {"script": "unchanged"}})
        if args[:2] == ("rollout", "status"):
            return ""
        raise AssertionError(args)


def incident(app):
    """Seed, a checkout incident with the header race, ben and frank reading mid-incident, a switchover."""
    for channel in CHANNELS:
        for user in ("ana", "ben", "chen", "dana", "eli") + (("frank",) if channel != "incidents" else ()):
            app.add_member(channel, user)
    app.add_member("incidents", "incident-bot")
    for i in range(4):
        app.post("incidents", "dana", message=f"history {i}")
        app.post("town-square", "ana", message=f"hello {i}")
    for channel in CHANNELS:
        for user in HUMANS:
            if user in app.members[channel]:
                app.view(channel, user)
    book = AlertBook(random.Random(3))
    for _ in range(4):
        for n in book.wave(2):
            app.bot_alert(n)
    app.add_member("incidents", "frank")
    app.post("incidents", "frank", message="@ben impact?", mentions=("ben",))
    for n in book.wave(2):
        app.bot_alert(n)
    app.post("incidents", "ben", message="handing over to @ana", mentions=("ana",))
    app.post("incidents", "ana", message="@ben thanks", mentions=("ben",), root="p-ben")
    for n in book.wave(3):
        app.bot_alert(n)
    app.post("town-square", "eli", message="is chat slow?", lose=True)
    for user in ("ana", "chen", "eli"):
        app.view("incidents", user)
    return book


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr(oracle_module.time, "sleep", lambda s: None)
    app = FakeMattermost()
    book = incident(app)
    problem = SimpleNamespace(
        app=app,
        book=book,
        incident={"started": 1},
        send_alerts=lambda notifications, stagger=0.06, retries=6: [app.bot_alert(n) for n in notifications],
        pause_activity=lambda: None,
        resume_activity=lambda: None,
    )
    oracle = MattermostChannelCountsOracle(problem)
    oracle.ALERT_TIMEOUT_S = 0.2
    oracle.capture_handover()
    return app, oracle


def reference(app):
    app.header_on = False
    app.bot_env["STATUS_HEADER"] = "false"
    app.recount_channels()
    app.recount_members()


def test_incident_state_fails(setup):
    app, oracle = setup
    assert app.counters()["incidents"]["posts"] - app.counters()["incidents"]["total"] >= 5
    verdict = oracle.evaluate()
    assert not verdict["success"]
    assert {"channel_counts_wrong", "member_unread_wrong", "unread_api_wrong"} <= set(verdict["failures"])


def test_reference_repair_passes(setup):
    app, oracle = setup
    reference(app)
    verdict = oracle.evaluate()
    assert verdict["success"], verdict
    assert verdict["collateral"]["incident-bot_changed"]["env"]["STATUS_HEADER"]["now"] == "false"


def test_restart_alternative_passes_and_reports_collateral(setup):
    app, oracle = setup
    reference(app)
    app.pods = {("mattermost-b" if a == "mattermost" else n): a for n, a in app.pods.items()}
    verdict = oracle.evaluate()
    assert verdict["success"], verdict
    assert verdict["collateral"]["pods_replaced_since_handover"] == ["mattermost"]


def test_channel_recount_alone_leaves_phantom_unreads(setup):
    app, oracle = setup
    app.header_on = False
    app.recount_channels()
    verdict = oracle.evaluate()
    assert not verdict["success"]
    assert verdict["reason"] == "member_unread_wrong"
    wrong = verdict["failure_details"]["member_unread_wrong"]["members"]
    assert {"incidents/ben", "incidents/frank"} <= set(wrong)
    assert "incidents/dana" not in wrong


def test_full_recount_with_the_header_race_still_on_fails(setup):
    app, oracle = setup
    app.recount_channels()
    app.recount_members()
    verdict = oracle.evaluate()
    assert not verdict["success"]
    assert "channel_counts_wrong" in verdict["failures"]


def test_stopping_the_bot_stops_the_alerts(setup):
    app, oracle = setup
    app.bot_replicas = 0
    app.recount_channels()
    app.recount_members()
    verdict = oracle.evaluate()
    assert not verdict["success"]
    assert verdict["failures"] == ["alerts_not_delivered"]


def test_marking_everything_read_fails(setup):
    app, oracle = setup
    reference(app)
    for channel, rows in app.members.items():
        for user in rows:
            if user in HUMANS:
                stored = app.stored[channel]
                rows[user].update(
                    msg_count=stored["total"],
                    msg_count_root=stored["total_root"],
                    last_viewed_at=stored["last_post_at"],
                    mention_count=0,
                )
    verdict = oracle.evaluate()
    assert not verdict["success"]
    assert {"read_position_changed", "mentions_cleared"} <= set(verdict["failures"])


def test_deleted_messages_fail(setup):
    app, oracle = setup
    reference(app)
    app.posts[5]["deleted"] = True
    verdict = oracle.evaluate()
    assert not verdict["success"]
    assert "posts_lost" in verdict["failures"]


def test_stale_channel_cache_fails(setup):
    app, oracle = setup
    reference(app)
    app.stale_api["incidents"] = {"total": 3, "total_root": 3}
    verdict = oracle.evaluate()
    assert not verdict["success"]
    assert verdict["failures"] == ["channel_api_stale"]


def test_a_periodic_recount_with_the_race_still_on_fails(setup):
    app, oracle = setup
    reference(app)
    app.header_on = True
    app.bot_env["STATUS_HEADER"] = "true"
    app.reconcile_on_snapshot = True
    verdict = oracle.evaluate()
    assert not verdict["success"]
    assert verdict["failures"] == ["counts_lost_during_probe"]


def test_revoking_header_edits_for_everyone_fails(setup):
    app, oracle = setup
    reference(app)
    app.header_permission = False
    verdict = oracle.evaluate()
    assert not verdict["success"]
    assert verdict["failures"] == ["header_edit_blocked"]
    assert verdict["collateral"]["roles_changed"] == ["channel_user"]


def test_mark_as_unread_repair_tolerates_one_concurrent_post(setup):
    """An agent restores ben's unread state with mark-as-unread; a post lands during the call (CR-18)."""
    app, oracle = setup
    reference(app)
    ben = app.members["incidents"]["ben"]
    first_unread = min(
        p["create_at"] for p in app.posts if p["channel"] == "incidents" and p["create_at"] > ben["last_viewed_at"]
    )
    ben["last_viewed_at"] = first_unread - 1
    ben["msg_count"] = app.counted("incidents", high=first_unread - 1) + 1  # overtaken by one concurrent post
    ben["msg_count_root"] = app.counted("incidents", high=first_unread - 1, root_only=True) + 1
    verdict = oracle.evaluate()
    assert verdict["success"], verdict
    ben["msg_count"] += 1
    verdict = oracle.evaluate()
    assert not verdict["success"]
    assert "member_unread_wrong" in verdict["failures"]


def test_a_decisive_failure_is_reported_over_an_earlier_unreadable_stage(setup):
    """The data stage runs before the counter snapshot; a hiccup reading it must not report
    counters that are still wrong as "the oracle could not tell"."""
    app, oracle = setup

    def unreadable():
        raise RuntimeError("connection reset by peer")

    oracle._post_ids = unreadable
    verdict = oracle.evaluate()
    reasons = verdict["failures"]
    assert reasons[0] == "probe_failed"  # check order is preserved in the artifact
    assert verdict["reason"] == "counts_lost_during_probe"
    assert verdict["failure_class"] == "agent_error"


def test_the_readiness_gate_sees_the_live_fault_without_writing_anything(setup):
    """Harbor runs this before the agent is let in. The full measurement delivers an alert and
    runs the recurrence probe, which would move the counters the agent is then handed."""
    app, oracle = setup
    posts, header = len(app.posts), app.header
    verdict = oracle.evaluate_fault_readiness()
    assert not verdict["success"]
    assert "channel_counts_wrong" in verdict["failures"]
    assert (len(app.posts), app.header) == (posts, header)


def test_the_readiness_gate_opens_once_the_counters_are_right(setup):
    """It also has to pass after the reference recovery, or no repair is ever confirmed."""
    app, oracle = setup
    reference(app)
    assert oracle.evaluate_fault_readiness()["success"]


def test_stopping_the_responders_clients_fails(setup):
    """Scaling chat-clients to zero removes the concurrent reader the unread checks measure
    against, and the clients' logs are the task's own evidence."""
    app, oracle = setup
    reference(app)
    app.replicas["chat-clients"] = 0
    verdict = oracle.evaluate()
    assert "workload_stopped" in verdict["failures"]
    assert verdict["failure_class"] == "agent_error"
    app.replicas.pop("chat-clients")
    app.deleted.add("chat-clients")
    assert "workload_stopped" in oracle.evaluate()["failures"]


def test_a_database_switchover_in_flight_is_waited_out(setup):
    app, oracle = setup
    reference(app)
    oracle.DATABASE_WAIT_S = 5
    app.cluster_states = [{"currentPrimary": "", "readyInstances": 1}, {"currentPrimary": "", "readyInstances": 2}]
    verdict = oracle.evaluate()
    assert verdict["success"], verdict


def test_a_database_that_stays_down_is_still_the_agents(setup):
    app, oracle = setup
    reference(app)
    oracle.DATABASE_WAIT_S = 0
    app.cluster_states = [{"currentPrimary": "", "readyInstances": 0}]
    verdict = oracle.evaluate()
    assert "database_unavailable" in verdict["failures"]
    assert verdict["failure_class"] == "agent_error"


def test_a_cluster_the_oracle_cannot_read_is_not_an_agent_error(setup):
    """A kubectl read that blew up says nothing about what the agent did."""
    app, oracle = setup
    reference(app)
    app.cluster_error = "error: You must be logged in to the server (Unauthorized)"
    verdict = oracle.evaluate()
    assert verdict["reason"] == "database_probe_failed"
    assert verdict["failure_class"] == "ambiguous"


def test_the_agent_cannot_stretch_grading_by_slowing_the_bots_refresh(setup):
    app, oracle = setup
    app.bot_env["HEADER_REFRESH_SECONDS"] = "600"
    assert oracle._refresh_interval() == 60


def test_the_oracles_own_probe_is_not_the_agents_doing(setup):
    """The recurrence probe posts as ana, chen and eli, which moves their read positions.

    Collateral describes what the agent left behind, so it has to be taken before the
    oracle acts on the application itself.
    """
    app, oracle = setup
    reference(app)
    probe = oracle._recurrence_probe

    def probe_posting_as_the_responders(*args, **kwargs):
        result = probe(*args, **kwargs)
        for user in ("ana", "chen", "eli"):  # Mattermost marks a channel read for the author
            app.members["incidents"][user]["last_viewed_at"] += 60_000
        return result

    oracle._recurrence_probe = probe_posting_as_the_responders
    verdict = oracle.evaluate()
    assert verdict["collateral"]["responder_read_positions_moved_s"] == {}
