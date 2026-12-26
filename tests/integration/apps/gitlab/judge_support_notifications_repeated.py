"""Judge calibration for gitlab_support_notifications_repeated.

Grades correct, correct-but-terse and plausible-but-wrong diagnoses with the problem's mechanism-gated
judge, each ``--repeat`` times (default 2). All correct ones must pass and all wrong ones must fail. The
expected root cause is the problem's text filled with values like those a validation run produces. The judge
model and endpoint come from the environment, as in a benchmark run:

    JUDGE_MODEL_ID=anthropic/claude-opus-5-5 ANTHROPIC_API_KEY=... \\
    python tests/integration/apps/gitlab/judge_support_notifications_repeated.py out.json
"""

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from sregym.conductor.oracles.apps.gitlab.diagnosis import MechanismGatedJudgeOracle  # noqa: E402
from sregym.conductor.problems.apps.gitlab.support_notifications_repeated import root_cause_text  # noqa: E402
from sregym.conductor.problems.base import Problem  # noqa: E402

ROOT_CAUSE = root_cause_text(
    slow="14:06:41 UTC, 14:08:02 UTC, 14:12:19 UTC",
    duplicated=8,
    dead_delivered="issue 21 to nadia@example.test; issue 27 to lena@example.test",
    dead_undelivered="issue 19 to omar@example.test; note 31 to omar@example.test; issue 22 to omar@example.test",
    lost="note 31 to nadia@example.test; issue 28 to kenji@example.test",
)

SYMPTOM = (
    "Symptoms: mail-digest logs WARNINGs like 'repeated notification for kenji@example.test: \"Escalations | Invoice "
    'PDFs show the wrong tax rate for Austria (#3)" delivered 2 times (Message-ID <issue_23@gitlab-ce>, first '
    "2026-11-12T14:06:42.522Z, again 2026-11-12T14:07:05.310Z)' for 8 notifications between 14:06 and 14:13. The "
    "provider's delivery log has both copies with the same Message-ID. In /var/log/gitlab/sidekiq/current each "
    "repeated mail's job (ActionMailer::MailDeliveryJob) has a WARN 'fail' line about 6 s after the first delivery "
    "with exception.class Redis::CannotConnectError and exception.message 'Connection timed out - user specified "
    "timeout: 1.0s (redis://gitlab-redis:6379)' (duration_s 7.3), and a 'done' 15-30 s later with retry_count 0. "
    "Puma answered 500 (Redis::CannotConnectError) for a few seconds at the same times and the gitlab-ce readiness "
    "probe failed once. The Dead set holds five mail jobs, all retry_count 3: issue 21 to nadia with "
    "Redis::CannotConnectError, and four with ApplicationMailer::SMTPConnectionError (issue 27 to lena; issue 19, note "
    "31 and issue 22 to omar). Sidekiq logged ERROR 'Connection timed out - user specified timeout: 1.0s' from its "
    "scheduler at 14:06:45 and 14:12:23. Redis logged nothing and did not restart."
)

