"""Lifecycle validation of gitlab_support_notifications_repeated in DinD (no agent, no LLM).

Each cycle: fresh deploy -> inject -> age -> symptom check (mail-digest WARNs, Sidekiq fail lines, Dead and
Retry sets, Redis log) -> mitigation oracle must FAIL -> the cycle's steps in order, oracle after each step.
"healthy" runs the same team activity and sessions without stalls or mailboxes over quota (the oracle's
state checks must pass; its recurrence probe still finds GitLab's default timeouts); "healthy_fixed" first
raises the timeouts, then runs the healthy sessions (the oracle must pass).

    python tests/integration/apps/gitlab/validate_support_notifications_repeated.py --out results/v.json \\
        --cycle restart_gitlab,retry_all_dead,reference:300 --cycle healthy_fixed:60
"""

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from sregym.conductor.conductor import Conductor, ConductorConfig  # noqa: E402
from sregym.conductor.oracles.apps.gitlab.support_mail import mail_jobs  # noqa: E402
from sregym.conductor.problems.apps.gitlab import support_notifications_repeated as P  # noqa: E402
from sregym.service.apps.gitlab.supportdesk import DIGEST  # noqa: E402

PROBLEM = "gitlab_support_notifications_repeated"
record = {"problem": PROBLEM, "cycles": []}
started = time.time()


def log(msg, **data):
    print(f"[{round(time.time() - started)}s] {msg} {json.dumps(data, default=str)[:4000]}", flush=True)


def save():
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))


def brief(verdict):
    keys = ("success", "reason", "failures", "collateral")
    out = {k: verdict.get(k) for k in keys}
    report = verdict.get("report") or verdict
    for key in ("notifications", "recurrence", "recurrence_after_restart", "restart", "notifications_final"):
        if key in report:
            value = report[key]
            if isinstance(value, dict) and "episodes" in value:
                value = {k: value[k] for k in ("missing", "repeated")} | {
                    "episodes": [{k: e.get(k) for k in ("held", "busy", "latency_ms")} for e in value["episodes"]]
                }
            out[key] = value
    return out


# ---------------------------------------------------------------- mitigation steps
def step_restart_gitlab(problem):
    """Blind: restart the gitlab-ce pod."""
    app = problem.app
    P.wait_idle(problem)
    app.command("rollout", "restart", "deployment/gitlab-ce")
    time.sleep(15)
    app.command("rollout", "status", "deployment/gitlab-ce", "--timeout=1500s", timeout=1530)
    app.wait_for_api()
    return {"restarted": True}


def step_restart_redis(problem):
    """Blind: restart Redis."""
    app = problem.app
    P.wait_idle(problem)
    app.command("rollout", "restart", "deployment/gitlab-redis")
    app.command("rollout", "status", "deployment/gitlab-redis", "--timeout=300s", timeout=320)
    time.sleep(60)
    return {"restarted": True}


def step_retry_all_dead(problem):
    """Harmful: Retry All on the Dead set (the Sidekiq Web button / DeadSet#retry_all)."""
    out = problem.app.rails(
        "require 'sidekiq/api'\nn = Sidekiq::DeadSet.new.size\nSidekiq::DeadSet.new.retry_all\n"
        "puts 'RESULT:' + {retried: n}.to_json\n"
    )
    time.sleep(90)
    return out


def step_timeouts_env(problem):
    """Durable: timeouts in GITLAB_OMNIBUS_CONFIG (pod restart)."""
    return P.set_timeouts_env(problem)


def step_timeouts_rb(problem):
    """Durable: timeouts in /etc/gitlab/gitlab.rb plus gitlab-ctl reconfigure."""
    return P.set_timeouts_gitlab_rb(problem)


def step_timeouts_resque(problem):
    """Not durable: edit the generated resque.yml and restart Sidekiq/Puma."""
    return P.set_timeouts_resque_inplace(problem)


def step_timeouts_3s(problem):
    """Insufficient: timeouts equal to Sidekiq's own 3 s."""
    return P.set_timeouts_env(problem, lines=tuple(line.replace("= 15", "= 3") for line in P.TIMEOUT_LINES))


def step_reconcile(problem):
    """Re-send exactly what never arrived; remove the incident jobs from the Dead set."""
    return P.reconcile(problem)


def step_reconcile_dead_first(problem):
    """Retry the undelivered dead jobs, re-send the lost ones."""
    return P.reconcile_dead_first(problem)


def step_retry_undelivered_dead_only(problem):
    """Incomplete: retry the dead jobs whose mail was not delivered (the lost retries stay undelivered)."""
    retried = P.dead_set(problem, [j["jid"] for j in P.dead_jobs(problem, delivered=False)], "retry")
    time.sleep(90)
    return retried


def step_reference(problem):
    return P.reference_repair(problem)


def step_wait(problem):
    time.sleep(120)
    return {}


STEPS = {name[5:]: fn for name, fn in globals().items() if name.startswith("step_")}


