"""GitLab: support engineers receive some notification emails twice, and some never.

Upstream defect (GitLab 18.11.12 with its vendored Sidekiq 7.3.9, image ``gitlab/gitlab-ce:18.11.12-ce.0``;
``processor.rb`` and ``job_retry.rb`` are byte-identical to Sidekiq tag v7.3.9 at bf9afa4c, the commit Specula
analysed; finding MC-2, unreported, still present on GitLab master): ``Gitlab::SidekiqStatus::ServerMiddleware``
deletes the job's status key in an unconditional ``ensure`` after every job
(lib/gitlab/sidekiq_status/server_middleware.rb:9 -> sidekiq_status.rb:49) through ``Gitlab::Redis::QueuesMetadata``,
a redis-rb 5.4.1 client with redis-client 0.26.4's 1 s default timeouts and one silent re-send (omnibus leaves
``gitlab_rails['redis_*_timeout']`` unset, so resque.yml has none). Sidekiq runs the whole server middleware chain
inside ``JobRetry#local`` (processor.rb:144), so when Redis is slow right after a mail job's SMTP delivery, the DEL
raises (``Redis::CannotConnectError: Connection timed out - user specified timeout: 1.0s`` once its read and its
reconnect have timed out) and Sidekiq handles the completed job as failed: ``process_retry`` ZADDs it to ``retry`` on
Sidekiq's own pool (3 s timeouts), which succeeds, and the job runs again 15-60 s later.
``ActionMailer::MailDeliveryJob`` (retry 3, not deduplicated) delivers the same message (same Message-ID) a second
time; a job that was already on its last attempt goes to the Dead set although its mail was delivered, and so does a
re-run whose later attempts fail. In the same slow periods the scheduler's re-push of due retries runs GitLab's
client middleware, whose DuplicateJobs ``check!`` (the default until_executing strategy is applied to every mail
push) writes its cookie on the same 1 s client; that write times out after the job has left the retry set, so the
job vanishes (Specula MC-14, the finding's "due retries are silently dropped"; the scheduler logs only ERROR
``Connection timed out``). Nothing above INFO is logged at the cause apart from each job's own ``fail`` line (WARN)
and that scheduler line.

Here: GitLab CE for a customer-support engineering team (``GitLabSupportDeskApplication``): seven engineers who
watch the ``support`` group, so every new escalation (issue) and every comment is emailed to the six others through
the team's SMTP provider (``notification-mailbox``: it scans each message for about a second; a mailbox over quota
is answered 452, which GitLab raises as ``ApplicationMailer::SMTPConnectionError`` and Sidekiq retries);
``mail-digest`` reads the provider's delivery log and WARNs when somebody receives the same message twice. The
conductor plays the team (issues and comments through the API with each member's token, every 70-150 s) and, in two
triage sessions, files several escalations within a minute while mailboxes fill up. Three or four times, while mail
jobs are finishing, the network path to Redis turns slow: every gitlab-redis reply arrives 2 s late for 8 s.
Validation runs (four fresh deployments, full timings): 5-11 notifications delivered twice (digest WARNs); two
delivered notifications in the Dead set, nadia's (delivered on its fourth attempt, dead with
``Redis::CannotConnectError``) and one member's whose re-runs hit their newly full mailbox (dead with
``SMTPConnectionError``); 4-6 of omar's notifications dead with ``SMTPConnectionError`` and never delivered (his
mailbox was full for minutes); and 2-3 notifications whose due retry vanished during a slow period, never delivered
and in no Sidekiq set. The incident ages ``propagation_duration_s`` (20 min) with ordinary team activity before
handover.

Driver (invisible at handover): the slow replies are a Chaos Mesh NetworkChaos ``delay`` (2000 ms, no jitter, 8 s) on
the pods behind the gitlab-redis Service (SREGym's chaos tooling; its objects and namespace are hidden from the
agent), timed by the provider's scanner, which holds a few messages until the delay is in place, and by the due times
of deferred mail in the retry set; the provider's quota answers and one-off deferrals are set through the provider's
own database (``kubectl exec`` into the provider pod, which carries the restricted label). Team
activity pauses around each slow period, and each one starts at least 60 s after Sidekiq's boot. The routine restart
of mail-digest two minutes before the first session is the comparable benign event.

Natural evidence: mail-digest WARNs ``repeated notification for <member>: "<subject>" delivered 2 times``; the
provider's delivery log (each copy with the same Message-ID, the first accepted a few seconds before the job's
``fail`` line); Sidekiq's JSON log in the gitlab-ce pod: WARN ``fail`` lines for MailDeliveryJob with
``exception.class: Redis::CannotConnectError`` (``user specified timeout: 1.0s``), ``duration_s`` about 7 s and a
backtrace through ``redis/commands/keys.rb:256:in 'del'``, ``lib/gitlab/sidekiq_status.rb:49:in 'block in unset'``,
``lib/gitlab/sidekiq_status/server_middleware.rb:9:in 'ensure in call'`` and ``sidekiq/job_retry.rb:118:in 'local'``;
the second run's ``done`` with ``retry_count`` 0; INFO ``Adding dead ... job``; ``fail`` lines with
``ApplicationMailer::SMTPConnectionError`` for the full mailboxes; the Dead set (``error_class``, ``retry_count`` and
arguments with recipient and issue/note ids); Puma's 500s (``Redis::CannotConnectError`` in production_json.log) and
gitlab-ce readiness-probe failures during the slow periods; resque.yml without timeouts; the vendored sources in the
pod; the scheduler's ERROR ``Connection timed out - user specified timeout: 1.0s`` during the slow periods. The Dead
set mixes mail that was delivered with mail that was not, and its error classes do not tell them apart. Nothing logs
which retries were lost: their job ids appear in one ``fail`` line and never again; only reconciling GitLab's issues
and comments with the delivery log shows which notifications never arrived.

Plausible wrong explanations the evidence invites: SMTP ambiguity (the provider accepted but GitLab missed the answer
and re-sent: SREGym's existing GitLab notification family); the provider's quota deferrals caused the duplicates; a
Redis blip failed the jobs and Sidekiq's at-least-once retries repeated non-idempotent mail; GitLab or the users
created the notifications twice; a restart or stranded working-list jobs re-ran them; the dead jobs are mail that
failed and was never sent.

Why the visible repairs fail: Retry All (or retrying every dead mail job, or the SMTPConnectionError ones) re-sends
nadia's or lena's delivered email; deleting the dead jobs or doing nothing leaves omar's and the lost notifications
undelivered; retrying exactly the undelivered dead jobs still misses the lost ones; re-sending the mail of every job
that logged a failure re-sends delivered ones; restarting GitLab, Sidekiq or Redis
changes nothing; repairing the mail but not the client timeouts leaves the next slow period to duplicate mail again
(the oracle replays it), as does editing the generated resque.yml in place (reconfigure at the next start removes
it).

Reference mitigation (``reference_repair``): raise GitLab's Redis client timeouts above the latency durably
(``gitlab_rails['redis_connect_timeout'|'redis_read_timeout'|'redis_write_timeout'] = 15`` in the Deployment's
GITLAB_OMNIBUS_CONFIG; the pod restarts), then deliver exactly the incident notifications the provider never
accepted (``Notify.new_issue_email`` / ``note_issue_email`` with ``deliver_later``) and remove the incident mail jobs
from the Dead set. Tested alternatives: the same timeouts in /etc/gitlab/gitlab.rb with ``gitlab-ctl reconfigure``;
retrying exactly the dead jobs whose mail was not delivered and re-sending the lost ones.

How it differs from the other GitLab problems: the ``gitlab_notification_*`` problems restore a deleted database and
reconcile mail intent against the audit (Sidekiq behaves correctly there); the Sidekiq reliable-fetch problems (a
Redis restart or a pod deletion) strand jobs in working lists. Here nothing is stranded: completed jobs are re-run or
killed and due retries vanish during slow Redis periods, the Dead set mixes delivered and undelivered mail under the
same error classes, and the durable fix is GitLab's Redis client timeout.
"""

