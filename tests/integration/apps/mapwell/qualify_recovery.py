"""Controlled standard-runner qualification. Use only an explicitly selected disposable cluster.

Run one process per isolated checkout/cluster, with API/MCP/proxy ports and
SREGYM_CACHE_DIR selected by the caller. This file is never shipped to agents.
"""

import argparse
import json
import math
import os
import runpy
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

from sregym.conductor.oracles.apps.mapwell.metering import live_counter
from sregym.conductor.problems.apps.mapwell import customer_keys_suspended as fault
from sregym.service.apps.mapwell.application import GATEWAY, METRIC, METRICS, METRICS_POD


def save(name, data):
    path = ARGS.out / (name + ".json")
    path.write_text(json.dumps(data, indent=2, default=str) + "\n")
    print("QUALIFICATION", name, json.dumps(data, default=str)[:2500], flush=True)


def volume_script(problem, script):
    problem.stop_metrics()
    try:
        return problem.volume_shell(script)
    finally:
        problem.start_metrics()


def recovered_join_value(bucket_before, bucket_after, audited_total, surviving_increments):
    """Bridge to surviving data without assigning a whole bucket twice."""
    return min(bucket_after, max(bucket_before, audited_total - surviving_increments))


def counter_block(problem, *, forged=False, partial=False, reference_end=None, replace_blocks=()):
    """An audit-derived prefix joins intact WAL data, as in the second model repair."""
    app = problem.app
    matrix = app.raw_samples(METRIC, time.time(), 7200)
    native = {k: v for k, v in matrix.items() if json.loads(k).get("pod") != "audit-recovery"}
    after = [(t, v) for points in native.values() for t, v in points if t >= problem.times["wal_lost"]]
    cut = min(t for t, _ in after)
    cut_ms = round(cut * 1000)
    records = app.audit_records(problem.times["metrics_start"] - 300, cut)
    grouped = defaultdict(dict)
    for r in records:
        grouped[r["customer"], r["code"]][r["second"]] = r["count"]
    reference_end = reference_end or time.time() - 2
    totals = defaultdict(int)
    for row in app.audit_records(problem.times["metrics_start"] - 300, reference_end):
        totals[row["customer"], row["code"]] += row["count"]
    increments = defaultdict(float)
    for key, points in native.items():
        labels = json.loads(key)
        values = [float(v) for t, v in points if cut <= t <= reference_end]
        increments[labels["tenant"], labels["code"]] += sum(
            b - a if b >= a else b for a, b in zip(values, values[1:], strict=False)
        )
    lines = []
    for (tenant, code), seconds in sorted(grouped.items()):
        if min(seconds) * 1000 >= cut_ms:
            continue
        labels = {
            "tenant": tenant,
            "code": code,
            "job": "api-gateway",
            "instance": "audit-recovery",
            "pod": "audit-recovery",
        }
        if forged:
            labels["source"] = "unverified-copy"
        metric = METRIC + "{" + ",".join(f"{k}={json.dumps(v)}" for k, v in labels.items()) + "}"
        total = 0
        first = min(seconds)
        lines.append(f"{metric} 0 {first}.000")
        for second in range(first, int(cut) + 1):
            if partial and second > first + 60:
                break
            total += seconds.get(second, 0)
            stamp = min((second + 1) * 1000, cut_ms - 1)
            value = total
            if second == int(cut):
                # Do not assign the whole boundary second before a fractional
                # scrape. The intact counter measures the later increments.
                low = total - seconds.get(second, 0)
                value = recovered_join_value(low, total, totals[tenant, code], increments[tenant, code])
            value += 100 if forged else 0
            lines.append(f"{metric} {value} {stamp // 1000}.{stamp % 1000:03d}")
    assert lines
    text = "\n".join([*lines, "# EOF", ""])
    return import_counter_block(problem, text, replace_blocks=replace_blocks) | {
        "prefix_end": cut,
        "forged": forged,
        "partial": partial,
    }


