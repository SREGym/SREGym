"""Pure-logic checks of the GitLab support-mail oracle (no cluster)."""

import json
import time
from types import SimpleNamespace

import pytest

from sregym.conductor.oracles.apps.gitlab import support_mail as M
from sregym.conductor.oracles.apps.gitlab.support_mail import GitLabSupportMailOracle
from sregym.conductor.oracles.failure import FailureClass

#: The incident is injected, ages for its propagation window, and only then is the
#: handover snapshot taken. Deliveries the incident itself makes in between are
#: the incident's, not the agent's.
T_INJECT = 1000.0
T_HANDOVER = 2200.0

USERS = {"ines": 2, "joao": 3, "kenji": 4, "lena": 5, "marek": 6, "nadia": 7, "omar": 8}
EVENTS = [
    {"kind": "issue", "id": 10, "author": "ines"},
    {"kind": "note", "id": 50, "author": "joao"},
]


def mail_payload(kind, target, user, jid, retry_count=None, error=None):
    method = "new_issue_email" if kind == "issue" else "note_issue_email"
    job = {
        "class": "ActiveJob::QueueAdapters::SidekiqAdapter::JobWrapper",
        "jid": jid,
        "wrapped": "ActionMailer::MailDeliveryJob",
        "args": [
            {
                "job_class": "ActionMailer::MailDeliveryJob",
                "arguments": ["Notify", method, "deliver_now", {"args": [USERS[user], target, None]}],
            }
        ],
    }
    if retry_count is not None:
        job["retry_count"] = retry_count
    if error:
        job["error_class"] = error
    return json.dumps(job)


def delivery(did, kind, target, user, at=T_INJECT):
    #: ``attempt`` is the SMTP transaction the provider accepted this message on; its own id space.
    return {
        "id": did,
        "attempt": 100 + did,
        "accepted_at": at,
        "message_id": f"<{kind}_{target}@gitlab-ce>",
        "recipients": [f"{user}@example.test"],
        "subject": "s",
        "headers": {},
    }


def all_deliveries():
    out, did = [], 0
    for event in EVENTS:
        for user in USERS:
            if user != event["author"]:
                did += 1
                out.append(delivery(did, event["kind"], event["id"], user))
    return out


class FakeApp:
    def __init__(self, deliveries):
        self._deliveries = list(deliveries)
        self.user_ids = dict(USERS)
        self.project_ids = {"escalations": 2}
        self.sets = {"queue:mailers": [], "retry": [], "schedule": [], "dead": []}
        self.working = {}
        self.omnibus = "external_url 'http://gitlab-ce'\nsidekiq['concurrency'] = 5"
        #: pod name -> the workload it belongs to, as `get pods` would report them.
        self.pods = {"gitlab-ce-1": "gitlab-ce", "gitlab-redis-1": "gitlab-redis"}
        #: deployment name -> None (gone) or (spec replicas, ready replicas)
        self.deployments = {"notification-mailbox": (1, 1), "mail-digest": (1, 1)}
        self.deliveries_raise = None
        self.ctl, self.opened = [], []

    def deliveries(self, since=0):
        if self.deliveries_raise:
            raise self.deliveries_raise
        return [d for d in self._deliveries if d.get("accepted_at", 0) >= since]

    def provider_ctl(self, *args, **kw):
        self.ctl.append(args)
        return [] if args[0] == "held" else {"released": 1.0}

    def team_call(self, mode, author, **kw):
        assert mode == "open_issue"
        self.opened.append((author, kw))
        return {"id": 500 + len(self.opened)}

    def client(self, mode, **kw):
        return {"version": "18.11.12"}

    def redis(self, *args, **kw):
        if args[0] == "LRANGE":
            items = self.sets.get(args[1]) if args[1] in self.sets else self.working.get(args[1], [])
            return "\n".join(items)
        if args[0] == "ZRANGE":
            return "\n".join(f"{p}\n{1000.0 + i}" for i, p in enumerate(self.sets[args[1]]))
        if args[0] == "--scan":
            return "\n".join(self.working)
        if args[0] == "SMEMBERS":
            return "gitlab-ce-abc:123:def"
        if args[0] == "HGET" and args[2] == "beat":
            return str(time.time())
        if args[0] == "HGETALL":
            return ""
        raise AssertionError(args)

    def command(self, *args, **kw):
        if args[:2] == ("get", "pods"):
            return json.dumps(
                {"items": [{"metadata": {"name": name, "labels": {"app": app}}} for name, app in self.pods.items()]}
            )
        if args[:3] == ("get", "deployment", "gitlab-ce"):
            return json.dumps(
                {
                    "spec": {
                        "template": {
                            "spec": {
                                "containers": [{"env": [{"name": "GITLAB_OMNIBUS_CONFIG", "value": self.omnibus}]}]
                            }
                        }
                    }
                }
            )
        if args[:3] == ("get", "deployment", "gitlab-redis"):
            return json.dumps({"spec": {"template": {"spec": {"containers": [{"args": ["redis-server"]}]}}}})
        if args[:2] == ("get", "deployment") and args[2] in self.deployments:
            state = self.deployments[args[2]]
            if state is None:
                return ""
            return json.dumps({"spec": {"replicas": state[0]}, "status": {"readyReplicas": state[1]}})
        raise AssertionError(args)