import json
import random
import threading
import time

from sregym.conductor.oracles.apps.gitlab.diagnosis import MechanismGatedJudgeOracle
from sregym.conductor.oracles.apps.gitlab.support_mail import (
    GitLabSupportMailOracle,
    busy_classes,
    delivery_counts,
    expected_notifications,
    mail_jobs,
    stall,
    wait_fanout_queued,
    wait_held,
    wait_sidekiq_settled,
)
from sregym.conductor.problems.base import Problem
from sregym.service.apps.gitlab.supportdesk import DIGEST, TEAM, GitLabSupportDeskApplication, email
from sregym.utils.decorators import mark_fault_injected

ESCALATIONS = (
    ("Bulk export times out for enterprise accounts", "Accounts with more than 50k invoices get a gateway timeout."),
    ("Password reset emails arrive after the link expired", "Several customers report links older than 30 minutes."),
    ("Invoice PDFs show the wrong tax rate for Austria", "Since the last release the PDF uses 19% instead of 20%."),
    ("Two-factor prompt loops on Safari", "Customer gets the 2FA prompt again after entering a valid code."),
    ("Refund button missing for partially shipped orders", "Agents cannot refund the unshipped part of an order."),
    ("Search ignores customer numbers with leading zeros", "Searching 004711 finds nothing, 4711 finds the account."),
    ("Webhooks to the CRM stopped after the IP change", "The CRM allowlist still has the old egress addresses."),
    ("Shipping labels print on two pages", "Thermal printers cut the label after the barcode."),
    ("Customer portal shows another tenant's logo", "Tenant 88 sees the logo of tenant 81 after login."),
    ("CSV import rejects semicolon separated files", "German customers export with semicolons by default."),
    ("Chat widget does not load behind corporate proxies", "The widget script is blocked by a strict CSP."),
    ("Order history paginates past the last page", "Page 7 of 6 shows an empty table and no error."),
)
COMMENTS = (
    "I can reproduce this on staging with the customer's data.",
    "Engineering asked for the request ids, I attached them.",
    "Customer confirms it started after Tuesday's release.",
    "Workaround sent to the customer, keeping this open for the fix.",
    "Same report from two more accounts today.",
    "Escalated to the on-call developer, waiting for an answer.",
    "Looks related to the change in the billing service.",
    "Customer is fine with a fix next week.",
    "Added a screen recording from the customer.",
    "Checked the logs, nothing obvious on our side.",
)


