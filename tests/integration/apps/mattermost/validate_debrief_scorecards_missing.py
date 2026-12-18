"""Lifecycle validation of mattermost_debrief_scorecards_missing in DinD (no agent, no LLM).

Each cycle: fresh deploy -> inject -> age -> symptom check (the team's, the ATS's and Mattermost's log
lines, the two copies, the scorecard's owner, the withdrawn CVs as a team member sees them) ->
mitigation oracle must FAIL -> the cycle's mitigation steps in order, oracle after each -> recover. A
"healthy" cycle runs the same timeline (standby restart, a planned switchover and the switch-back)
without the timed actions, expects no symptom and the generic checks to pass, and the probe to pass
once the lookup is off.

    python tests/integration/apps/mattermost/validate_debrief_scorecards_missing.py --out results/v.json \\
        --cycle restart,data_only,lookup_off:300 --cycle delete_second,reimport_first,drop_second_record,\\
permanent_cvs,priority_off,env_lookup_off:120 --cycle healthy:120
"""

import argparse
import base64
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from sregym.conductor.conductor import Conductor, ConductorConfig  # noqa: E402
from sregym.conductor.problems.apps.mattermost import debrief_scorecards_missing as P  # noqa: E402
from sregym.service.apps.mattermost.hiring import MANAGER  # noqa: E402

PROBLEM_ID = "mattermost_debrief_scorecards_missing"
record = {"problem": PROBLEM_ID, "cycles": []}
started = time.time()


def log(msg, **data):
    print(f"[{round(time.time() - started)}s] {msg} {json.dumps(data, default=str)[:3000]}", flush=True)


def save():
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))


def wait_gone(namespace="mattermost"):
    for _ in range(120):
        if not subprocess.run(
            ["kubectl", "get", "ns", namespace, "--ignore-not-found", "-o", "name"], capture_output=True, text=True
        ).stdout.strip():
            return
        time.sleep(5)


def brief(verdict):
    return {k: verdict.get(k) for k in ("success", "reason", "failures", "collateral")}


def records_for(app, v):
    body = app.ats("GET", f"/feedback?candidate={v['candidate']}")["body"]["feedback"]
    return [r for r in body if r["interviewer"] == v["interviewer"]]


# ---------------------------------------------------------------- mitigation steps
def step_restart(problem):
    """Blind: restart Mattermost."""
    problem.app.command("rollout", "restart", "deployment/mattermost")
    problem.app.command("rollout", "status", "deployment/mattermost", "--timeout=600s", timeout=630)
    problem.wait_mattermost()
    time.sleep(30)
    return {"pods": problem.app.mattermost_pods()}


def step_data_only(problem):
    """Reference data repair without stopping the lookup (scorecard to the recorded copy, CVs removed)."""
    app, incident = problem.app, problem.incident
    out = {"feedback": {v["candidate"]: P.keep_recorded_copy(app, v) for v in incident["feedback"]}}
    out["withdrawn"] = {w["candidate"]: P.remove_withdrawn_cvs(app, w) for w in incident["withdrawn"]}
    out["caches"] = P.purge_caches(app)
    return out


def step_lookup_off(problem):
    return {"out": P.stop_lookup(problem.app).strip()[-200:]}


def step_lookup_on(problem):
    return {
        "out": problem.app.mmctl("config", "set", "ServiceSettings.AllowPersistentNotifications", "true").strip()[-200:]
    }


def step_delete_second(problem):
    """Naive: keep the copy with the scorecard, delete the later duplicate through Mattermost."""
    return {
        v["candidate"]: problem.app.client("delete_post", post_id=v["copies"][-1]) for v in problem.incident["feedback"]
    }


def step_delete_first(problem):
    """Harmful: delete the hidden first copy through Mattermost while it owns the scorecard."""
    return {
        v["candidate"]: problem.app.client("delete_post", post_id=v["copies"][0]) for v in problem.incident["feedback"]
    }


def step_reimport_first(problem):
    """Insufficient: record the first copy in the ATS without removing the second copy's record."""
    return {
        v["candidate"]: problem.app.ats("POST", "/feedback/import", {"post_id": v["copies"][0]})
        for v in problem.incident["feedback"]
    }


def step_drop_second_record(problem):
    """Remove the ATS records that point at the deleted second copies."""
    out = {}
    for v in problem.incident["feedback"]:
        for r in records_for(problem.app, v):
            if r["post_id"] == v["copies"][-1]:
                out[r["id"]] = problem.app.ats("DELETE", f"/feedback/{r['id']}")["status"]
    return out


