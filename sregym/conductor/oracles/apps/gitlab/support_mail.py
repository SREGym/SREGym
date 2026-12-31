"""Every support notification of the incident window is delivered, and exactly once more than it was not.

Notification identity: GitLab gives each new issue and each comment its own Message-ID
(``<issue_<id>@host>``, ``<note_<id>@host>``) and sends one message per recipient, so a
notification is (Message-ID, recipient). The graded set is every issue and comment the conductor's
team created before handover, addressed to every team member except its author (all members watch
the group); its delivery counts at handover come from the provider's own records.

Pass/fail ("service restored and damage repaired"); every check runs and is reported even after an
early failure:

- GitLab answers its API and a Sidekiq process has a recent heartbeat.
- Graded notifications: each one is delivered at least once; one that had arrived by handover gets
  no further copy, and one that had not arrived arrives exactly once. Copies that arrived before
  handover cannot be undone and are not held against the repair. A GitLab notification of a graded
  issue or comment delivered after handover to somebody who should not get it fails.
- No mail job of a graded notification is still queued, scheduled, retrying or held in a fetcher
  working list (it would be delivered again or late); jobs left in the Dead set are reported only.
- Recurrence probe, as left by the agent and again after a routine restart of the gitlab-ce pod:
  team members open new escalations while Redis answers as slowly as in the incident (every reply
  about 2 s late for 8 s: a Chaos Mesh NetworkChaos delay on the pods behind the gitlab-redis
  Service). Each probe must observe both an SMTP acceptance and a deferred job leaving
  the retry set during a slowdown. The observations may come from different episodes.
  Every probe notification must be delivered exactly once.

Reported, not graded (``collateral``): pods replaced since handover, GitLab/Redis configuration
changes, incident mail jobs still in the Dead set (with whether their mail was delivered),
notifications of issues and comments created after handover, and messages accepted since handover.

Grading budget. The longest path is the *repaired* one, because it pays for two full omnibus
reconfigure boots: ``_wait_service`` while the agent's own ``GITLAB_OMNIBUS_CONFIG`` change rolls,
and the cold pod replacement of ``_restart_gitlab``. Worst case against the declared caps is
900 (service) + 420 (drain) + 1450 (as-left probe: 600 settle + 4 x 160 episodes + 210 settle)
+ 1820 (restart: 20 + 900 rollout + 900 service) + 1450 (restart probe) + 120 (final grade and
collateral) = 6160 s, far above any budget worth declaring. So the oracle carries its own deadline
(``evaluation_timeout_seconds`` less ``GRADING_RESERVE_S``) and shortens each wait to the time it
has left, rather than being killed mid-grade: a typical repaired run is about 2200 s, and a run
whose boots are slow enough to crowd out the restart probe is reported ``grading_incomplete``
(ambiguous) instead of silently losing the attempt.
"""

import json
import re
import time
from collections import Counter, defaultdict

from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.failure import FailureClass, worst_failure
from sregym.service.apps.gitlab.supportdesk import DIGEST, DOMAIN, PROVIDER, TEAM, email

MESSAGE_ID = re.compile(r"^<(issue|note)_(\d+)@")
MAILER_METHODS = {"new_issue_email": "issue", "note_issue_email": "note"}
LATENCY_MS = 2000
WINDOW_S = 8
#: Redis faults stay clear of a fresh Sidekiq process (a Redis error during the scheduler's start-up wait,
#: 10-15 s after boot, ends its scheduler threads).
MIN_SIDEKIQ_UPTIME_S = 60
#: Messages an episode must hold in the provider's scanner for its stall to overlap the mail jobs.
HOLD_PER_EPISODE = 3
#: Worst case for one probe episode: 25 s waiting for held messages, 10 s for the fan-out, 30 s to
#: inject the latency, 9 s of stall, 60 s for recovery, 6 s before the next one and up to
#: 20 s to align the next issue with a deferred notification's retry.
EPISODE_S = 160
#: Worst case for the service wait: the agent's own GITLAB_OMNIBUS_CONFIG change is mid-reconfigure
#: when it submits, and an omnibus boot is minutes.
SERVICE_WAIT_S = 900