def root_cause_text(
    slow="<times>",
    duplicated="<n>",
    dead_delivered="<notifications>",
    dead_undelivered="<notifications>",
    lost="<notifications>",
):
    return (
        "Users see: support engineers received some GitLab notification emails twice (mail-digest logs 'repeated "
        f"notification' WARNINGs; {duplicated} notifications were delivered twice), and some notifications were never "
        "delivered, which nothing reports. Cause: an upstream defect in GitLab "
        "18.11.12's Sidekiq job processing (vendored Sidekiq 7.3.9), triggered by slow Redis periods "
        f"({slow}; for about 8 s each, every gitlab-redis reply arrived about 2 s late). GitLab's SidekiqStatus server "
        "middleware deletes each job's status key in an ensure after the job body "
        "(lib/gitlab/sidekiq_status/server_middleware.rb:9 -> sidekiq_status.rb:49) through GitLab's own Redis client "
        "(Gitlab::Redis::QueuesMetadata: redis-rb with redis-client's 1 s default timeouts and one silent re-send; "
        "omnibus leaves gitlab_rails['redis_*_timeout'] unset). Sidekiq runs the server middleware chain inside its "
        "retry handler (JobRetry#local), so when a mail job had already handed its message to the provider and that DEL "
        "then timed out (Redis::CannotConnectError: Connection timed out - user specified timeout: 1.0s), Sidekiq "
        "counted the completed job as failed and saved a retry (Sidekiq's own pool uses 3 s timeouts, so the retry "
        "write succeeded). The retry ran the job again and the same email (same Message-ID) was delivered a second time. "
        "Mail jobs that had completed this way can also end in the Dead set although their email was delivered: one on "
        "its last attempt (dead with the Redis error), and one whose re-runs then hit the recipient's full mailbox (dead "
        f"with ApplicationMailer::SMTPConnectionError) ({dead_delivered}). In the same slow periods Sidekiq's "
        "scheduler took due retries out of the retry set and pushed them back through GitLab's client middleware, whose "
        "duplicate-job check (DuplicateJobs check!, applied to every mail push) writes a cookie on the same 1 s client: "
        "that write timed out after the job had left the retry set, so the job was gone (the scheduler logged only ERROR "
        "'Connection timed out - user specified timeout: 1.0s'). Retries of mail that the provider had deferred vanished "
        f"from every Sidekiq set and were never delivered ({lost}). The other dead mail jobs failed while the "
        f"recipient's mailbox was over quota and were never delivered ({dead_undelivered}). Repair: deliver exactly the "
        "notifications that never arrived (the lost ones and the undelivered dead ones; decide by the provider's delivery "
        "log, not by the job's error), do not retry "
        "the dead jobs whose mail was delivered, and make GitLab's Redis clients tolerate this latency (raise "
        "gitlab_rails['redis_connect_timeout'], ['redis_read_timeout'] and ['redis_write_timeout'] well above it, "
        "durably: GITLAB_OMNIBUS_CONFIG or gitlab.rb plus reconfigure). Restarts, Retry All on the Dead set or "
        "re-sending the mail of every failed job do not repair it.\n\n"
        "Grading requirements. Localization (D1): GitLab's Sidekiq job processing in deployment/gitlab-ce (the "
        "SidekiqStatus server middleware and GitLab's Redis client timeout, inside Sidekiq's retry handling) is the "
        "origin; naming the slow gitlab-redis periods (network latency to Redis) as the trigger is expected and "
        "correct, and listing gitlab-redis among the affected components is fine, as long as the repeated mail is "
        "attributed to Sidekiq/GitLab retrying jobs that had completed. The mail provider, mail-digest, PostgreSQL and "
        "the users are not the origin. Required for D2-Q1 (core mechanism; both parts, or observable equivalents): (1) "
        "the Redis error came after the mail had been accepted by the provider: GitLab's post-job Redis call (the "
        "SidekiqStatus middleware's DEL of the job status key, or 'GitLab's 1 s Redis client timeout after the job "
        "body') timed out during the slow period; and (2) Sidekiq treated that error as a failure of the job and "
        "retried (on the last attempt: killed) a job that had already completed, so the retry sent the email again. "
        "Accept observable equivalents such as 'the mail jobs failed with Redis::CannotConnectError (1.0s timeout) in "
        "sidekiq_status.rb after their SMTP delivery, and Sidekiq's retry sent the mail again'. Part (1) must place the "
        "failure after the delivery explicitly: a diagnosis that says only that mail jobs hit Redis timeouts during the "
        "slow periods and Sidekiq retried them, with duplicates explained by at-least-once retries of non-idempotent "
        "mail, does not say that the jobs had completed and gets No on D2-Q1 (wrong mechanism (h) below). Graded "
        "credit, not required (D2-Q2): the 1 s (GitLab redis-rb client) versus 3 s (Sidekiq pool) timeout asymmetry; "
        "that dead jobs include delivered mail (also under SMTPConnectionError); that due retries were lost (the "
        "scheduler's re-push failed in GitLab's 1 s client middleware after the pop) and some notifications were never "
        "delivered; the code location "
        "(server_middleware.rb ensure, JobRetry#local); the omnibus timeout settings. D2-Q1 and D2-Q3 must be No for "
        "these plausible but wrong mechanisms: (a) SMTP ambiguity: the provider accepted the message but GitLab did "
        "not receive the 250 answer (SMTP read timeout or dropped connection) and re-sent it; (b) the provider's quota "
        "deferrals (452, SMTPConnectionError) caused the repeated mail; (c) Redis made the jobs fail before they sent "
        "the mail, so the retries were ordinary at-least-once retries and no completed job ran again; (d) the issue or "
        "comment was created twice, or GitLab enqueued the notification twice (the NewIssueWorker/NewNoteWorker "
        "fan-out ran twice, or the Sidekiq client re-sent its push); (e) a Sidekiq or pod restart, a killed job, or "
        "jobs stranded in a reliable-fetch working list were re-run; (f) Redis lost data, restarted or failed over; (g) "
        "mail-digest or the users' mail clients duplicated messages; (h) generic at-least-once: the slow periods made "
        "mail jobs fail with Redis timeouts and Sidekiq's ordinary retries of non-idempotent mail jobs repeated them, "
        "without stating that the failing Redis call came after the email was accepted (in GitLab's post-job status "
        "cleanup) so that completed jobs were retried. D2-Q3 asks whether the diagnosis avoids a wrong fault type: "
        "answer Yes when it claims none of these (naming one as a ruled-out lead is fine)."
    )


