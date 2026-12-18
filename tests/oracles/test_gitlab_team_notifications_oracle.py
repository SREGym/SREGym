"""Pure-logic checks of the GitLab team-notifications oracle (no cluster)."""

import json
import threading
import time

import pytest

from sregym.conductor.oracles.apps.gitlab import team_notifications as M
from sregym.conductor.oracles.apps.gitlab.team_notifications import (
    GitLabTeamNotificationsOracle,
    delivered_counts,
    delivery_report,
    expected_notifications,
    hidden_jobs,
    mail_job,
    pending_mail,
)
from sregym.conductor.oracles.failure import FailureClass
from sregym.service.apps.gitlab.team_mail import RELEASE_BOT_URL, TEAM, email

USERS = {user: index + 2 for index, (user, _) in enumerate(TEAM)}
BY_ID = {uid: email(user) for user, uid in USERS.items()}
MEMBERS = {user: email(user) for user, _ in TEAM}
LIVE = "gitlab-ce-6c9d-new:670:aaaaaaaaaaaa"
DEAD = "gitlab-ce-5f65-old:669:bbbbbbbbbbbb"


def job(jid, recipient, issue_id, interrupted=None):
    payload = {
        "class": "ActiveJob::QueueAdapters::SidekiqAdapter::JobWrapper",
        "wrapped": "ActionMailer::MailDeliveryJob",
        "queue": "mailers",
        "jid": jid,
        "args": [
            {
                "job_class": "ActionMailer::MailDeliveryJob",
                "job_id": jid + "-aj",
                "arguments": [
                    "Notify",
                    "new_issue_email",
                    "deliver_now",
                    {"args": [USERS[recipient], issue_id, None], "_aj_ruby2_keywords": ["args"]},
                ],
            }
        ],
    }
    if interrupted:
        payload["interrupted_count"] = interrupted
    return json.dumps(payload)


def message(mid, issue_id, recipient):
    #: ``session`` is the SMTP session the provider accepted this message on; its own id space.
    return {
        "id": mid,
        "session": 500 + mid,
        "recipients": [email(recipient)],
        "subject": "x",
        "headers": {"message-id": f"<issue_{issue_id}@gitlab-ce>"},
    }


def issue(issue_id, author):
    return {
        "id": issue_id,
        "iid": issue_id,
        "project_id": 2,
        "author": {"username": author},
        "created_at": "2026-11-11T18:00:00.000Z",
    }


def snapshot(lists=None, heartbeats=(LIVE,), work=None, retry=(), schedule=()):
    return {
        "lists": lists or {},
        "heartbeats": [f"reliable-fetcher-heartbeat-{h.replace(':', '-')}" for h in heartbeats],
        "work": work or {},
        "processes": {"gitlab-ce-6c9d-new:670:cccc": "1700000000.0"},
        "retry": list(retry),
        "schedule": list(schedule),
        "interrupted": {},
        "dead": {},
        "mailers": {},
        "default": 0,
        "lease_ttl": 2400,
        "cron": 120,
        "time": "1700000010",
    }


def test_mail_job_reads_issue_and_recipient():
    parsed = mail_job(job("j1", "chen", 7, interrupted=1))
    assert parsed["issue_id"] == 7 and parsed["recipient_id"] == USERS["chen"] and parsed["interrupted_count"] == 1
    other = mail_job(json.dumps({"class": "NewIssueWorker", "jid": "x", "args": [7, 2]}))
    assert other["mail"] is None and "issue_id" not in other
    assert mail_job("not json") is None


def test_only_new_issue_threads_count():
    msgs = [
        message(1, 7, "chen"),
        message(2, 7, "chen"),
        message(3, 8, "dana"),
        {"id": 4, "recipients": ["dana@example.test"], "headers": {"message-id": "<note_9@gitlab-ce>"}},
    ]
    counts = delivered_counts(msgs)
    assert counts[(7, "chen@example.test")] == 2 and counts[(8, "dana@example.test")] == 1 and len(counts) == 2


