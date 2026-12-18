"""Lifecycle validation of gitlab_team_notifications_missing in DinD (no agent, no LLM).

Each cycle: fresh deploy -> inject -> age -> symptom check (monitor WARN lines, Sidekiq's own views empty, the
parked working list and the cleanup lease in Redis, nothing above INFO from the new pod's Sidekiq) ->
mitigation oracle must FAIL -> the cycle's mitigation steps in order, oracle after each. A "healthy" cycle
injects nothing; its steps (for example a durable fix) run after the first oracle verdict.

    python tests/integration/apps/gitlab/validate_team_notifications_missing.py --out results/v.json \\
        --cycle restart,resend,reconcile,durable_grace:900 --cycle healthy,durable_timeout:60
"""

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from sregym.conductor.conductor import Conductor, ConductorConfig  # noqa: E402
from sregym.conductor.oracles.apps.gitlab.team_notifications import (  # noqa: E402
    LEASE,
    delivered_counts,
    expected_notifications,
)
from sregym.conductor.problems.apps.gitlab import team_notifications_missing as P  # noqa: E402
from sregym.service.apps.gitlab.team_mail import GROUP, TEAM, email  # noqa: E402

record = {"problem": "gitlab_team_notifications_missing", "cycles": []}
started = time.time()


def log(msg, **data):
    print(f"[{round(time.time() - started)}s] {msg} {json.dumps(data, default=str)[:3000]}", flush=True)


def save():
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))


def wait_gone():
    for _ in range(120):
        if not subprocess.run(
            ["kubectl", "get", "ns", "gitlab-ce", "--ignore-not-found", "-o", "name"], capture_output=True, text=True
        ).stdout.strip():
            return
        time.sleep(5)


def brief(verdict):
    return {k: verdict.get(k) for k in ("success", "reason", "failures", "collateral")}


# ---------------------------------------------------------------- mitigation steps
def step_restart(problem):
    """Blind: restart GitLab."""
    app = problem.app
    app.command("rollout", "restart", "deployment/gitlab-ce")
    time.sleep(5)
    return {"pod": app.wait_ready(timeout=1500)}


def missing_pairs(problem):
    app = problem.app
    issues = app.team_client("all_issues", group=GROUP, page=1)
    expected = expected_notifications(issues, {u: email(u) for u, _ in TEAM})
    counts = delivered_counts(app.messages())
    users = {email(u): uid for u, uid in app.load_team()["users"].items()}
    return [
        [users[r], i]
        for i, r in sorted(expected)
        if not counts.get((i, r)) and i not in problem.mitigation_oracle.probe_issues
    ]


def step_resend(problem):
    """Blind: re-send the notifications the audit does not have (the parked jobs stay where they are)."""
    pairs = missing_pairs(problem)
    problem.app.rails(f"""pairs = JSON.parse({json.dumps(json.dumps(pairs))})
pairs.each {{ |user_id, issue_id| Notify.new_issue_email(user_id, issue_id, nil).deliver_later }}
puts 'RESULT:' + {{sent: pairs.length}}.to_json
""")
    time.sleep(30)
    return {"resent": pairs}


def step_requeue_all(problem):
    """Blind: move every parked job back to the mailers queue."""
    moved = []
    for job in problem.stranded():
        problem.app.redis("LREM", job["key"], "1", job["payload"])
        problem.app.redis("LPUSH", "queue:mailers", job["payload"])
        moved.append(job.get("jid"))
    time.sleep(30)
    return {"moved": moved}


def step_del_lease(problem):
    """Blind: delete the cleanup lease so the fetcher's cleanup requeues the parked jobs."""
    problem.app.redis("DEL", LEASE)
    time.sleep(150)
    return {"lease_ttl": problem.app.redis("TTL", LEASE).strip(), "parked": len(problem.stranded())}


def step_reconcile(problem):
    """Drop parked jobs whose notification was delivered; requeue the rest."""
    out = P.reconcile_parked(problem)
    time.sleep(30)
    return out


def step_reconcile_resend(problem):
    """Remove every parked job and re-send exactly the undelivered notifications through GitLab's mailer."""
    out = P.reconcile_parked(problem, delete_all=True)
    time.sleep(30)
    return out


def step_durable_grace(problem):
    return {"pod": P.make_termination_safe(problem.app, "grace")}


def step_durable_prestop(problem):
    return {"pod": P.make_termination_safe(problem.app, "prestop")}


def step_durable_timeout(problem):
    return {"pod": P.make_termination_safe(problem.app, "timeout")}


def step_durable_timeout_short(problem):
    """Unsafe: a Sidekiq shutdown timeout below the fetcher's BRPOP timeout."""
    return {"pod": P.make_termination_safe(problem.app, "timeout_short")}


def step_wait(problem):
    time.sleep(60)
    return {}


STEPS = {name[5:]: fn for name, fn in globals().items() if name.startswith("step_")}