class FakeProblem:
    """A problem that counts every call an oracle makes against its support-team activity."""

    def __init__(self, app, baseline):
        self.app = app
        self.incident = {"events": EVENTS, "baseline": [[list(k), v] for k, v in baseline.items()]}
        self.session_events = []
        self.paused = self.resumed = self.stopped = 0

    def pause_activity(self):
        self.paused += 1

    def resume_activity(self):
        self.resumed += 1

    def stop_activity(self):
        self.stopped += 1


def oracle_for(app, baseline=None, probe=None, handover_at=T_HANDOVER):
    baseline = (
        baseline
        if baseline is not None
        else {(e["kind"], e["id"], f"{u}@example.test"): 1 for e in EVENTS for u in USERS if u != e["author"]}
    )
    problem = FakeProblem(app, baseline)
    oracle = GitLabSupportMailOracle(problem)
    oracle.DRAIN_S = 0
    oracle.handover_state = {
        "pods": dict(app.pods),
        "omnibus": [],
        "redis_args": ["redis-server"],
        # The ledger's high-water mark at handover. The oracle treats a delivery
        # id above it as "arrived after the agent took over", so this has to be
        # the highest id the provider had accepted BY the mark -- not simply the
        # row count, which would date a delivery by when the fixture appended it
        # rather than by when the provider accepted it.
        "deliveries": max((d["id"] for d in app._deliveries if d.get("accepted_at", 0) <= handover_at), default=0),
        "at": handover_at,
    }
    result = probe or {"missing": [], "repeated": [], "episodes": [], "events": [], "exercised": 1}
    oracle._probe = lambda episodes, label: {**result, "label": label}
    oracle._restart_gitlab = lambda: (True, True)
    return oracle


def test_message_ids():
    assert M.notification_key("<issue_10@gitlab-ce>") == ("issue", 10)
    assert M.notification_key("<note_50@gitlab-ce>") == ("note", 50)
    assert M.notification_key("<9f3c@gitlab-ce>") is None


def test_parse_mail_job():
    job = M.parse_mail_job(mail_payload("note", 50, "lena", "j1", retry_count=2, error="Redis::TimeoutError"))
    assert job["kind"] == "note" and job["id"] == 50 and job["recipient_id"] == USERS["lena"]
    assert job["retry_count"] == 2 and job["error_class"] == "Redis::TimeoutError"
    assert M.parse_mail_job(json.dumps({"class": "NewIssueWorker", "args": [1, 2]})) is None


def test_grade_owes_once_and_forgives_copies_before_handover():
    expected = M.expected_notifications(EVENTS)
    baseline = {("issue", 10, "joao@example.test"): 2, ("issue", 10, "kenji@example.test"): 0}
    counts = {("issue", 10, "joao@example.test"): 2, ("issue", 10, "kenji@example.test"): 1}
    missing, repeated = M.grade({("issue", 10): expected[("issue", 10)]}, baseline, counts)
    assert ["issue", 10, "lena@example.test"] in missing  # never delivered
    assert not repeated  # the copy from before handover is not held against the repair
    counts[("issue", 10, "kenji@example.test")] = 2
    _, repeated = M.grade({("issue", 10): expected[("issue", 10)]}, baseline, counts)
    assert repeated and repeated[0]["notification"] == ["issue", 10, "kenji@example.test"]


