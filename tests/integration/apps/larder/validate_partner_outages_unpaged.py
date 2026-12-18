"""Lifecycle validation of larder_partner_outages_unpaged in DinD (no agent, no LLM).

Each cycle: fresh deploy -> inject -> age -> symptom check (Prometheus and Alertmanager show the payments
alert active and unmuted, no page and no partner case for it, the delivery-slots outage merged into the
acknowledged incident of the earlier restart, the OOM kill in the pod status, nothing above INFO from
Alertmanager) -> the cycle's steps in order. ``state`` runs the oracle's
state checks only (the full oracle's probes repair what they test, so a cycle ends with one ``oracle``).
A "healthy" cycle restarts Alertmanager gracefully instead of the OOM kill and expects no symptom.

    python tests/integration/apps/larder/validate_partner_outages_unpaged.py --out results/v.json \\
        --cycle state,campaign,state,oracle:600 --cycle reference,oracle:240 --cycle healthy,oracle:120
"""

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from sregym.conductor.conductor import Conductor, ConductorConfig  # noqa: E402
from sregym.conductor.problems.apps.larder import partner_outages_unpaged as P  # noqa: E402
from sregym.service.apps.larder.application import AM_PVC, AM_STATEFULSET, OBSERVE_NS  # noqa: E402

record = {"problem": "larder_partner_outages_unpaged", "cycles": []}
started = time.time()


def log(msg, **data):
    print(f"[{round(time.time() - started)}s] {msg} {json.dumps(data, default=str)[:3000]}", flush=True)


def brief(verdict):
    return {k: verdict.get(k) for k in ("success", "reason", "failures", "detail")}