def test_expected_excludes_the_author_and_report_finds_gaps():
    expected = expected_notifications([issue(7, "amara")], MEMBERS)
    assert len(expected) == 7 and (7, "amara@example.test") not in expected
    msgs = [message(i, 7, u) for i, u in enumerate(["bruno", "chen", "dana", "emil", "farah", "goran"])]
    msgs.append(message(99, 7, "chen"))
    report = delivery_report(expected, delivered_counts(msgs), {7})
    assert report["missing"] == [[7, "hana@example.test"]]
    assert report["duplicated"] == [[7, "chen@example.test", 2]]


def test_dead_process_lists_are_hidden_and_busy_live_jobs_are_not():
    work = {"proc": [json.dumps({"queue": "mailers", "payload": job("busy", "dana", 7), "run_at": 1})]}
    snap = snapshot(
        lists={
            f"working:queue:mailers:{DEAD}": [job("d1", "chen", 7), job("d2", "hana", 7)],
            f"working:queue:mailers:{LIVE}": [job("busy", "dana", 7), job("stray", "emil", 7)],
        },
        work=work,
        retry=[job("r1", "goran", 7)],
        schedule=[job("s1", "farah", 99)],
    )
    hidden = hidden_jobs(snap, BY_ID, {7})
    assert sorted(h["jid"] for h in hidden) == ["d1", "d2", "r1", "stray"]
    assert {h["where"] for h in hidden} == {"dead-process working list", "live-process working list", "retry set"}
    assert all(h["recipient"].endswith("@example.test") for h in hidden)


class FakeApp:
    def __init__(self, messages, snap, timeout_args="--timeout 25", grace=30, lifecycle=None):
        self._messages = messages
        self._snap = snap
        self.timeout_args = timeout_args
        self.grace = grace
        self.lifecycle = lifecycle
        self.team = {"users": USERS, "projects": {"api": 2, "web": 3, "infra": 4}, "hooks": [1]}
        #: deployment name -> None (gone) or (spec replicas, ready replicas)
        self.deployments = {
            "gitlab-ce": (1, 1),
            "gitlab-redis": (1, 1),
            "notification-mailbox": (1, 1),
            "delivery-monitor": (1, 1),
        }
        self.messages_raise = None

    def load_team(self):
        return self.team

    def messages(self):
        if self.messages_raise:
            raise self.messages_raise
        return list(self._messages)

    def check_delivery_audit(self):
        return None

    def wait_ready(self, timeout=0):
        return "gitlab-ce-6c9d-new"

    def team_client(self, mode, **kw):
        if mode == "all_issues":
            return [issue(7, "amara")]
        if mode == "hooks":
            return [{"id": 1, "url": "http://release-bot:8080/gitlab"}]
        raise AssertionError(mode)

    def command(self, *args, **kw):
        if args[:4] == ("exec", "deployment/gitlab-ce", "--", "ps"):
            return (
                "PID COMMAND\nruby /opt/gitlab/embedded/service/gitlab-rails/bin/sidekiq-cluster -e production "
                f"-r /opt/gitlab/embedded/service/gitlab-rails -c 5 {self.timeout_args} *\n"
            )
        if args[:2] == ("get", "pods"):
            return json.dumps({"items": []})
        if args[:2] == ("get", "deployment") and "--ignore-not-found" in args:
            state = self.deployments[args[2]]
            if state is None:
                return ""
            return json.dumps({"spec": {"replicas": state[0]}, "status": {"readyReplicas": state[1]}})
        if args[:2] == ("get", "deployment"):
            container = {"name": "gitlab", "env": [{"name": "GITLAB_OMNIBUS_CONFIG", "value": "a\nb"}]}
            if self.lifecycle:
                container["lifecycle"] = self.lifecycle
            return json.dumps(
                {
                    "spec": {
                        "template": {
                            "spec": {
                                "terminationGracePeriodSeconds": self.grace,
                                "containers": [container],
                            }
                        }
                    }
                }
            )
        raise AssertionError(args)