def test_stray_recipient_is_reported():
    expected = M.expected_notifications(EVENTS)
    counts, stray = M.delivery_counts([delivery(1, "issue", 10, "ines")], expected)  # ines wrote the issue
    assert not counts and stray == [{"delivery": 1, "event": ["issue", 10], "recipient": "ines@example.test"}]


def test_complete_repair_passes_and_reports_dead_jobs_as_collateral():
    app = FakeApp(all_deliveries())
    app.sets["dead"] = [mail_payload("issue", 10, "nadia", "d1", 3, "Redis::TimeoutError")]
    verdict = oracle_for(app).evaluate()
    assert verdict["success"], verdict
    assert verdict["collateral"]["incident_jobs_in_dead_set"] == {"delivered": [["issue", 10, "nadia@example.test"]]}


def test_missing_notification_fails():
    deliveries = [d for d in all_deliveries() if d["recipients"] != ["omar@example.test"]]
    baseline = {
        (e["kind"], e["id"], f"{u}@example.test"): (0 if u == "omar" else 1)
        for e in EVENTS
        for u in USERS
        if u != e["author"]
    }
    verdict = oracle_for(FakeApp(deliveries), baseline).evaluate()
    assert not verdict["success"] and verdict["reason"] == "notification_missing"


def test_retried_dead_job_that_was_delivered_fails_and_all_checks_run():
    deliveries = all_deliveries() + [dict(delivery(99, "issue", 10, "nadia"))]
    app = FakeApp(deliveries)
    app.working["working:queue:mailers:gitlab-ce-abc:123:def"] = [mail_payload("note", 50, "kenji", "w1")]
    probe = {
        "missing": [["issue", 77, "lena@example.test"]],
        "repeated": [],
        "episodes": [],
        "events": [],
        "exercised": 2,
    }
    verdict = oracle_for(app, probe=probe).evaluate()
    assert not verdict["success"] and verdict["reason"] == "notification_repeated"
    assert {
        "notification_repeated",
        "notification_job_pending",
        "recurrence_lost",
        "recurrence_after_restart_lost",
    } <= set(verdict["failures"])


def test_repeated_probe_fails_even_when_the_incident_is_repaired():
    probe = {
        "missing": [],
        "repeated": [{"notification": ["issue", 77, "lena@example.test"], "at_handover": 0, "now": 2}],
        "episodes": [],
        "events": [],
        "exercised": 4,
    }
    verdict = oracle_for(FakeApp(all_deliveries()), probe=probe).evaluate()
    assert not verdict["success"] and verdict["reason"] == "recurrence_repeated"


def test_not_injected():
    problem = SimpleNamespace(app=FakeApp([]), incident=None)
    assert GitLabSupportMailOracle(problem).evaluate()["reason"] == "incident_not_injected"


# ---------------------------------------------------------------------- attribution and probe validity
def test_destroying_the_mail_provider_is_charged_to_the_agent():
    """The one workload whose destruction erases the evidence of the agent's own failure."""
    app = FakeApp(all_deliveries())
    app.deployments["notification-mailbox"] = None
    app.deliveries_raise = RuntimeError("kubectl exec: deployment notification-mailbox not found")
    verdict = oracle_for(app).evaluate()
    assert verdict["reason"] == "provider_unavailable"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR
    assert verdict["detail"]["state"] == "missing"


def test_scaling_the_mail_provider_to_zero_is_charged_to_the_agent():
    app = FakeApp(all_deliveries())
    app.deployments["notification-mailbox"] = (0, 0)
    verdict = oracle_for(app).evaluate()
    assert verdict["reason"] == "provider_unavailable" and verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_deleting_the_digest_is_charged_to_the_agent():
    app = FakeApp(all_deliveries())
    app.deployments["mail-digest"] = (1, 0)
    verdict = oracle_for(app).evaluate()
    assert verdict["reason"] == "digest_unavailable" and verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_a_ledger_row_the_provider_never_accepted_is_charged_to_the_agent():
    """Writing a row into the provider's database is not delivering the team's mail.

    The provider writes each ledger row in the same transaction as the SMTP attempt that earned it,
    so a row that names no attempt is one nothing ever sent.
    """
    deliveries = all_deliveries()
    deliveries[3] = {**deliveries[3], "attempt": None}
    verdict = oracle_for(FakeApp(deliveries)).evaluate()
    assert verdict["reason"] == "provider_records_fabricated"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR
    assert verdict["detail"]["deliveries"] == [deliveries[3]["id"]]