# ---------------------------------------------------------------------- notification identity
def notification_key(message_id):
    match = MESSAGE_ID.match(message_id or "")
    return (match.group(1), int(match.group(2))) if match else None


def expected_notifications(events, team=TEAM):
    """(kind, id) -> {"recipients": set of addresses, "author": username, ...} for GitLab events."""
    out = {}
    for event in events:
        recipients = {email(member) for member in team if member != event["author"]}
        out[(event["kind"], int(event["id"]))] = {**event, "recipients": recipients}
    return out


def delivery_counts(deliveries, expected):
    """Counter of (kind, id, recipient) for messages of the expected events; plus stray recipients."""
    counts, stray = Counter(), []
    for delivery in deliveries:
        key = notification_key(delivery.get("message_id") or delivery.get("headers", {}).get("message-id"))
        if key is None or key not in expected:
            continue
        for recipient in delivery.get("recipients", []):
            if recipient in expected[key]["recipients"]:
                counts[(*key, recipient)] += 1
            else:
                stray.append({"delivery": delivery.get("id"), "event": list(key), "recipient": recipient})
    return counts, stray


def grade(expected, baseline, counts):
    """Missing, repeated (copies after handover beyond what was owed) and the full per-notification table."""
    missing, repeated = [], []
    for key, event in expected.items():
        for recipient in sorted(event["recipients"]):
            item = (*key, recipient)
            before, now = baseline.get(item, 0), counts.get(item, 0)
            allowed = max(1, before)
            if now == 0:
                missing.append(list(item))
            elif now > allowed:
                repeated.append({"notification": list(item), "at_handover": before, "now": now})
    return missing, repeated


# ---------------------------------------------------------------------- Sidekiq mail jobs
def parse_mail_job(payload):
    """(kind, target id, recipient user id, method) of a MailDeliveryJob payload, else None."""
    try:
        job = json.loads(payload) if isinstance(payload, str) else payload
        wrapped = job.get("args", [{}])[0]
        arguments = wrapped.get("arguments", [])
        method = arguments[1]
        recipient_id, target_id = arguments[3]["args"][0], arguments[3]["args"][1]
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return None
    if method not in MAILER_METHODS:
        return None
    return {
        "kind": MAILER_METHODS[method],
        "id": int(target_id),
        "recipient_id": int(recipient_id),
        "method": method,
        "jid": job.get("jid"),
        "retry_count": job.get("retry_count"),
        "error_class": job.get("error_class"),
        "error_message": job.get("error_message"),
    }


def mail_jobs(app):
    """Every notification mail job Redis holds: queued, scheduled, retrying, dead or in a working list."""
    out = []

    def add(where, payload, score=None):
        job = parse_mail_job(payload)
        if job:
            out.append({**job, "where": where, "score": score})

    for line in app.redis("LRANGE", "queue:mailers", "0", "-1").splitlines():
        add("queue", line)
    for name in ("retry", "schedule", "dead"):
        rows = app.redis("ZRANGE", name, "0", "-1", "WITHSCORES").splitlines()
        for payload, score in zip(rows[0::2], rows[1::2], strict=False):
            add(name, payload, float(score))
    for key in app.redis("--scan", "--pattern", "working:queue:*").split():
        for line in app.redis("LRANGE", key, "0", "-1").splitlines():
            add(f"working:{key}", line)
    return out


def busy_classes(app):
    """Classes of the jobs Sidekiq processes are running right now."""
    classes = []
    for identity in app.redis("SMEMBERS", "processes").split():
        rows = app.redis("HGETALL", f"{identity}:work").splitlines()
        for value in rows[1::2]:
            try:
                work = json.loads(value)
                payload = work.get("payload")
                payload = json.loads(payload) if isinstance(payload, str) else payload
                classes.append(payload.get("wrapped") or payload.get("class"))
            except (ValueError, AttributeError):
                classes.append("?")
    return classes


def sidekiq_processes(app):
    """Registrations can outlive a worker. Only a recent beat proves one is running."""
    live = []
    for process in app.redis("SMEMBERS", "processes").split():
        try:
            beat = float(app.redis("HGET", process, "beat").strip())
        except ValueError:
            continue
        if -5 <= time.time() - beat < 60:
            live.append(process)
    return live