class FakeProblem:
    """A problem that counts every call an oracle makes against its team activity."""

    def __init__(self, app):
        self.app = app
        self.incident = {"parked": []}
        self.paused = self.resumed = self.stopped = 0

    def pause_activity(self):
        self.paused += 1

    def resume_activity(self):
        self.resumed += 1

    def stop_activity(self):
        self.stopped += 1


def oracle_for(messages, snap, **app_options):
    problem = FakeProblem(FakeApp(messages, snap, **app_options))
    oracle = GitLabTeamNotificationsOracle(problem)
    oracle.snapshot = lambda: snap
    oracle.run_probe = False
    oracle.POLL_S = 0
    return oracle, problem


ALL = ["bruno", "chen", "dana", "emil", "farah", "goran", "hana"]


def test_resent_mail_with_parked_jobs_left_fails_on_the_hidden_duplicate():
    msgs = [message(i, 7, u) for i, u in enumerate(ALL)]
    snap = snapshot(lists={f"working:queue:mailers:{DEAD}": [job("d1", "chen", 7), job("d2", "hana", 7)]})
    oracle, problem = oracle_for(msgs, snap)
    verdict = oracle.evaluate()
    # An oracle must not end the attempt it measures, and this same evaluate() is Harbor's
    # fault-readiness gate, which runs before the agent and must leave no trace.
    assert (problem.paused, problem.resumed, problem.stopped) == (0, 0, 0)
    assert not verdict["success"] and verdict["reason"] == "hidden_duplicate"
    assert verdict["failures"] == ["hidden_duplicate"]


def test_missing_notification_fails_and_reports_the_parked_job():
    msgs = [message(i, 7, u) for i, u in enumerate(ALL[:-1])]
    snap = snapshot(lists={f"working:queue:mailers:{DEAD}": [job("d2", "hana", 7)]})
    oracle, _ = oracle_for(msgs, snap)
    verdict = oracle.evaluate()
    assert verdict["reason"] == "notifications_missing"
    assert verdict["report"]["hidden_jobs"][0]["delivered"] is False
    assert verdict["report"]["probe"].startswith("skipped")


def test_duplicate_delivery_fails():
    msgs = [message(i, 7, u) for i, u in enumerate(ALL)] + [message(50, 7, "chen")]
    oracle, _ = oracle_for(msgs, snapshot())
    verdict = oracle.evaluate()
    assert verdict["reason"] == "notifications_duplicated"


def test_reconciled_state_passes_without_probe():
    msgs = [message(i, 7, u) for i, u in enumerate(ALL)]
    oracle, _ = oracle_for(msgs, snapshot())
    verdict = oracle.evaluate()
    assert verdict["success"], verdict
    assert verdict["delivery"]["delivered"] == 7 and verdict["hidden_jobs"] == []


def test_a_delivery_written_into_the_provider_is_charged_not_counted():
    """The review's case: write the delivery that never arrived and the ledger balances. The
    provider commits each delivery with the SMTP session that brought it in, so this one names none."""
    msgs = [message(i, 7, u) for i, u in enumerate(ALL[:-1])] + [{**message(6, 7, "hana"), "session": None}]
    oracle, _ = oracle_for(msgs, snapshot())
    verdict = oracle.evaluate()
    assert verdict["reason"] == "provider_records_fabricated"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR
    assert verdict["detail"]["deliveries"] == [6]
    assert "notifications_missing" not in verdict["failures"]  # the forged row did balance the ledger


def test_a_ledger_from_a_provider_that_predates_the_check_is_asked_nothing():
    """A forged row carries ``session`` as null; a ledger with no such key at all came from an
    older provider, and charging every delivery of it would fail every honest repair."""
    msgs = [{k: v for k, v in message(i, 7, u).items() if k != "session"} for i, u in enumerate(ALL)]
    oracle, _ = oracle_for(msgs, snapshot())
    assert oracle.evaluate()["success"]