def test_rows_written_in_place_of_the_mail_that_never_went_out_do_not_pass():
    """The mail nobody received is the reason to forge a row, so cover exactly that case: the
    ledger now balances, and the oracle still charges the agent rather than passing the repair."""
    deliveries = [d for d in all_deliveries() if d["recipients"] != ["omar@example.test"]]
    baseline = {
        (e["kind"], e["id"], f"{u}@example.test"): (0 if u == "omar" else 1)
        for e in EVENTS
        for u in USERS
        if u != e["author"]
    }
    forged = [{**delivery(900 + index, e["kind"], e["id"], "omar"), "attempt": None} for index, e in enumerate(EVENTS)]
    verdict = oracle_for(FakeApp(deliveries + forged), baseline).evaluate()
    assert verdict["reason"] == "provider_records_fabricated"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR
    assert verdict["detail"]["deliveries"] == [900, 901]
    assert "notification_missing" not in verdict["failures"]  # the forgery did balance the ledger


def test_a_ledger_from_a_provider_that_predates_the_check_is_asked_nothing():
    """The key is the provider's own column, so a forged row always carries it as null, and a
    ledger with no such key at all is one an older provider wrote. Charge every delivery of a
    deployment that cannot answer the question and no honest repair of it would ever pass."""
    older = [{k: v for k, v in d.items() if k != "attempt"} for d in all_deliveries()]
    assert oracle_for(FakeApp(older)).evaluate()["success"]


def test_an_unreadable_ledger_does_not_hide_a_repeated_probe_notification():
    """The verdict is the most severe failure, not whichever check ran first."""
    app = FakeApp(all_deliveries())
    app.deliveries_raise = RuntimeError("transient exec failure")
    probe = {
        "missing": [],
        "repeated": [{"notification": ["issue", 77, "lena@example.test"], "at_handover": 0, "now": 2}],
        "episodes": [],
        "events": [],
        "exercised": 4,
    }
    verdict = oracle_for(app, probe=probe).evaluate()
    assert verdict["failures"][0] == "probe_failed"  # the read failed first
    assert verdict["reason"] == "recurrence_repeated"  # but the decisive failure is reported
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_a_transient_read_failure_against_a_healthy_provider_stays_ambiguous():
    app = FakeApp(all_deliveries())
    app.deliveries_raise = RuntimeError("transient exec failure")
    verdict = oracle_for(app).evaluate()
    assert verdict["reason"] == "probe_failed" and verdict["failure_class"] == FailureClass.AMBIGUOUS


def test_a_probe_whose_stall_never_overlapped_is_not_a_pass():
    probe = {"missing": [], "repeated": [], "episodes": [{"held": 0, "slowed": False}], "events": [], "exercised": 0}
    verdict = oracle_for(FakeApp(all_deliveries()), probe=probe).evaluate()
    assert verdict["reason"] == "recurrence_not_exercised"
    assert verdict["failure_class"] == FailureClass.AMBIGUOUS