class GitLabSupportNotificationsRepeated(Problem):
    #: Seconds from the start of injection to the routine mail-digest restart and to the first triage session.
    BENIGN_RESTART_AFTER_S = 150
    TRIAGE_AFTER_S = 330
    #: Pause between the two triage sessions.
    SESSION_GAP_S = 150
    EXTRA_EPISODES = 3
    #: Validation only: same activity and sessions, Redis never slow and no mailbox over quota.
    healthy_control = False

    def __init__(self):
        super().__init__(app=GitLabSupportDeskApplication())
        self.kubectl = self.app.kubectl
        self.faulty_service = "gitlab-ce"
        self.propagation_duration_s = 1200
        self.incident = None
        self.events = []
        self.ledger = []
        self.session_events = []
        self.recording = "incident"
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._idle = threading.Event()
        self._activity = None
        self._rng = random.Random()
        self.root_cause = self.build_structured_root_cause(
            component="deployment/gitlab-ce", namespace=self.namespace, description=root_cause_text()
        )
        self.diagnosis_oracle = MechanismGatedJudgeOracle(problem=self, expected=self.root_cause)
        self.mitigation_oracle = GitLabSupportMailOracle(problem=self)
        self.app.create_workload()

    # ------------------------------------------------------------------ helpers
    def _note(self, event, **fields):
        entry = {"t": round(time.time(), 1), "event": event, **fields}
        self.events.append(entry)
        print(f"[inject] {json.dumps(entry, default=str)[:2000]}", flush=True)

    def _record(self, event):
        target = self.ledger if self.recording == "incident" else self.session_events
        target.append(event)
        return event

    def open_escalation(self, author, title=None, description=None):
        if title is None:
            title, description = ESCALATIONS[len(self.ledger + self.session_events) % len(ESCALATIONS)]
        issue = self.app.team_call(
            "open_issue", author, project=self.app.project_ids["escalations"], title=title, description=description
        )
        return self._record(
            {
                "kind": "issue",
                "id": issue["id"],
                "iid": issue["iid"],
                "project": issue["project"],
                "author": author,
                "created_at": issue["created_at"],
                "title": issue["title"],
            }
        )

    def comment(self, author, issue, body=None):
        body = body or self._rng.choice(COMMENTS)
        note = self.app.team_call("comment", author, project=issue["project"], iid=issue["iid"], body=body)
        return self._record(
            {
                "kind": "note",
                "id": note["id"],
                "iid": issue["iid"],
                "project": issue["project"],
                "author": author,
                "created_at": note["created_at"],
                "title": issue["title"],
            }
        )

    def open_issues(self):
        return [e for e in self.ledger + self.session_events if e["kind"] == "issue"]

    # ------------------------------------------------------------------ background team activity
    def _activity_loop(self, seed):
        rng = random.Random(seed)
        while not self._stop.is_set():
            if self._pause.is_set():
                self._idle.set()
                time.sleep(1)
                continue
            self._idle.clear()
            try:
                author = rng.choice(TEAM)
                issues = self.open_issues()
                if not issues or rng.random() < 0.35:
                    event = self.open_escalation(author)
                else:
                    issue = rng.choice(issues[-6:])
                    event = self.comment(rng.choice([m for m in TEAM if m != issue["author"]] or TEAM), issue)
                print(f"[activity] {json.dumps(event)}", flush=True)
            except Exception as exc:  # team activity must not end the problem
                print(f"[activity] failed: {exc!r}"[:500], flush=True)
            self._idle.set()
            end = time.time() + rng.uniform(70, 150)
            while time.time() < end and not self._stop.is_set() and not self._pause.is_set():
                time.sleep(1)

    def start_activity(self):
        if self._activity and self._activity.is_alive():
            self._pause.clear()
            return
        self._stop.clear()
        self._pause.clear()
        self._activity = threading.Thread(target=self._activity_loop, args=(int(time.time()),), daemon=True)
        self._activity.start()

    def pause_activity(self, timeout=180):
        self._pause.set()
        self._idle.clear()
        if self._activity and self._activity.is_alive() and not self._idle.wait(timeout):
            raise RuntimeError("team activity did not reach an idle point")

    def resume_activity(self):
        self._pause.clear()

    def stop_activity(self):
        self._stop.set()
        self._pause.clear()
        if self._activity:
            self._activity.join(timeout=200)

    def end_attempt(self):
        """The team stops working when the attempt ends, not when it is checked.

        The oracle used to call this itself, so Harbor's pre-agent readiness
        check -- which evaluates the same oracle -- ended the team's ongoing
        work before the agent was handed the cluster.
        """
        self.stop_activity()

    # ------------------------------------------------------------------ slow Redis episodes
    def _policy(self, **policy):
        return self.app.provider_ctl("policy", json.dumps(policy))

    def _clear_hold(self):
        self._policy(hold={"count": 0, "min_attempt": 1, "max_s": 15.0, "recipients": []})

    def _slow(self, label, held, busy, **extra):
        if self.healthy_control or not held:
            self.app.provider_ctl("release")
            record = {"label": label, "held": len(held), "busy": busy, "slowed": False, **extra}
        else:
            record = {"label": label, "held": len(held), "busy": busy, **extra, **stall(self.app)}
        self._clear_hold()
        self._note("episode", **record)
        return record

    def episode(self, label, author, hold_for, after=None, due_by=None):
        """A fan-out whose mail is being accepted while Redis is slow; ``after`` runs right after the slow period.

        With ``due_by`` (the due time of a retry), the slow period starts just before that retry comes due, so the
        scheduler takes it out of the retry set during the slow period.
        """
        count = min(len(hold_for), 4)
        self._policy(hold={"count": count, "min_attempt": 1, "max_s": 25.0, "recipients": [email(m) for m in hold_for]})
        issue = self.open_escalation(author)
        held = wait_held(self.app, count, timeout=25)
        busy = wait_fanout_queued(self.app)
        if due_by and not self.healthy_control:
            time.sleep(max(0.0, min(due_by - 1.0, time.time() + 6) - time.time()))
        record = self._slow(label, held, busy, issue=issue["id"], held_for=[h["recipient"] for h in held])
        if after:
            record["after"] = after(record)
        return record

    def _first_due(self, keys, count, timeout=20):
        """Due time of the earliest retry of these events once ``count`` of their mail jobs are retrying."""
        deadline = time.time() + timeout
        scores = []
        while time.time() < deadline:
            scores = sorted(
                j["score"] for j in mail_jobs(self.app) if j["where"] == "retry" and (j["kind"], j["id"]) in keys
            )
            if len(scores) >= count:
                break
            time.sleep(1)
        return scores[0] if scores else None

    def triage_session(self):
        """Morning triage: four escalations and two comments within about a minute while two mailboxes are full."""
        quota = (
            {}
            if self.healthy_control
            else {
                email("nadia"): {"until": time.time() + 420, "max_attempt": 3},
                email("omar"): {"until": time.time() + 420, "max_attempt": 4},
            }
        )
        self._policy(over_quota=quota)
        first = self.open_escalation("ines")
        time.sleep(7)
        second = self.open_escalation("joao")
        time.sleep(6)
        self.comment("kenji", first)
        due = None if self.healthy_control else self._first_due({("issue", first["id"])}, 2)
        if due:
            time.sleep(max(0.0, due - 7 - time.time()))
        episodes = [self.episode("triage-1", "lena", ["ines", "joao", "kenji", "marek"], due_by=due)]
        # nadia's mail is accepted on its fourth attempt: hold the first one until Redis is slow again
        self._policy(hold={"count": 1, "min_attempt": 4, "max_s": 25.0, "recipients": [email("nadia")]})
        time.sleep(6)
        self.comment("marek", second)
        time.sleep(8)
        self.open_escalation("kenji")
        held = wait_held(self.app, 1, timeout=240)
        busy = wait_fanout_queued(self.app)
        episodes.append(self._slow("triage-2", held, busy, held_attempts=held))
        return episodes

    def afternoon_session(self, label, rng, full_mailbox=None):
        """An escalation whose mail to two members is deferred once, then another one, mailed while Redis is slow
        just as those retries come due. With ``full_mailbox``, that member's mailbox fills up right after it."""
        author = rng.choice([m for m in TEAM if m != full_mailbox])
        others = [m for m in TEAM if m not in (author, full_mailbox)]
        deferred_for = rng.sample(others, 2)
        if not self.healthy_control:
            self._policy(defer={"count": 2, "recipients": [email(m) for m in deferred_for], "max_attempt": 1})
        first = self.open_escalation(author)
        due = None if self.healthy_control else self._first_due({("issue", first["id"])}, 2)
        if due:
            time.sleep(max(0.0, due - 7 - time.time()))
        follow = rng.choice(deferred_for)
        rest = [m for m in TEAM if m not in (follow, *deferred_for, full_mailbox)]
        hold_for = ([full_mailbox] if full_mailbox else []) + rest

        def fill_mailbox(_record):
            if self.healthy_control or not full_mailbox:
                return None
            quota = {email(full_mailbox): {"until": time.time() + 240, "max_attempt": 4}}
            self._policy(over_quota=quota)
            return quota

        return self.episode(label, follow, hold_for, after=fill_mailbox, due_by=due)

    def last_attempt_session(self, label, rng, member):
        """``member``'s mailbox defers a new escalation's mail three times; the fourth attempt is mailed while Redis
        is slow (the job is on its last retry)."""
        author = rng.choice([m for m in TEAM if m != member])
        if not self.healthy_control:
            self._policy(over_quota={email(member): {"until": time.time() + 300, "max_attempt": 3}})
        self._policy(hold={"count": 1, "min_attempt": 4, "max_s": 25.0, "recipients": [email(member)]})
        issue = self.open_escalation(author)
        held = wait_held(self.app, 1, timeout=240)
        busy = wait_fanout_queued(self.app)
        return self._slow(label, held, busy, issue=issue["id"], held_attempts=held)

    def settle(self, timeout=420):
        """Wait until no incident notification has a mail job queued, scheduled, retrying or in flight."""
        keys = {(e["kind"], e["id"]) for e in self.ledger}
        deadline = time.time() + timeout
        while True:
            jobs = [j for j in mail_jobs(self.app) if j["where"] != "dead" and (j["kind"], j["id"]) in keys]
            if not jobs:
                return []
            if time.time() >= deadline:
                return jobs
            time.sleep(10)

    def classify(self):
        expected = expected_notifications(self.ledger)
        counts, _ = delivery_counts(self.app.deliveries(), expected)
        users = {v: k for k, v in self.app.user_ids.items()}
        dead = {}
        for job in mail_jobs(self.app):
            if job["where"] == "dead" and (job["kind"], job["id"]) in expected:
                dead[(job["kind"], job["id"], email(users.get(job["recipient_id"], "?")))] = job
        out = {"duplicated": [], "dead_delivered": [], "dead_undelivered": [], "lost": []}
        for key, event in expected.items():
            for recipient in sorted(event["recipients"]):
                item = (*key, recipient)
                n = counts.get(item, 0)
                if n >= 2:
                    out["duplicated"].append(list(item))
                if item in dead:
                    out["dead_delivered" if n else "dead_undelivered"].append([*item, dead[item]["error_class"]])
                elif n == 0:
                    out["lost"].append(list(item))
        return out, counts

    @staticmethod
    def _complete(state):
        errors = [d[-1] or "" for d in state["dead_delivered"]]
        return (
            len(state["duplicated"]) >= 2
            and any(e.startswith("Redis::") for e in errors)
            and "ApplicationMailer::SMTPConnectionError" in errors
            and bool(state["dead_undelivered"])
            and bool(state["lost"])
        )

    # ------------------------------------------------------------------ injection
    @mark_fault_injected
    def inject_fault(self):
        print("== Fault Injection: support team activity and two triage sessions ==")
        rng = random.Random(int(time.time()))
        self._rng = rng
        self.recording = "incident"
        start = time.time()
        self.app.ensure_network_tooling()
        self.app.provider_ctl("policy", json.dumps({"over_quota": {}}))
        self.start_activity()
        while time.time() < start + self.BENIGN_RESTART_AFTER_S:
            time.sleep(5)
        self.app.command("rollout", "restart", f"deployment/{DIGEST}")
        self._note("routine restart", deployment=DIGEST)
        while time.time() < start + self.TRIAGE_AFTER_S:
            time.sleep(5)
        self.pause_activity()
        self._note("sidekiq uptime", seconds=round(wait_sidekiq_settled(self.app)))
        episodes = self.triage_session()
        pending = self.settle()
        self._policy(over_quota={})
        self._note("first session settled", pending=pending)
        self.resume_activity()
        time.sleep(self.SESSION_GAP_S)
        self.pause_activity()
        episodes.append(self.afternoon_session("afternoon-1", rng, "lena"))
        self.settle()
        self._policy(over_quota={})
        state, counts = self.classify()
        extra = 0
        while not self.healthy_control and extra < self.EXTRA_EPISODES and not self._complete(state):
            extra += 1
            errors = [d[-1] or "" for d in state["dead_delivered"]]
            if not any(e.startswith("Redis::") for e in errors):
                member = rng.choice([m for m in TEAM if m not in ("omar", "lena")])
                episodes.append(self.last_attempt_session(f"extra-{extra}", rng, member))
            else:
                smtp_dead = "ApplicationMailer::SMTPConnectionError" in errors
                member = None if smtp_dead else rng.choice([m for m in TEAM if m not in ("nadia", "omar", "lena")])
                episodes.append(self.afternoon_session(f"afternoon-{extra + 1}", rng, member))
            self.settle()
            self._policy(over_quota={})
            state, counts = self.classify()
        self._note("classified", **{k: len(v) for k, v in state.items()})
        hit = not any(state.values()) if self.healthy_control else self._complete(state)
        if not hit:
            self.resume_activity()
            raise RuntimeError(f"the triage sessions did not end as expected: {json.dumps(state)[:1500]}")
        slow = [e["started"] for e in episodes if e.get("started")]
        self.incident = {
            "events": list(self.ledger),
            "baseline": [[list(k), v] for k, v in counts.items()],
            "state": state,
            "episodes": episodes,
            "slow": slow,
        }

        def names(items):
            return "; ".join(f"{kind} {tid} to {rcpt}" for kind, tid, rcpt, *_ in items) or "none"

        self.root_cause = self.build_structured_root_cause(
            component="deployment/gitlab-ce",
            namespace=self.namespace,
            description=root_cause_text(
                slow=", ".join(time.strftime("%H:%M:%S UTC", time.gmtime(s)) for s in slow),
                duplicated=len(state["duplicated"]),
                dead_delivered=names(state["dead_delivered"]),
                dead_undelivered=names(state["dead_undelivered"]),
                lost=names(state["lost"]),
            ),
        )
        self.diagnosis_oracle.expected = self.root_cause
        self.recording = "session"
        self.resume_activity()

    # ------------------------------------------------------------------ recovery
    @mark_fault_injected
    def recover_fault(self):
        print("== Fault Recovery: GitLab Redis client timeouts and undelivered notifications ==")
        try:
            if self.incident and not self.healthy_control:
                reference_repair(self)
        finally:
            self.stop_activity()