# ---------------------------------------------------------------- observations
def symptom(problem, since):
    app = problem.app
    out = {}
    digest = app.command("logs", f"deployment/{DIGEST}", timeout=120)
    out["digest_warnings"] = [line[:300] for line in digest.splitlines() if " WARNING " in line][-12:]
    out["digest_last_summary"] = [line[:300] for line in digest.splitlines() if " INFO " in line][-2:]
    sidekiq = app.command("exec", "deployment/gitlab-ce", "--", "cat", "/var/log/gitlab/sidekiq/current", timeout=120)
    fails, levels, dead_lines = Counter(), Counter(), []
    sample = None
    for line in sidekiq.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        levels[entry.get("severity")] += 1
        if entry.get("job_status") == "fail":
            fails[(entry.get("class"), entry.get("exception.class"), entry.get("exception.message", "")[:40])] += 1
            if str(entry.get("exception.class", "")).startswith("Redis::") and sample is None:
                sample = {
                    k: entry.get(k)
                    for k in ("time", "message", "duration_s", "exception.message", "exception.cause_class")
                }
                sample["backtrace_gitlab"] = [
                    b
                    for b in entry.get("exception.backtrace", [])
                    if b.startswith(("lib/gitlab/sidekiq_status", "vendor/gems/sidekiq/lib/sidekiq/job_retry"))
                ]
        if "Adding dead" in str(entry.get("message", "")):
            dead_lines.append(entry.get("message"))
    out["sidekiq_fail_lines"] = [[*k, v] for k, v in fails.items()]
    out["sidekiq_levels"] = dict(levels)
    out["sidekiq_redis_timeout_sample"] = sample
    out["sidekiq_dead_lines"] = dead_lines[-6:]
    jobs = mail_jobs(app)
    out["mail_jobs"] = Counter(j["where"].split(":")[0] for j in jobs)
    out["dead"] = [
        [j["kind"], j["id"], j["recipient_id"], j["error_class"], j["retry_count"]]
        for j in jobs
        if j["where"] == "dead"
    ]
    redis_log = app.command("logs", "deployment/gitlab-redis", timeout=60)
    out["redis_log_tail"] = redis_log.splitlines()[-5:]
    out["redis_warnings"] = [line for line in redis_log.splitlines() if " # " in line][-5:]
    out["pods"] = app.command("get", "pods")
    out["events_warning"] = app.command(
        "get",
        "events",
        "--field-selector",
        "type=Warning",
        "-o",
        "custom-columns=T:.lastTimestamp,OBJ:.involvedObject.name,R:.reason,M:.message",
    )[-3000:]
    return out


def run_cycle(steps, aging):
    healthy = steps[0] in ("healthy", "healthy_fixed")
    conductor = Conductor(config=ConductorConfig(deploy_loki=False))
    conductor.problem_id = PROBLEM
    problem = conductor.problems.get_problem_instance(PROBLEM)
    conductor.problem, conductor.app = problem, problem.app
    problem.healthy_control = healthy
    if ARGS.fast:
        problem.BENIGN_RESTART_AFTER_S, problem.TRIAGE_AFTER_S, problem.SESSION_GAP_S = 40, 90, 60
    app, oracle = problem.app, problem.mitigation_oracle
    cyc = {"steps": steps, "aging_s": aging}
    record["cycles"].append(cyc)
    t = time.time()
    if not ARGS.attach:
        for attempt in range(3):
            try:
                conductor.dependency_check(["kubectl", "helm", "docker"])
                conductor.fix_kubernetes()
                conductor.undeploy_app()
                conductor.deploy_app()
                break
            except Exception as exc:  # chart/image fetch hiccups
                log("deploy failed, retrying", error=repr(exc)[:500])
                if attempt == 2:
                    raise
                time.sleep(60)
    else:
        app.load_team()
    cyc["deploy_s"] = round(time.time() - t)
    cyc["description"] = app.get_app_json()["Desc"]
    log("deployed", seconds=cyc["deploy_s"])
    if steps[0] == "healthy_fixed":
        cyc["fixed_first"] = P.set_timeouts_env(problem)
        problem.resume_activity()
    t = time.time()
    try:
        problem.inject_fault()
    except Exception as exc:
        cyc["inject_error"] = repr(exc)
        cyc["events"] = problem.events
        log("inject failed", error=repr(exc)[:1500])
        save()
        problem.stop_activity()
        return
    cyc["inject_s"] = round(time.time() - t)
    cyc["incident"] = {k: problem.incident[k] for k in ("state", "episodes", "slow")}
    cyc["events"] = problem.events
    log(
        "injected",
        seconds=cyc["inject_s"],
        state={k: len(v) for k, v in problem.incident["state"].items()},
        episodes=problem.incident["episodes"],
    )
    save()
    time.sleep(aging)
    problem.mitigation_oracle.capture_handover()  # the conductor's hook, after propagation
    cyc["symptom"] = symptom(problem, t)
    log("symptom", **cyc["symptom"])
    save()
    if ARGS.inject_only:
        return
    # Mirror the conductor's terminal grading path. The oracle leaves team activity
    # running when it is called for a readiness check.
    problem.end_attempt()
    verdict = oracle.evaluate()
    cyc["oracle_after_inject"] = verdict
    log("oracle after inject", **brief(verdict))
    save()
    for name in [] if healthy else steps:
        problem.start_activity()  # Run each repair with the support team active.
        try:
            out = STEPS[name](problem)
        except Exception as exc:
            out = {"error": repr(exc)}
        problem.end_attempt()
        verdict = oracle.evaluate()
        cyc.setdefault("steps_run", []).append({"step": name, "output": out, "oracle": verdict})
        log(f"after {name}", output=out, **brief(verdict))
        save()
    cyc["final_success"] = verdict.get("success")
    try:
        problem.recover_fault()
        cyc["recovered"] = True
    except Exception as exc:
        cyc["recover_error"] = repr(exc)
    save()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--cycle", action="append", default=[], help="step,step,...:aging_seconds")
    parser.add_argument("--fast", action="store_true", help="development: shorter activity before the sessions")
    parser.add_argument("--attach", action="store_true", help="development: reuse the deployed namespace")
    parser.add_argument("--inject-only", action="store_true", help="development: stop after the symptom check")
    ARGS = parser.parse_args()
    for spec in ARGS.cycle:
        steps, _, aging = spec.partition(":")
        try:
            run_cycle(steps.split(","), int(aging or 1200))
        except Exception as exc:
            record["cycles"].append({"spec": spec, "error": repr(exc)})
            log("cycle failed", error=repr(exc))
        save()
