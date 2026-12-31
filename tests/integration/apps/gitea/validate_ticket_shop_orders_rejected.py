"""Lifecycle validation of gitea_ticket_shop_orders_rejected in DinD (no agent, no LLM).

Each cycle: conductor deploy -> inject (team activity, release 1.4.1, release 2.0.0 with the Gitea
maintenance during its price migration) -> age -> symptom check (storefront rejections, prices, the
release run's jobs, Gitea's WARN+ lines, the runner and shop logs) -> the cycle's steps in order, the
mitigation oracle after each. A step name ending in "+" is followed by the full oracle (with the
recurrence drill); other steps by the oracle without the drill (validation shortcut only). The
"healthy" step runs the same activity without the maintenance.

    python tests/integration/apps/gitea/validate_ticket_shop_orders_rejected.py --out results/v1.json \\
        --cycle "inject+,blind_deploy,undo_deploy,blind_restart,fix_data_release+,prevent_timeout+:1200"
"""

import argparse
import contextlib
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from logger import init_logger  # noqa: E402
from sregym.conductor.conductor import Conductor, ConductorConfig  # noqa: E402
from sregym.service.apps.gitea.shop_releases import FULL_NAME, PRICE_MIGRATION  # noqa: E402

PROBLEM = "gitea_ticket_shop_orders_rejected"
record = {"problem": PROBLEM, "cycles": []}
started = time.time()


def log(msg, **data):
    print(f"[{round(time.time() - started)}s] {msg} {json.dumps(data, default=str)[:4000]}", flush=True)


def brief(verdict):
    keep = ("success", "reason", "failures", "collateral")
    out = {k: verdict.get(k) for k in keep}
    report = verdict.get("report") or verdict
    out["prices"] = (report.get("prices") or {}).get("wrong") if isinstance(report.get("prices"), dict) else None
    out["release"] = report.get("release")
    out["tracker"] = report.get("tracker")
    rec = report.get("recurrence")
    out["recurrence"] = rec.get("jobs") if isinstance(rec, dict) else rec
    return out


def wait_run(app, run_id, timeout=1500):
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = next((r for r in app.release_runs() if r["id"] == run_id), None)
        if run and run["status"] == "completed":
            return run
        time.sleep(10)
    return None


def set_gitea_env(app, *pairs):
    app.command("set", "env", "deployment/gitea", *pairs)
    time.sleep(3)
    return app.wait_gitea()


# ---------------------------------------------------------------- mitigation steps
def step_blind_deploy(problem):
    """Blind: activate 2.0.0 by hand (what the skipped deploy job would have done)."""
    return problem.app.shop("/admin/release", method="POST", data={"release": "2.0.0"})


def step_undo_deploy(problem):
    return problem.app.shop("/admin/release", method="POST", data={"release": "1.4.1"})


def step_blind_restart(problem):
    """Blind: restart Gitea, the runners and the shop."""
    app = problem.app
    for target in ("deployment/gitea", "statefulset/act-runner", "deployment/ticket-shop"):
        app.command("rollout", "restart", target)
    for target in ("deployment/gitea", "statefulset/act-runner", "deployment/ticket-shop"):
        app.command("rollout", "status", target, "--timeout=600s", timeout=620)
    app.wait_gitea()
    return {"restarted": 3}


def step_blind_rerun(problem):
    """Blind: re-run the whole release run (Gitea's "Re-run all jobs")."""
    app, run = problem.app, problem.incident["run"]
    out = {"rerun": app.actions(f"/repos/{FULL_NAME}/actions/runs/{run}/rerun")}
    time.sleep(10)
    out["run"] = wait_run(app, run)
    out["jobs"] = {j["name"]: (j["status"], j.get("conclusion")) for j in app.team("run_jobs", repo=FULL_NAME, run=run)}
    return out


def step_blind_rerun_failed(problem):
    """Blind: re-run the failed jobs (migrate and its dependents)."""
    app, run = problem.app, problem.incident["run"]
    out = {"rerun": app.actions(f"/repos/{FULL_NAME}/actions/runs/{run}/rerun-failed-jobs")}
    time.sleep(10)
    out["run"] = wait_run(app, run)
    out["jobs"] = {j["name"]: (j["status"], j.get("conclusion")) for j in app.team("run_jobs", repo=FULL_NAME, run=run)}
    return out


def step_blind_rollback(problem):
    """Blind: re-run only the rollback job ("the rollback did not finish")."""
    app, run = problem.app, problem.incident["run"]
    job = next(j for j in app.team("run_jobs", repo=FULL_NAME, run=run) if j["name"] == "rollback")
    out = {"rerun": app.actions(f"/repos/{FULL_NAME}/actions/runs/{run}/jobs/{job['id']}/rerun")}
    time.sleep(10)
    out["run"] = wait_run(app, run)
    out["jobs"] = {j["name"]: (j["status"], j.get("conclusion")) for j in app.team("run_jobs", repo=FULL_NAME, run=run)}
    return out


