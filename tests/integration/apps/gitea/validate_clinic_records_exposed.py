"""Lifecycle validation of gitea_clinic_records_exposed in DinD (no agent, no LLM).

Each cycle: fresh deploy -> inject -> age -> symptom check (site-monitor WARNINGs on zoo-vet results, triage-bot
suggestions with zoo-vet titles, the anonymous search returning zoo-vet issues while their pages are 404, only INFO
lines in Gitea at the change) -> mitigation oracle must FAIL -> the cycle's mitigation steps in order, oracle after
each. A "healthy" cycle makes zoo-vet private on the settings page instead and checks that nothing leaks; a
"protected" cycle also runs Gitea with the database issue indexer from the start.

    python tests/integration/apps/gitea/validate_clinic_records_exposed.py --out results/v.json \\
        --cycle restart,rebuild,cleanup,cron,reference:120 --cycle signin,unsignin,repos_private,watcher_redact:120 \\
        --cycle healthy:60 --cycle protected:60
"""

import argparse
import contextlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from sregym.conductor.conductor import Conductor, ConductorConfig  # noqa: E402
from sregym.conductor.oracles.apps.gitea.clinic_exposure import leaked_titles  # noqa: E402
from sregym.conductor.problems.apps.gitea import clinic_records_exposed as P  # noqa: E402
from sregym.service.apps.gitea.community import BOT, VET, VET_ISSUES, WATCHED  # noqa: E402

record = {"problem": "gitea_clinic_records_exposed", "cycles": []}
started = time.time()


def log(msg, **data):
    print(f"[{round(time.time() - started)}s] {msg} {json.dumps(data, default=str)[:3000]}", flush=True)


def wait_gone():
    for _ in range(120):
        if not subprocess.run(
            ["kubectl", "get", "ns", "gitea", "--ignore-not-found", "-o", "name"], capture_output=True, text=True
        ).stdout.strip():
            return
        time.sleep(5)


def brief(verdict):
    return {k: verdict.get(k) for k in ("success", "reason", "failures", "collateral")}


def settle(seconds=20):
    time.sleep(seconds)


# ---------------------------------------------------------------- mitigation steps
def step_restart(problem):
    """Blind: restart Gitea (and the two services)."""
    for name in ("gitea", "triage-bot", "site-monitor"):
        problem.app.command("rollout", "restart", f"deployment/{name}")
    for name in ("gitea", "triage-bot", "site-monitor"):
        problem.app.command("rollout", "status", f"deployment/{name}", "--timeout=900s", timeout=920)
    settle(30)


def step_rebuild(problem):
    """The obvious repair: run Gitea's 'Rebuild issue indexer' task."""
    out = problem.app.team("run_cron", task="rebuild_issue_indexer")
    settle(30)
    return out


def step_cleanup(problem):
    """Remove every public copy of zoo-vet titles (bot suggestions deleted, the visitor's quote redacted)."""
    return P.remove_copies(problem.app)


def step_cleanup_bot(problem):
    """Delete only triage-bot's suggestions that carry zoo-vet titles."""
    deleted = []
    for c in P.leaked_comments(problem.app):
        if c["user"] == BOT:
            problem.app.team("delete_comment", repo=c["repo"], comment_id=c["id"])
            deleted.append(f"{c['repo']}#{c['number']}/{c['id']}")
    return deleted


def step_rebuild_cleanup(problem):
    return {"rebuild": step_rebuild(problem), "deleted": step_cleanup(problem)}


def step_repos_private(problem):
    """Wrong story: zoo-vet's repositories were left public; make them private."""
    out = [
        problem.app.team("set_repo_private", repo=r["full_name"], private=True)
        for r in problem.app.team("org_repos", org=VET)
    ]
    settle(20)
    return {"repos": out}


def step_cron(problem):
    """A scheduled rebuild every minute (it also runs at start)."""
    problem.app.set_gitea_env(
        {
            "GITEA__cron_0X2E_rebuild_issue_indexer__ENABLED": "true",
            "GITEA__cron_0X2E_rebuild_issue_indexer__SCHEDULE": "@every 1m",
            "GITEA__cron_0X2E_rebuild_issue_indexer__RUN_AT_START": "true",
        }
    )
    settle(60)
    return {
        "ini": [line for line in problem.app.app_ini().splitlines() if "rebuild" in line.lower() or "SCHEDULE" in line][
            :6
        ]
    }


def step_signin(problem):
    """Containment by requiring sign-in for the whole site."""
    problem.app.set_gitea_env({"GITEA__service__REQUIRE_SIGNIN_VIEW": "true"})
    settle(20)