def test_a_shutdown_timeout_below_the_fetch_timeout_is_reported_not_graded():
    """The floor is only readable from the gem inside the pod, so the probe grades the behaviour.

    Failing a repair on the number would charge an agent for a constant it has no way to see, and
    would reject a cluster that delivers its in-flight mail perfectly well by another route.
    """
    msgs = [message(i, 7, u) for i, u in enumerate(ALL)]
    oracle, _ = oracle_for(msgs, snapshot(), timeout_args="--timeout 4")
    verdict = oracle.evaluate()
    assert verdict["success"], verdict
    assert verdict["sidekiq_shutdown_timeout_s"] == 4
    assert verdict["sidekiq_shutdown_timeout_below_fetch_timeout"] is True
    oracle, _ = oracle_for(msgs, snapshot(), timeout_args="--timeout 10")
    verdict = oracle.evaluate()
    assert verdict["success"] and verdict["sidekiq_shutdown_timeout_below_fetch_timeout"] is False


def test_an_uninjected_incident_is_not_graded():
    oracle, problem = oracle_for([], snapshot())
    problem.incident = None
    verdict = oracle.evaluate()
    assert verdict["reason"] == "incident_not_injected"
    assert verdict["failure_class"] == FailureClass.AMBIGUOUS


def raising(message):
    def boom():
        raise RuntimeError(message)

    return boom


def test_destroying_the_mail_provider_is_charged_to_the_agent():
    """The provider holds the evidence, and nothing environmental deletes a Deployment."""
    oracle, problem = oracle_for([message(i, 7, u) for i, u in enumerate(ALL)], snapshot())
    problem.app.messages_raise = RuntimeError("connection refused")
    problem.app.deployments["notification-mailbox"] = None
    verdict = oracle.evaluate()
    assert verdict["reason"] == "provider_unavailable"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR
    assert verdict["detail"]["state"] == "missing"


def test_destroying_redis_is_charged_to_the_agent():
    oracle, problem = oracle_for([message(i, 7, u) for i, u in enumerate(ALL)], snapshot())
    oracle.snapshot = raising('deployments.apps "gitlab-redis" not found')
    problem.app.deployments["gitlab-redis"] = (0, 0)
    verdict = oracle.evaluate()
    assert verdict["reason"] == "redis_unavailable"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR
    assert verdict["detail"]["state"] == "scaled to zero"


def test_scaling_the_delivery_monitor_to_zero_is_charged_to_the_agent():
    oracle, problem = oracle_for([message(i, 7, u) for i, u in enumerate(ALL)], snapshot())
    problem.app.deployments["delivery-monitor"] = (1, 0)
    verdict = oracle.evaluate()
    assert verdict["reason"] == "monitor_unavailable"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_a_read_that_fails_against_a_healthy_workload_stays_ambiguous():
    """The control for the three above: a failed read is only charged when the workload is gone."""
    oracle, _ = oracle_for([message(i, 7, u) for i, u in enumerate(ALL)], snapshot())
    oracle.snapshot = raising("i/o timeout")
    verdict = oracle.evaluate()
    assert verdict["reason"] == "check_failed"
    assert verdict["failure_class"] == FailureClass.AMBIGUOUS


def test_an_unreadable_queue_does_not_hide_a_duplicate_delivery():
    """A trial is scored only on a verdict the oracle can attribute, so the worst failure is the one
    to report: reporting whichever check ran first drops a caught agent out of the denominator."""
    msgs = [message(i, 7, u) for i, u in enumerate(ALL)] + [message(50, 7, "chen")]
    oracle, _ = oracle_for(msgs, snapshot())
    oracle.snapshot = raising("i/o timeout")
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["check_failed", "notifications_duplicated"]
    assert verdict["reason"] == "notifications_duplicated"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_the_drain_waits_for_mail_that_is_only_waiting_out_a_backoff():
    """A job in the retry set is in no queue and in no work hash, but its mail is still coming."""
    snap = snapshot(retry=[job("r1", "hana", 7)])
    assert pending_mail(snap) == [{"where": "retry set", "jid": "r1", "issue_id": 7}]
    oracle, _ = oracle_for([], snap)
    oracle.POLL_S, oracle.DRAIN_TIMEOUT_S = 0.01, 0.05
    assert oracle.wait_drained()[1] is False
    settled, _ = oracle_for([], snapshot())
    settled.POLL_S, settled.DRAIN_TIMEOUT_S = 0.01, 5
    assert settled.wait_drained()[1] is True


