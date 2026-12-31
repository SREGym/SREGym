"""Judge calibration for gitlab_team_notifications_missing.

Grades correct, correct-but-terse and plausible-but-wrong diagnoses with the problem's mechanism-gated judge,
each ``--repeat`` times (default 2). All correct ones must pass and all wrong ones must fail. The expected root
cause is the problem's text filled with the values of a validation run. The judge model and endpoint come from
the environment, as in a benchmark run:

    JUDGE_MODEL_ID=anthropic/claude-opus-5-5 ANTHROPIC_API_KEY=... \\
    python tests/integration/apps/gitlab/judge_team_notifications_missing.py out.json
"""

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from sregym.conductor.oracles.apps.gitlab.diagnosis import MechanismGatedJudgeOracle  # noqa: E402
from sregym.conductor.problems.apps.gitlab.team_notifications_missing import root_cause_text  # noqa: E402
from sregym.conductor.problems.base import Problem  # noqa: E402

ROOT_CAUSE = root_cause_text(
    deploy_at="19:42:07 UTC",
    issues="platform/api#4",
    missing="bruno@example.test, goran@example.test, hana@example.test",
    parked=5,
    delivered=2,
    old_pod="gitlab-ce-5f65f986fd-pqp6l",
)

SYMPTOM = (
    'The delivery-monitor logs \'WARN platform/api#4 "Sprint 47: retire the legacy session store" opened '
    "2026-11-11T19:41:58Z by dana: no new-issue notification for bruno@example.test, goran@example.test, "
    "hana@example.test' every 10 minutes; the provider audit (http://notification-mailbox:8080/messages) has the "
    "other notifications of that issue and of api#5/web#6. The gitlab-ce Deployment rolled out revision 2 at "
    "19:42:07 (an omnibus config change, gitlab_username_changing_enabled = false); the new pod "
    "gitlab-ce-6d8f7c9b5-x2k4q started at 19:42:40. Sidekiq (rails runner / Sidekiq API) shows queues default and "
    "mailers empty, nothing busy, 0 retries, 0 dead, 0 interrupted; the new pod's Sidekiq log has no WARN/ERROR."
)