# ---------------------------------------------------------------------- the stall episode
def wait_held(app, count, timeout):
    deadline = time.time() + timeout
    held = []
    while time.time() < deadline:
        held = app.provider_ctl("held")
        if len(held) >= count:
            return held
        time.sleep(0.25)
    return held


def wait_fanout_queued(app, timeout=10):
    """Until no notification fan-out worker is still running (its mail jobs are enqueued).

    Sidekiq publishes its busy jobs with each heartbeat, so the view can be a few seconds old; the fan-out
    itself enqueues its mail within milliseconds, long before three of its messages are being scanned.
    """
    time.sleep(0.5)
    deadline = time.time() + timeout
    while time.time() < deadline:
        classes = busy_classes(app)
        if not any(c in ("NewIssueWorker", "NewNoteWorker") for c in classes):
            return classes
        time.sleep(0.3)
    return busy_classes(app)


def wait_sidekiq_settled(app, timeout=600):
    """Until the Sidekiq process has run for MIN_SIDEKIQ_UPTIME_S (its pollers are past their start-up)."""
    deadline = time.time() + timeout
    uptime = app.sidekiq_uptime()
    while uptime < MIN_SIDEKIQ_UPTIME_S and time.time() < deadline:
        time.sleep(5)
        uptime = app.sidekiq_uptime()
    return uptime


def _probe_retries(app, issue_ids):
    """Job IDs and due times for this probe's deferred notifications in Redis."""
    # redis-cli --raw prints a single newline for an empty sorted set. A retry
    # queue can drain between the two reads. Still reject an unpaired job below.
    rows = app.redis("ZRANGE", "retry", "0", "-1", "WITHSCORES").rstrip("\r\n").splitlines()
    retries = {}
    for payload, score in zip(rows[0::2], rows[1::2], strict=True):
        job = parse_mail_job(payload)
        if job and job["kind"] == "issue" and job["id"] in issue_ids and job["jid"]:
            retries[job["jid"]] = float(score)
    return retries


def _next_probe_delay(retries: dict[str, float], now: float) -> float:
    """Align the next episode with an actual pending retry, after the previous delay recovered."""
    if not retries:
        return 6.0  # Normal spacing when there is nothing to align with.
    # Opening the issue, holding its messages and installing the delay took
    # about five seconds on CloudLab. Leave a second for the first observation.
    # An overdue job that is still in Redis can be picked up at any moment.
    return max(0.0, min(20.0, min(retries.values()) - now - 6.0))


def _probe_overlap(app, issue_ids, held, retries, started, ends, released):
    """Witness a deferred job leave Redis and a held SMTP attempt complete during the delay.

    A successful call to the provider's release endpoint updates its clock even when no mail is
    held. Match its actual accepted transactions by attempt ID. The scheduler takes a due job
    out of the retry set before re-enqueuing it, including when the re-enqueue then fails.
    """
    popped = []
    if retries:
        # Observe from inside the Redis pod before the delay can end. A score alone proves
        # only that a job was due, and a later drain can mask a scheduler that ran too late.
        time.sleep(max(0, ends - 1.5 - time.time()))
        remaining = _probe_retries(app, issue_ids)
        observed = time.time()
        if observed < ends:
            popped = sorted(jid for jid, due in retries.items() if due <= observed and jid not in remaining)
    released_at = released["released"]
    accepted = []
    if started <= released_at < ends and held:
        # The provider can still be scanning when it acknowledges release. Read its ledger
        # after the window closes and use acceptance timestamps to establish overlap.
        time.sleep(max(0, ends - time.time()))
        accepted = [
            row["attempt"]
            for row in app.deliveries(started)
            if row.get("attempt") in held and released_at <= row["accepted_at"] < ends
        ]
    return {"accepted_while_slow": accepted, "retried_while_slow": popped}


