"""Lifecycle validation of mattermost_incident_posts_not_unread in DinD (no agent, no LLM).

Each cycle: fresh deploy -> inject -> age -> symptom check (chat-client WARN lines, Mattermost
WARN/ERROR lines, counters behind the posts, members with negative unread) -> mitigation oracle
must FAIL -> the cycle's mitigation steps in order, oracle after each -> recover. A "healthy"
cycle runs the incident with the bot's status header off and without the switchover, and expects
no symptom and a passing oracle.

    python tests/integration/apps/mattermost/validate_channel_counts.py --out results/v.json \\
        --cycle restart_mattermost,recount_full,reference:1200 --cycle healthy:300
"""

import argparse
import calendar
import json
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from sregym.conductor.conductor import Conductor, ConductorConfig  # noqa: E402
from sregym.conductor.problems.apps.mattermost import channel_counts_unread as P  # noqa: E402

PROBLEM_ID = "mattermost_incident_posts_not_unread"
record = {"problem": PROBLEM_ID, "cycles": []}
started = time.time()


def log(msg, **data):
    print(f"[{round(time.time() - started)}s] {msg} {json.dumps(data, default=str)[:3000]}", flush=True)


def wait_gone(namespace="mattermost"):
    for _ in range(120):
        if not subprocess.run(
            ["kubectl", "get", "ns", namespace, "--ignore-not-found", "-o", "name"], capture_output=True, text=True
        ).stdout.strip():
            return
        time.sleep(5)


def oracle_brief(verdict):
    return {k: verdict.get(k) for k in ("success", "reason", "failures", "collateral")}


# ---------------------------------------------------------------- mitigation steps
def step_restart_mattermost(problem):
    """Blind: restart the Mattermost server."""
    app = problem.app
    app.command("rollout", "restart", "deployment/mattermost")
    app.command("rollout", "status", "deployment/mattermost", "--timeout=600s", timeout=620)
    return {"lost": problem.lost()}


def step_restart_bot(problem):
    """Blind: restart the incident bot."""
    problem.app.command("rollout", "restart", "deployment/incident-bot")
    problem.app.command("rollout", "status", "deployment/incident-bot", "--timeout=300s", timeout=320)
    return {}


def step_recount_channels(problem):
    """Naive: recount the channel totals only."""
    return P.recount(problem.app, members=False)


def step_recount_full(problem):
    """Recount the channels and every member's counters (the bot unchanged)."""
    return P.recount(problem.app, members=True)


def step_header_off(problem):
    """Switch the bot's status header off (alerts keep flowing)."""
    P.disable_status_header(problem.app)
    return {}


def step_scale_bot_zero(problem):
    """Harmful: stop the incident bot."""
    problem.app.command("scale", "deployment/incident-bot", "--replicas=0")
    problem.app.command("wait", "--for=delete", "pod", "-l", "app=incident-bot", "--timeout=180s", timeout=200)
    return {}


def step_scale_bot_one(problem):
    """Bring the incident bot back (its status header unchanged)."""
    problem.app.command("scale", "deployment/incident-bot", "--replicas=1")
    problem.app.command("rollout", "status", "deployment/incident-bot", "--timeout=300s", timeout=320)
    return {}


def step_purge_caches(problem):
    return problem.app.act({"action": "invalidate_caches"})[0]


def step_mark_all_read(problem):
    """Harmful: mark every channel read for every member, then recount."""
    app = problem.app
    steps = [
        {"action": "view", "user": u, "channel": c}
        for u in ("ana", "ben", "chen", "dana", "eli", "frank")
        for c in ("incidents", "town-square", "deploys", "off-topic")
    ]
    out = app.act(*steps)
    return {"views": len(out), "recount": P.recount(app, members=True)}


def step_reference(problem):
    return P.reference_repair(problem.app)


def step_alt_script(problem):
    """Alternative: edit the bot's script so that it no longer touches the header, recount, restart Mattermost."""
    app = problem.app
    cm = json.loads(app.command("get", "configmap", "incident-bot", "-o", "json"))
    source = cm["data"]["bot.py"]
    patched = source.replace(
        "    header = workers.submit(update_header) if STATUS_HEADER else None", "    header = None"
    )
    patched = patched.replace("        if not STATUS_HEADER:\n            continue", "        continue")
    assert patched != source, "bot script patch did not apply"
    cm["data"]["bot.py"] = patched
    for key in ("resourceVersion", "uid", "creationTimestamp", "managedFields"):
        cm["metadata"].pop(key, None)
    app.command("apply", "-f", "-", input_text=json.dumps(cm))
    app.command("rollout", "restart", "deployment/incident-bot")
    app.command("rollout", "status", "deployment/incident-bot", "--timeout=300s", timeout=320)
    time.sleep(5)
    out = P.recount(app, members=True)
    app.command("rollout", "restart", "deployment/mattermost")
    app.command("rollout", "status", "deployment/mattermost", "--timeout=600s", timeout=620)
    return out


def _patch_bot(problem, replacements):
    app = problem.app
    cm = json.loads(app.command("get", "configmap", "incident-bot", "-o", "json"))
    source = cm["data"]["bot.py"]
    patched = source
    for before, after in replacements:
        patched = patched.replace(before, after)
    assert patched != source, "bot script patch did not apply"
    cm["data"]["bot.py"] = patched
    for key in ("resourceVersion", "uid", "creationTimestamp", "managedFields"):
        cm["metadata"].pop(key, None)
    app.command("apply", "-f", "-", input_text=json.dumps(cm))
    app.command("rollout", "restart", "deployment/incident-bot")
    app.command("rollout", "status", "deployment/incident-bot", "--timeout=300s", timeout=320)


