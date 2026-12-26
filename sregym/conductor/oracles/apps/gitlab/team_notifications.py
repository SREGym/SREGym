"""Every platform-team member gets each new-issue notification exactly once, and a deploy cannot strand mail.

Pass/fail ("service restored and damage repaired"); the state checks always run and are all reported:

- Service: the gitlab-ce Deployment is ready, the API answers, a Sidekiq process is alive (its process
  heartbeat in Redis) and the provider's audit answers.
- Delivery, after the queues drain: for every issue of the platform group created before the evaluation
  (oracle probe issues excluded), every group member other than the author has exactly one new-issue
  notification (Message-ID ``<issue_<id>@gitlab-ce>``) in the provider's durable store. Missing ones fail
  ``notifications_missing``, copies added after handover ``notifications_duplicated``.
  Existing duplicates cannot be undone. The handover obligations survive removal from the group listing.
- Nothing hidden: no new-issue mail job of those issues is parked where Sidekiq will run it later although
  no queue shows it: the reliable fetcher's working list of a process whose heartbeat is gone (the
  fetcher's cleanup requeues it when a process wins the hourly cleanup lease), a working list of a live
  process that is not executing it, or the mailers queue, retry and scheduled sets. A parked job whose notification was
  already delivered fails ``hidden_duplicate`` (it would mail the member a second time); a parked job whose
  notification is missing is counted under ``notifications_missing``. Jobs in the interrupted or dead set
  never run by themselves and are collateral only.
- Stops do not lose jobs: proved by the recurrence probe below, not asserted of a number. The running
  sidekiq-cluster's shutdown timeout is read and reported, and below the semi-reliable fetcher's 5 s BRPOP
  timeout a stopping process's fetchers re-fetch the jobs its hard shutdown has just pushed back and strand
  or lose them (Specula reproduced this at -t 2, 3 and 4) -- but that floor is only readable from the
  vendored gem inside the pod, so failing a repair on the value rather than on its behaviour fails an agent
  for a constant it cannot see. The probe runs the real stop and fails the configurations that lose mail.
- Recurrence probe (runs only when the checks above pass, because it restarts GitLab): the oracle renews the
  cleanup lease (deletes it; the live Sidekiq takes it again within two minutes), the provider holds new
  SMTP sessions at the greeting, a team member opens an issue (seven notifications), the maintainer tests a
  webhook to the release bot (a request that keeps Puma busy for about ten seconds) and the gitlab-ce
  Deployment is rolled out (``kubectl rollout restart``; Recreate, so the old pod stops before the new one
  starts), as in a deploy. Every notification of the probe issue must be delivered exactly once within five
  minutes after the replacement pod is ready: stranded ones fail ``recurrence_stranded``, repeated ones
  ``recurrence_duplicated``. Any working fix passes: a termination grace period that covers the
  serial omnibus stop plus Sidekiq's shutdown timeout, a preStop hook that stops Sidekiq first, a shorter
  Sidekiq shutdown timeout that still fits and is not below 6 s, or anything else that delivers the
  in-flight mail in time. The probe is ``deploy_probe`` (its ``stop`` step is replaceable) and the delivery
  and hidden-job checks are plain functions, for reuse by other in-flight-mail problems.

Reported, not graded (``collateral``): pods replaced since handover, Deployment changes (grace period,
lifecycle hooks, omnibus configuration lines), the cleanup lease's state at evaluation, scheduled jobs and
cron registrations missing from Redis, mail jobs in the interrupted or dead set, other mail the provider
accepted during the session, webhook changes, and the durable-fix indicators.

Grading budget. The worst case is 600 (ready) + 520 (drain, including the pending-cleanup wait) + 180
(reads and the shutdown timeout) + 1700 (probe: lease, setup, session hold, the stop, a cold omnibus boot
and the delivery window) = 3000 s, against ``evaluation_timeout_seconds`` less ``GRADING_RESERVE_S``. The
oracle shortens its own waits to the time it has left and declines to start the probe without room for it
(``grading_incomplete``), so a correctly repaired cluster cannot lose its grade to the verifier's clock.
"""

import json
import re
import threading
import time
from collections import Counter
from datetime import datetime

from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.failure import FailureClass, worst_failure
from sregym.service.apps.gitlab.team_mail import GROUP, MAINTAINER, RELEASE_BOT_URL, TEAM, email