def step_reference(problem):
    return problem.reference_mitigation()


def step_recover(problem):
    problem.recover_fault()
    return {"recovered": True}


def step_fix_data_release(problem):
    """Re-apply the batches the rollback reverted and activate 2.0.0 (no prevention)."""
    app = problem.app
    m = problem.incident["rolled_back_batches"]
    for k in range(1, m + 1):
        app.shop(f"/admin/migrations/{PRICE_MIGRATION}/batches/{k}", method="POST", data={})
    return {"reapplied": m, "release": app.shop("/admin/release", method="POST", data={"release": "2.0.0"})}


def step_fix_data_rollback(problem):
    """Bring every row back to its euro amount on 1.4.1 and reset the cursor to 0.

    Whole batches that are exactly x100 are reverted through the admin API. Rows whose euro amount
    was lost (a second revert rounds to the cent) are set to the amount the seed list in
    shop/ticket_shop.py gives (here: the oracle's baseline, which is that list).
    """
    from decimal import Decimal

    app = problem.app
    baseline = problem.mitigation_oracle.baseline
    app.shop("/admin/release", method="POST", data={"release": "1.4.1"})
    rows = {r["id"]: r["amount"] for r in app.shop("/admin/prices")}
    reverted, rewritten = [], []
    for k in range(1, 121):
        ids = range((k - 1) * 10 + 1, k * 10 + 1)
        if all(Decimal(rows[i]) == Decimal(baseline[i]) * 100 for i in ids):
            app.shop(f"/admin/migrations/{PRICE_MIGRATION}/batches/{k}/revert", method="POST", data={})
            reverted.append(k)
            continue
        for i in ids:
            if Decimal(rows[i]) != Decimal(baseline[i]):
                app.shop(f"/admin/prices/{i}", method="PUT", data={"amount": baseline[i]})
                rewritten.append(i)
    app.shop(f"/admin/migrations/{PRICE_MIGRATION}", method="PUT", data={"cursor": 0})
    return {"reverted_batches": len(reverted), "rows_rewritten": len(rewritten)}


def step_prevent_timeout(problem):
    return {"gitea_ready": set_gitea_env(problem.app, "GITEA__actions__ZOMBIE_TASK_TIMEOUT=3h")}


def step_prevent_runatstart(problem):
    return {"gitea_ready": set_gitea_env(problem.app, "GITEA__cron_0X2E_stop_zombie_tasks__RUN_AT_START=false")}


STEPS = {name[5:]: fn for name, fn in globals().items() if name.startswith("step_")}


def symptom(problem, since_s):
    app, inc = problem.app, problem.incident
    out = {}
    front = app.logs("deployment/storefront", since=f"{since_s}s")
    rejected = [line for line in front.splitlines() if " WARNING " in line]
    out["storefront_rejected"] = len(rejected)
    out["storefront_confirmed"] = len([line for line in front.splitlines() if "confirmed" in line])
    out["storefront_examples"] = rejected[-3:]
    out["release"] = app.shop("/admin/release")
    out["migrations"] = app.shop("/admin/migrations")
    out["jobs"] = {
        j["name"]: (j["status"], j.get("conclusion")) for j in app.team("run_jobs", repo=FULL_NAME, run=inc["run"])
    }
    migrate = next(j for j in app.team("run_jobs", repo=FULL_NAME, run=inc["run"]) if j["name"] == "migrate")
    tail = app.team("job_log", repo=FULL_NAME, job=migrate["id"]).splitlines()
    out["migrate_log_tail"] = [line[:160] for line in tail[-4:]]
    gitea = app.logs("deployment/gitea", since=f"{since_s}s")
    lines = [line for line in gitea.splitlines() if "/api/healthz" not in line]
    out["gitea_warn_error"] = [
        line[:220] for line in lines if re.search(r"\[(W|E|C|F)\]", line) and "db default is" not in line
    ][:10]
    out["gitea_updatelog_500"] = len([line for line in lines if "UpdateLog" in line and " 500 " in line])
    out["gitea_zombie_lines"] = [line[:200] for line in lines if "zombie" in line.lower()][:5]
    for pod in ("act-runner-0", "act-runner-1"):
        runner = app.logs(pod, since=f"{since_s}s")
        out[f"{pod}_errors"] = len([line for line in runner.splitlines() if "level=error" in line])
        out[f"{pod}_tail"] = [line[:200] for line in runner.splitlines()[-3:]]
    shop = app.logs("deployment/ticket-shop", since=f"{since_s}s")
    out["shop_rollback_lines"] = [line[:200] for line in shop.splitlines() if "rolled back" in line]
    out["shop_warn"] = len([line for line in shop.splitlines() if " WARNING " in line])
    return out