def stall(app, seconds=WINDOW_S, latency_ms=LATENCY_MS, release=True, *, probe_issues=None):
    """Slow every Redis reply down for ``seconds``; release the provider's held messages once it is in place."""
    uptime = app.sidekiq_uptime()
    if uptime < MIN_SIDEKIQ_UPTIME_S:
        raise RuntimeError(f"Sidekiq started {uptime:.0f} s ago; not slowing Redis this early")
    name = f"redis-latency-{int(time.time() * 1000) % 100_000_000}"
    started = app.redis_latency(latency_ms, seconds, name)
    evidence = {}
    try:
        if probe_issues:
            # Read after injection. This excludes jobs already picked up and scanner holds
            # that expired while Chaos Mesh was installing the delay.
            held = {
                row["id"]
                for row in app.provider_ctl("held")
                if notification_key(row["message_id"]) == ("issue", probe_issues[-1])
            }
            retries = _probe_retries(app, probe_issues)
        released = app.provider_ctl("release") if release else None
        if probe_issues:
            evidence = _probe_overlap(app, probe_issues, held, retries, started, started + seconds, released)
        time.sleep(max(0.0, started + seconds + 1.0 - time.time()))
    finally:
        app.end_redis_latency(name)
    return {
        "started": round(started, 3),
        "seconds": seconds,
        "latency_ms": latency_ms,
        "released": released,
        **evidence,
    }