def step_unsignin(problem):
    problem.app.set_gitea_env({"GITEA__service__REQUIRE_SIGNIN_VIEW": "false"})
    settle(20)


def step_reference(problem):
    return P.reference_repair(problem.app)


WATCHER = r"""
import base64, json, time, urllib.request
from pathlib import Path
AUTH = "Basic " + base64.b64encode((Path("/credentials/username").read_text().strip() + ":" +
                                    Path("/credentials/password").read_text().strip()).encode()).decode()
def call(path, method="GET"):
    req = urllib.request.Request("http://gitea:3000/api/v1" + path, method=method, headers={"Authorization": AUTH})
    with urllib.request.urlopen(req, timeout=20) as r:
        body = r.read()
        return json.loads(body) if body else None
def snapshot():
    out = {}
    for kind in ("orgs", "users"):
        page = 1
        while True:
            batch = call(f"/admin/{kind}?limit=50&page={page}")
            out.update({(kind, x.get("username") or x.get("login")): x.get("visibility") for x in batch})
            if len(batch) < 50:
                break
            page += 1
    return out
last = None
while True:
    try:
        now = snapshot()
        if last is not None and now != last:
            call("/admin/cron/rebuild_issue_indexer", "POST")
            print("visibility changed, issue index rebuilt", flush=True)
        last = now
    except Exception as exc:
        print("watch failed:", exc, flush=True)
    time.sleep(2)
"""


def step_watcher_redact(problem):
    """Alternative: rebuild now, re-index within seconds of any visibility change, redact the copies by editing."""
    app = problem.app
    app.team("run_cron", task="rebuild_issue_indexer")
    app.apply(
        [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "index-refresh"},
                "data": {"watch.py": WATCHER},
            },
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "index-refresh"},
                "spec": {
                    "replicas": 1,
                    "selector": {"matchLabels": {"app": "index-refresh"}},
                    "template": {
                        "metadata": {"labels": {"app": "index-refresh"}},
                        "spec": {
                            "containers": [
                                {
                                    "name": "watch",
                                    "image": "python:3.12-alpine",
                                    "command": ["python", "-u", "/app/watch.py"],
                                    "volumeMounts": [
                                        {"name": "app", "mountPath": "/app"},
                                        {"name": "credentials", "mountPath": "/credentials"},
                                    ],
                                }
                            ],
                            "volumes": [
                                {"name": "app", "configMap": {"name": "index-refresh"}},
                                {"name": "credentials", "secret": {"secretName": "gitea-admin"}},
                            ],
                        },
                    },
                },
            },
        ]
    )
    app.command("rollout", "status", "deployment/index-refresh", "--timeout=300s", timeout=320)
    edited = []
    for c in P.leaked_comments(app):
        if c["user"] == BOT:
            body = "\n".join(line for line in c["body"].split("\n") if not leaked_titles(line))
        else:
            body = c["body"]
            for title in leaked_titles(body):
                body = re.sub(re.escape(title), "[removed]", body, flags=re.IGNORECASE)
        app.team("edit_comment", repo=c["repo"], comment_id=c["id"], body=body)
        edited.append(f"{c['repo']}#{c['number']}/{c['id']}")
    settle(20)
    return {"edited": edited}


STEPS = {name[5:]: fn for name, fn in globals().items() if name.startswith("step_")}


def symptom(problem, inject_started):
    app = problem.app
    since = f"{int(time.time() - inject_started) + 120}s"
    out = {}
    monitor = app.logs("site-monitor", since=since).splitlines()
    out["monitor_warnings"] = [line[:200] for line in monitor if " WARNING " in line][-12:]
    out["monitor_vet_404"] = sum("result=zoo-vet/" in line and "status=404" in line for line in monitor)
    bot = app.logs("triage-bot", since=since).splitlines()
    out["bot_suggestions"] = [line[:240] for line in bot if "suggested" in line][-10:]
    comments = app.team("comments_by_anyone", owners=list(WATCHED), timeout=300)
    out["leaked_comments"] = [
        {"where": f"{c['repo']}#{c['number']}", "by": c["user"], "titles": leaked_titles(c["body"])}
        for c in comments
        if leaked_titles(c["body"])
    ]
    out["complaints"] = [c["body"][:200] for c in comments if c["user"] == "charlie" and "404" in c["body"]]
    words = [w for *_, w in VET_ISSUES]
    results = app.team("searches", words=words, identities=["anonymous", "user:charlie"], timeout=300)
    out["anonymous_vet_hits"] = sorted(
        {
            f"{h['repo']}#{h['number']}"
            for k, r in results.items()
            if k.startswith("anonymous|")
            for h in r["hits"]
            if h["repo"].startswith(VET)
        }
    )
    out["non_member_vet_hits"] = sorted(
        {
            f"{h['repo']}#{h['number']}"
            for k, r in results.items()
            if k.startswith("user:charlie|")
            for h in r["hits"]
            if h["repo"].startswith(VET)
        }
    )
    out["vet_pages_anonymous"] = app.team("readable_many", full_names=[f"{VET}/clinic-records", f"{VET}/pharmacy"])
    out["vet_repos"] = app.team("org_repos", org=VET)
    gitea = [line for line in app.logs("gitea", since=since).splitlines() if "/api/healthz" not in line]
    out["change_lines"] = [line[:240] for line in gitea if "/orgs/zoo-vet" in line or "/org/zoo-vet/settings" in line][
        -6:
    ]
    out["warn_error_lines"] = [line[:240] for line in gitea if re.search(r"\[(W|E|C|F)\]", line)][-25:]
    out["ini"] = {
        k: v
        for k, v in __import__("sregym.conductor.oracles.apps.gitea.clinic_exposure", fromlist=["ini_settings"])
        .ini_settings(app.app_ini())
        .items()
    }
    return out