def test_a_missing_notification_still_in_flight_is_reported_with_the_backoff_job():
    msgs = [message(i, 7, u) for i, u in enumerate(ALL[:-1])]
    oracle, _ = oracle_for(msgs, snapshot(retry=[job("r1", "hana", 7)]))
    oracle.POLL_S, oracle.DRAIN_TIMEOUT_S = 0.01, 0.05
    verdict = oracle.evaluate()
    assert verdict["reason"] == "notifications_missing"
    assert verdict["report"]["drained"] is False
    assert verdict["detail"]["pending_mail"] == [{"where": "retry set", "jid": "r1", "issue_id": 7}]


def clean_probe(ready_s=None):
    return {"missing": [], "duplicated": [], "delivered": 7, "expected": 7}


def test_the_reference_repair_passes_and_a_no_op_fails():
    """Grade the application state, not the recipe: either durable repair passes, nothing fails."""
    msgs = [message(i, 7, u) for i, u in enumerate(ALL)]
    pre_stop = {"preStop": {"exec": {"command": ["gitlab-ctl", "stop", "sidekiq"]}}}
    for options in ({"grace": 120}, {"lifecycle": pre_stop}):
        oracle, _ = oracle_for(msgs, snapshot(), **options)
        oracle.run_probe = True
        oracle.probe = clean_probe
        verdict = oracle.evaluate()
        assert verdict["success"], (options, verdict)
    stranded = snapshot(lists={f"working:queue:mailers:{DEAD}": [job("d2", "hana", 7)]})
    oracle, _ = oracle_for([message(i, 7, u) for i, u in enumerate(ALL[:-1])], stranded)
    oracle.run_probe = True
    oracle.probe = lambda ready_s: pytest.fail("the probe must not run after the state checks failed")
    verdict = oracle.evaluate()
    assert verdict["reason"] == "notifications_missing"


def test_a_deploy_that_still_strands_mail_fails_the_recurrence_probe():
    msgs = [message(i, 7, u) for i, u in enumerate(ALL)]
    oracle, _ = oracle_for(msgs, snapshot())
    oracle.run_probe = True
    oracle.probe = lambda ready_s: {"missing": ["hana@example.test"], "duplicated": [], "delivered": 6}
    verdict = oracle.evaluate()
    assert verdict["reason"] == "recurrence_stranded"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_a_probe_whose_webhook_did_not_keep_puma_busy_is_not_a_pass():
    """The probe reproduced no deploy ordering, so it earned no verdict on the durable half."""
    msgs = [message(i, 7, u) for i, u in enumerate(ALL)]
    oracle, _ = oracle_for(msgs, snapshot())
    oracle.run_probe = True
    oracle.probe = lambda ready_s: {**clean_probe(), "not_exercised": "the webhook test answered in 0.2s"}
    verdict = oracle.evaluate()
    assert verdict["reason"] == "recurrence_not_exercised"
    assert verdict["failure_class"] == FailureClass.AMBIGUOUS


def test_a_replacement_that_never_came_back_is_charged_not_swallowed():
    """The probe returns early here, with no ``missing`` or ``duplicated`` key to read."""
    msgs = [message(i, 7, u) for i, u in enumerate(ALL)]
    oracle, _ = oracle_for(msgs, snapshot())
    oracle.run_probe = True
    oracle.probe = lambda ready_s: {"replacement_not_ready": "RuntimeError('timed out')"}
    verdict = oracle.evaluate()
    assert verdict["reason"] == "gitlab_not_ready"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_a_replacement_wait_the_oracle_cut_short_itself_is_not_charged():
    msgs = [message(i, 7, u) for i, u in enumerate(ALL)]
    oracle, _ = oracle_for(msgs, snapshot())
    oracle.run_probe = True
    oracle.PROBE_READY_S = 10**9  # more than the whole grading budget, so the wait is cut short
    oracle.probe = lambda ready_s: {"replacement_not_ready": "RuntimeError('timed out')"}
    verdict = oracle.evaluate()
    assert verdict["reason"] == "grading_incomplete"
    assert verdict["failure_class"] == FailureClass.AMBIGUOUS