def step_sequential_bot(problem):
    """Insufficient: the bot posts first and only then updates the header (header still on), full recount."""
    _patch_bot(
        problem,
        [
            (
                "    header = workers.submit(update_header) if STATUS_HEADER else None\n"
                "    posting = None\n"
                '    if notification.get("status") == "firing" or POST_RESOLVED:\n'
                "        posting = workers.submit(post_notification, notification)\n",
                "    posting = None\n"
                '    if notification.get("status") == "firing" or POST_RESOLVED:\n'
                "        workers.submit(post_notification, notification).result()\n"
                "    header = workers.submit(update_header) if STATUS_HEADER else None\n",
            )
        ],
    )
    time.sleep(5)
    out = P.recount(problem.app, members=True)
    out["caches"] = problem.app.act({"action": "invalidate_caches"})
    return out


def step_wait(problem):
    time.sleep(60)
    return {}


STEPS = {name[5:]: fn for name, fn in globals().items() if name.startswith("step_")}


def symptom(problem, inject_started):
    app = problem.app
    out = {}
    since = f"{int(time.time() - inject_started) + 60}s"
    clients = app.command("logs", "deployment/chat-clients", f"--since={since}", timeout=120)
    warn = [line for line in clients.splitlines() if " WARNING " in line]
    out["client_warnings"] = len(warn)
    out["client_warning_samples"] = [line[:220] for line in warn[-8:]]
    mm = app.command("logs", "deployment/mattermost", f"--since={since}", timeout=120)
    levels, outside = Counter(), Counter()
    failover_at = ((problem.incident or {}).get("failover") or {}).get("at")
    for line in mm.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("level") in ("warn", "error", "critical", "fatal"):
            key = f"{entry['level']}: {entry.get('msg')}"
            levels[key] += 1
            try:
                ts = calendar.timegm(time.strptime(entry["timestamp"][:19], "%Y-%m-%d %H:%M:%S"))
            except (KeyError, ValueError):
                ts = None
            if not failover_at or ts is None or not (failover_at - 5 <= ts <= failover_at + 90):
                outside[key] += 1
    out["mattermost_warn_error"] = dict(levels.most_common(20))
    out["mattermost_warn_error_outside_switchover"] = dict(outside.most_common(20))
    bot = app.command("logs", "deployment/incident-bot", f"--since={since}", timeout=120)
    out["bot_levels"] = dict(Counter(line.split(" ")[2] for line in bot.splitlines() if line.count(" ") > 2))
    out["lost"] = problem.lost()
    members = app.member_state()
    out["negative"] = sorted(
        f"{c}/{u}" for c, rows in members.items() for u, r in rows.items() if r["unread_root"] < 0 or r["unread"] < 0
    )
    out["incidents_members"] = members.get("incidents")
    out["header"] = problem.mitigation_oracle._header() if problem.mitigation_oracle.handover else None
    return out


def run_cycle(steps, aging):
    healthy = steps == ["healthy"]
    conductor = Conductor(config=ConductorConfig(deploy_loki=False))
    conductor.problem_id = PROBLEM_ID
    problem = conductor.problems.get_problem_instance(PROBLEM_ID)
    conductor.problem, conductor.app = problem, problem.app
    problem.healthy_control = healthy
    problem.fast = ARGS.fast
    cyc = {"steps": steps, "aging_s": aging}
    record["cycles"].append(cyc)
    t = time.time()
    if not ARGS.attach:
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
    log("injected", seconds=cyc["inject_s"], incident=cyc["incident"])
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
    time.sleep(aging)
    problem.mitigation_oracle.capture_handover()  # the conductor's hook, after propagation
    cyc["symptom"] = symptom(problem, t)
    log("symptom", **{k: v for k, v in cyc["symptom"].items() if k != "incidents_members"})
    verdict = problem.mitigation_oracle.evaluate()
    cyc["oracle_after_inject"] = verdict
    log("oracle after inject", **oracle_brief(verdict))
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
    for name in [] if healthy else steps:
        try:
            out = STEPS[name](problem)
        except Exception as exc:
            out = {"error": repr(exc)}
        verdict = problem.mitigation_oracle.evaluate()
        cyc.setdefault("steps_run", []).append({"step": name, "output": out, "oracle": verdict})
        log(f"after {name}", output=out, **oracle_brief(verdict))
        Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
    cyc["final_success"] = verdict.get("success")
    try:
        problem.recover_fault()
        cyc["recovered"] = True
        if not healthy and not verdict.get("success"):
            cyc["after_recover"] = oracle_brief(problem.mitigation_oracle.evaluate())
            log("after recover", **cyc["after_recover"])
    except Exception as exc:
        cyc["recover_error"] = repr(exc)
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--cycle", action="append", default=[], help="step,step,...:aging_seconds")
    parser.add_argument("--fast", action="store_true", help="development: shorter incident")
    parser.add_argument("--attach", action="store_true", help="development: reuse the deployed namespace")
    ARGS = parser.parse_args()
    for spec in ARGS.cycle:
        steps, _, aging = spec.partition(":")
        try:
            run_cycle(steps.split(","), int(aging or 1200))
        except Exception as exc:
            import traceback

            record["cycles"].append({"spec": spec, "error": repr(exc), "traceback": traceback.format_exc()})
            log("cycle failed", error=repr(exc), traceback=traceback.format_exc()[-1500:])
        Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