def symptom(problem):
    app = problem.app
    out = {}
    monitor = app.command("logs", "deployment/delivery-monitor", "--tail=200", timeout=60)
    out["monitor_warn"] = [line[:400] for line in monitor.splitlines() if " WARN " in line][-6:]
    out["monitor_last"] = monitor.strip().splitlines()[-1:] if monitor.strip() else []
    out["pods"] = app.command("get", "pods", "-o", "wide")
    out["replicasets"] = app.command("get", "rs", "-l", "app=gitlab-ce")
    out["sidekiq_views"] = app.rails("""require 'sidekiq/api'
puts 'RESULT:' + {queues: Sidekiq::Queue.all.map { |q| [q.name, q.size] }, busy: Sidekiq::Workers.new.size,
  retry: Sidekiq::RetrySet.new.size, scheduled: Sidekiq::ScheduledSet.new.size, dead: Sidekiq::DeadSet.new.size,
  interrupted: Sidekiq::InterruptedSet.new.size, processes: Sidekiq::ProcessSet.new.map { |p| p['identity'] }}.to_json""")
    keys = app.redis("--scan", "--pattern", "working:*").split()
    out["working_lists"] = {k: app.redis("LLEN", k).strip() for k in keys}
    out["heartbeats"] = app.redis("--scan", "--pattern", "reliable-fetcher-heartbeat-*").split()
    out["lease_ttl"] = app.redis("TTL", LEASE).strip()
    logs = app.command("logs", "deployment/gitlab-ce", "--since=4h", timeout=120)
    sidekiq = [line for line in logs.splitlines() if line.startswith("{") and '"severity"' in line]
    out["sidekiq_cleanups_logged"] = sum("Cleaning working queues" in line for line in sidekiq)
    out["sidekiq_warn_error"] = [line[:300] for line in sidekiq if re.search(r'"severity":"(WARN|ERROR|FATAL)"', line)][
        -10:
    ]
    counts = delivered_counts(app.messages())
    out["parked_delivered_now"] = [
        {"recipient": r["recipient"], "issue": r["issue"], "delivered": counts.get((r["issue_id"], r["recipient"]), 0)}
        for r in (problem.incident or {}).get("parked", [])
    ]
    return out


def run_cycle(steps, aging):
    healthy = steps[0] == "healthy"
    if healthy:
        steps = steps[1:]
    conductor = Conductor(config=ConductorConfig(deploy_loki=False))
    conductor.problem_id = "gitlab_team_notifications_missing"
    problem = conductor.problems.get_problem_instance(conductor.problem_id)
    conductor.problem, conductor.app = problem, problem.app
    problem.healthy_control = healthy
    if ARGS.fast:
        problem.TRIGGER_AFTER_S, problem.BENIGN_RESTART_AFTER_S = 90, 240
    cyc = {"steps": steps, "healthy": healthy, "aging_s": aging}
    record["cycles"].append(cyc)
    t = time.time()
    for attempt in range(3):
        try:
            conductor.dependency_check(["kubectl", "helm", "docker"])
            conductor.fix_kubernetes()
            conductor.undeploy_app()
            wait_gone()
            conductor.deploy_app()
            break
        except Exception as exc:  # chart/image fetch hiccups
            log("deploy failed, retrying", error=repr(exc)[:500])
            if attempt == 2:
                raise
    cyc["deploy_s"] = round(time.time() - t)
    cyc["description"] = problem.app.get_app_json()["Desc"]
    log("deployed", seconds=cyc["deploy_s"])
    t = time.time()
    problem.inject_fault()
    cyc["inject_s"] = round(time.time() - t)
    cyc["incident"] = problem.incident
    cyc["events"] = problem.events
    cyc["root_cause"] = problem.root_cause
    log("injected", seconds=cyc["inject_s"], incident=cyc["incident"])
    save()
    time.sleep(aging)
    problem.mitigation_oracle.capture_handover()  # the conductor's hook, after propagation
    cyc["symptom"] = symptom(problem)
    log("symptom", **cyc["symptom"])
    save()
    oracle = problem.mitigation_oracle
    verdict = oracle.evaluate()
    cyc["oracle_after_inject"] = verdict
    log("oracle after inject", **brief(verdict))
    save()
    for name in steps:
        try:
            out = STEPS[name](problem)
        except Exception as exc:  # noqa: BLE001
            out = {
                "error": repr(exc)[:1000],
                "stderr": getattr(exc, "stderr", "")[-2000:] if getattr(exc, "stderr", "") else "",
            }
        verdict = oracle.evaluate()
        cyc.setdefault("steps_run", []).append({"step": name, "output": out, "oracle": verdict})
        log(f"after {name}", output=out, **brief(verdict))
        save()
    cyc["final_success"] = verdict.get("success")
    try:
        problem.recover_fault()
        cyc["recovered"] = True
    except Exception as exc:  # noqa: BLE001
        cyc["recover_error"] = repr(exc)[:500]
    save()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--cycle", action="append", default=[], help="step,step,...:aging_seconds")
    parser.add_argument("--fast", action="store_true", help="development: shorter activity before the trigger")
    ARGS = parser.parse_args()
    for spec in ARGS.cycle:
        steps, _, aging = spec.partition(":")
        try:
            run_cycle(steps.split(","), int(aging or 900))
        except Exception as exc:  # noqa: BLE001
            record["cycles"].append(
                {"spec": spec, "error": repr(exc)[:2000], "stderr": (getattr(exc, "stderr", "") or "")[-3000:]}
            )
            log("cycle failed", error=repr(exc)[:1000])
        save()