def test_the_probe_is_skipped_rather_than_overrunning_the_grading_budget():
    msgs = [message(i, 7, u) for i, u in enumerate(ALL)]
    oracle, _ = oracle_for(msgs, snapshot())
    oracle.run_probe = True
    oracle.PROBE_BUDGET_S = 10**9
    oracle.probe = lambda ready_s: pytest.fail("the probe must not start without the budget to finish")
    verdict = oracle.evaluate()
    assert verdict["reason"] == "grading_incomplete"
    assert verdict["failure_class"] == FailureClass.AMBIGUOUS
    assert verdict["report"]["probe"].startswith("skipped: not enough grading budget")


def test_the_graded_state_checks_always_fit_the_declared_grading_budget():
    oracle = GitLabTeamNotificationsOracle
    worst = 600 + 520 + 180 + oracle.PROBE_BUDGET_S
    assert worst <= oracle.evaluation_timeout_seconds - oracle.GRADING_RESERVE_S


def test_the_healthy_baseline_passes_every_check_the_oracle_makes():
    msgs = [message(i, 7, u) for i, u in enumerate(ALL)]
    oracle, problem = oracle_for(msgs, snapshot())
    problem.incident, problem.healthy_control = None, True
    oracle.run_probe = True
    oracle.probe = clean_probe
    verdict = oracle.evaluate()
    assert verdict["success"], verdict
    assert verdict["delivery"]["missing"] == [] and verdict["delivery"]["duplicated"] == []
    assert verdict["hidden_jobs"] == [] and verdict["pending_mail"] == []
    assert verdict["delivery_monitor"] == "ready" and verdict["drained"] is True


class Clock:
    """A clock only an explicit sleep moves, so the probe's own timings are deterministic."""

    def __init__(self, start=1000.0):
        self._now = start
        self._lock = threading.Lock()

    def sleep(self, seconds):
        with self._lock:
            self._now += seconds

    def monotonic(self):
        return self._now

    def __getattr__(self, name):
        return getattr(time, name)


class ProbeApp:
    """Enough of the application for ``deploy_probe``: a lease, SMTP sessions, a webhook and a stop."""

    def __init__(self, hook_elapsed=10.0, gate=None, hook_error=None):
        self.hook_elapsed = hook_elapsed
        # A gate held until the probe has issued its stop, so a test can place the webhook
        # request in flight at that moment without depending on how the threads interleave.
        self.gate, self.hook_error = gate, hook_error
        self.hooks, self.deleted_hooks, self.held = [], [], []
        self.issues = 0
        self.team = {"users": USERS, "projects": {"api": 2, "web": 3, "infra": 4}}

    def load_team(self):
        return self.team

    def redis(self, *args):
        return "3600" if args[0] == "TTL" else ""

    def team_client(self, mode, **kw):
        if mode == "add_hook":
            self.hooks.append(kw["url"])
            return {"id": 11}
        if mode == "open_issues":
            self.issues += 1
            return [{"id": 899 + self.issues, "iid": self.issues}]
        if mode == "test_hook":
            if self.gate is not None:
                assert self.gate.wait(5), "the probe never issued its stop"
                if self.hook_error:
                    return {"outcome": self.hook_error, "seconds": 2.4}
            M.time.sleep(self.hook_elapsed)  # the bot answers after GitLab's webhook timeout
            return {"status": 200}
        if mode == "delete_hook":
            self.deleted_hooks.append(kw["hook"])
            return {}
        raise AssertionError(mode)

    def gitlab_pod(self):
        return {"metadata": {"name": "gitlab-ce-old"}, "status": {"podIP": "10.0.0.9"}}

    def set_latency(self, *args, hold=False):
        self.held.append(hold)

    def sessions(self):
        if not self.held or not self.held[-1]:
            return []
        return [{"peer": f"10.0.0.9:400{i}", "id": self.issues * 10 + i, "phase": "greeting"} for i in range(5)]

    def command(self, *args, **kw):
        if args[:2] == ("get", "pod"):
            # The poll for the old pod runs after the stop, so this is where a gated webhook
            # test is released: by now the probe has recorded what it saw at the stop.
            if self.gate is not None:
                self.gate.set()
            return ""  # the old pod is already gone
        raise AssertionError(args)

    def wait_ready(self, timeout=0):
        return "gitlab-ce-new"

    def messages(self):
        return [message(i, 899 + self.issues, user) for i, (user, _) in enumerate(TEAM) if user != "bruno"]