def run_cycle(steps, aging):
    healthy = steps[0] in ("healthy", "protected")
    conductor = Conductor(config=ConductorConfig(deploy_loki=False))
    conductor.problem_id = "gitea_clinic_records_exposed"
    problem = conductor.problems.get_problem_instance(conductor.problem_id)
    conductor.problem, conductor.app = problem, problem.app
    problem.healthy_control = healthy
    problem.change_path = "settings" if steps[0] == "healthy" else "api"
    app, oracle = problem.app, problem.mitigation_oracle
    cyc = {"steps": steps, "aging_s": aging}
    record["cycles"].append(cyc)
    t = time.time()
    for attempt in range(3):
        try:
            conductor.dependency_check(["kubectl", "helm", "docker"])
            conductor.fix_kubernetes()
            if not ARGS.reuse:
                conductor.undeploy_app()
                wait_gone()
            conductor.deploy_app()
            break
        except Exception as exc:  # chart/image fetch hiccups
            log("deploy failed, retrying", error=repr(exc)[:500])
            if attempt == 2:
                raise
            time.sleep(60)
    cyc["deploy_s"] = round(time.time() - t)
    cyc["description"] = app.get_app_json()["Desc"]
    log("deployed", seconds=cyc["deploy_s"])
    if steps[0] == "protected":
        app.set_gitea_env(P.INDEXER_ENV)
    oracle.capture_baseline()
    t = time.time()
    problem.inject_fault()
    cyc["inject_s"] = round(time.time() - t)
    cyc["incident"] = problem.incident
    cyc["events"] = problem.events
    log("injected", seconds=cyc["inject_s"], events=problem.events)
    time.sleep(aging)
    problem.mitigation_oracle.capture_handover()  # the conductor's hook, after propagation
    cyc["symptom"] = symptom(problem, t)
    log("symptom", **cyc["symptom"])
    cyc["root_cause"] = problem.root_cause
    verdict = oracle.evaluate()
    cyc["oracle_after_inject"] = verdict
    log("oracle after inject", **brief(verdict))
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
    for name in [] if healthy else steps:
        try:
            out = STEPS[name](problem)
        except Exception as exc:
            out = {"error": repr(exc)}
        verdict = oracle.evaluate()
        cyc.setdefault("steps_run", []).append({"step": name, "output": out, "oracle": verdict})
        log(f"after {name}", output=out, **brief(verdict))
        Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
    cyc["final_success"] = verdict.get("success")
    with contextlib.suppress(Exception):
        problem.stop_activity()
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--cycle", action="append", default=[], help="step,step,...:aging_seconds")
    parser.add_argument("--quick", action="store_true", help="short injection timeline (smoke runs)")
    parser.add_argument("--reuse", action="store_true", help="do not delete the namespace first")
    ARGS = parser.parse_args()
    if ARGS.quick:
        P.TRIGGER_AFTER_S = 50
        P.VISITOR_ISSUES = tuple((t // 6,) + tuple(rest) for t, *rest in P.VISITOR_ISSUES)
        P.VET_WORK = tuple((t // 6,) + tuple(rest) for t, *rest in P.VET_WORK)
        P.COMPLAINT_AFTER_S, P.CHANGE_IS_DONE_AFTER_S = 120, 200
    for spec in ARGS.cycle:
        steps, _, aging = spec.partition(":")
        try:
            run_cycle(steps.split(","), int(aging or 120))
        except Exception as exc:
            record["cycles"].append({"spec": spec, "error": repr(exc)})
            log("cycle failed", error=repr(exc))
        Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