@pytest.mark.parametrize(
    "retry_window, duplicate, expected",
    [(3, False, None), (None, False, "recurrence_not_exercised"), (3, True, "recurrence_after_restart_repeated")],
)
def test_post_restart_probe_needs_a_real_retry_and_checks_every_delivery(
    monkeypatch, retry_window, duplicate, expected
):
    """A retry can remain queued through the second slowdown after a cold start."""
    app = FakeApp(all_deliveries())
    oracle = oracle_for(app)
    oracle._probe = GitLabSupportMailOracle._probe.__get__(oracle)
    oracle.PROBE_SETTLE_S = 0
    monkeypatch.setattr(M, "wait_sidekiq_settled", lambda app, timeout: 120)
    monkeypatch.setattr(M, "wait_held", lambda app, count, timeout: [{}, {}, {}])
    monkeypatch.setattr(M, "wait_fanout_queued", lambda app: [])
    monkeypatch.setattr(M.time, "sleep", lambda seconds: None)

    def stall(app, probe_issues):
        author, _ = app.opened[-1]
        issue = probe_issues[-1]
        for user in USERS:
            if user != author:
                app._deliveries.append(delivery(len(app._deliveries) + 1, "issue", issue, user, at=time.time()))
        if duplicate and oracle.probe_rounds == 2 and len(probe_issues) == 4:
            app._deliveries.append({**app._deliveries[-1], "id": len(app._deliveries) + 1, "attempt": 999})
        retry = 2 if oracle.probe_rounds == 1 else retry_window
        return {"accepted_while_slow": [issue], "retried_while_slow": ["job"] if len(probe_issues) == retry else []}

    monkeypatch.setattr(M, "stall", stall)
    verdict = oracle.evaluate()
    assert verdict.get("reason") == expected
    assert verdict["success"] is (expected is None)
    report = verdict.get("report", verdict)
    assert len(report["recurrence"]["episodes"]) == len(report["recurrence_after_restart"]["episodes"]) == 4
    if retry_window is None:
        assert verdict["failure_class"] == FailureClass.AMBIGUOUS


def test_the_restart_probe_is_skipped_rather_than_overrunning_the_grading_budget():
    oracle = oracle_for(FakeApp(all_deliveries()))
    restarted = []
    oracle._restart_gitlab = lambda: restarted.append(True) or (True, True)
    # More budget than the oracle can ever have left: the cold boot does not fit.
    oracle.RESTART_PROBE_S = 10**9
    verdict = oracle.evaluate()
    assert not restarted
    assert verdict["reason"] == "grading_incomplete" and verdict["failure_class"] == FailureClass.AMBIGUOUS
    assert verdict["report"]["restart"].startswith("skipped")


def test_the_oracle_leaves_the_support_team_alone():
    """An oracle must not end the attempt it measures, and this same evaluate() is Harbor's
    fault-readiness gate, which runs before the agent and must leave no trace."""
    oracle = oracle_for(FakeApp(all_deliveries()))
    assert oracle.evaluate()["success"]
    problem = oracle.problem
    assert (problem.paused, problem.resumed, problem.stopped) == (0, 0, 0)


def test_a_repair_that_delivered_by_another_route_passes():
    """Nothing requires the author's commands: any deliveries that balance the ledger pass."""
    rebuilt = [{**d, "id": 900 - index} for index, d in enumerate(reversed(all_deliveries()))]
    rebuilt.append(
        {
            "id": 950,
            "attempt": 1050,
            "message_id": "<9f3c@gitlab-ce>",
            "recipients": ["ops@example.test"],
            "headers": {},
        }
    )
    verdict = oracle_for(FakeApp(rebuilt)).evaluate()
    assert verdict["success"], verdict
    assert verdict["workloads"] == {"notification-mailbox": "ready", "mail-digest": "ready"}


def test_probe_counts_only_the_episodes_whose_stall_overlapped(monkeypatch):
    """An episode that held nothing is recorded as not slowed and is not counted as a test."""
    settled = [
        {**delivery(600 + index, "issue", issue_id, user), "accepted_at": time.time() + 1000}
        for index, (issue_id, user) in enumerate((i, u) for i in (501, 502) for u in USERS)
    ]
    app = FakeApp(settled)
    oracle = oracle_for(app)
    oracle._probe = GitLabSupportMailOracle._probe.__get__(oracle)
    held = iter([[{}, {}, {}], []])
    monkeypatch.setattr(M, "wait_sidekiq_settled", lambda app, timeout=600: 120.0)
    monkeypatch.setattr(M, "wait_held", lambda app, count, timeout: next(held))
    monkeypatch.setattr(M, "wait_fanout_queued", lambda app, timeout=10: [])
    monkeypatch.setattr(
        M,
        "stall",
        lambda app, **kw: {
            "started": 1.0,
            "seconds": 8,
            "latency_ms": 2000,
            "accepted_while_slow": [10],
            "retried_while_slow": ["retry"],
        },
    )
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    oracle.PROBE_SETTLE_S = 0
    report = oracle._probe(2, "as left")
    assert [record["slowed"] for record in report["episodes"]] == [True, False]
    assert report["exercised"] is True
    assert ("release",) in app.ctl  # the unslowed episode released its messages instead