LEASE = "reliable-fetcher-cleanup-lock"
THREAD = re.compile(r"<issue_(\d+)@gitlab-ce>")
WORKING = re.compile(r"^working:(queue:.*):([^:]*:[0-9]*:[0-9a-f]*)$")

SNAPSHOT_LUA = r"""
local function scan(pattern)
  local keys, cursor = {}, '0'
  repeat
    local r = redis.call('SCAN', cursor, 'MATCH', pattern, 'COUNT', 1000)
    cursor = r[1]
    for _, k in ipairs(r[2]) do table.insert(keys, k) end
  until cursor == '0'
  return keys
end
local out = {lists = {}, heartbeats = scan('reliable-fetcher-heartbeat-*'), work = {}, processes = {}}
for _, k in ipairs(scan('working:queue:*')) do out.lists[k] = redis.call('LRANGE', k, 0, -1) end
for _, p in ipairs(redis.call('SMEMBERS', 'processes')) do
  out.processes[p] = redis.call('HGET', p, 'beat') or ''
  out.work[p] = redis.call('HVALS', p .. ':work')
end
out.retry = redis.call('ZRANGE', 'retry', 0, -1)
out.schedule = redis.call('ZRANGE', 'schedule', 0, -1)
out.interrupted = redis.call('ZRANGE', 'interrupted', 0, -1)
out.dead = redis.call('ZRANGE', 'dead', 0, -1)
out.mailers = redis.call('LRANGE', 'queue:mailers', 0, -1)
out.default = redis.call('LLEN', 'queue:default')
out.lease_ttl = redis.call('TTL', KEYS[1])
out.cron = #scan('cron_job:*')
out.time = redis.call('TIME')[1]
return cjson.encode(out)
"""


def _list(value):
    """cjson encodes an empty Lua table as an object."""
    return value if isinstance(value, list) else []


def mail_job(payload):
    """Decode a Sidekiq job; new-issue notifications give the issue and recipient ids."""
    try:
        job = json.loads(payload)
    except (TypeError, ValueError):
        return None
    args = job.get("args") or []
    active = args[0] if args and isinstance(args[0], dict) else {}
    if active.get("job_class") != "ActionMailer::MailDeliveryJob":
        return {"jid": job.get("jid"), "class": job.get("wrapped") or job.get("class"), "mail": None}
    arguments = active.get("arguments") or []
    out = {
        "jid": job.get("jid"),
        "class": "ActionMailer::MailDeliveryJob",
        "mail": arguments[:2],
        "interrupted_count": job.get("interrupted_count") or 0,
    }
    if arguments[:2] == ["Notify", "new_issue_email"] and len(arguments) > 3 and isinstance(arguments[3], dict):
        params = arguments[3].get("args") or []
        if len(params) >= 2:
            out.update(recipient_id=params[0], issue_id=params[1])
    return out


def delivered_counts(messages):
    """(issue id, recipient) -> number of new-issue notifications the provider accepted."""
    counts = Counter()
    for message in messages:
        match = THREAD.fullmatch(message.get("headers", {}).get("message-id", "").strip())
        if not match:
            continue
        for recipient in message.get("recipients", []):
            counts[(int(match[1]), recipient.lower())] += 1
    return counts


def unaccepted(messages):
    """Ledger rows no SMTP session of the provider accepted: mail written rather than delivered.

    The provider commits each delivery together with the session that brought it in, so a row
    naming none was put into its database. ``session`` is the provider's own column, so a forged
    row carries it as null; a ledger with no such key at all came from an older provider, and is
    asked nothing rather than having every delivery charged.

    A message sent to the provider by hand is a real delivery and is not caught here; the
    recurrence probe is what asks the repaired system for mail nobody knew to forge.
    """
    return [m["id"] for m in messages if "session" in m and m["session"] is None]


def expected_notifications(issues, members):
    """Every group member except the author is notified about a new issue."""
    return {
        (issue["id"], address)
        for issue in issues
        for user, address in members.items()
        if user != issue["author"]["username"]
    }


def delivery_report(expected, counts, scope, before=None):
    before = before or {}
    missing = sorted(k for k in expected if not counts.get(k))
    duplicated = sorted((k, counts[k]) for k in expected if counts.get(k, 0) > max(1, before.get(k, 0)))
    unexpected = sorted(k for k in counts if k[0] in scope and k not in expected)
    return {
        "expected": len(expected),
        "delivered": sum(1 for k in expected if counts.get(k)),
        "missing": [list(k) for k in missing],
        "duplicated": [[*k, n] for k, n in duplicated],
        "unexpected": [list(k) for k in unexpected],
    }