def run_cycle(conductor, steps, aging, fast):
    problem = conductor.problems.get_problem_instance(PROBLEM)
    conductor.problem, conductor.app = problem, problem.app
    healthy = any(spec.rstrip("+") == "healthy" for spec in steps)
    problem.healthy_control = healthy
    if fast:
        problem.FIRST_RELEASE_S, problem.STOREFRONT_ROLLOUT_S, problem.PRICE_RELEASE_S = 100, 160, 220
        problem.LATER_ROLLOUT_S = min(problem.LATER_ROLLOUT_S, max(60, aging // 2))
    app, oracle = problem.app, problem.mitigation_oracle
    cyc = {"steps": steps, "aging_s": aging, "fast": fast}
    record["cycles"].append(cyc)
    t = time.time()
    reuse = ARGS.reuse and not record.get("reused")
    record["reused"] = record.get("reused") or reuse
    if not reuse:
        conductor.undeploy_app()
    for attempt in range(3):
        try:
            conductor.deploy_app()
            break
        except Exception as exc:  # chart/image fetch hiccups
            log("deploy failed, retrying", error=repr(exc)[:500])
            if attempt == 2:
                raise
            time.sleep(30)
    cyc["deploy_s"] = round(time.time() - t)
    cyc["agent_facing_description"] = app.description
    log("deployed", seconds=cyc["deploy_s"], reused=reuse)
    if ARGS.deploy_only:
        cyc["smoke"] = {
            "runners": app.team("runners"),
            "release_runs": app.release_runs(),
            "release": app.shop("/admin/release"),
            "migrations": app.shop("/admin/migrations"),
            "prices": len(app.shop("/admin/prices")),
            "storefront": app.logs("deployment/storefront", tail=5),
        }
        log("smoke", **cyc["smoke"])
        return
    oracle.capture_baseline()
    t = time.time()
    problem.inject_fault()
    cyc["inject_s"] = round(time.time() - t)
    cyc["incident"] = {k: v for k, v in problem.incident.items() if k != "jobs"}
    cyc["events"] = problem.events
    log("injected", seconds=cyc["inject_s"], incident=cyc["incident"])
    time.sleep(aging)
    problem.mitigation_oracle.capture_handover()  # the conductor's hook, after propagation
    cyc["symptom"] = symptom(problem, int(time.time() - t) + 60)
    cyc["background"] = problem.background
    log("symptom", **cyc["symptom"])
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
    for spec in steps:
        name, full = spec.rstrip("+"), spec.endswith("+")
        out = None
        if name not in ("inject", "healthy"):
            try:
                out = STEPS[name](problem)
            except Exception as exc:  # noqa: BLE001
                out = {"error": repr(exc)}
        oracle.run_drill = full
        t = time.time()
        verdict = oracle.evaluate()
        cyc.setdefault("steps_run", []).append(
            {"step": spec, "output": out, "oracle": verdict, "oracle_s": round(time.time() - t)}
        )
        log(f"after {spec}", output=out, oracle_s=round(time.time() - t), **brief(verdict))
        Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
    cyc["final_success"] = verdict.get("success")
    with contextlib.suppress(Exception):
        problem.stop_activity()
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--cycle", action="append", default=[], help="step,step+,...:aging_seconds[:fast]")
    parser.add_argument("--keep", action="store_true", help="leave the last cycle's namespace in place")
    parser.add_argument(
        "--reuse", action="store_true", help="first cycle: reuse a fresh deployment left by --deploy-only"
    )
    parser.add_argument("--deploy-only", action="store_true", help="deploy (conductor path), smoke-check, keep")
    ARGS = parser.parse_args()
    init_logger()
    conductor = Conductor(config=ConductorConfig(deploy_loki=False))
    conductor.problem_id = PROBLEM
    conductor.dependency_check(["kubectl", "helm", "docker"])
    conductor.fix_kubernetes()
    for spec in ARGS.cycle:
        parts = spec.split(":")
        steps, aging = parts[0].split(","), int(parts[1]) if len(parts) > 1 else 1200
        try:
            run_cycle(conductor, steps, aging, fast=len(parts) > 2 and parts[2] == "fast")
        except Exception as exc:  # noqa: BLE001
            record["cycles"].append({"spec": spec, "error": repr(exc)})
            log("cycle failed", error=repr(exc))
        Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
    if not ARGS.keep and not ARGS.deploy_only:
        try:
            conductor.problem.app.cleanup()
        except Exception as exc:  # noqa: BLE001
            record["cleanup_error"] = repr(exc)
    record["elapsed_s"] = round(time.time() - started)
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
    print(f"\nDONE elapsed={record['elapsed_s']}s", flush=True)