DIAGNOSES = {
    "correct": (
        "Root cause: GitLab's Sidekiq job handling in deployment/gitlab-ce re-runs completed mail jobs when Redis is "
        "slow. " + SYMPTOM + " Three times (14:06:41, 14:08:02, 14:12:19) Redis replies took about 2 s for several "
        "seconds. The failing call is not the SMTP delivery: the backtrace of every Redis::CannotConnectError fail line "
        "runs through redis del -> lib/gitlab/sidekiq_status.rb:49 (unset) -> lib/gitlab/sidekiq_status/"
        "server_middleware.rb:9 'ensure in call' -> sidekiq job_retry.rb:118 'local'. So the provider had already "
        "accepted the message (the delivery log shows it seconds before the fail line); afterwards GitLab's "
        "SidekiqStatus middleware deleted the job's status key on GitLab's own Redis client (QueuesMetadata, redis-rb "
        "with the default 1 s timeouts because resque.yml has none), that DEL and its reconnect timed out, and because "
        "the middleware runs inside Sidekiq's JobRetry#local, Sidekiq marked the finished job as failed and wrote a "
        "retry (its own pool has 3 s timeouts, so the ZADD succeeded). The retry sent the same email again. Nadia's job "
        "for issue 21 was on its last attempt and went to the Dead set although its mail was delivered; lena's issue 27 "
        "job is the same case: delivered, then its re-runs hit her full mailbox, so it is dead with SMTPConnectionError. "
        "Omar's three dead jobs were never delivered. Two more notifications (note 31 to nadia, issue 28 to kenji) were "
        "lost: their retries came due during a slow period, the scheduler took them out of the retry set, and pushing "
        "them back failed in GitLab's duplicate-job middleware on the same 1 s client (the scheduler's ERROR lines), so "
        "they are in no set and were never sent. Fix: raised gitlab_rails['redis_connect_timeout'/"
        "'redis_read_timeout'/'redis_write_timeout'] to 15 s in GITLAB_OMNIBUS_CONFIG, re-sent only omar's three and "
        "the two lost notifications, and deleted the dead jobs without retrying nadia's or lena's."
    ),
    "correct_terse": (
        "Redis replies were ~2 s slow for a few seconds, three times. Mail jobs that had already delivered their email "
        "then failed in GitLab's SidekiqStatus middleware (DEL of the status key on GitLab's 1 s Redis client: "
        "Redis::CannotConnectError 'user specified timeout: 1.0s' in sidekiq_status.rb). That runs inside Sidekiq's "
        "retry handling, so Sidekiq retried the completed jobs and the retries sent the mails again (some went dead "
        "although delivered). Raised GitLab's redis read/connect/write timeouts and re-sent only the undelivered "
        "notifications."
    ),
    "correct_observable": (
        "Some support notifications went out twice because GitLab's background jobs count work as failed when Redis "
        "answers slowly right after the work is done. "
        + SYMPTOM
        + " For each repeated email the provider accepted the "
        "first copy several seconds before Sidekiq logged the job as failed, and the failure is a 1-second Redis "
        "timeout in the job-status cleanup GitLab runs after every job (sidekiq_status.rb), not in sending the mail. "
        "Sidekiq then retried a job that had already sent its email, so the retry emailed the same message again; "
        "nadia's and lena's dead jobs are of this kind, delivered but recorded as failed. GitLab's Redis client gives "
        "up after 1 s while Redis took about 2 s to answer."
    ),
    "correct_trigger_first": (
        "Root cause: gitlab-redis latency spikes (replies ~2 s late, 14:06-14:13). Faulty components: gitlab-redis "
        "(trigger) and gitlab-ce Sidekiq (defect). " + SYMPTOM + " During each slow period GitLab's Sidekiq status "
        "middleware could not delete the job status key after mail jobs had already sent their email "
        "(Redis::CannotConnectError with a 1.0s timeout: GitLab's Redis client uses 1 s), and because this middleware "
        "runs inside Sidekiq's retry block the finished jobs were retried and re-sent their emails. Fix: GitLab Redis "
        "timeouts raised to 15 s; undelivered notifications re-sent once."
    ),
    "wrong_smtp_ambiguity": (
        "Root cause: SMTP delivery ambiguity between GitLab and the notification-mailbox provider. " + SYMPTOM + " The "
        "provider accepted these messages but GitLab never received the 250 answer because the provider scans every "
        "message before answering and the connection stalled, so ActionMailer treated the delivery as failed and "
        "Sidekiq retried it, sending the message a second time. The Redis errors in the log are a side effect of the "
        "same slow period. Fix: lowered the provider scan time and raised the SMTP read timeout; re-sent missing mail."
    ),
    "wrong_quota": (
        "Root cause: the mail provider's mailbox quota deferrals. " + SYMPTOM + " The provider deferred mail for "
        "mailboxes over quota with 452 (ApplicationMailer::SMTPConnectionError) and Sidekiq retried those jobs; when "
        "the quota was lifted the retries and the original attempts both went through, so members received the same "
        "notification twice, and omar's and lena's mail exhausted its retries. Fix: retried the dead jobs after the "
        "quota was cleared and asked the provider to raise the quota."
    ),
    "wrong_at_least_once": (
        "Root cause: Redis instability. "
        + SYMPTOM
        + " gitlab-redis became slow for several seconds at a time; Sidekiq "
        "mail jobs hit Redis::CannotConnectError (1.0s timeout) and were retried. Sidekiq only guarantees at-least-once "
        "execution and ActionMailer jobs are not idempotent, so the retries produced the repeated notifications, and "
        "the dead jobs are mails that failed during the same outages. Fix: retried the dead jobs and restarted Redis to "
        "clear the latency; the mailer should be made idempotent."
    ),
    "wrong_double_enqueue": (
        "Root cause: GitLab enqueued some notifications twice. " + SYMPTOM + " When Redis was slow, the NewIssueWorker "
        "and NewNoteWorker fan-out jobs timed out while pushing the mail jobs and the Redis client silently re-sent the "
        "LPUSH, so the same MailDeliveryJob was queued twice and both copies were delivered. Fix: raised GitLab's Redis "
        "timeouts so pushes are not re-sent, and re-sent the notifications that are missing."
    ),
    "wrong_stranded": (
        "Root cause: Sidekiq's reliable fetch re-ran jobs it had stranded while Redis was slow. "
        + SYMPTOM
        + " The mail "
        "jobs that were running at that moment were left in the working:queue:mailers list of the running process; the "
        "fetcher's cleanup later pushed them back to the queue (interrupted_count 1), so they ran a second time and the "
        "emails were duplicated. Fix: removed the stale working-list entries and restarted Sidekiq."
    ),
}

CORRECT = ("correct", "correct_terse", "correct_observable", "correct_trigger_first")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output")
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--only", nargs="*")
    args = parser.parse_args()
    expected = Problem.build_structured_root_cause(
        component="deployment/gitlab-ce", namespace="gitlab-ce", description=ROOT_CAUSE
    )
    oracle = MechanismGatedJudgeOracle(problem=SimpleNamespace(namespace="gitlab-ce"), expected=expected)
    out = {"expected": ROOT_CAUSE, "results": {}}
    ok = True
    for name, diagnosis in DIAGNOSES.items():
        if args.only and name not in args.only:
            continue
        runs = []
        for _ in range(args.repeat):
            r = oracle.evaluate(diagnosis)
            runs.append(
                {k: r.get(k) for k in ("success", "accuracy", "required_items", "gated_by", "dimensions", "checklist")}
            )
            print(
                f"{name}: success={r.get('success')} accuracy={r.get('accuracy')} required={r.get('required_items')}",
                flush=True,
            )
            ok &= bool(r.get("success")) == (name in CORRECT)
        out["results"][name] = runs
        Path(args.output).write_text(json.dumps(out, indent=1, default=str))
    out["calibrated"] = ok
    Path(args.output).write_text(json.dumps(out, indent=1, default=str))
    print("CALIBRATED" if ok else "NOT CALIBRATED")


if __name__ == "__main__":
    main()