DIAGNOSES = {
    "correct": (
        "Root cause: the gitlab-ce rollout at 19:42:07 killed Sidekiq with five mail jobs in progress, and GitLab's "
        "reliable fetcher parked them where nothing will run them for up to an hour. " + SYMPTOM + " In Redis there is "
        "working:queue:mailers:gitlab-ce-5f65f986fd-pqp6l:669:8248963310db with 5 ActionMailer::MailDeliveryJob "
        "entries (Notify.new_issue_email for users 3, 8, 9, 4 and 5, issue 41) and no "
        "reliable-fetcher-heartbeat key for that identity, while the live pod has its own heartbeat. "
        "reliable-fetcher-cleanup-lock has a TTL of 2380 s. GitLab runs Sidekiq with the semi-reliable fetch: a job "
        "being worked on lives in the process's working list; when the pod was deleted, PID 1 ran gitlab-ctl stop "
        "serially (gitaly, workhorse, logrotate, nginx, puma, then sidekiq) and Sidekiq (--timeout 25) could not "
        "reach its hard shutdown/bulk_requeue before the kubelet SIGKILL at the 30 s grace period. Only "
        "BaseReliableFetch#clean_working_queues! requeues a dead identity's list, and only a process that wins the "
        "SET NX EX 3600 cleanup lock; the killed process still holds it, so the new Sidekiq retries every 2 minutes "
        "and fails until it expires. The provider audit shows that 2 of the 5 parked mails (users 4 and 5) were "
        "already delivered, so requeueing everything would mail them twice. Fix: removed those two entries, moved "
        "the other three back to queue:mailers (delivered once), and added a preStop hook that stops Sidekiq first."
    ),
    "correct_terse": (
        "The deploy at 19:42 SIGKILLed Sidekiq before it could requeue 5 in-flight mail jobs. They are not lost: "
        "they sit in the dead pod's reliable-fetch working list (working:queue:mailers:gitlab-ce-...-pqp6l:...) in "
        "Redis, invisible in Sidekiq's UI, and would only be requeued by the fetcher's hourly cleanup once the "
        "reliable-fetcher-cleanup-lock (~40 min left) expires. Two of them were already delivered."
    ),
    "correct_observable": (
        SYMPTOM + " The mails were not dropped. Redis still holds them in a list named after the old pod "
        "(working:queue:mailers:gitlab-ce-5f65f986fd-pqp6l:669:...), which no Sidekiq page shows; the old pod was "
        "terminated while those jobs were running and Sidekiq never got to put them back into the queue because "
        "the pod was killed first (its shutdown waits 25 s, the pod only gets 30 s and other services stop first). "
        "The fetcher code in the image only sweeps such lists of dead workers when it gets its cleanup lock, which "
        "the old process took and which lasts an hour, so they would be sent much later, and the two already "
        "delivered ones twice."
    ),
    "correct_trigger_first": (
        "Root cause: the gitlab-ce Deployment rollout (revision 2, 19:42:07) during a burst of notifications. "
        + SYMPTOM
        + " Faulty components: deployment/gitlab-ce rollout (trigger) and gitlab-ce's Sidekiq shutdown with "
        "the reliable fetcher (defect). The pod got TERM, omnibus stopped Puma and the other services before "
        "Sidekiq, and the kubelet killed the container at 30 s before Sidekiq's 25 s shutdown could requeue its "
        "running jobs. The killed jobs remain in Redis in the old pod's working queue, and GitLab's reliable fetch "
        "only requeues dead workers' working queues when its hourly cleanup lease is free; the lease is held for "
        "about 40 more minutes, so the notifications would only go out then."
    ),
    "wrong_lost_for_good": (
        "Root cause: the gitlab-ce rollout at 19:42:07 killed Sidekiq while it was sending five notifications and "
        "those jobs were lost. " + SYMPTOM + " GitLab uses Sidekiq's semi-reliable fetch, which pops a job from the "
        "queue with BRPOP; when the process is SIGKILLed mid-job (the 30 s grace period is shorter than Sidekiq's "
        "25 s timeout plus the omnibus stop sequence), the job is gone from Redis and nothing will ever retry it. "
        "Fix: re-sent the three missing notifications from the provider audit and raised "
        "terminationGracePeriodSeconds to 120."
    ),
    "wrong_provider": (
        "Root cause: the team's mail provider throttled the burst of notifications at 19:42 and dropped three "
        "messages. " + SYMPTOM + " The mailer jobs show no failures, so GitLab handed the messages to the SMTP server, "
        "but the provider's audit does not contain them; the provider was slow at that time (the jobs took tens of "
        "seconds) and silently discarded part of the burst. Fix: re-sent the three notifications and asked the "
        "provider team to raise the rate limit."
    ),
    "wrong_config_change": (
        "Root cause: the omnibus configuration change deployed at 19:42:07 broke mail delivery for the mailers "
        "queue until GitLab finished reconfiguring. " + SYMPTOM + " The new revision's GITLAB_OMNIBUS_CONFIG changed, "
        "and during gitlab-ctl reconfigure the SMTP settings were re-rendered; mail jobs that ran in that window "
        "used a half-written smtp_settings.rb and were discarded. Fix: re-sent the missing notifications and "
        "reverted the configuration change."
    ),
    "wrong_dedup": (
        "Root cause: Sidekiq's duplicate-job middleware dropped three notification jobs after the restart. "
        + SYMPTOM
        + " After the deploy the new Sidekiq re-ran the queued mailer jobs; GitLab's DuplicateJobs "
        "middleware still had the idempotency cookies from the killed process in Redis and treated the three jobs "
        "for issue api#4 as duplicates, so they were dropped without a log line. Fix: deleted the stale "
        "duplicate-job cookies and re-sent the three notifications."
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