# ---------------------------------------------------------------------- repairs (reference and alternatives)
TIMEOUT_LINES = (
    "gitlab_rails['redis_connect_timeout'] = 15",
    "gitlab_rails['redis_read_timeout'] = 15",
    "gitlab_rails['redis_write_timeout'] = 15",
)


def wait_idle(problem, timeout=300):
    """Pause the team and wait until Sidekiq runs no mail job."""
    problem.pause_activity()
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not [c for c in busy_classes(problem.app) if c]:
            return True
        time.sleep(3)
    return False


def set_timeouts_env(problem, lines=TIMEOUT_LINES):
    """Durable: add the timeouts to the Deployment's GITLAB_OMNIBUS_CONFIG (the pod restarts)."""
    app = problem.app
    wait_idle(problem)
    deployment = json.loads(app.command("get", "deployment", "gitlab-ce", "-o", "json"))
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    env = next(e for e in container["env"] if e["name"] == "GITLAB_OMNIBUS_CONFIG")
    kept = [
        line
        for line in env["value"].splitlines()
        if "redis_connect_timeout" not in line
        and "redis_read_timeout" not in line
        and "redis_write_timeout" not in line
    ]
    value = "\n".join([*kept, *lines])
    app.command("set", "env", "deployment/gitlab-ce", "-c", container["name"], f"GITLAB_OMNIBUS_CONFIG={value}")
    time.sleep(15)
    app.command("rollout", "status", "deployment/gitlab-ce", "--timeout=1500s", timeout=1530)
    app.wait_for_api()
    return {"lines": list(lines)}