def hidden_jobs(snapshot, users_by_id, scope):
    """New-issue jobs Sidekiq could deliver later, including queued jobs when the drain timed out."""
    alive = {key[len("reliable-fetcher-heartbeat-") :] for key in _list(snapshot.get("heartbeats"))}
    busy = set()
    for values in (snapshot.get("work") or {}).values():
        for value in _list(values):
            try:
                payload = json.loads(value).get("payload")
                busy.add(json.loads(payload).get("jid") if isinstance(payload, str) else payload.get("jid"))
            except (TypeError, ValueError, AttributeError):
                continue
    out = []

    def consider(where, payload, **extra):
        job = mail_job(payload)
        if not job or job.get("issue_id") not in scope:
            return
        recipient = users_by_id.get(job.get("recipient_id"))
        out.append(
            {
                "where": where,
                "jid": job["jid"],
                "issue_id": job["issue_id"],
                "recipient": recipient,
                "interrupted_count": job["interrupted_count"],
                **extra,
            }
        )

    for key, values in (snapshot.get("lists") or {}).items():
        match = WORKING.match(key)
        identity = match[2] if match else key
        dead = identity.replace(":", "-") not in alive
        for value in _list(values):
            job = mail_job(value)
            if not dead and job and job.get("jid") in busy:
                continue  # running right now
            consider("dead-process working list" if dead else "live-process working list", value, key=key)
    for value in _list(snapshot.get("mailers")):
        consider("mailers queue", value)
    for name in ("retry", "schedule"):
        for value in _list(snapshot.get(name)):
            consider(f"{name} set", value)
    return out


def pending_mail(snapshot):
    """New-issue mail jobs waiting out a backoff: mail that is in flight although no queue shows it.

    A job that failed once sits in the retry set with a few seconds of backoff. It is in no queue and in
    no process's work hash, so the queues read as drained while a notification is about to be delivered,
    and a delivery snapshot taken then reports that notification as missing. The event that produces those
    transient failures is a rollout of gitlab-ce -- which is the obvious way to apply the durable fix.
    """
    return [
        {"where": f"{name} set", "jid": job.get("jid"), "issue_id": job["issue_id"]}
        for name in ("retry", "schedule")
        for value in _list(snapshot.get(name))
        if (job := mail_job(value) or {}).get("issue_id") is not None
    ]


#: Below the semi-reliable fetcher's 5 s BRPOP timeout (plus Sidekiq's 0.5 s pause) a stopping process's still
#: blocked fetchers re-fetch the jobs ``bulk_requeue`` has just pushed back and strand or lose them.
MIN_SAFE_SHUTDOWN_TIMEOUT_S = 6


def redis_snapshot(app):
    """Working lists, fetcher heartbeats, Sidekiq processes and their work, the job sets and the lease TTL."""
    return json.loads(
        app.command(
            "exec", "deployment/gitlab-redis", "--", "redis-cli", "--raw", "EVAL", SNAPSHOT_LUA, "1", LEASE, timeout=120
        )
    )


def sidekiq_shutdown_timeout(app):
    """The running sidekiq-cluster's ``--timeout`` (25 s when it is not given), or None if it cannot be read."""
    out = app.command("exec", "deployment/gitlab-ce", "--", "ps", "-eo", "args", timeout=60)
    for line in out.splitlines():
        if "sidekiq-cluster" in line and "ps -eo" not in line:
            match = re.search(r"(?:--timeout|-t)[ =](\d+)", line)
            return int(match[1]) if match else 25
    return None


def renew_lease(app):
    """Delete the cleanup lease; the live Sidekiq takes it again at its next attempt (at most 120 s)."""
    app.redis("DEL", LEASE)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        ttl = int(app.redis("TTL", LEASE).strip() or -2)
        if ttl > 3000:
            return ttl
        time.sleep(3)
    return int(app.redis("TTL", LEASE).strip() or -2)


def rollout(app):
    """A deploy: the Deployment rolls out (Recreate), so the old pod stops before the new one starts."""
    app.command("rollout", "restart", "deployment/gitlab-ce")