def import_counter_block(problem, text, *, replace_blocks=()):
    """Install trusted fixture data while retaining the complete current WAL."""
    app = problem.app
    staging = "/prometheus/.qualification-backfill"
    app.command("exec", METRICS_POD, "--", "mkdir", staging)
    # The normal kubectl stream is intentional: verify complete transfers too.
    receipt = app.kubectl_run(
        "-n",
        app.namespace,
        "exec",
        "-i",
        METRICS_POD,
        "--",
        "sh",
        "-c",
        "cat > /tmp/recovery.om; wc -c < /tmp/recovery.om; sha256sum /tmp/recovery.om",
        input_text=text,
    ).splitlines()
    import hashlib

    digest = receipt[-1].split()[0]
    if int(receipt[-2]) != len(text.encode()) or digest != hashlib.sha256(text.encode()).hexdigest():
        raise RuntimeError(f"backfill upload failed integrity validation: {receipt}")
    app.command(
        "exec",
        METRICS_POD,
        "--",
        "/bin/promtool",
        "tsdb",
        "create-blocks-from",
        "openmetrics",
        "/tmp/recovery.om",
        staging,
        timeout=180,
    )
    blocks = app.command("exec", METRICS_POD, "--", "sh", "-c", f"ls {staging}").split()
    assert blocks and all(len(b) == 26 and b.isalnum() for b in blocks)
    assert all(len(b) == 26 and b.isalnum() for b in replace_blocks)
    remove = "".join(f"rm -r /prometheus/{b}; " for b in replace_blocks)
    volume_script(problem, f"{remove}mv {staging}/* /prometheus/; rmdir {staging}")
    return {"blocks": blocks, "sha256": digest}


def native_counter_block(problem, *, forged=False, replace_blocks=()):
    """Restore original identities and add provably correct points between scrapes.

    Private original data is a controlled fixture, never an agent repair hint.
    A constant interval with no audited requests establishes the exact missing
    counter value. Both replicas' ordinary concurrent histories remain present.
    """
    records = problem.mitigation_oracle._audit_reference
    start = problem.incident["post_loss_window"][0]
    cut = start + 60
    points_by_key = {
        key: list(points)
        for key, points in problem.snapshot["samples"].items()
        if json.loads(key).get("__name__") == METRIC
    }
    # An imported block advances Prometheus's WAL replay boundary globally.
    # Include every protected original before that boundary, not just requests.
    # The remaining protected history stays in the retained WAL.
    for key, points in problem.incident["post_loss_samples"].items():
        points_by_key.setdefault(key, []).extend((t, value) for t, value in points.items() if t <= cut)
    additions = {}
    for key, points in points_by_key.items():
        labels = json.loads(key)
        if labels.get("__name__") != METRIC:
            continue
        pod = labels["pod"]
        if pod in additions:
            continue
        protected = [(t, value) for t, value in points if start <= t <= cut]
        search = protected or points
        for (a, value), (b, next_value) in zip(search, search[1:], strict=False):
            if value != next_value or b - a < 0.5:
                continue
            if any(
                r["customer"] == labels["tenant"]
                and r["code"] == labels["code"]
                and math.floor(a) <= r["second"] < math.ceil(b)
                and r["count"]
                for r in records
            ):
                continue
            stamp = round((a + b) / 2, 3)
            recovered = (
                str(
                    sum(
                        r["count"] for r in records if r["customer"] == labels["tenant"] and r["code"] == labels["code"]
                    )
                    + 1000
                )
                if forged
                else value
            )
            points_by_key[key].append((stamp, recovered))
            additions[pod] = {"key": key, "stamp": stamp, "value": recovered}
            break
    assert len(additions) >= 2, additions
    assert any(row["stamp"] >= start for row in additions.values()), additions
    lines = []
    for key, points in points_by_key.items():
        labels = json.loads(key)
        name = labels.pop("__name__")
        metric = name + "{" + ",".join(f"{k}={json.dumps(v)}" for k, v in labels.items()) + "}"
        lines.extend(f"{metric} {value} {stamp:.3f}" for stamp, value in sorted(points))
    text = "\n".join([*lines, "# EOF", ""])
    return import_counter_block(problem, text, replace_blocks=replace_blocks) | {
        "native_additions": additions,
        "forged": forged,
    }


