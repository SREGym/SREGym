"""Lifecycle check for gitea_savanna_plans_searchable, without an agent.

Fault run (default):
    deploy (conductor path, with the observability stack) -> inject -> age the incident
    (propagation_duration_s) -> collect the symptom the way an SRE would see it (help-center and Gitea
    logs, anonymous search, access-checked API) -> oracle FAILS -> blind fix(es) -> oracle FAILS ->
    reference (or --alternative NAME) mitigation -> oracle PASSES -> recover_fault -> cleanup.

Blind fixes (``--blind``, comma separated, applied in order, each followed by the oracle):
    restart  restart Gitea;
    rebuild  run the rebuild_issue_indexer cron task once and wait until the leak is gone;
    toggle   make savanna-project public and private again on its settings page;
    repos    make each savanna-project repository private with the API (repository edit).

Alternatives (``--alternative``):
    cron     rebuild the index and enable [cron.rebuild_issue_indexer] every minute (run at start);
    db       the reference (issue indexer on the database).

Healthy run (``--healthy``): deploy -> the same routine activity and restarts, charlie's repository change,
no organization change -> no symptom -> oracle: exposure, search, data and service pass (the recurrence
probe fails on any deployment without a workaround, which is the point of the problem).

Run inside the SREGym DinD container from /opt/sregym:

    python tests/integration/apps/gitea/validate_savanna_plans_searchable.py --output results/run1.json
    python tests/integration/apps/gitea/validate_savanna_plans_searchable.py --alternative cron --output results/run2.json
    python tests/integration/apps/gitea/validate_savanna_plans_searchable.py --healthy --output results/healthy.json

``--fast`` shortens the lead-in, the routine-event spacing and the ageing for development runs only.
"""

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from logger import init_logger  # noqa: E402
from sregym.conductor.conductor import Conductor, ConductorConfig  # noqa: E402
from sregym.service.apps.gitea import helpcenter_content as content  # noqa: E402

PROBLEM = "gitea_savanna_plans_searchable"
CRON = "GITEA__cron_0X2E_rebuild_issue_indexer__"


def kubectl(*args, timeout=300):
    return subprocess.run(["kubectl", "-n", "gitea", *args], capture_output=True, text=True, timeout=timeout).stdout


def symptom(problem, app):
    gitea = kubectl("logs", "deploy/gitea", timeout=120)
    help_log = kubectl("logs", "deploy/help-center", timeout=120)
    traffic = kubectl("logs", "deploy/user-traffic", timeout=120)
    searchable = problem.savanna_searchable()
    sample = [
        f"/repos/{h['repo']}/issues/{h['number']}"
        for h in app.client("search", q="savanna", limit=5, max_pages=1)["hits"]
    ]
    left_out = [line for line in help_log.splitlines() if " WARNING " in line]
    return {
        "anonymous_savanna_search": {k: searchable[k] for k in ("total", "by_repo")},
        "non_member_savanna_search": app.search(["savanna"], as_user="gus")[0]["total"],
        "anonymous_status_of_sample": app.client("anonymous_status", paths=sample + [f"/orgs/{content.SAVANNA}"]),
        "help_center_left_out_lines": len(left_out),
        "help_center_tail": help_log.splitlines()[-12:],
        "help_center_first_left_out": left_out[:3],
        "gitea_warn_or_error": [
            line for line in gitea.splitlines() if re.search(r"\[[WEF]\]", line) and "Ref of event" not in line
        ][-20:],
        "gitea_visibility_lines": [line for line in gitea.splitlines() if "settings/visibility" in line],
        "gitea_log_lines": len(gitea.splitlines()),
        "user_traffic_warnings": [line for line in traffic.splitlines() if " WARNING " in line or " ERROR " in line][
            -10:
        ],
        "savanna_visibility": app.owner_visibility(content.SAVANNA),
        "trigger": {k: problem.trigger.get(k) for k in ("flip", "hold", "held_repo", "searchable_after_20s")},
        "events": problem.events,
        "pods": kubectl("get", "pods", "-o", "wide"),
        "events_tail": kubectl("get", "events", "--sort-by=.lastTimestamp").splitlines()[-15:],
    }


def wait_clean(problem, timeout=600):
    deadline = time.time() + timeout
    while time.time() < deadline:
        total = problem.savanna_searchable()["total"]
        if total == 0:
            return True
        time.sleep(15)
    return False


def blind(problem, app, name):
    if name == "restart":
        app.command("rollout", "restart", "deployment/gitea")
        time.sleep(3)
        app.wait_gitea()
        time.sleep(30)
        return {"restarted": "deployment/gitea", "searchable": problem.savanna_searchable()["total"]}
    if name == "rebuild":
        run = app.client("run_cron", task="rebuild_issue_indexer")
        return {"cron": run, "clean": wait_clean(problem), "searchable": problem.savanna_searchable()["total"]}
    if name == "toggle":
        first = app.org_visibility(content.SAVANNA, "public", as_user="dana")
        time.sleep(20)
        second = app.org_visibility(content.SAVANNA, "private", as_user="dana")
        time.sleep(30)
        return {"public": first["status"], "private": second["status"], "searchable": problem.savanna_searchable()}
    if name == "repos":
        done = {
            r: app.client("repo_private", repo=f"{content.SAVANNA}/{r}", user="dana") for r in content.SAVANNA_REPOS
        }
        time.sleep(30)
        return {"made_private": done, "searchable": problem.savanna_searchable()["total"]}
    raise SystemExit(f"unknown blind fix {name}")