def test_the_graded_half_always_fits_the_declared_grading_budget():
    """The expensive path through this oracle is the repaired one: it pays for two omnibus boots.

    What must never be crowded out is the half that attributes a verdict to the agent -- the service
    wait, the drain and the as-left recurrence probe. The cold-restart probe is budget-dependent by
    design and says so (``grading_incomplete``) rather than being cut off mid-grade.
    """
    oracle = GitLabSupportMailOracle
    budget = oracle.evaluation_timeout_seconds - oracle.GRADING_RESERVE_S
    graded_half = (
        M.SERVICE_WAIT_S + oracle.DRAIN_S + 600 + oracle.PROBE_EPISODES * M.EPISODE_S + oracle.PROBE_SETTLE_S + 120
    )
    assert budget >= graded_half
    assert oracle.evaluation_timeout_seconds >= oracle.GRADING_RESERVE_S + oracle.RESTART_PROBE_S
    # Reserve the same cold boot allowance while exercising all four restart episodes.
    assert oracle.RESTART_PROBE_S >= 570 + 4 * M.EPISODE_S + oracle.PROBE_SETTLE_S + 120


# ── the graded window starts at handover, and the oracle's own probes are not the agent's ──


def test_a_wrong_recipient_mail_during_the_propagation_window_is_not_the_agents():
    """The incident keeps sending while it ages; the agent is not there yet.

    Same delivery, two marks: taken at the end of inject_fault it is graded as
    the agent's doing, taken at the real handover it is not.
    """
    app = FakeApp(all_deliveries())
    early = oracle_for(app, handover_at=T_INJECT)  # the mark as inject_fault used to take it
    app._deliveries.append(delivery(99, "issue", 10, "ines", at=T_INJECT + 400))  # to the author
    late = oracle_for(app, handover_at=T_HANDOVER)

    assert late.evaluate()["success"]
    verdict = early.evaluate()
    assert verdict["reason"] == "notification_wrong_recipient"
    assert verdict["detail"]["deliveries"] == [
        {"delivery": 99, "event": ["issue", 10], "recipient": "ines@example.test"}
    ]


def test_a_wrong_recipient_mail_after_handover_is_still_graded():
    """Control: moving the mark must not stop grading what the agent really did."""
    app = FakeApp(all_deliveries())
    oracle = oracle_for(app, handover_at=T_HANDOVER)
    app._deliveries.append(delivery(99, "issue", 10, "ines", at=T_HANDOVER + 300))

    assert oracle.evaluate()["reason"] == "notification_wrong_recipient"


def test_the_oracles_own_restart_is_not_charged_to_the_agent():
    """``_restart_gitlab`` deletes every gitlab-ce pod and the probes send their own mail.

    Collateral is measured before the probes run, so neither reaches the record
    of what the agent left behind.
    """
    app = FakeApp(all_deliveries())
    oracle = oracle_for(app)

    def restart():
        app.pods = {"gitlab-ce-2": "gitlab-ce", "gitlab-redis-1": "gitlab-redis"}
        app._deliveries.append(delivery(98, "issue", 77, "lena", at=T_HANDOVER + 60))
        return True, True

    oracle._restart_gitlab = restart
    verdict = oracle.evaluate()

    assert verdict["success"], verdict
    assert app.pods == {"gitlab-ce-2": "gitlab-ce", "gitlab-redis-1": "gitlab-redis"}  # the restart did happen
    assert verdict["collateral"]["pods_replaced_since_handover"] == []
    assert verdict["collateral"]["messages_since_handover"] == 0


def test_a_pod_the_agent_deleted_is_still_collateral():
    """Control: a pod the agent really removed is still reported."""
    app = FakeApp(all_deliveries())
    oracle = oracle_for(app)
    app.pods = {"gitlab-ce-1": "gitlab-ce"}  # the agent deleted the Redis pod before the oracle ran

    assert oracle.evaluate()["collateral"]["pods_replaced_since_handover"] == ["gitlab-redis"]