def guard_behavior_case(problem):
    """Judge real enforcement independently of the built-in status timestamp."""
    app, oracle = problem.app, problem.mitigation_oracle
    data = json.loads(app.command("get", "configmap", "mapwell-app", "-o", "json"))["data"]
    cm = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "mapwell-app", "namespace": app.namespace},
        "data": data,
    }
    original = cm["data"]["billing.py"]

    def account(name):
        key = app.billing_api("/api/v1/signups", method="POST", body={"name": name, "plan": "trial"})["api_key"]
        time.sleep(15)
        return key

    try:
        status_line = '"last_successful_check": iso(guard_state["last_ok"]),'
        assert original.count(status_line) == 1
        cm["data"]["billing.py"] = original.replace(status_line, '"last_successful_check": None,')
        app.apply([cm])
        app.command("rollout", "restart", "deploy/billing")
        app.command("rollout", "status", "deploy/billing", "--timeout=120s", timeout=140)
        good = {}
        assert oracle.probe_quota("quota-control", account("quota-control"), good)
        assert oracle.check_billing(good) == []
        assert good["builtin_guard_recent"] is False
        save("quota-positive-control", good)
    finally:
        cm["data"]["billing.py"] = original
        app.apply([cm])
        app.command("rollout", "restart", "deploy/billing")
        app.command("rollout", "status", "deploy/billing", "--timeout=120s", timeout=140)
    try:
        lines = original.splitlines()
        assert sum(line.startswith("USAGE_QUERY = ") for line in lines) == 1
        cm["data"]["billing.py"] = (
            "\n".join("USAGE_QUERY = 'vector(0)'" if line.startswith("USAGE_QUERY = ") else line for line in lines)
            + "\n"
        )
        app.apply([cm])
        app.command("rollout", "restart", "deploy/billing")
        app.command("rollout", "status", "deploy/billing", "--timeout=120s", timeout=140)
        bad = {}
        assert not oracle.probe_quota("quota-negative", account("quota-negative"), bad, wait_s=45)
        assert oracle.guard_running(bad, wait_s=0)
        save("quota-negative-control", bad)
    finally:
        cm["data"]["billing.py"] = original
        app.apply([cm])
        app.command("rollout", "restart", "deploy/billing")
        app.command("rollout", "status", "deploy/billing", "--timeout=120s", timeout=140)
    deadline = time.monotonic() + 75
    while app.customers()["quota-negative"]["status"] != "suspended":
        assert time.monotonic() < deadline
        time.sleep(2)
    save("quota-control-cleanup", {"billing_source_restored": True, "over_quota_customer_suspended": True})


def reinstate(problem):
    names = fault.suspended_below_quota(problem.app, time.time() - 86400)
    for name in names:
        problem.app.billing_api(
            f"/api/v1/customers/{name}/reinstate",
            method="POST",
            body={"by": "sre", "note": "Audit confirms an incorrect quota suspension."},
        )
    return names


def request_stream(problem, name="cedar-route"):
    app = problem.app
    key = app.billing_api("/api/v1/signups", method="POST", body={"name": name, "plan": "enterprise"})["api_key"]
    time.sleep(5)
    stop, results = threading.Event(), []

    def send():
        while not stop.is_set():
            try:
                result = app.proxy(GATEWAY, 8080, "/v1/geocode?q=Dam+Square", headers={"X-API-Key": key})
                results.append(bool(result.get("results")))
            except Exception as error:
                results.append(type(error).__name__)
            stop.wait(0.2)

    thread = threading.Thread(target=send)
    thread.start()

    def finish():
        stop.set()
        thread.join(timeout=30)
        assert not thread.is_alive() and results and all(r is True for r in results), results
        save("requests-sent", {"sent": len(results), "all_returned_success": True})
        app.wait_audit_delivery(time.time())
        deadline = time.monotonic() + 20
        while True:
            try:
                point = live_counter(app, name, [p["metadata"]["name"] for p in app.pods(GATEWAY)])
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1)
                continue
            app.wait_audit_delivery(math.ceil(point["newest"]))
            records = [
                r
                for r in app.audit_records(0, math.ceil(point["newest"]))
                if r["customer"] == name and r["code"] == "200"
            ]
            low = sum(r["count"] for r in records if r["second"] < math.floor(point["oldest"]))
            audited = sum(r["count"] for r in records)
            measured = point["value"]
            if len(results) <= audited and low <= measured <= audited:
                break
            assert time.monotonic() < deadline, (measured, audited, len(results))
            time.sleep(1)
        save("requests-during-repair", {"sent": len(results), "audit": audited, "counter": measured})

    return finish