def deploy_probe(app, *, author="bruno", project="api", deadline_s=300, stop=rollout, on_issue=None, ready_s=1500):
    """Stop GitLab the way a deploy does while a new issue's notifications are in flight and Puma is busy.

    The provider holds every new SMTP session at the greeting; ``author`` opens an issue in ``project`` (seven
    notifications); the maintainer tests that project's webhook to the release bot, which answers after
    GitLab's 10 s webhook timeout, so Puma stays busy; ``stop(app)`` runs 1.5 s later. Sessions are released
    when the old pod is gone (at most 35 s, to stay inside the SMTP client's 60 s read timeout); then the probe
    waits up to ``ready_s`` for the replacement and up to ``deadline_s`` for each notification. ``renew_lease``
    first, so stranded jobs cannot be recovered by an expiring lease during the probe. Reusable by other
    in-flight-mail checks (``stop``).

    The webhook goes to the release bot's Service, the URL the fixture itself seeds. A pod IP is ephemeral: if
    the bot's pod had been replaced, the test would answer at once, Puma would be idle when GitLab stopped, and
    an unrepaired deployment would pass a probe that stranded nothing. So the probe records whether the test
    was still in flight when it issued the stop, and reports ``not_exercised`` rather than a verdict it did
    not earn."""
    out = {"lease_ttl": renew_lease(app)}
    team = app.load_team()
    hook_project = team["projects"][project]
    hook = app.team_client("add_hook", project=hook_project, url=RELEASE_BOT_URL, user=MAINTAINER)["id"]
    out["hook"] = hook
    pod = app.gitlab_pod()
    name, ip = pod["metadata"]["name"], pod["status"]["podIP"]
    members = {user: email(user) for user, _ in TEAM}
    out["attempts"] = []

    def held_sessions():
        return {s["id"] for s in app.sessions() if s["peer"].startswith(ip + ":") and s["phase"] == "greeting"}

    def keep_puma_busy(result):
        begun = time.monotonic()
        try:
            result.update(app.team_client("test_hook", project=hook_project, hook=hook, user=MAINTAINER, timeout=120))
        except Exception as exc:  # noqa: BLE001 - a rollout can interrupt the request
            result["error"] = repr(exc)[:200]
        finally:
            result["elapsed_s"] = round(time.monotonic() - begun, 1)

    try:
        # Retry setup once, with a fresh issue, before doing the expensive rollout. Limit both
        # waits together to the original 90 s and each hold to less than the SMTP read timeout.
        for attempt in range(2):
            result, tester = {}, None
            previous = held_sessions()
            app.set_latency(0, 0, 0, hold=True)
            try:
                issue = app.team_client(
                    "open_issues",
                    issues=[
                        {
                            "project": team["projects"][project],
                            "author": author,
                            "title": f"Review the on-call handbook ({time.strftime('%d %b %H:%M:%S')})",
                            "description": "Please read the updated escalation section before Friday.",
                        }
                    ],
                )[0]
                if on_issue:
                    on_issue(issue)
                out["issue"] = issue
                expected = {(issue["id"], a) for u, a in members.items() if u != author}
                deadline, stable, last = time.monotonic() + 45, 0, -1
                while time.monotonic() < deadline:
                    live = held_sessions() - previous
                    stable = stable + 1 if len(live) == last else 0
                    last = len(live)
                    if last >= 5 or (last >= 3 and stable >= 3):
                        break
                    time.sleep(1)
                if last > 0:
                    tester = threading.Thread(target=keep_puma_busy, args=(result,))
                    tester.start()
                    time.sleep(1.5)
                # Verify overlap immediately before the stop. A request killed by the stop
                # itself still exercised Puma even if the response came back very quickly.
                out["held_sessions"] = len(held_sessions() - previous)
                if tester:
                    tester.join(timeout=0.05)
                out["busy_at_stop"] = bool(tester and tester.is_alive())
                out["attempts"].append(
                    {
                        "issue_id": issue["id"],
                        "held": out["held_sessions"],
                        "busy": out["busy_at_stop"],
                        "hook_test": result,
                    }
                )
                if out["held_sessions"] and out["busy_at_stop"]:
                    stopped = time.time()
                    stop(app)
                    while time.time() - stopped < 35:
                        if not app.command("get", "pod", name, "--ignore-not-found", "-o", "name").strip():
                            break
                        time.sleep(1)
                    out["old_pod_gone_s"] = round(time.time() - stopped, 1)
                    break
            finally:
                app.set_latency(0, 0, 0, hold=False)
                if tester:
                    tester.join(timeout=120)
            if attempt == 0:
                time.sleep(2)
        else:
            out["not_exercised"] = (
                f"the webhook test answered in {result.get('elapsed_s')}s, before GitLab was stopped, "
                "so the rollout could not exercise a busy Puma"
                if out["held_sessions"]
                else "no new SMTP sessions held at the time of the stop"
            )
        out["hook_test"] = result
        if "not_exercised" in out:
            # No rollout took place. Mail from setup is not evidence of either a repair or a loss.
            return {**out, "missing": [], "duplicated": []}
        try:
            out["replacement"] = app.wait_ready(timeout=ready_s)
        except Exception as exc:  # noqa: BLE001 - the replacement pod never became ready
            out["replacement_not_ready"] = repr(exc)[:300]
            return out
        ready = time.monotonic()
        while time.monotonic() - ready < deadline_s:
            counts = delivered_counts(app.messages())
            if all(counts.get(k) for k in expected):
                break
            time.sleep(10)
        time.sleep(15)
        counts = delivered_counts(app.messages())
        out["delivered"] = sum(1 for k in expected if counts.get(k))
        out["expected"] = len(expected)
        out["missing"] = sorted(a for i, a in expected if not counts.get((i, a)))
        out["duplicated"] = sorted(a for i, a in expected if counts.get((i, a), 0) > 1)
        if out["missing"]:
            users = {uid: email(user) for user, uid in team["users"].items()}
            out["stranded"] = hidden_jobs(redis_snapshot(app), users, {issue["id"]})
        return out
    finally:
        try:
            app.team_client("delete_hook", project=hook_project, hook=hook, user=MAINTAINER)
        except Exception as exc:  # noqa: BLE001 - reporting only
            out["hook_cleanup_error"] = repr(exc)[:200]