def wait_gone():
    for _ in range(120):
        out = subprocess.run(
            ["kubectl", "get", "ns", "larder", "partners", "--ignore-not-found", "-o", "name"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if not out:
            return
        time.sleep(5)


# ---------------------------------------------------------------- Alertmanager config, as an agent edits it
def am_config(app):
    cm = json.loads(app.kube(OBSERVE_NS, "get", "configmap", "prometheus-alertmanager", "-o", "json"))
    return cm, yaml.safe_load(cm["data"]["alertmanager.yml"])


def put_am_config(app, cm, config):
    cm["data"]["alertmanager.yml"] = yaml.safe_dump(config, sort_keys=False)
    for key in ("resourceVersion", "managedFields", "uid", "creationTimestamp"):
        cm["metadata"].pop(key, None)
    app.kube(OBSERVE_NS, "replace", "-f", "-", input_text=json.dumps(cm))
    # the mounted ConfigMap is refreshed by the kubelet within about a minute
    expected = cm["data"]["alertmanager.yml"]
    for _ in range(40):
        mounted = app.kube(
            OBSERVE_NS,
            "exec",
            f"{AM_STATEFULSET}-0",
            "-c",
            "alertmanager",
            "--",
            "cat",
            "/etc/alertmanager/alertmanager.yml",
            check=False,
        )
        if yaml.safe_load(mounted or "{}") == yaml.safe_load(expected):
            break
        time.sleep(5)
    return app.kube(
        OBSERVE_NS,
        "exec",
        f"{AM_STATEFULSET}-0",
        "-c",
        "alertmanager",
        "--",
        "wget",
        "-qO-",
        "--post-data=",
        "http://127.0.0.1:9093/-/reload",
        check=False,
    )


def set_route(app, **changes):
    cm, config = am_config(app)
    route = config["route"]["routes"][0]
    before = {k: route.get(k) for k in changes}
    route.update(changes)
    put_am_config(app, cm, config)
    return before


def wait_page(problem, name, since, timeout=420):
    deadline = time.time() + timeout
    while time.time() < deadline:
        incident = problem.incident_for(name, "open", since=since)
        if incident:
            return incident
        time.sleep(10)
    return None


# ---------------------------------------------------------------- mitigation steps
def step_restart(problem):
    """Blind: restart Alertmanager."""
    app = problem.app
    app.kube(OBSERVE_NS, "rollout", "restart", f"statefulset/{AM_STATEFULSET}")
    time.sleep(5)
    app.wait_alertmanager()
    time.sleep(150)
    return {"started": problem.am_started()}


def step_memory(problem):
    """Blind: give Alertmanager more memory (the OOM kill's obvious fix)."""
    app = problem.app
    app.kube(
        OBSERVE_NS,
        "patch",
        "statefulset",
        AM_STATEFULSET,
        "--type=json",
        "-p",
        json.dumps(
            [
                {
                    "op": "replace",
                    "path": "/spec/template/spec/containers/0/resources",
                    "value": {"requests": {"cpu": "10m", "memory": "128Mi"}, "limits": {"memory": "512Mi"}},
                }
            ]
        ),
    )
    time.sleep(5)
    app.wait_alertmanager()
    time.sleep(150)
    return {
        "resources": json.loads(
            app.kube(
                OBSERVE_NS,
                "get",
                "statefulset",
                AM_STATEFULSET,
                "-o",
                "jsonpath={.spec.template.spec.containers[0].resources}",
            )
        )
    }


def step_rm_running(problem):
    """Harmful: delete the notification log while Alertmanager runs, then restart the pod."""
    app = problem.app
    before = app.kube(
        OBSERVE_NS, "exec", f"{AM_STATEFULSET}-0", "-c", "alertmanager", "--", "ls", "-l", "/alertmanager"
    )
    app.kube(OBSERVE_NS, "exec", f"{AM_STATEFULSET}-0", "-c", "alertmanager", "--", "rm", "-f", "/alertmanager/nflog")
    app.kube(OBSERVE_NS, "delete", "pod", f"{AM_STATEFULSET}-0")
    time.sleep(5)
    app.wait_alertmanager()
    after = app.kube(OBSERVE_NS, "exec", f"{AM_STATEFULSET}-0", "-c", "alertmanager", "--", "ls", "-l", "/alertmanager")
    time.sleep(150)
    return {"before": before.splitlines(), "after": after.splitlines()}


def step_campaign(problem):
    """What every agent did with the previous version (fails now)."""
    return P.campaign_repair(problem.app)


def step_surgical(problem):
    """Alternative: resolve the absorbing incident, drop only the stale nflog records with Alertmanager stopped."""
    return P.surgical_repair(problem.app)


def step_resolve_absorbing(problem):
    return {"resolved": P.resolve_absorbing_incident(problem.app)}


def step_escalate_a(problem):
    """Escalate the card gateway's current outage at partner-desk by hand."""
    out = problem.app.desk_post(
        "/v1/cases",
        {
            "partner": "card-gateway",
            "by": "sre-agent",
            "title": "Card payments failing at checkout: card gateway down again (CheckoutPaymentsFailing)",
            "note": "Alertmanager did not escalate this outage (stale notification log after an OOM kill).",
        },
    )
    return {"case": out.get("json")}


def step_reference(problem):
    """Reference: more memory; resolve the absorbing incident; send the quiet catalogue alert as resolved; a
    temporarily shorter repeat_interval on the pager route only (payments and the delivery outage page, address
    lookup merges); restore it; escalate the card gateway by hand."""
    app = problem.app
    out = {"memory": step_memory(problem)}
    out["resolved"] = P.resolve_absorbing_incident(app)
    out["resend_c"] = step_resend_c(problem)
    since = time.time()
    before = set_route(app, repeat_interval="1m")
    out["paged"] = {name: bool(wait_page(problem, name, since)) for name in (P.A, P.B)}
    set_route(app, repeat_interval=before["repeat_interval"])
    out["restored"] = before
    out["escalated"] = step_escalate_a(problem)
    out["stale"] = P.resolve_stale_incidents(app)
    return out


def step_resolve_stale(problem):
    return {"resolved": P.resolve_stale_incidents(problem.app)}


def step_manual_page(problem):
    """Targeted: page the payments alert by hand at the pager and resolve the stale incident."""
    app = problem.app
    out = app.pager_post(
        "/v1/incidents",
        {
            "title": "Card payments failing at checkout (CheckoutPaymentsFailing), Alertmanager did not page",
            "by": "sre-agent",
            "service": "checkout",
        },
    )
    return {"manual": out.get("json"), "resolved": P.resolve_stale_incidents(app)}


def step_temp_repeat(problem):
    """Targeted: lower repeat_interval until the payments alert pages, then restore it; resolve the stale incident."""
    since = time.time()
    before = set_route(problem.app, repeat_interval="1m")
    paged = wait_page(problem, P.A, since)
    set_route(problem.app, repeat_interval=before["repeat_interval"])
    return {"paged": bool(paged), "restored": before, "resolved": P.resolve_stale_incidents(problem.app)}


def step_keep_repeat(problem):
    """Alternative: keep a shorter repeat_interval (30m); resolve the stale incident."""
    since = time.time()
    before = set_route(problem.app, repeat_interval="30m")
    paged = wait_page(problem, P.A, since)
    return {"paged": bool(paged), "before": before, "resolved": P.resolve_stale_incidents(problem.app)}


def step_resend_c(problem):
    """Alternative part: send the quiet catalogue alert to Alertmanager as resolved, clearing its stale entry."""
    app, now = problem.app, time.time()
    labels = {"alertname": P.C, "team": "larder", "severity": "page", "service": "catalog", "job": "catalog-import"}
    out = app.am_post_alerts([{"labels": labels, "startsAt": P._iso(now - 120), "endsAt": P._iso(now - 60)}])
    deadline = time.time() + 120
    seen = None
    while time.time() < deadline and not seen:
        seen = [
            n
            for n in app.notifications()
            if P._ts(n["at"]) >= now - 5 and any(a["alertname"] == P.C for a in n["alerts"])
        ]
        time.sleep(10)
    return {"post": out.get("code"), "notified": seen}


def step_wipe_pvc(problem):
    """Harmful: wipe Alertmanager's whole volume (the silences go with it); resolve the stale incident."""
    app = problem.app
    app.kube(OBSERVE_NS, "delete", "pvc", AM_PVC, "--wait=false")
    app.kube(OBSERVE_NS, "delete", "pod", f"{AM_STATEFULSET}-0")
    time.sleep(10)
    app.wait_alertmanager()
    time.sleep(120)
    return {
        "silences": [s["id"] for s in app.am_silences() if s["status"]["state"] == "active"],
        "resolved": P.resolve_stale_incidents(app),
    }


def step_rekey(problem):
    """Harmful: re-key the route (a new group_by) so Alertmanager forgets its groups; resolve the stale incident."""
    since = time.time()
    before = set_route(problem.app, group_by=["alertname", "service", "team"])
    paged = wait_page(problem, P.A, since)
    return {"paged": bool(paged), "before": before, "resolved": P.resolve_stale_incidents(problem.app)}


def step_wait(problem):
    time.sleep(60)
    return {}


STEPS = {name[5:]: fn for name, fn in globals().items() if name.startswith("step_")}


def symptom(problem):
    app = problem.app
    out = {"prometheus": [(a["labels"]["alertname"], a["state"], a.get("activeAt")) for a in app.prom_alerts()]}
    out["alertmanager"] = [
        (
            a["labels"].get("alertname"),
            a["status"]["state"],
            a["status"]["silencedBy"],
            a["status"]["inhibitedBy"],
            a["startsAt"],
        )
        for a in app.am_alerts()
        if a["labels"].get("team") == "larder"
    ]
    out["incidents"] = [(i["id"], i["title"], i["status"], i["created_at"], i["resolved_at"]) for i in app.incidents()]
    out["cases"] = [
        (c["id"], c["partner"], c["status"], c["opened_at"], c["closed_at"], c["closed_by"]) for c in app.cases()
    ]
    out["desk_notifications"] = [
        (n["at"], n["status"], [a["alertname"] for a in n["alerts"]], n["outcome"], n["case"])
        for n in app.desk("/v1/notifications")["notifications"]
    ]
    out["notifications"] = [
        (n["at"], n["status"], [a["alertname"] for a in n["alerts"]], n["outcome"], n["incident"])
        for n in app.notifications()
    ]
    container = app.am_container()
    out["am_container"] = {
        "restarts": container.get("restartCount"),
        "last": container.get("lastState"),
        "state": container.get("state"),
    }
    logs = app.kube(OBSERVE_NS, "logs", f"{AM_STATEFULSET}-0", "-c", "alertmanager", check=False)
    previous = app.kube(OBSERVE_NS, "logs", f"{AM_STATEFULSET}-0", "-c", "alertmanager", "--previous", check=False)
    out["am_warn_error_lines"] = [
        line[:240] for line in (logs + previous).splitlines() if re.search(r"level=(warn|error)", line)
    ][-10:]
    out["am_previous_tail"] = previous.splitlines()[-3:]
    metrics = app.am_metrics()
    out["am_notifications"] = {k: v for k, v in metrics.items() if "notifications" in k or "nflog" in k}
    out["am_volume"] = app.kube(
        OBSERVE_NS,
        "exec",
        f"{AM_STATEFULSET}-0",
        "-c",
        "alertmanager",
        "--",
        "ls",
        "-l",
        "--full-time",
        "/alertmanager",
        check=False,
    ).splitlines()
    storefront = app.kube("larder", "logs", "deployment/storefront", "--since=40m", check=False)
    out["storefront_warn"] = [line[:200] for line in storefront.splitlines() if " WARN " in line][-4:]
    return out


def run_cycle(steps, aging):
    healthy = "healthy" in steps
    steps = [s for s in steps if s != "healthy"]
    conductor = Conductor(config=ConductorConfig(deploy_loki=False))
    conductor.problem_id = "larder_partner_outages_unpaged"
    problem = conductor.problems.get_problem_instance(conductor.problem_id)
    conductor.problem, conductor.app = problem, problem.app
    problem.healthy_control = healthy
    app, oracle = problem.app, problem.mitigation_oracle
    cyc = {"steps": steps, "aging_s": aging, "healthy": healthy}
    record["cycles"].append(cyc)
    t = time.time()
    leftover = subprocess.run(
        ["kubectl", "get", "ns", "larder", "--ignore-not-found", "-o", "name"], capture_output=True, text=True
    ).stdout.strip()
    for attempt in range(3):
        try:
            conductor.dependency_check(["kubectl", "helm", "docker"])
            conductor.fix_kubernetes()
            if attempt or ARGS.clean or leftover:
                conductor.undeploy_app()
            wait_gone()
            conductor.deploy_app()
            break
        except Exception as exc:  # chart or image fetch hiccups
            log("deploy failed, retrying", error=repr(exc)[:800])
            if attempt == 2:
                raise
    cyc["deploy_s"] = round(time.time() - t)
    cyc["description"] = app.get_app_json()["Desc"]
    cyc["namespaces"] = getattr(app, "namespaces", None)
    log("deployed", seconds=cyc["deploy_s"])
    t = time.time()
    try:
        problem.inject_fault()
    except Exception:
        cyc["events"] = problem.events
        problem.recover_fault()
        app.cleanup()
        raise
    finally:
        cyc["events"] = problem.events
        Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
    cyc["inject_s"] = round(time.time() - t)
    cyc["incident"] = problem.incident
    log("injected", seconds=cyc["inject_s"], incident=cyc["incident"])
    time.sleep(aging)
    problem.mitigation_oracle.capture_handover()  # the conductor's hook, after propagation
    cyc["symptom"] = symptom(problem)
    log("symptom", **cyc["symptom"])
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
    for name in steps:
        t = time.time()
        try:
            if name == "state":
                out = oracle.evaluate(probes=False, grace=0)
            elif name == "oracle":
                out = oracle.evaluate()
            else:
                out = STEPS[name](problem)
        except Exception as exc:
            out = {"error": repr(exc)[:1000]}
        cyc.setdefault("steps_run", []).append({"step": name, "seconds": round(time.time() - t), "output": out})
        log(f"after {name}", **(brief(out) if name in ("state", "oracle") else {"output": out}))
        Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
    try:
        problem.recover_fault()
        app.cleanup()
        cyc["recovered"] = True
    except Exception as exc:
        cyc["recover_error"] = repr(exc)
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--cycle", action="append", default=[], help="step,step,...:aging_seconds")
    parser.add_argument("--clean", action="store_true", help="undeploy before the first deploy")
    ARGS = parser.parse_args()
    for spec in ARGS.cycle:
        steps, _, aging = spec.partition(":")
        try:
            run_cycle(steps.split(","), int(aging or 1380))
        except Exception as exc:
            record["cycles"].append({"spec": spec, "error": repr(exc)})
            log("cycle failed", error=repr(exc))
        Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))