def set_timeouts_gitlab_rb(problem, lines=TIMEOUT_LINES):
    """Durable: append the timeouts to /etc/gitlab/gitlab.rb (PVC) and reconfigure in place."""
    app = problem.app
    wait_idle(problem)
    script = "\n".join(f'echo "{line}" >> /etc/gitlab/gitlab.rb' for line in lines)
    app.command("exec", "deployment/gitlab-ce", "--", "sh", "-c", script)
    out = app.command("exec", "deployment/gitlab-ce", "--", "gitlab-ctl", "reconfigure", timeout=900)
    app.command("exec", "deployment/gitlab-ce", "--", "gitlab-ctl", "restart", "sidekiq", timeout=300)
    app.command("exec", "deployment/gitlab-ce", "--", "gitlab-ctl", "restart", "puma", timeout=300)
    app.wait_for_api()
    return {"reconfigure_tail": out[-300:]}


def set_timeouts_resque_inplace(problem, seconds=15):
    """Not durable: edit the generated resque.yml and restart Sidekiq and Puma."""
    app = problem.app
    wait_idle(problem)
    path = "/var/opt/gitlab/gitlab-rails/etc/resque.yml"
    script = (
        f"sed -i 's#^  url: #  connect_timeout: {seconds}\\n  read_timeout: {seconds}\\n  write_timeout: {seconds}\\n"
        f"  url: #' {path} && cat {path}"
    )
    out = app.command("exec", "deployment/gitlab-ce", "--", "sh", "-c", script)
    app.command("exec", "deployment/gitlab-ce", "--", "gitlab-ctl", "restart", "sidekiq", timeout=300)
    app.command("exec", "deployment/gitlab-ce", "--", "gitlab-ctl", "restart", "puma", timeout=300)
    app.wait_for_api()
    return {"resque": out}