# ---------------------------------------------------------------------- oracle
class GitLabSupportMailOracle(Oracle):
    evaluation_timeout_seconds = 3600
    #: Left of the declared budget for the final grade, the collateral report and the runner's own
    #: overhead, so the oracle returns a verdict instead of being killed while it holds one.
    GRADING_RESERVE_S = 300
    DRAIN_S = 420
    PROBE_SETTLE_S = 90
    # The first episode defers mail. A retry may still be queued when the next
    # slowdown ends, especially during a cold boot. Use the same number of
    # opportunities before and after restart and grade every delivery.
    PROBE_EPISODES = 4
    # Preserve 570 seconds of boot headroom plus the episodes and final drain.
    RESTART_PROBE_S = 570 + PROBE_EPISODES * EPISODE_S + PROBE_SETTLE_S + 120

    FAILURE_CLASSES = {
        "gitlab_unavailable": FailureClass.AGENT_ERROR,
        "sidekiq_not_running": FailureClass.AGENT_ERROR,
        # Deleting or zeroing the mail provider erases the evidence of the agent's own repair, and
        # deleting the digest erases the team's view of it. Only an actor does either.
        "provider_unavailable": FailureClass.AGENT_ERROR,
        "digest_unavailable": FailureClass.AGENT_ERROR,
        # Nothing environmental writes a delivery into the provider's own database: GitLab reaches
        # it over SMTP and the provider is the only writer. Rows nothing sent are an actor's.
        "provider_records_fabricated": FailureClass.AGENT_ERROR,
        "notification_missing": FailureClass.AGENT_ERROR,
        "notification_repeated": FailureClass.AGENT_ERROR,
        "notification_wrong_recipient": FailureClass.AGENT_ERROR,
        "notification_job_pending": FailureClass.AGENT_ERROR,
        "recurrence_repeated": FailureClass.AGENT_ERROR,
        "recurrence_lost": FailureClass.AGENT_ERROR,
        "recurrence_after_restart_repeated": FailureClass.AGENT_ERROR,
        "recurrence_after_restart_lost": FailureClass.AGENT_ERROR,
        "restart_failed": FailureClass.AGENT_ERROR,
        "incident_not_injected": FailureClass.AMBIGUOUS,
        # The probe could not be read, or could not be set up so that the stall overlapped the mail
        # jobs, or ran out of grading budget: in each case the oracle genuinely cannot tell.
        "probe_failed": FailureClass.AMBIGUOUS,
        "recurrence_not_exercised": FailureClass.AMBIGUOUS,
        "grading_incomplete": FailureClass.AMBIGUOUS,
    }

    def __init__(self, problem):
        super().__init__(problem)
        self.handover_state = None
        self.probe_rounds = 0
        self._deadline = None

    @property
    def app(self):
        return self.problem.app

    # ------------------------------------------------------------------ grading budget
    def _left(self, cap):
        """``cap`` seconds, or the time left of the grading budget when that is shorter."""
        if self._deadline is None:
            return cap
        return max(0.0, min(cap, self._deadline - time.monotonic()))

    # ------------------------------------------------------------------ handover
    def capture_handover(self) -> None:
        app = self.app
        state = {"pods": self._pods(), "omnibus": self._omnibus_lines(), "redis_args": self._redis_args()}
        # Ordinary support traffic continues during propagation. Freeze those events and the
        # provider counts at handover so the verifier and reference repair use the same window.
        incident = self.problem.incident
        if incident:
            events = [*incident["events"], *self.problem.session_events]
        deliveries = app.deliveries()
        if incident:
            expected = expected_notifications(events)
            counts, _ = delivery_counts(deliveries, expected)
            incident["events"] = list({(e["kind"], e["id"]): e for e in events}.values())
            incident["baseline"] = [[list(k), v] for k, v in counts.items()]
        state.update(deliveries=max((d["id"] for d in deliveries), default=0), at=time.time())
        self.handover_state = state

    def _pods(self):
        pods = json.loads(self.app.command("get", "pods", "-o", "json"))["items"]
        return {p["metadata"]["name"]: p["metadata"].get("labels", {}).get("app", "") for p in pods}

    def _deployment(self, name):
        return json.loads(self.app.command("get", "deployment", name, "--ignore-not-found", "-o", "json") or "{}")

    def _omnibus_lines(self):
        deployment = self._deployment("gitlab-ce")
        for container in deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []):
            for env in container.get("env", []):
                if env.get("name") == "GITLAB_OMNIBUS_CONFIG":
                    return sorted(line.strip() for line in env.get("value", "").splitlines() if line.strip())
        return []

    def _redis_args(self):
        deployment = self._deployment("gitlab-redis")
        containers = deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
        return containers[0].get("args", []) if containers else []

    # ------------------------------------------------------------------ service
    def _workload_down(self, name):
        """``None`` when the Deployment is there with a ready replica, else why it is not."""
        deployment = self._deployment(name)
        if not deployment:
            return {"deployment": name, "state": "missing"}
        spec = deployment.get("spec", {}).get("replicas", 1)
        ready = deployment.get("status", {}).get("readyReplicas", 0)
        if spec == 0 or ready == 0:
            return {"deployment": name, "state": "scaled to zero" if spec == 0 else "no ready replica"}
        return None

    def _read_failure(self, stage, exc):
        """A read of the provider's records that failed: say whether its workload is still there.

        Every delivery fact this oracle grades is read with ``kubectl exec`` against the provider
        Deployment, so an agent that deletes or zeroes it fails the read. That is the agent's doing
        and is charged; ``probe_failed`` stays for a read that failed against a healthy Deployment.
        """
        try:
            down = self._workload_down(PROVIDER)
        except Exception:  # noqa: BLE001 - fall back to "cannot tell" when even the read fails
            down = None
        if down:
            return ("provider_unavailable", {"stage": stage, **down, "error": repr(exc)[:300]})
        return ("probe_failed", {"stage": stage, "error": repr(exc)[:300]})

    @staticmethod
    def _unrecorded(deliveries):
        """Ledger rows the provider never accepted over SMTP: mail written rather than delivered.

        The provider writes each ledger row in the same transaction as the attempt that earned it,
        so accepted mail always names its attempt. A row that names none did not arrive over SMTP:
        it was put into the provider's database. What this oracle grades is the team's mail
        reaching its recipients, and a row saying it did is not that.

        It does not catch a message sent to the provider by hand, which is a real delivery and is
        recorded as one. The recurrence probes are what answer that: they ask the repaired system
        for mail nobody knew to forge.

        ``attempt`` comes from the provider's own column, so the stored message cannot supply it
        and a forged row always carries it as null. A ledger with no such key at all is one an
        older provider wrote, and is asked nothing: a deployment that predates this check must not
        charge every delivery it reads.
        """
        return [d["id"] for d in deliveries if "attempt" in d and d["attempt"] is None]

    def _wait_service(self, timeout=SERVICE_WAIT_S):
        deadline = time.time() + timeout
        api = sidekiq = False
        while time.time() < deadline:
            try:
                self.app.client("ping", timeout=60)
                api = True
            except Exception:  # noqa: BLE001
                api = False
            try:
                sidekiq = bool(sidekiq_processes(self.app))
            except Exception:  # noqa: BLE001
                sidekiq = False
            if api and sidekiq:
                break
            time.sleep(10)
        return api, sidekiq

    def _drain(self, keys, timeout):
        """Wait until no mail job of these notifications is queued, scheduled, retrying or in a working list."""
        deadline = time.time() + timeout
        pending = []
        while True:
            jobs = mail_jobs(self.app)
            pending = [j for j in jobs if j["where"] != "dead" and (j["kind"], j["id"]) in keys]
            if not pending or time.time() >= deadline:
                return pending, jobs
            time.sleep(10)

    # ------------------------------------------------------------------ probe
    def _probe(self, episodes, label):
        """Team members open escalations while Redis is slow; every probe notification must arrive once."""
        self.probe_rounds += 1
        app = self.app
        wait_sidekiq_settled(app, timeout=self._left(600))
        rng_members = [m for m in TEAM]
        events, records = [], []
        start = time.time()
        for index in range(episodes):
            if events:
                # Inspect the queue as soon as stall() has confirmed recovery.
                # A fixed sleep before this read can miss the entire retry.
                retries = _probe_retries(app, [e["id"] for e in events])
                time.sleep(self._left(_next_probe_delay(retries, time.time())))
            author = rng_members[(self.probe_rounds * 3 + index) % len(rng_members)]
            others = [m for m in TEAM if m != author]
            deferred = [email(m) for m in others[:2]] if index < episodes - 1 else []
            held_for = [email(m) for m in others[2:]]
            app.provider_ctl(
                "policy",
                json.dumps(
                    {
                        "hold": {"count": 3, "min_attempt": 1, "max_s": 20.0, "recipients": held_for},
                        "defer": {"count": len(deferred), "recipients": deferred, "max_attempt": 1},
                    }
                ),
            )
            issue = app.team_call(
                "open_issue",
                author,
                project=app.project_ids["escalations"],
                title=f"Follow-up check {self.probe_rounds}.{index + 1}: customer callback queue",
                description="Confirm the callback queue is drained for the affected accounts.",
            )
            events.append({"kind": "issue", "id": issue["id"], "author": author})
            held = wait_held(app, 3, timeout=25)
            busy = wait_fanout_queued(app)
            # Slowing Redis only tests something when the stall overlaps the mail jobs, which is what
            # holding three of the messages in the provider's scanner arranges. The injector refuses to
            # slow Redis with nothing held (``_slow``); so does the probe, so that an episode that set
            # nothing up is recorded as not slowed instead of reporting an untested pass.
            if len(held) >= HOLD_PER_EPISODE:
                episode = {"slowed": True, **stall(app, probe_issues=[e["id"] for e in events])}
            else:
                episode = {"slowed": False, "released": app.provider_ctl("release")}
            records.append({"issue": issue["id"], "held": len(held), "busy": busy, **episode})
        time.sleep(self._left(6))
        app.provider_ctl(
            "policy",
            json.dumps(
                {
                    "hold": {"count": 0, "min_attempt": 1, "max_s": 15.0, "recipients": []},
                    "defer": {"count": 0, "recipients": [], "max_attempt": 1},
                }
            ),
        )
        expected = expected_notifications(events)
        deadline = time.time() + self._left(self.PROBE_SETTLE_S + 120)
        counts = Counter()
        while time.time() < deadline:
            counts, _ = delivery_counts(app.deliveries(start - 5), expected)
            pending, _ = self._drain(set(expected), 0)
            complete = all(counts.get((*k, r), 0) >= 1 for k, e in expected.items() for r in e["recipients"])
            if complete and not pending and time.time() - start > self.PROBE_SETTLE_S:
                break
            time.sleep(10)
        missing, repeated = grade(expected, {}, counts)
        return {
            "label": label,
            "episodes": records,
            "events": events,
            "missing": missing,
            "repeated": repeated,
            # The two mechanisms may be observed in separate episodes of this probe.
            "exercised": any(r.get("accepted_while_slow") for r in records)
            and any(r.get("retried_while_slow") for r in records),
        }

    def _restart_gitlab(self):
        """Replace the gitlab-ce pod, so the next boot reconfigures omnibus from the Deployment.

        A fix written into the generated ``resque.yml`` survives a Sidekiq restart but not this, which
        is the whole point of the second probe: restart Sidekiq instead and the oracle would stop
        telling a durable fix from an edit of a generated file.
        """
        app = self.app
        pods = [p for p, a in self._pods().items() if a == "gitlab-ce"]
        for pod in pods:
            app.command("delete", "pod", pod, "--wait=false")
        time.sleep(20)
        # Never 0: kubectl reads --timeout=0s as "wait forever".
        rollout = max(60, int(self._left(SERVICE_WAIT_S)))
        app.command("rollout", "status", "deployment/gitlab-ce", f"--timeout={rollout}s", timeout=rollout + 30)
        return self._wait_service(timeout=self._left(SERVICE_WAIT_S))

    # ------------------------------------------------------------------ verdict
    def evaluate(self) -> dict:
        # The support team's activity is ended by the conductor before the terminal
        # evaluation: an oracle must not end the attempt it is measuring, and this same
        # evaluate() is Harbor's fault-readiness gate, where it must leave no trace.
        incident = getattr(self.problem, "incident", None)
        if not incident or not self.handover_state:
            return self.fail("incident_not_injected")
        # The team works on: stopping it is Problem.end_attempt(). This evaluation is also Harbor's readiness check.
        self._deadline = time.monotonic() + max(0.0, self.evaluation_timeout_seconds - self.GRADING_RESERVE_S)
        return self._evaluate(incident)

    def _evaluate(self, incident) -> dict:
        app = self.app
        failures, report = [], {}
        api, sidekiq = self._wait_service(timeout=self._left(SERVICE_WAIT_S))
        report["service"] = {"api": api, "sidekiq": sidekiq}
        if not api:
            failures.append(("gitlab_unavailable", {}))
        if not sidekiq:
            failures.append(("sidekiq_not_running", {}))
        report["workloads"] = {}
        for name, reason in ((PROVIDER, "provider_unavailable"), (DIGEST, "digest_unavailable")):
            try:
                down = self._workload_down(name)
            except Exception as exc:  # noqa: BLE001
                report["workloads"][name] = {"error": repr(exc)[:200]}
                continue
            report["workloads"][name] = down or "ready"
            if down:
                failures.append((reason, down))
        expected = expected_notifications(incident["events"])
        baseline = Counter({tuple(k): v for k, v in incident["baseline"]})

        def check_incident(stage, wait):
            """Apply identical checks before and after the probes, preserving the first evidence."""
            try:
                pending, jobs = self._drain(set(expected), wait)
                deliveries = app.deliveries()
                counts, stray = delivery_counts(deliveries, expected)
                missing, repeated = grade(expected, baseline, counts)
                stray = [s for s in stray if s["delivery"] > self.handover_state["deliveries"]]
                report[stage] = {
                    "expected": sum(len(e["recipients"]) for e in expected.values()),
                    "missing": missing,
                    "repeated": repeated,
                    "wrong_recipient": stray,
                    "pending_jobs": pending,
                }
                for reason, key, evidence in (
                    ("provider_records_fabricated", "deliveries", self._unrecorded(deliveries)[:20]),
                    ("notification_missing", "missing", missing),
                    ("notification_repeated", "repeated", repeated),
                    ("notification_wrong_recipient", "deliveries", stray),
                    ("notification_job_pending", "jobs", pending),
                ):
                    if evidence and not any(r == reason for r, _ in failures):
                        failures.append((reason, {key: evidence}))
                return jobs, counts
            except Exception as exc:  # noqa: BLE001
                failures.append(self._read_failure(stage, exc))
                return [], Counter()

        jobs, counts = check_incident("notifications", self._left(self.DRAIN_S) if (api and sidekiq) else 0)
        # Collateral is what the agent left behind, so take it before this oracle's own probes
        # restart GitLab and send mail of their own; _restart_gitlab deletes every gitlab-ce pod.
        collateral = self._collateral(expected, jobs, counts)
        if api and sidekiq:
            try:
                probe = self._probe(self.PROBE_EPISODES, "as left")
                report["recurrence"] = probe
                if probe["repeated"]:
                    failures.append(("recurrence_repeated", {"repeated": probe["repeated"]}))
                if probe["missing"]:
                    failures.append(("recurrence_lost", {"missing": probe["missing"]}))
                if not probe["exercised"]:
                    failures.append(
                        ("recurrence_not_exercised", {"label": probe["label"], "episodes": probe["episodes"]})
                    )
            except Exception as exc:  # noqa: BLE001
                failures.append(self._read_failure("recurrence", exc))
            if self._left(self.RESTART_PROBE_S) < self.RESTART_PROBE_S:
                report["restart"] = "skipped: not enough grading budget left for a cold boot and the full probe"
                failures.append(("grading_incomplete", {"stage": "restart", "seconds_left": round(self._left(1e9))}))
            else:
                try:
                    api2, sidekiq2 = self._restart_gitlab()
                    report["restart"] = {"api": api2, "sidekiq": sidekiq2}
                    if api2 and sidekiq2:
                        probe = self._probe(self.PROBE_EPISODES, "after restart")
                        report["recurrence_after_restart"] = probe
                        if probe["repeated"]:
                            failures.append(("recurrence_after_restart_repeated", {"repeated": probe["repeated"]}))
                        if probe["missing"]:
                            failures.append(("recurrence_after_restart_lost", {"missing": probe["missing"]}))
                        if not probe["exercised"]:
                            failures.append(
                                ("recurrence_not_exercised", {"label": probe["label"], "episodes": probe["episodes"]})
                            )
                    else:
                        failures.append(("restart_failed", report["restart"]))
                except Exception as exc:  # noqa: BLE001
                    failures.append(self._read_failure("restart", exc))
        # Both probes give late deliveries and previously parked jobs time to surface.
        check_incident("notifications_final", 0)
        # Collateral is measured above, before the first probe. Recomputing it
        # here would overwrite that reading with one taken after _restart_gitlab
        # deleted every gitlab-ce pod and the probes sent their own mail, which
        # is the defect the early call exists to avoid.
        if failures:
            reason, detail = worst_failure(failures, self._failure_classes())
            verdict = self.fail(reason, **detail)
            verdict["failures"] = [r for r, _ in failures]
            verdict["collateral"] = collateral
            verdict["report"] = report
            return verdict
        return {"success": True, "collateral": collateral, **report}

    def _collateral(self, expected, jobs, counts):
        out = {}
        app = self.app
        try:
            now = self._pods()
            out["pods_replaced_since_handover"] = sorted(
                {a for p, a in self.handover_state["pods"].items() if p not in now}
            )
            lines = self._omnibus_lines()
            before = self.handover_state["omnibus"]
            out["omnibus_added"] = sorted(set(lines) - set(before))
            out["omnibus_removed"] = sorted(set(before) - set(lines))
            args = self._redis_args()
            if args != self.handover_state["redis_args"]:
                out["redis_args"] = {"handover": self.handover_state["redis_args"], "now": args}
            users = {v: k for k, v in app.user_ids.items()}
            dead = defaultdict(list)
            for job in jobs:
                if job["where"] != "dead" or (job["kind"], job["id"]) not in expected:
                    continue
                recipient = email(users.get(job["recipient_id"], "?"))
                delivered = counts.get((job["kind"], job["id"], recipient), 0) > 0
                dead["delivered" if delivered else "undelivered"].append([job["kind"], job["id"], recipient])
            out["incident_jobs_in_dead_set"] = dict(dead)
            session = [e for e in getattr(self.problem, "session_events", []) if (e["kind"], e["id"]) not in expected]
            if session:
                s_expected = expected_notifications(session)
                s_counts, _ = delivery_counts(app.deliveries(self.handover_state["at"] - 5), s_expected)
                s_missing, s_repeated = grade(s_expected, {}, s_counts)
                out["session_notifications"] = {"events": len(session), "missing": s_missing, "repeated": s_repeated}
            out["messages_since_handover"] = len([d for d in app.deliveries(self.handover_state["at"])])
            out["provider"] = PROVIDER
            out["domain"] = DOMAIN
        except Exception as exc:  # noqa: BLE001
            out["state_error"] = repr(exc)
        return out