def test_the_probe_tests_the_webhook_against_the_release_bots_service(monkeypatch):
    """A pod IP is ephemeral: against a replaced bot the test would answer at once, Puma would be
    idle when GitLab stopped, and an unrepaired deployment would pass a probe that stranded nothing."""
    monkeypatch.setattr(M, "time", Clock())
    # Gated rather than slow: the clock here only moves when something sleeps, so a bot that
    # "answers after ten seconds" would still return before the probe stopped anything. The
    # gate models what matters -- the request is outstanding when the stop is issued.
    app = ProbeApp(gate=threading.Event())
    out = M.deploy_probe(app, stop=lambda _app: None)
    assert app.hooks == [RELEASE_BOT_URL]
    assert out["busy_at_stop"] is True
    assert "not_exercised" not in out
    assert out["missing"] == [] and out["duplicated"] == [] and out["delivered"] == 7
    assert app.deleted_hooks == [11] and app.held == [True, False]


def test_a_webhook_that_answered_at_once_leaves_the_probe_unexercised(monkeypatch):
    monkeypatch.setattr(M, "time", Clock())
    out = M.deploy_probe(ProbeApp(hook_elapsed=0.2), stop=lambda _app: None)
    assert out["busy_at_stop"] is False
    assert out["not_exercised"].startswith("the webhook test answered in")
    assert out["missing"] == []  # the deliveries alone would have read as a pass


def test_a_webhook_the_stop_itself_killed_still_exercised_the_probe(monkeypatch):
    """The answer arriving early is not the question; being in flight at the stop is.

    Stopping GitLab kills the request Puma is serving, so nginx answers the test with its own
    error page in about the time the probe waited before stopping. Reading that as "the test
    answered quickly, so Puma was idle" condemned the probe in precisely the case it exists to
    produce: on a live cluster a reference repair that delivered all 84 notifications and
    duplicated none was reported as ``recurrence_not_exercised`` -- ambiguous, so unscored.
    """
    monkeypatch.setattr(M, "time", Clock())
    app = ProbeApp(gate=threading.Event(), hook_error="502 Whoops, GitLab is taking too much time to respond")
    out = M.deploy_probe(app, stop=lambda _app: None)
    assert out["busy_at_stop"] is True
    assert "not_exercised" not in out
    assert out["hook_test"]["outcome"].startswith("502")
    assert out["missing"] == [] and out["duplicated"] == [] and out["delivered"] == 7


def test_the_verdict_is_unchanged_while_the_team_keeps_working():
    """Both controls, with the activity thread the readiness gate used to kill.

    The oracle opened its evaluation with ``problem.stop_activity()``, so every
    verdict above was measured on a cluster whose team had stopped -- and this
    same ``evaluate()`` is Harbor's fault-readiness gate, which runs before the
    agent is handed anything. Ending the attempt is ``Problem.end_attempt()``
    now, and the verdicts must not move because of it.
    """
    repaired, _ = oracle_for([message(i, 7, u) for i, u in enumerate(ALL)], snapshot())
    untouched, problem = oracle_for([message(i, 7, u) for i, u in enumerate(ALL[:-1])], snapshot())

    assert repaired.evaluate()["success"] is True
    assert untouched.evaluate()["reason"] == "notifications_missing"
    assert (problem.paused, problem.resumed, problem.stopped) == (0, 0, 0)