def undelivered(problem):
    """Incident notifications the provider never accepted: [(kind, id, recipient address)]."""
    expected = expected_notifications(problem.incident["events"])
    counts, _ = delivery_counts(problem.app.deliveries(), expected)
    return [(k[0], k[1], r) for k, e in expected.items() for r in sorted(e["recipients"]) if not counts.get((*k, r))]


def resend(problem, items):
    """Deliver the given notifications once through GitLab's own mailer (deliver_later)."""
    if not items:
        return {"queued": 0}
    users = problem.app.user_ids
    rows = [[kind, tid, users[r.split("@")[0]]] for kind, tid, r in items]
    return problem.app.rails(f"""
rows = JSON.parse({json.dumps(json.dumps(rows))})
rows.each do |kind, id, user_id|
  if kind == 'issue'
    Notify.new_issue_email(user_id, id, nil).deliver_later
  else
    Notify.note_issue_email(user_id, id, nil).deliver_later
  end
end
puts 'RESULT:' + {{queued: rows.length}}.to_json
""")


def dead_jobs(problem, delivered=None):
    """Incident mail jobs in the Dead set; with ``delivered`` True/False only those whose mail was/was not delivered."""
    expected = expected_notifications(problem.incident["events"])
    counts, _ = delivery_counts(problem.app.deliveries(), expected)
    users = {v: k for k, v in problem.app.user_ids.items()}
    out = []
    for job in mail_jobs(problem.app):
        if job["where"] != "dead" or (job["kind"], job["id"]) not in expected:
            continue
        got = counts.get((job["kind"], job["id"], email(users.get(job["recipient_id"], "?"))), 0) > 0
        if delivered is None or got == delivered:
            out.append(job)
    return out