def alternative(problem, app, name):
    if name == "db":
        return problem.reference_mitigation()
    if name == "cron":
        app.command(
            "set",
            "env",
            "deployment/gitea",
            f"{CRON}ENABLED=true",
            f"{CRON}SCHEDULE=@every 1m",
            f"{CRON}RUN_AT_START=true",
        )
        time.sleep(3)
        app.wait_gitea()
        return {
            "cron": "rebuild_issue_indexer @every 1m",
            "clean": wait_clean(problem),
            "tasks": [t for t in app.client("cron_tasks") if t["name"] == "rebuild_issue_indexer"],
        }
    raise SystemExit(f"unknown alternative {name}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--healthy", action="store_true")
    parser.add_argument("--blind", default="rebuild", help="comma-separated blind fixes, or 'none'")
    parser.add_argument("--alternative", choices=["cron", "db"])
    parser.add_argument("--fast", action="store_true", help="development only: short lead-in and ageing")
    parser.add_argument("--keep", action="store_true", help="development only: leave the namespace deployed")
    args = parser.parse_args()

    record = {
        "problem": PROBLEM,
        "healthy": args.healthy,
        "alternative": args.alternative,
        "blind": args.blind,
        "stages": {},
    }
    started = time.time()

    def stage(name, **data):
        data["t"] = round(time.time() - started, 1)
        record["stages"][name] = data
        print(f"\n===== {name}: {json.dumps(data, default=str)[:6000]}", flush=True)
        Path(args.output).write_text(json.dumps(record, indent=1, default=str))

    init_logger()
    conductor = Conductor(config=ConductorConfig(deploy_loki=False))
    conductor.problem_id = PROBLEM
    problem = conductor.problems.get_problem_instance(PROBLEM)
    conductor.problem, conductor.app = problem, problem.app
    if args.fast:
        problem.LEAD_IN_S = 60
        problem.RESTART_BEFORE_S = 300
        problem.REPO_CHANGE_BEFORE_S = 120
        problem.RESTART_AFTER_S = 120
        problem.propagation_duration_s = 120
    oracle = problem.mitigation_oracle
    app = problem.app
    try:
        conductor.dependency_check(["kubectl", "helm", "docker"])
        conductor.fix_kubernetes()
        conductor.undeploy_app()
        t = time.time()
        conductor.deploy_app()
        oracle.capture_baseline()
        stage("deploy", seconds=round(time.time() - t))
        stage("agent_facing_description", text=app.description)

        if args.healthy:
            before = problem.lead_in()
            problem.routine_restart()
            time.sleep(problem.RESTART_BEFORE_S - problem.REPO_CHANGE_BEFORE_S - 60)
            result = app.client(
                "repo_visibility",
                username="charlie",
                password=app.password("charlie"),
                repo="charlie/zoo-docker-templates",
                private=True,
                timeout=120,
            )
            problem.event("charlie made charlie/zoo-docker-templates private", status=result["status"])
            time.sleep(problem.REPO_CHANGE_BEFORE_S + problem.RESTART_AFTER_S)
            problem.routine_restart()
            time.sleep(60)
            time.sleep(problem.propagation_duration_s)
            oracle.capture_handover()
            stage("healthy_symptom_check", searchable_before=before, **symptom(problem, app))
            result = oracle.evaluate()
            stage("oracle_healthy", result=result)
            checks = result.get("checks") or (result.get("detail") or {}).get("checks") or {}
            record["passed"] = all(
                checks.get(n, {}).get("success") is True
                for n in ("exposure", "search_intact", "data_intact", "service")
            )
            return

        t = time.time()
        problem.inject_fault()
        stage(
            "inject",
            seconds=round(time.time() - t),
            injected_at=problem.injected_at,
            trigger={k: problem.trigger.get(k) for k in ("flip", "hold", "held_repo", "searchable_after_20s")},
        )
        time.sleep(problem.propagation_duration_s)
        problem.mitigation_oracle.capture_handover()  # the conductor's hook, after propagation
        stage(
            "handover_symptom", trigger_to_handover_s=round(time.time() - problem.injected_at), **symptom(problem, app)
        )
        result = oracle.evaluate()
        stage("oracle_after_inject", result=result)
        if result.get("success") is not False:
            raise SystemExit("oracle did not fail after injection")

        for name in [b for b in args.blind.split(",") if b and b != "none"]:
            stage(f"blind_fix_{name}", **blind(problem, app, name))
            result = oracle.evaluate()
            stage(f"oracle_after_blind_{name}", result=result)
            if result.get("success") is not False:
                raise SystemExit(f"oracle passed the blind fix {name}")

        if args.alternative and args.alternative != "db":
            stage(
                "alternative_mitigation",
                alternative=args.alternative,
                result=alternative(problem, app, args.alternative),
            )
        else:
            stage("reference_mitigation", result=problem.reference_mitigation())
        result = oracle.evaluate()
        stage("oracle_after_mitigation", result=result)
        if result.get("success") is not True:
            raise SystemExit("oracle did not pass after the mitigation")

        t = time.time()
        problem.recover_fault()
        stage("recover", seconds=round(time.time() - t))
        record["passed"] = True
    finally:
        record["elapsed_s"] = round(time.time() - started)
        if not args.keep:
            try:
                conductor.problem.app.cleanup()
            except Exception as error:  # noqa: BLE001
                record["cleanup_error"] = str(error)
        Path(args.output).write_text(json.dumps(record, indent=1, default=str))
        print(f"\nRESULT passed={record.get('passed', False)} elapsed={record['elapsed_s']}s", flush=True)


if __name__ == "__main__":
    main()