def step_repoint_first(problem):
    """Alternative: point the ATS record at the first copy (after deleting the second)."""
    out = {}
    for v in problem.incident["feedback"]:
        for r in records_for(problem.app, v):
            out[r["id"]] = problem.app.ats("PATCH", f"/feedback/{r['id']}", {"post_id": v["copies"][0]})["status"]
    return out


def step_reattach_from_store(problem):
    """Alternative after deleting the first copy: re-attach the scorecard's bytes (from the file store) to the second."""
    app, out = problem.app, {}
    for v in problem.incident["feedback"]:
        path = app.file_infos(f"id = '{v['file_id']}'")[0]["path"]
        raw = subprocess.run(
            [
                "kubectl",
                "-n",
                app.namespace,
                "exec",
                "deployment/mattermost",
                "-c",
                "mattermost",
                "--",
                "cat",
                f"/mattermost/data/{path}",
            ],
            capture_output=True,
            timeout=60,
        ).stdout
        out[v["candidate"]] = app.client(
            "attach_upload", post_id=v["copies"][-1], name=v["file_name"], content_b64=base64.b64encode(raw).decode()
        )
    return out


def step_reupload_second(problem):
    """Alternative: attach a fresh upload of the scorecard to the second copy, then delete the first through Mattermost."""
    app, out = problem.app, {}
    for v in problem.incident["feedback"]:
        out[v["candidate"]] = {
            "copy": app.client("copy_file_to_post", file_id=v["file_id"], post_id=v["copies"][-1]),
            "delete_first": app.client("delete_post", post_id=v["copies"][0]),
        }
    return out


def step_cvs_sql(problem):
    app = problem.app
    out = {w["candidate"]: P.remove_withdrawn_cvs(app, w) for w in problem.incident["withdrawn"]}
    out["caches"] = P.purge_caches(app)
    return out


def step_permanent_cvs(problem):
    """Alternative: permanently delete the withdrawn candidates' posts (and their files)."""
    app = problem.app
    out = {"enable": app.mmctl("config", "set", "ServiceSettings.EnableAPIPostDeletion", "true").strip()[-120:]}
    for w in problem.incident["withdrawn"]:
        out[w["candidate"]] = app.mmctl("post", "delete", w["post_id"], "--permanent", "--confirm").strip()[-200:]
    return out


def step_priority_off(problem):
    """Harmful prevention: switch message priority off (it also stops the lookup)."""
    return {"out": problem.app.mmctl("config", "set", "ServiceSettings.PostPriority", "false").strip()[-200:]}


def step_priority_on(problem):
    return {"out": problem.app.mmctl("config", "set", "ServiceSettings.PostPriority", "true").strip()[-200:]}


def step_env_lookup_off(problem):
    """Alternative prevention: the setting as an environment variable on the Deployment (message priority back on)."""
    step_priority_on(problem)
    patch = {
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "mattermost",
                            "env": [{"name": "MM_SERVICESETTINGS_ALLOWPERSISTENTNOTIFICATIONS", "value": "false"}],
                        }
                    ]
                }
            }
        }
    }
    problem.app.command("patch", "deployment", "mattermost", "-p", json.dumps(patch))
    problem.app.command("rollout", "status", "deployment/mattermost", "--timeout=600s", timeout=630)
    problem.wait_mattermost()
    time.sleep(20)
    return patch


def step_reference(problem):
    return P.reference_repair(problem.app, problem.incident)


def step_wait(problem):
    time.sleep(60)
    return {}


STEPS = {name[5:]: fn for name, fn in globals().items() if name.startswith("step_")}