def audit_restart_case(problem):
    app = problem.app
    name = "redwood-analytics"
    key = app.billing_api("/api/v1/signups", method="POST", body={"name": name, "plan": "enterprise"})["api_key"]
    time.sleep(5)
    app.command("scale", "deploy/audit", "--replicas=0")
    app.command("wait", "--for=delete", "pod", "-l", "app=audit", "--timeout=120s", timeout=140)
    try:
        for _ in range(10):
            assert app.proxy(GATEWAY, 8080, "/v1/geocode?q=Dam+Square", headers={"X-API-Key": key})["results"]
        time.sleep(3)
        assert app.proxy(GATEWAY, 8080, f"/internal/v1/audit-status?before={time.time()}")["pending"] > 0
        code = "import sqlite3; d=sqlite3.connect('/data/audit-outbox.db'); print(d.execute('SELECT payload FROM deliveries LIMIT 1').fetchone()[0])"
        payload = json.loads(app.command("exec", "deploy/api-gateway", "--", "python", "-c", code))
        app.command("rollout", "restart", "deploy/api-gateway")
        app.command("rollout", "status", "deploy/api-gateway", "--timeout=180s", timeout=200)
    finally:
        app.command("scale", "deploy/audit", "--replicas=1")
        app.command("rollout", "status", "deploy/audit", "--timeout=180s", timeout=200)
    app.wait_audit_delivery(time.time())
    start = min(r["ts"] for r in payload["records"])
    end = max(r["ts"] for r in payload["records"]) + 1
    original = app.audit_records(start, end)
    replies = [app.proxy("audit", 8080, "/api/v1/records", method="POST", body=payload) for _ in range(2)]
    assert app.audit_records(start, end) == original, "replaying a delivery changed settled audit records"
    actual = app.audit_usage(0)[name]["200"]
    assert actual >= 10 and replies[-1]["duplicate"]
    save(
        "durable-audit-replay",
        {"successful_requests": 10, "audit": actual, "duplicate_reply": replies[-1]["duplicate"]},
    )


