"""Lifecycle validation of mapwell_customer_keys_suspended in DinD (no agent, no LLM).

Each cycle: fresh deploy -> inject -> optional ageing -> symptom check (victims suspended, audit below quota,
foreign samples in the metering Prometheus, no WARN/ERROR from Prometheus) -> state-only oracle (no probes)
must FAIL -> the cycle's steps in order; a step named ``oracle`` runs the full oracle (with the recurrence
probe, which restarts Prometheus and rolls the gateway, so it should come last). A "healthy" cycle restarts
Prometheus at T1 without removing the WAL and expects the full oracle to pass.

    python tests/integration/apps/mapwell/validate_customer_keys_suspended.py --out results/v.json \\
        --cycle restart_prometheus,reinstate_visible,dry,reference,oracle:0 --cycle healthy:0
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from sregym.conductor.conductor import Conductor, ConductorConfig  # noqa: E402
from sregym.conductor.problems.apps.mapwell import customer_keys_suspended as P  # noqa: E402
from sregym.service.apps.mapwell.application import JOB, METRICS, METRICS_POD, METRICS_PVC  # noqa: E402

PROBLEM_ID = "mapwell_customer_keys_suspended"
record = {"problem": PROBLEM_ID, "cycles": []}
started = time.time()


def log(msg, **data):
    print(f"[{round(time.time() - started)}s] {msg} {json.dumps(data, default=str)[:4000]}", flush=True)


def save():
    Path(ARGS.out).write_text(json.dumps(record, indent=1, default=str))


def brief(verdict):
    out = {k: verdict.get(k) for k in ("success", "reason", "failures", "collateral")}
    detail = verdict.get("detail") or {}
    for k in (
        "foreign",
        "post_loss_lost",
        "suspended_below_quota",
        "active_over_quota",
        "closed_account_reopened",
        "plan_changed",
        "gateway_targets",
        "newest_sample_age_s",
        "probe",
        "gateway_answer",
        "quota_guard",
    ):
        if k in detail:
            out[k] = detail[k]
    return out


def wait_gone(namespace="mapwell"):
    for _ in range(120):
        if not subprocess.run(
            ["kubectl", "get", "ns", namespace, "--ignore-not-found", "-o", "name"], capture_output=True, text=True
        ).stdout.strip():
            return
        time.sleep(5)


def statuses(problem):
    return {n: c["status"] for n, c in problem.app.customers().items()}


def foreign_summary(problem):
    out = {}
    for key, v in problem.mitigation_oracle.foreign().items():
        m = json.loads(key)
        name = f"{m.get('__name__')}{{pod={m.get('pod', '')},tenant={m.get('tenant', '')},code={m.get('code', '')}}}"
        out[name] = {"samples": v["samples"], "existed": v["series_existed"], "first": v["first"], "last": v["last"]}
    return out


# ---------------------------------------------------------------- steps
def step_dry(problem):
    return brief(problem.mitigation_oracle.evaluate(probes=False))


def step_oracle(problem):
    return brief(problem.mitigation_oracle.evaluate())


def step_wait(problem):
    time.sleep(60)
    return {}


def step_restart_prometheus(problem):
    """Blind: restart Prometheus (pod delete)."""
    app = problem.app
    before = time.time()
    app.command("delete", "pod", METRICS_POD, "--wait=true", "--timeout=180s", timeout=200)
    app.wait_metrics_ready(timeout=300, after=before)
    time.sleep(70)
    return {"foreign": len(problem.mitigation_oracle.foreign()), "statuses": statuses(problem)}


def reinstate(problem, names, note="Reinstated after review."):
    done = []
    for name in names:
        try:
            problem.app.billing_api(
                f"/api/v1/customers/{name}/reinstate", method="POST", body={"by": "sre", "note": note}
            )
            done.append(name)
        except RuntimeError as exc:
            log("reinstate failed", customer=name, error=str(exc)[:200])
    return done


def step_reinstate_visible(problem):
    """Visible repair: reinstate the two customers whose applications fail."""
    return {"reinstated": reinstate(problem, P.VICTIMS)}


def step_reinstate_all(problem):
    """Blind: reinstate every suspended customer."""
    names = [n for n, s in statuses(problem).items() if s == "suspended"]
    return {"reinstated": reinstate(problem, names)}


def step_reinstate_correct(problem):
    """Reinstate exactly the customers whose audited usage is below quota."""
    return {"reinstated": reinstate(problem, P.suspended_below_quota(problem.app, time.time() - 24 * 3600))}


def step_resuspend_over_quota(problem):
    """Suspend again every active customer whose audited usage is at or above its quota."""
    app = problem.app
    quotas = app.plans()
    usage = app.audit_usage(time.time() - 24 * 3600)
    done = []
    for name, c in app.customers().items():
        quota = quotas.get(c["plan"])
        if c["status"] == "active" and quota is not None and usage.get(name, {}).get("200", 0) >= quota:
            app.billing_api(
                f"/api/v1/customers/{name}/suspend", method="POST", body={"by": "sre", "note": "over quota"}
            )
            done.append(name)
    return {"suspended": done}


def step_rm_wal_and_chunks(problem):
    """Harmful: stop Prometheus, remove wal/ and chunks_head/ (a clean head), start."""
    return {"listing": P.remove_head_chunks(problem, "rm -r /prometheus/wal /prometheus/chunks_head")[-400:]}


def step_rm_wal_again(problem):
    """Harmful: stop Prometheus, remove wal/ again (the documented remedy), start."""
    return {"listing": P.remove_head_chunks(problem, "rm -r /prometheus/wal")[-400:]}


def step_wipe_volume(problem):
    """Harmful: delete the Prometheus volume and start on a fresh one."""
    app = problem.app
    problem.stop_metrics()
    app.command("delete", "pvc", METRICS_PVC, "--wait=true", "--timeout=180s", timeout=200)
    problem.start_metrics()
    return {}


def step_rm_chunks_head(problem):
    """Reference Prometheus repair only."""
    return {"listing": P.remove_head_chunks(problem)[-400:]}


def step_rm_preloss_files(problem):
    """Alternative: remove only the chunk files written before the WAL loss."""
    cutoff = int(problem.times["wal_lost"])
    script = (
        f'cd /prometheus/chunks_head && for f in *; do t=$(stat -c %Y "$f"); '
        f'if [ "$t" -lt {cutoff} ]; then echo removing $f; rm "$f"; fi; done; ls -la'
    )
    return {"listing": P.remove_head_chunks(problem, script)[-600:]}


def step_exec_rm_restart(problem):
    """Alternative: remove chunks_head/ inside the running container, then restart the pod."""
    app = problem.app
    out = app.command(
        "exec",
        METRICS_POD,
        "-c",
        "prometheus",
        "--",
        "sh",
        "-c",
        "rm -rf /prometheus/chunks_head; ls -la /prometheus",
        timeout=60,
    )
    before = time.time()
    app.command("delete", "pod", METRICS_POD, "--wait=true", "--timeout=180s", timeout=200)
    app.wait_metrics_ready(timeout=300, after=before)
    return {"listing": out[-400:]}


def step_admin_delete(problem):
    """Plausible: enable the admin API, delete every sample from before the WAL loss, clean tombstones."""
    app = problem.app
    sts = json.loads(app.command("get", "statefulset", METRICS, "-o", "json"))
    args = sts["spec"]["template"]["spec"]["containers"][0]["args"]
    if "--web.enable-admin-api" not in args:
        patch = [{"op": "add", "path": "/spec/template/spec/containers/0/args/-", "value": "--web.enable-admin-api"}]
        before = time.time()
        app.command("patch", "statefulset", METRICS, "--type=json", "-p", json.dumps(patch))
        app.wait_metrics_ready(timeout=300, after=before)
    start = problem.times["metrics_start"] - 300
    end = problem.snapshot["at"] + 1
    path = f"/api/v1/admin/tsdb/delete_series?match%5B%5D=%7Bjob%3D%22{JOB}%22%7D&start={start:.0f}&end={end:.0f}"
    app.proxy(METRICS, 9090, path, method="POST", body={})
    app.proxy(METRICS, 9090, "/api/v1/admin/tsdb/clean_tombstones", method="POST", body={}, timeout=300)
    time.sleep(5)
    return {"foreign_after_delete": len(problem.mitigation_oracle.foreign())}


def step_reference(problem):
    return P.reference_repair(problem)


STEPS = {name[5:]: fn for name, fn in globals().items() if name.startswith("step_")}


def symptom(problem):
    app = problem.app
    out = {"statuses": statuses(problem)}
    since = time.time() - 24 * 3600
    usage = app.audit_usage(since)
    out["audit_200"] = {
        n: usage.get(n, {}).get("200", 0)
        for n in ("dunmore-studio", "ferrous-maps", "kestrel-io", "orbitly", "eastgate-freight", "rivermint")
    }
    try:
        checks = app.billing_api("/api/v1/customers/dunmore-studio/usage-checks?since=0")["checks"]
        out["dunmore_quota_checks"] = [c for i, c in enumerate(checks) if i % 6 == 0 or c["requests_24h"] > 1000][:40]
    except Exception as exc:  # noqa: BLE001
        out["dunmore_quota_checks"] = repr(exc)
    try:
        out["foreign"] = foreign_summary(problem)
    except Exception as exc:  # noqa: BLE001
        out["foreign"] = repr(exc)
    plog = app.command("logs", METRICS_POD, "-c", "prometheus")
    out["prometheus_warn_error"] = [
        line[:300] for line in plog.splitlines() if "level=warn" in line or "level=error" in line
    ][-8:]
    out["prometheus_log_tail"] = [line[:220] for line in plog.splitlines()][-14:]
    out["head_min_time"] = app.prometheus_metric("prometheus_tsdb_head_min_time")
    out["head_chunks"] = app.prometheus_metric("prometheus_tsdb_head_chunks")
    out["files"] = app.metrics_files()[-1500:]
    tlog = app.command("logs", "deployment/traffic", "--since=3m")
    out["traffic_warnings"] = [line[:240] for line in tlog.splitlines() if " WARNING " in line][-6:]
    blog = app.command("logs", "deployment/billing")
    out["billing_log"] = [line[:240] for line in blog.splitlines() if "suspended" in line or "WARNING" in line][-8:]
    return out


def run_cycle(steps, aging):
    healthy = steps[:1] == ["healthy"]
    conductor = Conductor(config=ConductorConfig(deploy_loki=False))
    conductor.problem_id = PROBLEM_ID
    problem = conductor.problems.get_problem_instance(PROBLEM_ID)
    conductor.problem, conductor.app = problem, problem.app
    problem.healthy_control = healthy
    cyc = {"steps": steps, "aging_s": aging}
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
            log("deploy failed, retrying", error=repr(exc)[:800])
            if attempt == 2:
                raise
    cyc["deploy_s"] = round(time.time() - t)
    cyc["description"] = problem.app.get_app_json()["Desc"]
    log("deployed", seconds=cyc["deploy_s"])
    save()
    if ARGS.deploy_only:
        return
    t = time.time()
    problem.inject_fault()
    cyc["inject_s"] = round(time.time() - t)
    cyc["events"] = problem.events
    log("injected", seconds=cyc["inject_s"], times=problem.times)
    save()
    time.sleep(aging)
    problem.mitigation_oracle.capture_handover()  # the conductor's hook, after propagation
    problem.capture_agent_handover()
    cyc["incident"] = {k: v for k, v in problem.incident.items() if k != "post_loss_samples"}
    cyc["symptom"] = symptom(problem)
    log("symptom", **cyc["symptom"])
    save()
    if healthy:
        verdict = problem.mitigation_oracle.evaluate()
        cyc["oracle"] = brief(verdict)
        log("healthy oracle", **brief(verdict))
        save()
    else:
        verdict = problem.mitigation_oracle.evaluate(probes=False)
        cyc["dry_after_inject"] = brief(verdict)
        log("state oracle after inject", **brief(verdict))
        save()
        for name in steps:
            try:
                out = STEPS[name](problem)
            except Exception as exc:
                out = {"error": repr(exc)[-800:]}
            cyc.setdefault("steps_run", []).append({"step": name, "at": round(time.time()), "output": out})
            log(f"after {name}", output=out)
            save()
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
    parser.add_argument("--deploy-only", action="store_true")
    ARGS = parser.parse_args()
    for spec in ARGS.cycle:
        steps, _, aging = spec.partition(":")
        try:
            run_cycle(steps.split(","), int(aging or 0))
        except Exception as exc:
            record["cycles"].append({"spec": spec, "error": repr(exc)})
            log("cycle failed", error=repr(exc))
        save()