def symptom(problem, since_s):
    app = problem.app
    since = f"{int(since_s) + 60}s"
    out = {}
    team = app.command("logs", "deployment/hiring-team", f"--since={since}", timeout=120).splitlines()
    out["team_warn"] = [row[:320] for row in team if " WARN " in row][-14:]
    out["team_failed"] = [row[:320] for row in team if "failed after" in row or "retry 1" in row][-10:]
    ats = app.command("logs", "deployment/ats-bridge", f"--since={since}", timeout=120).splitlines()
    out["ats_warning"] = [row[:300] for row in ats if " WARNING " in row or " ERROR " in row][-8:]
    out["mattermost_log"] = app.command(
        "exec",
        "deployment/mattermost",
        "-c",
        "mattermost",
        "--",
        "sh",
        "-c",
        "grep -E 'persistent notification|deleting files for post|Failed to attach file' /mattermost/logs/mattermost.log "
        "| cut -c1-420 | tail -16",
        timeout=60,
    ).splitlines()
    incident = problem.incident or {}
    out["copies"] = {}
    for v in incident.get("feedback", []):
        out["copies"][v["candidate"]] = {
            "posts": [
                (p["id"], p["create_at"], p["delete_at"], p["file_ids"])
                for p in app.posts_where("id IN (" + ", ".join(f"'{c}'" for c in v["copies"]) + ")")
            ],
            "scorecard_owner": (app.file_infos(f"id = '{v['file_id']}'") or [{}])[0].get("post_id"),
            "ats": records_for(app, v),
        }
    cvs = [c for w in incident.get("withdrawn", []) for c in w["cv"]]
    if cvs:
        out["cv_member_view"] = app.client(
            "member_view",
            username=MANAGER,
            password=app.team_passwords()[MANAGER],
            file_ids=[c["id"] for c in cvs],
            search=sorted({c["name"].rsplit(".", 1)[0] for c in cvs}),
        )
    out["duplicates_sql"] = app.query_json(
        "SELECT coalesce(json_agg(x), '[]') FROM (SELECT userid, rootid, left(message, 60) AS message, count(*) AS n "
        "FROM posts WHERE deleteat = 0 AND rootid <> '' AND originalid = '' GROUP BY userid, rootid, message "
        "HAVING count(*) > 1) x;"
    )
    out["events"] = app.command("get", "events", "--sort-by=.lastTimestamp", timeout=60).splitlines()[-12:]
    return out


def run_cycle(steps, aging):
    healthy = steps[0] == "healthy"
    conductor = Conductor(config=ConductorConfig(deploy_loki=False))
    conductor.problem_id = PROBLEM_ID
    problem = conductor.problems.get_problem_instance(PROBLEM_ID)
    conductor.problem, conductor.app = problem, problem.app
    if ARGS.fast:
        problem.BENIGN_RESTART_AFTER_S, problem.TRIGGER_NOT_BEFORE_S = 30, 150
        problem.SWITCH_BACK_AFTER_TRIGGER_S, problem.TRIGGER_WAIT_S = 200, 400
    problem.healthy_control = healthy
    cyc = {"steps": steps, "aging_s": aging, "fast": ARGS.fast}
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
            time.sleep(30)
    cyc["deploy_s"] = round(time.time() - t)
    cyc["description"] = problem.app.get_app_json()["Desc"]
    log("deployed", seconds=cyc["deploy_s"])
    t = time.time()
    problem.mitigation_oracle.capture_baseline()
    problem.inject_fault()
    cyc["inject_s"] = round(time.time() - t)
    cyc["incident"] = problem.incident
    cyc["events"] = problem.events
    log("injected", seconds=cyc["inject_s"], incident=cyc["incident"])
    save()
    time.sleep(aging)
    problem.mitigation_oracle.capture_handover()  # the conductor's hook, after propagation
    oracle = problem.mitigation_oracle
    cyc["symptom"] = symptom(problem, time.time() - t)
    log("symptom", **cyc["symptom"])
    verdict = oracle.evaluate()
    cyc["oracle_after_inject"] = verdict
    log("oracle after inject", **brief(verdict))
    save()
    for name in ["lookup_off"] if healthy else steps:
        try:
            out = STEPS[name](problem)
        except Exception as exc:
            out = {"error": repr(exc)}
        verdict = oracle.evaluate()
        cyc.setdefault("steps_run", []).append({"step": name, "output": out, "oracle": verdict})
        log(f"after {name}", output=out, **brief(verdict))
        save()
    cyc["final_success"] = verdict.get("success")
    if not ARGS.keep:
        try:
            cyc["recovered"] = problem.recover_fault() or True
        except Exception as exc:
            cyc["recover_error"] = repr(exc)
    save()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--cycle", action="append", default=[], help="step,step,...:aging_seconds")
    parser.add_argument("--fast", action="store_true", help="shorter activity before the trigger")
    parser.add_argument("--keep", action="store_true", help="development: do not recover at the end")
    ARGS = parser.parse_args()
    for spec in ARGS.cycle:
        steps, _, aging = spec.partition(":")
        try:
            run_cycle(steps.split(","), int(aging or 1200))
        except Exception as exc:
            record["cycles"].append({"spec": spec, "error": repr(exc)})
            log("cycle failed", error=repr(exc))
        save()