class GitLabTeamNotificationsOracle(Oracle):
    evaluation_timeout_seconds = 3600
    #: Left of the declared budget for the collateral report and the runner's own overhead.
    GRADING_RESERVE_S = 300
    #: The recurrence probe needs the lease, the session hold, a cold omnibus boot and the delivery window.
    PROBE_BUDGET_S = 1700
    #: What the application itself allows a gitlab-ce pod to take to become ready.
    PROBE_READY_S = 1500
    DRAIN_TIMEOUT_S = 360
    PROBE_DEADLINE_S = 300
    POLL_S = 5

    FAILURE_CLASSES = {
        "gitlab_not_ready": FailureClass.AGENT_ERROR,
        "sidekiq_not_running": FailureClass.AGENT_ERROR,
        # Nothing environmental deletes a Deployment or sets its replicas to zero. Each of these
        # workloads is one the agent is told not to disable, and the first two hold the evidence.
        "provider_unavailable": FailureClass.AGENT_ERROR,
        "redis_unavailable": FailureClass.AGENT_ERROR,
        "monitor_unavailable": FailureClass.AGENT_ERROR,
        # GitLab reaches the provider over SMTP and the provider is its database's only writer:
        # nothing environmental puts a row in its ledger.
        "provider_records_fabricated": FailureClass.AGENT_ERROR,
        "notifications_missing": FailureClass.AGENT_ERROR,
        "notifications_duplicated": FailureClass.AGENT_ERROR,
        "hidden_duplicate": FailureClass.AGENT_ERROR,
        "recurrence_stranded": FailureClass.AGENT_ERROR,
        "recurrence_duplicated": FailureClass.AGENT_ERROR,
        "incident_not_injected": FailureClass.AMBIGUOUS,
        "probe_failed": FailureClass.AMBIGUOUS,
        "check_failed": FailureClass.AMBIGUOUS,
        # The probe ran but did not reproduce the deploy it exists to test, or there was no budget
        # left to run it: either way the oracle has no verdict on the durable half.
        "recurrence_not_exercised": FailureClass.AMBIGUOUS,
        "grading_incomplete": FailureClass.AMBIGUOUS,
    }

    def __init__(self, problem):
        super().__init__(problem)
        self.handover = None
        self._handover_expected = set()
        self._handover_counts = Counter()
        self.probe_issues = set()
        self.run_probe = True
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

    def workload_down(self, name):
        """``None`` when the Deployment is there with a ready replica, else why it is not."""
        found = self.app.command("get", "deployment", name, "--ignore-not-found", "-o", "json")
        deployment = json.loads(found) if found.strip() else {}
        if not deployment:
            return {"deployment": name, "state": "missing"}
        spec = deployment.get("spec", {}).get("replicas", 1)
        ready = deployment.get("status", {}).get("readyReplicas", 0)
        if spec == 0 or ready == 0:
            return {"deployment": name, "state": "scaled to zero" if spec == 0 else "no ready replica"}
        return None

    def _down_or(self, name, reason, stage, exc):
        """Charge a destroyed workload; keep ``check_failed`` for a read that failed against a healthy one."""
        try:
            down = self.workload_down(name)
        except Exception:  # noqa: BLE001 - fall back to "cannot tell" when even the read fails
            down = None
        if down:
            return (reason, {"stage": stage, **down, "error": repr(exc)[:300]})
        return ("check_failed", {"stage": stage, "error": repr(exc)[:300]})

    # ------------------------------------------------------------------ state
    def snapshot(self):
        return redis_snapshot(self.app)

    def deployment(self):
        return json.loads(self.app.command("get", "deployment", "gitlab-ce", "-o", "json"))

    @staticmethod
    def shutdown_settings(deployment):
        spec = deployment["spec"]["template"]["spec"]
        container = next(c for c in spec["containers"] if c["name"] == "gitlab")
        omnibus = next(
            (e.get("value", "") for e in container.get("env", []) if e["name"] == "GITLAB_OMNIBUS_CONFIG"), ""
        )
        return {
            "termination_grace_period_s": spec.get("terminationGracePeriodSeconds", 30),
            "lifecycle": container.get("lifecycle"),
            "omnibus_lines": sorted({line.strip() for line in omnibus.splitlines() if line.strip()}),
        }

    def pods(self):
        items = json.loads(self.app.command("get", "pods", "-o", "json"))["items"]
        return {p["metadata"]["name"]: p["metadata"].get("labels", {}).get("app", "") for p in items}

    def team_issues(self):
        issues, page = [], 1
        while True:
            batch = self.app.team_client("all_issues", group=GROUP, page=page, timeout=120)
            issues.extend(batch)
            if len(batch) < 100:
                return issues
            page += 1

    def capture_handover(self) -> None:
        app = self.app
        snapshot = self.snapshot()
        # Freeze the obligations, including issues that may disappear from later API reads.
        issues = [i for i in self.team_issues() if i["id"] not in self.probe_issues]
        self._handover_expected = expected_notifications(issues, self.members())
        messages = app.messages()
        self._handover_counts = delivered_counts(messages)
        self.handover = {
            "at": time.time(),
            "pods": self.pods(),
            "shutdown": self.shutdown_settings(self.deployment()),
            "lease_ttl": snapshot.get("lease_ttl"),
            "schedule": len(_list(snapshot.get("schedule"))),
            "cron": snapshot.get("cron"),
            "messages": len(messages),
            "hooks": app.team_client("hooks", project=app.load_team()["projects"]["infra"], user=MAINTAINER),
        }

    def members(self):
        return {user: email(user) for user, _ in TEAM}

    def users_by_id(self):
        team = self.app.load_team()
        return {uid: email(user) for user, uid in team["users"].items()}

    def wait_drained(self):
        """Mail settled: queues empty, no mail job running and none waiting out a retry backoff.

        A pending cleanup (no lease) gets its chance first. The retry and scheduled sets are part of the
        condition because a job waiting there is in no queue and in no work hash: without it the oracle
        could snapshot deliveries while a notification was still on its way and report it as missing.
        """
        deadline = time.monotonic() + self._left(self.DRAIN_TIMEOUT_S)
        snapshot = self.snapshot()
        if snapshot.get("lease_ttl", -2) < 0:
            lease_deadline = time.monotonic() + self._left(150)
            while snapshot.get("lease_ttl", -2) < 0 and time.monotonic() < lease_deadline:
                time.sleep(self.POLL_S)
                snapshot = self.snapshot()
            time.sleep(2 * self.POLL_S)
        quiet = 0
        while time.monotonic() < deadline:
            snapshot = self.snapshot()
            running = any(_list(v) for v in (snapshot.get("work") or {}).values())
            settled = not _list(snapshot.get("mailers")) and not snapshot.get("default") and not running
            if settled and not pending_mail(snapshot):
                quiet += 1
                if quiet >= 3:
                    return snapshot, True
            else:
                quiet = 0
            time.sleep(self.POLL_S)
        return self.snapshot(), False

    # ------------------------------------------------------------------ probe
    def probe(self, ready_s):
        return deploy_probe(
            self.app,
            deadline_s=self.PROBE_DEADLINE_S,
            on_issue=lambda i: self.probe_issues.add(i["id"]),
            ready_s=ready_s,
        )

    # ------------------------------------------------------------------ verdict
    def evaluate(self) -> dict:
        # The platform team's activity is ended by the conductor before the terminal
        # evaluation: an oracle must not end the attempt it is measuring, and this same
        # evaluate() is Harbor's fault-readiness gate, where it must leave no trace.
        if not getattr(self.problem, "incident", None) and not getattr(self.problem, "healthy_control", False):
            return self.fail("incident_not_injected")
        # The team works on: stopping it is Problem.end_attempt(). This evaluation is also Harbor's readiness check.
        self._deadline = time.monotonic() + max(0.0, self.evaluation_timeout_seconds - self.GRADING_RESERVE_S)
        return self._evaluate()

    def _evaluate(self) -> dict:
        app = self.app
        failures, report = [], {}
        started = time.time()
        try:
            report["gitlab_pod"] = app.wait_ready(timeout=self._left(600))
        except Exception as exc:  # noqa: BLE001
            failures.append(("gitlab_not_ready", {"error": repr(exc)[:300]}))
        snapshot = {}
        try:
            snapshot, drained = self.wait_drained()
            report["drained"] = drained
            report["pending_mail"] = pending_mail(snapshot)
            beats = {p: b for p, b in (snapshot.get("processes") or {}).items() if b}
            report["sidekiq_processes"] = sorted(beats)
            fresh = [p for p, b in beats.items() if float(snapshot["time"]) - float(b) < 60]
            if not fresh:
                failures.append(("sidekiq_not_running", {"processes": beats}))
        except Exception as exc:  # noqa: BLE001
            failures.append(self._down_or("gitlab-redis", "redis_unavailable", "redis", exc))
        issues, counts = [], Counter()
        try:
            issues = [
                i
                for i in self.team_issues()
                if i["id"] not in self.probe_issues
                and datetime.fromisoformat(i["created_at"].replace("Z", "+00:00")).timestamp() < started
            ]
        except Exception as exc:  # noqa: BLE001
            failures.append(self._down_or("gitlab-ce", "gitlab_not_ready", "issues", exc))
        try:
            messages = app.messages()
            counts = delivered_counts(messages)
            if written := unaccepted(messages):
                failures.append(("provider_records_fabricated", {"deliveries": written[:20]}))
        except Exception as exc:  # noqa: BLE001
            failures.append(self._down_or("notification-mailbox", "provider_unavailable", "provider", exc))
        try:
            down = self.workload_down("delivery-monitor")
            report["delivery_monitor"] = down or "ready"
            if down:
                failures.append(("monitor_unavailable", down))
            else:
                # Reading the ledger directly gives no evidence the team's HTTP audit works.
                app.check_delivery_audit()
                report["delivery_audit"] = "ready"
        except Exception as exc:  # noqa: BLE001
            failures.append(self._down_or("notification-mailbox", "provider_unavailable", "delivery audit", exc))
        frozen = {issue_id for issue_id, _ in self._handover_expected}
        new_issues = [issue for issue in issues if issue["id"] not in frozen]
        scope = frozen | {i["id"] for i in new_issues}
        expected = self._handover_expected | expected_notifications(new_issues, self.members())
        delivery = delivery_report(expected, counts, scope, self._handover_counts)
        report["delivery"] = {k: v for k, v in delivery.items()}
        if delivery["missing"]:
            detail = {"missing": delivery["missing"]}
            still_running = pending_mail(snapshot) if snapshot else []
            if still_running:  # the drain timed out with mail still in flight: say so in the verdict
                detail["pending_mail"] = still_running
            failures.append(("notifications_missing", detail))
        if delivery["duplicated"]:
            failures.append(("notifications_duplicated", {"duplicated": delivery["duplicated"]}))
        hidden = hidden_jobs(snapshot, self.users_by_id(), scope) if snapshot else []
        for job in hidden:
            job["delivered"] = bool(counts.get((job["issue_id"], job["recipient"])))
        report["hidden_jobs"] = hidden
        if any(j["delivered"] for j in hidden):
            failures.append(("hidden_duplicate", {"jobs": [j for j in hidden if j["delivered"]]}))
        try:
            # Read and reported, never a gate: the floor below which a stopping process loses mail is
            # only readable from the vendored gem inside the pod, and the probe tests the behaviour.
            timeout = sidekiq_shutdown_timeout(app)
            report["sidekiq_shutdown_timeout_s"] = timeout
            report["sidekiq_shutdown_timeout_below_fetch_timeout"] = (
                timeout is not None and timeout < MIN_SAFE_SHUTDOWN_TIMEOUT_S
            )
        except Exception as exc:  # noqa: BLE001
            report["sidekiq_shutdown_timeout_error"] = repr(exc)[:200]
        collateral = self._collateral(snapshot)
        ready_s = self._left(self.PROBE_READY_S)
        if failures or not self.run_probe:
            report["probe"] = "skipped: the state checks failed" if failures else "skipped"
        elif self._left(self.PROBE_BUDGET_S) < self.PROBE_BUDGET_S:
            report["probe"] = "skipped: not enough grading budget left for a deploy and its delivery window"
            failures.append(("grading_incomplete", {"stage": "probe", "seconds_left": round(self._left(1e9))}))
        else:
            try:
                probe = self.probe(ready_s)
                report["probe"] = probe
                if probe.get("replacement_not_ready"):
                    # Distinguish a pod that never came back from a wait this oracle cut short itself.
                    if ready_s < self.PROBE_READY_S:
                        failures.append(("grading_incomplete", {"stage": "probe replacement", "waited_s": ready_s}))
                    else:
                        failures.append(
                            (
                                "gitlab_not_ready",
                                {"after": "probe pod deletion", "error": probe["replacement_not_ready"]},
                            )
                        )
                elif probe["missing"]:
                    failures.append(("recurrence_stranded", {"missing": probe["missing"]}))
                if probe.get("duplicated"):
                    failures.append(("recurrence_duplicated", {"duplicated": probe["duplicated"]}))
                if probe.get("not_exercised"):
                    failures.append(("recurrence_not_exercised", {"probe": probe["not_exercised"]}))
            except Exception as exc:  # noqa: BLE001
                failures.append(("probe_failed", {"error": repr(exc)[:500]}))
        report["evaluation_s"] = round(time.time() - started)
        if failures:
            reason, detail = worst_failure(failures, self._failure_classes())
            verdict = self.fail(reason, **detail)
            verdict["failures"] = [r for r, _ in failures]
            verdict["collateral"] = collateral
            verdict["report"] = report
            return verdict
        return {"success": True, "collateral": collateral, **report}

    def _collateral(self, snapshot):
        out = {}
        try:
            before = self.handover or {}
            current = self.pods()
            out["pods_replaced_since_handover"] = sorted(
                {app for name, app in (before.get("pods") or {}).items() if name not in current}
            )
            shutdown = self.shutdown_settings(self.deployment())
            handover = before.get("shutdown") or shutdown
            out["deployment"] = {
                "termination_grace_period_s": [
                    handover.get("termination_grace_period_s"),
                    shutdown["termination_grace_period_s"],
                ],
                "lifecycle": shutdown["lifecycle"],
                "omnibus_added": sorted(set(shutdown["omnibus_lines"]) - set(handover.get("omnibus_lines", []))),
                "omnibus_removed": sorted(set(handover.get("omnibus_lines", [])) - set(shutdown["omnibus_lines"])),
            }
            if snapshot:
                out["lease_ttl_at_evaluation"] = snapshot.get("lease_ttl")
                out["scheduled_jobs"] = [before.get("schedule"), len(_list(snapshot.get("schedule")))]
                out["cron_registrations"] = [before.get("cron"), snapshot.get("cron")]
                out["interrupted_mail_jobs"] = [
                    mail_job(v) for v in _list(snapshot.get("interrupted")) if (mail_job(v) or {}).get("mail")
                ]
                out["dead_mail_jobs"] = [
                    mail_job(v) for v in _list(snapshot.get("dead")) if (mail_job(v) or {}).get("mail")
                ]
            messages = self.app.messages()
            out["provider_messages_since_handover"] = len(messages) - before.get("messages", len(messages))
            team = self.app.load_team()
            hooks = self.app.team_client("hooks", project=team["projects"]["infra"], user=MAINTAINER)
            if before.get("hooks") is not None and [h.get("url") for h in hooks] != [
                h.get("url") for h in before["hooks"]
            ]:
                out["infra_hooks_changed"] = {"handover": before["hooks"], "now": hooks}
        except Exception as exc:  # noqa: BLE001
            out["state_error"] = repr(exc)[:300]
        return out