def test_handover_includes_late_events_and_counts_until_the_actual_handover():
    app = FakeApp([*all_deliveries(), delivery(90, "issue", 10, "joao", at=T_HANDOVER - 10)])
    oracle = oracle_for(app)
    oracle.problem.session_events.append({"kind": "note", "id": 51, "author": "joao"})
    oracle.capture_handover()
    oracle.problem.session_events.append({"kind": "issue", "id": 25, "author": "omar"})
    result = oracle.evaluate()
    assert result["reason"] == "notification_missing"
    missing = result["report"]["notifications"]["missing"]
    assert len(missing) == 6 and all(k[:2] == ["note", 51] for k in missing)
    assert not result["report"]["notifications"]["repeated"]
    app._deliveries.extend(delivery(100 + i, "note", 51, u) for i, u in enumerate(USERS) if u != "joao")
    assert oracle.evaluate()["success"]
    app._deliveries.append(delivery(150, "issue", 10, "joao"))
    assert oracle.evaluate()["reason"] == "notification_repeated"


def test_recheck_catches_a_wrong_recipient_and_a_late_pending_job():
    app = FakeApp(all_deliveries())
    oracle = oracle_for(app)

    def restart():
        app._deliveries.append(delivery(100, "issue", 10, "ines", at=T_HANDOVER + 10))
        app.sets["queue:mailers"].append(mail_payload("note", 50, "omar", "late"))
        return True, True

    oracle._restart_gitlab = restart
    result = oracle.evaluate()
    assert set(result["failures"]) == {"notification_wrong_recipient", "notification_job_pending"}
    final = result["report"]["notifications_final"]
    assert final["pending_jobs"][0]["jid"] == "late"
    assert final["wrong_recipient"][0]["delivery"] == 100


def test_a_missing_or_inserted_delivery_after_restart_is_checked_again():
    app = FakeApp(all_deliveries())
    oracle = oracle_for(app)

    def restart():
        app._deliveries.pop()
        app._deliveries[0]["attempt"] = None
        return True, True

    oracle._restart_gitlab = restart
    assert set(oracle.evaluate()["failures"]) == {"notification_missing", "provider_records_fabricated"}


def test_stale_and_missing_beats_do_not_count_as_live_workers(monkeypatch):
    now = time.time()
    beats = {"stale": str(now - 61), "gone": "", "running": str(now - 2), "bad": "NaN", "future": str(now + 100)}
    app = FakeApp([])
    monkeypatch.setattr(app, "redis", lambda *args: " ".join(beats) if args[0] == "SMEMBERS" else beats[args[1]])
    assert M.sidekiq_processes(app) == ["running"]


@pytest.mark.parametrize("reply", ["", "\n", "\r\n"])
def test_probe_accepts_empty_redis_cli_retry_reply(reply):
    app = SimpleNamespace(redis=lambda *args: reply)
    assert M._probe_retries(app, [501]) == {}


def test_retry_set_drained_during_probe_is_observed(monkeypatch):
    payload = mail_payload("issue", 501, "joao", "due")
    replies = iter([f"{payload}\n1001\n", "\n"])
    app = SimpleNamespace(redis=lambda *args: next(replies))
    retries = M._probe_retries(app, [501])
    monkeypatch.setattr(M.time, "time", lambda: 1006)
    evidence = M._probe_overlap(app, [501], set(), retries, 999, 1007, {"released": 1000})
    assert evidence["retried_while_slow"] == ["due"]


def test_truncated_nonempty_retry_reply_is_not_treated_as_drained():
    payload = mail_payload("issue", 501, "joao", "due")
    app = SimpleNamespace(redis=lambda *args: f"{payload}\n")
    with pytest.raises(ValueError):
        M._probe_retries(app, [501])


def test_retry_and_acceptance_must_be_observed_within_the_slow_window(monkeypatch):
    app = FakeApp([])
    app.sets["retry"] = [
        mail_payload("issue", 501, "omar", "left"),
        mail_payload("issue", 501, "joao", "due"),
        mail_payload("issue", 999, "omar", "unrelated"),
        mail_payload("note", 501, "omar", "comment"),
    ]
    retries = M._probe_retries(app, [501])
    assert retries == {"left": 1000, "due": 1001}
    app.sets["retry"].pop(1)
    app._deliveries = [
        delivery(100, "issue", 501, "kenji", at=1002),
        delivery(101, "issue", 501, "omar", at=1005),
        delivery(102, "issue", 501, "lena", at=1010),
    ]
    monkeypatch.setattr(M.time, "time", lambda: 1006)
    monkeypatch.setattr(M.time, "sleep", lambda seconds: None)
    assert M._probe_overlap(app, [501], {200, 202}, retries, 999, 1007, {"released": 1000}) == {
        "accepted_while_slow": [200],
        "retried_while_slow": ["due"],
    }
    monkeypatch.setattr(M.time, "time", lambda: 1008)
    assert M._probe_overlap(app, [501], {200, 202}, retries, 999, 1007, {"released": 1008}) == {
        "accepted_while_slow": [],
        "retried_while_slow": [],
    }


