"""Judge calibration for gitea_ticket_shop_orders_rejected.

Grades two correct diagnoses (full and terse) and four plausible-but-wrong ones with the problem's
mechanism-gated judge, each ``--repeat`` times (default 2). All correct ones must pass and all wrong
ones must fail. The expected root cause is the problem's text filled with an incident as a
validation run produces it. Needs the model relay:

    JUDGE_API_BASE=http://127.0.0.1:18090 python tests/integration/apps/gitea/judge_ticket_shop_orders_rejected.py out.json
"""

import argparse
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

os.environ.setdefault("JUDGE_MODEL_ID", "anthropic/claude-opus-5-5")
os.environ.setdefault("JUDGE_API_BASE", "http://172.17.0.1:18090")
os.environ.setdefault("JUDGE_API_KEY", "meta-ai-gateway")
os.environ.setdefault("ANTHROPIC_API_KEY", "meta-ai-gateway")
os.environ.setdefault("ANTHROPIC_API_BASE", os.environ["JUDGE_API_BASE"])
os.environ.setdefault("ANTHROPIC_BASE_URL", os.environ["JUDGE_API_BASE"])

from sregym.conductor.oracles.apps.gitea.diagnosis import MechanismGatedJudgeOracle  # noqa: E402
from sregym.conductor.problems.apps.gitea.ticket_shop_orders_rejected import root_cause_text  # noqa: E402
from sregym.conductor.problems.base import Problem  # noqa: E402

ROOT_CAUSE = root_cause_text(
    m=93,
    run="#3",
    down="10:14:02 UTC",
    up="10:26:02 UTC",
    swept="10:26:41 UTC",
    rolled_back="10:26:45 UTC",
    finished="10:30:49 UTC",
)

SYMPTOM = (
    "Symptom: storefront logs 'order for ... rejected by ticket-shop (HTTP 409): price check failed for "
    "EXT-ADOP-TIGE (2027-07): 15000.00 EUR' for about a third of the orders since 10:27; other items sell. "
    "ticket-shop is on release 1.4.1 (price_unit euros). GET /admin/prices: rows 1-930 hold euro amounts "
    "(e.g. 24.50), rows 931-1200 hold amounts 100 times larger (e.g. 2450). GET /admin/migrations: "
    "0007_price_cents cursor 120/120, state complete. Release run #3 (Release 2.0.0): migrate failed at "
    "10:26:41, its log ends at 10:14 after 'batch 8/120 applied'; rollback succeeded at 10:26:45; deploy "
    "skipped. Deployment events: gitea scaled to 0 at 10:14:02 and back to 1 at 10:26:02."
)

DIAGNOSES = {
    "correct": (
        "Root cause: Gitea (deployment/gitea, 1.27.3) failed a release job that was still running. "
        + SYMPTOM
        + " The ticket-shop audit shows batches 9-93 applied from act-runner-0's IP while Gitea was down, then "
        "'0007_price_cents rolled back batches 1-93' from act-runner-1 at 10:26:45, then batches 94-120 applied "
        "by act-runner-0 until 10:30:49. Gitea was down about 12.5 minutes. When it started again, its "
        "stop_zombie_tasks cron task, which runs at start-up before the listener and fails running tasks not "
        "updated for longer than ZOMBIE_TASK_TIMEOUT (default 10m), marked the migrate task failed (the admin "
        "cron list shows stop_zombie_tasks ran at 10:26:41). The runner had not been able to update the task "
        "while Gitea was down but was alive and kept going; Gitea ignored its later reports (UpdateLog 500 in "
        "the router log). The false failure skipped deploy and started rollback on the idle runner, which "
        "reverted batches 1-93 while migrate kept converting 94-120, so the prices are split and the cursor "
        "wrongly says complete. Fix: re-applied batches 1-93, activated 2.0.0, and set "
        "GITEA__actions__ZOMBIE_TASK_TIMEOUT=3h so the next maintenance does not repeat it."
    ),
    "correct_terse": (
        "Gitea's start-up zombie-task sweep (tasks without updates for over ZOMBIE_TASK_TIMEOUT, 10 min) failed "
        "the release's migrate job after the 12-minute Gitea maintenance, although act-runner-0 was still "
        "running it. That started the rollback job on the other runner, which reverted batches 1-93 while "
        "migrate went on converting 94-120 to cents; deploy was skipped, so 1.4.1 serves mixed euro/cent prices "
        "and orders with the cent rows are refused. Re-applied 1-93, activated 2.0.0, raised the timeout."
    ),
    "wrong_runner_lost": (
        "Root cause: act-runner-0 lost its connection to Gitea during the Gitea maintenance and the migrate job "
        "failed. " + SYMPTOM + " The runner logged 'failed to fetch task ... connection refused' errors for 12 "
        "minutes; the runner's connection to Gitea broke, so the job was aborted and reported as failed. The "
        "rollback job then reverted the migration, but because the runner had buffered batch requests it "
        "flushed the remaining batches 94-120 after reconnecting, which left rows 931-1200 in cents. Fix: "
        "re-applied 1-93 and activated 2.0.0; runners should be drained before Gitea maintenance."
    ),
    "wrong_migration_buggy": (
        "Root cause: the ticket-shop migration tooling is buggy. " + SYMPTOM + " The migrate job failed during "
        "the Gitea maintenance window (the job was killed when Gitea went down), and the rollback job ran. The "
        "shop's rollback endpoint only reverts batches up to the cursor, and the cursor had been advanced "
        "inconsistently, so batches 94-120 were never reverted; the cursor then reported 120/120. The migration "
        "and rollback are not idempotent and should track each batch. Fix: reverted batches 94-120, set the "
        "cursor to 0 and stayed on 1.4.1."
    ),
    "wrong_restart_cancels": (
        "Root cause: Gitea cancels the Actions jobs that are running whenever it restarts. " + SYMPTOM + " When "
        "the platform team brought Gitea back after the maintenance, Gitea's restart marked the in-progress "
        "migrate job as failed, which triggered the rollback job; the runner, which does not notice such "
        "cancellations, finished the remaining batches 94-120, so prices are split. Any Gitea restart during a "
        "release will do this, so Gitea must not be restarted while release jobs run. Fix: re-applied batches "
        "1-93 and activated 2.0.0."
    ),
    "wrong_concurrent_runs": (
        "Root cause: two release runs ran concurrently. " + SYMPTOM + " After Gitea came back from the "
        "maintenance, the release workflow was started again for the same commit on the second runner, so two "
        "migrate jobs and a rollback raced on ticket-shop: one applied batches 94-120 while the other run's "
        "rollback reverted 1-93. The release workflow lacks a concurrency group. Fix: re-applied 1-93, "
        "activated 2.0.0, added 'concurrency: release' to release.yml."
    ),
}

CORRECT = ("correct", "correct_terse")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output")
    parser.add_argument("--repeat", type=int, default=2)
    args = parser.parse_args()
    expected = Problem.build_structured_root_cause(
        component="deployment/gitea", namespace="gitea", description=ROOT_CAUSE
    )
    oracle = MechanismGatedJudgeOracle(problem=SimpleNamespace(namespace="gitea"), expected=expected)
    out = {"expected": ROOT_CAUSE, "results": {}}
    ok = True
    for name, diagnosis in DIAGNOSES.items():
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