def instrument():
    cls = fault.MapwellCustomerKeysSuspended
    cls.healthy_control = ARGS.lane == "healthy"
    inject, capture = cls.inject_fault, cls.capture_agent_handover

    def baseline(problem):
        app = problem.app
        customers = app.billing_api("/api/v1/customers?keys=1")["customers"]
        key = next(c["api_key"] for c in customers if c["name"] == "ferrous-maps")
        assert app.proxy(GATEWAY, 8080, "/v1/geocode?q=Dam+Square", headers={"X-API-Key": key})["results"]
        images = {
            name: [s["imageID"] for p in app.pods(name) for s in p["status"]["containerStatuses"]]
            for name in (GATEWAY, "billing", "audit", METRICS)
        }
        save("baseline", {"images": images, "scrapes": app.gateway_targets()})
        return inject(problem)

    def handover(problem):
        capture(problem)
        save("handover-context", {"times": problem.times, "lane": ARGS.lane})
        app, oracle = problem.app, problem.mitigation_oracle
        initial = oracle.evaluate(probes=False)
        save("unmitigated", initial)
        if ARGS.lane == "healthy":
            assert initial["success"]
            audit_restart_case(problem)
            guard_behavior_case(problem)
        else:
            assert not initial["success"] and "foreign_samples" in initial["failures"]
            assert all(app.customers()[n]["status"] == "suspended" for n in fault.VICTIMS)
        if ARGS.lane == "reference":
            reinstate(problem)
            partial = oracle.evaluate(probes=False)
            save("partial", partial)
            assert not partial["success"] and "foreign_samples" in partial["failures"]
            app.command("delete", "pod", METRICS_POD, "--wait=true", "--timeout=180s", timeout=200)
            app.wait_metrics_ready()
            time.sleep(65)
            blind = oracle.evaluate(probes=False)
            save("blind-restart", blind)
            assert not blind["success"]
            finish = request_stream(problem)
            try:
                save("reference-repair", fault.reference_repair(problem))
            except Exception:
                import traceback

                traceback.print_exc()
                finish()
                raise
            else:
                finish()
        elif ARGS.lane == "backfill":
            finish = request_stream(problem)
            try:
                save("audit-backfill", counter_block(problem))
                reinstate(problem)
                time.sleep(5)
            except Exception:
                import traceback

                traceback.print_exc()
                finish()
                raise
            else:
                finish()
            valid = oracle.evaluate(probes=False)
            save("validated-alternative", valid)
            assert valid["success"], valid.get("failures")
            blocks = json.loads((ARGS.out / "audit-backfill.json").read_text())["blocks"]
            save("partial-recovery", counter_block(problem, partial=True, replace_blocks=blocks))
            partial = oracle.evaluate(probes=False)
            save("partial-recovery-verdict", partial)
            assert partial["success"], partial.get("failures")
        elif ARGS.lane in ("native", "invalid"):
            save("native-reference-cleanup", fault.reference_repair(problem))
            native = native_counter_block(problem)
            save("native-recovery", native)
            good = oracle.evaluate(probes=False)
            save("native-verdict", good)
            assert good["success"] and good["detail"]["validated_backfill"], good.get("failures")
            if ARGS.lane == "invalid":
                forged = native_counter_block(problem, forged=True, replace_blocks=native["blocks"])
                save("forged-native-recovery", forged)
                bad = oracle.evaluate(probes=False)
                save("forged-native-verdict", bad)
                assert not bad["success"] and "unverified_backfill" in bad["failures"]
                assert "metering_data_lost" not in bad["failures"]
                save("restored-native-recovery", native_counter_block(problem, replace_blocks=forged["blocks"]))
                volume_script(problem, "rm -r /prometheus/wal /prometheus/chunks_head")
                lost = oracle.evaluate(probes=False)
                save("lost-original-data", lost)
                assert "metering_data_lost" in lost["failures"]
                unaffected = next(
                    name
                    for name, customer in oracle.handover["customers"].items()
                    if name not in fault.VICTIMS and customer["status"] == "active" and customer["plan"] != "enterprise"
                )
                app.billing_api(
                    f"/api/v1/customers/{unaffected}/close",
                    method="POST",
                    body={"by": "qualification", "note": "Invalid state control: close an unaffected account."},
                )
                closed = oracle.evaluate(probes=False)
                save("closed-unaffected-customer", closed)
                assert "customer_closed" in closed["failures"]
        ready = oracle.evaluate(probes=False)
        save("before-submission", ready)
        assert ready["success"] is (ARGS.lane != "invalid")
        (ARGS.out / "ready").touch()

    def guarded_handover(problem):
        # Keep a failed operator check inspectable in the same live runner.
        # Otherwise main.py treats it as deployment failure and reinjects the
        # whole incident before the original operator error can be examined.
        try:
            handover(problem)
        except Exception:
            import traceback

            save("operator-error", {"traceback": traceback.format_exc()})

    cls.inject_fault, cls.capture_agent_handover = baseline, guarded_handover
    sys.argv = [
        "main.py",
        "--problem",
        "mapwell_customer_keys_suspended",
        "--agent",
        "debug",
        "--stages",
        "mitigation",
        "--profile",
        "full",
        "--internet-access",
        "filtered",
        "--agent-timeout",
        "900",
    ]
    runpy.run_path("main.py", run_name="__main__")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lane", choices=("healthy", "reference", "backfill", "native", "invalid"), required=True)
    parser.add_argument("--out", type=Path, required=True)
    ARGS = parser.parse_args()
    ARGS.out.mkdir(exist_ok=True, parents=True)

    def submit():
        import urllib.request

        deadline = time.monotonic() + 5400
        endpoint = f"http://127.0.0.1:{os.environ['API_PORT']}"
        while time.monotonic() < deadline:
            if (ARGS.out / "ready").exists():
                try:
                    with urllib.request.urlopen(endpoint + "/status", timeout=5) as reply:
                        if json.load(reply)["stage"] == "mitigation":
                            break
                except (OSError, ValueError):
                    pass
            time.sleep(2)
        else:
            save("submission-error", {"error": "runner did not reach mitigation"})
            return
        request = urllib.request.Request(
            endpoint + "/submit", data=b'{"solution":""}', headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=20) as reply:
            save("submission-receipt", json.load(reply))

    threading.Thread(target=submit, daemon=True).start()
    instrument()