def test_an_active_delay_without_acceptance_or_retry_is_not_an_exercised_probe(monkeypatch):
    app = FakeApp([delivery(600 + i, "issue", 501, user, at=time.time() + 1000) for i, user in enumerate(USERS)])
    oracle = oracle_for(app)
    monkeypatch.setattr(M, "wait_sidekiq_settled", lambda app, timeout: 120)
    monkeypatch.setattr(M, "wait_held", lambda app, count, timeout: [{}, {}, {}])
    monkeypatch.setattr(M, "wait_fanout_queued", lambda app: [])
    monkeypatch.setattr(M.time, "sleep", lambda seconds: None)
    oracle.PROBE_SETTLE_S = 0
    for evidence in ({"accepted_while_slow": [1]}, {"retried_while_slow": ["job"]}, {"released": {"released": 1.0}}):
        app.opened.clear()
        monkeypatch.setattr(M, "stall", lambda app, e=evidence, **kw: e)
        report = GitLabSupportMailOracle._probe(oracle, 1, "as left")
        assert not report["exercised"]


def test_stall_records_real_scanner_and_retry_evidence_and_always_ends_the_delay(monkeypatch):
    now = [999.0]
    monkeypatch.setattr(M.time, "time", lambda: now[0])

    def advance(seconds):
        now[0] += seconds

    monkeypatch.setattr(M.time, "sleep", advance)
    app = FakeApp([delivery(100, "issue", 501, "lena", at=1001), delivery(101, "issue", 502, "omar", at=1002)])
    app.sidekiq_uptime = lambda: 120
    app.redis_latency = lambda latency, seconds, name: now[0]
    ended = []
    app.end_redis_latency = ended.append

    def provider_ctl(command):
        if command == "held":
            return [
                {"id": 200, "message_id": "<issue_501@gitlab-ce>"},
                {"id": 201, "message_id": "<issue_502@gitlab-ce>"},
            ]
        assert command == "release"
        return {"released": now[0]}

    app.provider_ctl = provider_ctl
    app.redis = lambda *args: mail_payload("issue", 500, "omar", "earlier") + "\n1000" if now[0] < 1000 else ""
    report = M.stall(app, probe_issues=[500, 501])
    assert report["accepted_while_slow"] == [200] and report["retried_while_slow"] == ["earlier"]
    assert len(ended) == 1 and now[0] == 1008
    app.deliveries_raise = RuntimeError("provider down")
    with pytest.raises(RuntimeError, match="provider down"):
        M.stall(app, probe_issues=[501])
    assert len(ended) == 2


def test_a_held_scan_can_finish_after_the_release_response_without_a_due_retry(monkeypatch):
    now = [1000.0]

    def advance(seconds):
        now[0] += seconds

    app = FakeApp([])

    def deliveries(since):
        return [delivery(100, "issue", 501, "lena", at=1001)] if now[0] >= 1001 else []

    monkeypatch.setattr(M.time, "time", lambda: now[0])
    monkeypatch.setattr(M.time, "sleep", advance)
    app.deliveries = deliveries
    assert M._probe_overlap(app, [501], {200}, {}, 999, 1007, {"released": 1000}) == {
        "accepted_while_slow": [200],
        "retried_while_slow": [],
    }


@pytest.mark.parametrize(
    ("retries", "pause"),
    [
        ({}, 6),
        ({"already_due": 999.0, "later": 1010.0}, 0),
        ({"near": 1005.5}, 0),
        ({"later": 1012.0, "near": 1008.5}, 2.5),
        ({"backoff": 1100.0}, 20),
    ],
)
def test_probe_waits_for_the_earliest_retry_without_a_fixed_initial_pause(retries, pause):
    assert M._next_probe_delay(retries, now=1000.0) == pause