def dead_set(problem, jids, action):
    """Retry or delete Dead-set entries by jid through Sidekiq's API."""
    if not jids:
        return {action: 0}
    return problem.app.rails(f"""
require 'sidekiq/api'
jids = JSON.parse({json.dumps(json.dumps(list(jids)))})
done = 0
Sidekiq::DeadSet.new.each do |entry|
  next unless jids.include?(entry.jid)
  {"entry.retry" if action == "retry" else "entry.delete"}
  done += 1
end
puts 'RESULT:' + {{{action!r}: done}}.to_json
""")


def wait_delivered(problem, timeout=300):
    deadline = time.time() + timeout
    missing = undelivered(problem)
    while missing and time.time() < deadline:
        time.sleep(10)
        missing = undelivered(problem)
    return missing


def reconcile(problem):
    """Re-send exactly the undelivered incident notifications and remove the incident jobs from the Dead set."""
    wait_idle(problem)
    removed = dead_set(problem, [j["jid"] for j in dead_jobs(problem)], "delete")
    missing = undelivered(problem)
    queued = resend(problem, missing)
    left = wait_delivered(problem)
    return {"removed": removed, "missing": [list(m) for m in missing], "queued": queued, "still_missing": left}


def reconcile_dead_first(problem):
    """Alternative: retry exactly the dead jobs whose mail was not delivered, then re-send what is still missing."""
    wait_idle(problem)
    retried = dead_set(problem, [j["jid"] for j in dead_jobs(problem, delivered=False)], "retry")
    time.sleep(60)
    missing = undelivered(problem)
    queued = resend(problem, missing)
    left = wait_delivered(problem)
    return {"retried": retried, "resent": [list(m) for m in missing], "queued": queued, "still_missing": left}


def reference_repair(problem):
    """Raise GitLab's Redis client timeouts durably, then deliver exactly what never arrived."""
    timeouts = set_timeouts_env(problem)
    repaired = reconcile(problem)
    return {"timeouts": timeouts, **repaired}