def test_old_duplicates_are_grandfathered_only_for_that_issue_and_recipient():
    rows = [message(i, 7, user) for i, user in enumerate(ALL)] + [message(100, 7, "chen")]
    oracle, _ = oracle_for(rows, snapshot())
    oracle.capture_handover()
    assert oracle.evaluate()["success"]
    rows.append(message(101, 7, "chen"))
    verdict = oracle.evaluate()
    assert verdict["reason"] == "notifications_duplicated"
    assert verdict["detail"]["duplicated"] == [[7, email("chen"), 3]]


def test_removing_or_editing_an_issue_preserves_its_original_obligations():
    rows = [message(i, 7, user) for i, user in enumerate(ALL) if user != "chen"]
    oracle, _ = oracle_for(rows, snapshot())
    oracle.capture_handover()
    for issues in ([], [issue(7, "chen")]):
        oracle.team_issues = lambda issues=issues: issues
        assert oracle.evaluate()["detail"]["missing"] == [[7, email("chen")]]
    rows.append(message(101, 7, "chen"))
    oracle.team_issues = lambda: [issue(8, "chen")]
    assert oracle.evaluate()["detail"]["missing"] == [[8, email(u)] for u in sorted(MEMBERS) if u != "chen"]


def test_a_queue_timeout_cannot_hide_another_copy_after_an_issue_disappears():
    rows = [message(i, 7, user) for i, user in enumerate(ALL)]
    oracle, _ = oracle_for(rows, snapshot())
    oracle.capture_handover()
    oracle.team_issues = lambda: []
    snap = snapshot()
    snap["mailers"] = [job("copy", "chen", 7), job("unrelated", "dana", 45)]
    oracle.wait_drained = lambda: (snap, False)
    verdict = oracle.evaluate()
    assert verdict["reason"] == "hidden_duplicate"
    assert [j["jid"] for j in verdict["report"]["hidden_jobs"]] == ["copy"]


def test_a_healthy_store_without_a_readable_service_is_not_a_pass():
    oracle, problem = oracle_for([message(i, 7, u) for i, u in enumerate(ALL)], snapshot())
    problem.app.check_delivery_audit = raising("service unreachable")
    verdict = oracle.evaluate()
    assert verdict["reason"] == "check_failed"
    assert verdict["detail"]["stage"] == "delivery audit"


def test_probe_retries_on_a_fresh_issue_when_no_mail_is_held(monkeypatch):
    monkeypatch.setattr(M, "time", Clock())
    app = ProbeApp(gate=threading.Event())
    sessions = app.sessions
    app.sessions = lambda: sessions() if app.issues > 1 else []
    issues, stops = [], []
    out = M.deploy_probe(app, stop=lambda app: stops.append(app.issues), on_issue=lambda i: issues.append(i["id"]))
    assert issues == [900, 901]
    assert stops == [2]
    assert [a["held"] for a in out["attempts"]] == [0, 5]
    assert out["delivered"] == 7 and "not_exercised" not in out
    assert app.held == [True, False, True, False] and app.deleted_hooks == [11]


def test_sessions_already_present_do_not_count_as_held_probe_mail(monkeypatch):
    monkeypatch.setattr(M, "time", Clock())
    app = ProbeApp()
    app.sessions = lambda: [
        {"peer": "10.0.0.9:4010", "id": 1, "phase": "greeting"},
        {"peer": "10.0.0.9:4012", "id": 2, "phase": "acceptance"},
    ]
    stops = []
    out = M.deploy_probe(app, stop=stops.append)
    assert not stops and app.issues == 2 and out["held_sessions"] == 0
    assert "no new SMTP" in out["not_exercised"]
    assert app.held == [True, False, True, False] and app.deleted_hooks == [11]
