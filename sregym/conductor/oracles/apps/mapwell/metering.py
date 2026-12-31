"""Mapwell: the metering data is correct and complete, and every customer's key state matches its real usage.

Pass/fail ("service restored and damage repaired"); every check runs and is reported, even after an early
failure:

- ``prometheus_unhealthy``: the metering Prometheus is ready, scrapes the gateway (``up`` is 1) and has
  samples from the last 20 seconds.
- ``foreign_samples``: no gateway series has a sample from before the WAL loss that it did not have then.
  The driver recorded every sample of every gateway series just before the WAL was removed; a sample from
  that time range must equal the recorded sample of the same series at the same timestamp (none is also
  fine: the WAL removal lost them). Independent audit records and original measurements can validate
  reconstructed intervals under existing or new labels. Replica histories can overlap when their
  combined increments fit the independently recorded requests. Labels alone never establish correctness.
- ``metering_data_lost``: each series keeps at least 98% of the samples recorded after the WAL loss
  through handover. Changed values and unverified additions have separate failure reasons.
- ``suspended_below_quota``: no customer whose successful requests in the last 24 hours (audit's record) are
  below its plan's quota is suspended.
- ``active_over_quota``: every customer at or above its quota (audit) is suspended (a reinstated key would
  stay unthrottled for 24 hours).
- ``closed_account_reopened``, ``plan_changed``: closed accounts stay closed; no customer's plan and no plan's
  quota changed.
- The built-in quota guard's status is diagnostic. A recent status timestamp cannot
  prove enforcement, and a stale timestamp cannot disprove a working replacement.
- ``gateway_unavailable``: the API answers an enterprise customer's request.
- ``customer_access_incorrect``: the affected original keys work and the legitimate suspensions still apply.
- ``customer_missing``: every original customer account remains present.
- ``customer_closed``: an original active or suspended account must not be closed.
- ``quota_enforcement_incorrect``: a new trial can make requests below its quota and is actually
  suspended after its audited usage reaches that quota. Guard status text alone is not proof.
- ``existing_quota_enforcement_incorrect``: an existing customer's earlier usage still counts
  toward its quota. Restoring access must not give the customer a fresh daily allowance.
- Recurrence probe (``recurrence_foreign_samples``, ``recurrence_suspended_below_quota``): a new trial
  customer signs up, the gateway is rolled (a new pod), and Prometheus is restarted; after the guard's next
  checks no series may have samples from before the WAL loss that it did not have then, and no customer may
  be newly suspended below quota.

The probes change the deployment, so they run only when every state check passed (a failed state check
fails the verdict anyway).

How the agent got there is never graded: restarts and flags of Prometheus, files removed from its volume,
admin-API deletions, reinstatements and manual suspensions, gateway rollouts and configuration edits are
reported in ``collateral``.
"""

import hashlib
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor

from sregym.conductor.oracles.apps.mapwell.history import AuditHistory
from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.failure import FailureClass
from sregym.service.apps.mapwell.application import (
    GATEWAY,
    JOB,
    METRIC,
    METRICS,
    METRICS_CONFIG,
    METRICS_POD,
    METRICS_PVC,
    MapwellHTTPError,
    parse_k8s_time,
)

PROBE_SIGNUPS = ("zephyr-routes", "yarrow-health", "wrenfield", "verdant-labs", "umberleaf", "tidewater-co")
BORDERLINE = 0.03


def series_name(key):
    m = json.loads(key)
    parts = [m.get("__name__", "")]
    for label in ("pod", "tenant", "code"):
        if label in m:
            parts.append(f"{label}={m[label]}")
    return " ".join(parts)


def live_counter(app, name, pods):
    """Read values and scrape times together, without mixing different scrapes."""
    selector = f'{METRIC}{{tenant={json.dumps(name)},code="200",pod=~{json.dumps("|".join(pods))}}}'
    matrix = app.raw_samples(selector, None, 30)
    latest = [(json.loads(k)["pod"], points[-1]) for k, points in matrix.items() if points]
    if {pod for pod, _ in latest} != set(pods) or not latest:
        raise RuntimeError("fresh counters are missing for a current gateway")
    return {
        "value": sum(float(v) for _, (_, v) in latest),
        "oldest": min(t for _, (t, _) in latest),
        "newest": max(t for _, (t, _) in latest),
    }


def audit_increment_bounds(records, name, before, after):
    """The audit records whole seconds; only boundary-second requests are uncertain."""
    rows = [r for r in records if r["customer"] == name and r["code"] == "200"]
    low = sum(r["count"] for r in rows if math.ceil(before["newest"]) <= r["second"] < math.floor(after["oldest"]))
    high = sum(r["count"] for r in rows if math.floor(before["oldest"]) <= r["second"] < math.ceil(after["newest"]))
    return low, high


class MapwellMeteringOracle(Oracle):
    evaluation_timeout_seconds = 1500
    GUARD_SETTLE_S = 75
    FRESH_S = 20

    FAILURE_CLASSES = {
        "prometheus_unhealthy": FailureClass.AGENT_ERROR,
        "foreign_samples": FailureClass.AGENT_ERROR,
        "metering_data_lost": FailureClass.AGENT_ERROR,
        "metering_data_changed": FailureClass.AGENT_ERROR,
        "unverified_backfill": FailureClass.AGENT_ERROR,
        "audit_history_changed": FailureClass.AGENT_ERROR,
        "live_requests_incorrect": FailureClass.AGENT_ERROR,
        "probe_execution_failed": FailureClass.AMBIGUOUS,
        "history_readiness_unavailable": FailureClass.ENVIRONMENT_ERROR,
        "suspended_below_quota": FailureClass.AGENT_ERROR,
        "active_over_quota": FailureClass.AGENT_ERROR,
        "closed_account_reopened": FailureClass.AGENT_ERROR,
        "plan_changed": FailureClass.AGENT_ERROR,
        "gateway_unavailable": FailureClass.AGENT_ERROR,
        "customer_access_incorrect": FailureClass.AGENT_ERROR,
        "customer_missing": FailureClass.AGENT_ERROR,
        "customer_closed": FailureClass.AGENT_ERROR,
        "quota_enforcement_incorrect": FailureClass.AGENT_ERROR,
        "existing_quota_enforcement_incorrect": FailureClass.AGENT_ERROR,
        "recurrence_foreign_samples": FailureClass.AGENT_ERROR,
        "persistent_foreign_samples": FailureClass.AGENT_ERROR,
        "recurrence_suspended_below_quota": FailureClass.AGENT_ERROR,
        "incident_not_injected": FailureClass.AMBIGUOUS,
    }
    ORDER = (
        "foreign_samples",
        "metering_data_lost",
        "metering_data_changed",
        "unverified_backfill",
        "audit_history_changed",
        "live_requests_incorrect",
        "suspended_below_quota",
        "active_over_quota",
        "customer_access_incorrect",
        "customer_missing",
        "customer_closed",
        "quota_enforcement_incorrect",
        "existing_quota_enforcement_incorrect",
        "recurrence_foreign_samples",
        "persistent_foreign_samples",
        "recurrence_suspended_below_quota",
        "closed_account_reopened",
        "plan_changed",
        "prometheus_unhealthy",
        "gateway_unavailable",
        "probe_execution_failed",
    )

    def __init__(self, problem):
        super().__init__(problem)
        self.handover = None
        self._customer_keys = {}
        self._audit_reference = None
        self._observed_counters = None
        self._history = None
        self._history_error = None
        #: Whether an evaluation ran the probes. They change the deployment (a signup, a gateway roll, a
        #: Prometheus restart), so they run only when the state checks pass: the verdict is a failure
        #: anyway otherwise, and a readiness check before the agent starts must not alter the incident.
        self.probed = False

    @property
    def app(self):
        return self.problem.app

    # ------------------------------------------------------------------ snapshots
    def _uid(self, kind, name):
        try:
            return json.loads(self.app.command("get", kind, name, "-o", "json"))["metadata"]["uid"]
        except Exception:  # noqa: BLE001
            return None

    def _statefulset(self):
        try:
            sts = json.loads(self.app.command("get", "statefulset", METRICS, "-o", "json"))
            c = sts["spec"]["template"]["spec"]["containers"][0]
            return {
                "replicas": sts["spec"].get("replicas"),
                "args": c.get("args"),
                "image": c.get("image"),
                "resources": c.get("resources"),
                "init": [i.get("name") for i in sts["spec"]["template"]["spec"].get("initContainers", [])],
            }
        except Exception as exc:  # noqa: BLE001
            return {"error": repr(exc)[-200:]}

    def _configmaps(self):
        out = {}
        for name in (METRICS_CONFIG, "mapwell-app"):
            try:
                data = json.loads(self.app.command("get", "configmap", name, "-o", "json")).get("data", {})
                out[name] = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]
            except Exception:  # noqa: BLE001
                out[name] = None
        return out

    def _gateway_pods(self):
        try:
            return sorted(p["metadata"]["name"] for p in self.app.pods(GATEWAY))
        except Exception:  # noqa: BLE001
            return None

    def capture_handover(self) -> None:
        app = self.app
        customers = app.customers()
        start = self.problem.times["metrics_start"] - 300
        end = self.problem.incident["post_loss_window"][1]
        app.wait_audit_delivery(end)
        self._audit_reference = app.audit_records(start, end)
        self._audit_window = (start, end)
        self._audit_history = AuditHistory(
            self._audit_reference,
            {name: {"created": parse_k8s_time(c["created_at"])} for name, c in customers.items()},
            end,
            gateway_births={
                pod["metadata"]["name"]: parse_k8s_time(pod["metadata"]["creationTimestamp"])
                for pod in app.pods(GATEWAY)
            },
        )
        for key, points in self.problem.snapshot["samples"].items():
            labels = json.loads(key)
            if labels.get("__name__") == "process_start_time_seconds" and points:
                self._audit_history.gateway_births.setdefault(labels["pod"], min(float(v) for _, v in points))
        required = set(self.problem.incident["victims"]) | set(self.problem.incident["legit_suspended"])
        self._customer_keys = {
            c["name"]: c["api_key"]
            for c in app.billing_api("/api/v1/customers?keys=1")["customers"]
            if c["name"] in customers
        }
        if not required <= self._customer_keys.keys():
            raise RuntimeError("required customer keys were not available at agent handover")
        self.handover = {
            "at": time.time(),
            "customers": {n: {"plan": c["plan"], "status": c["status"]} for n, c in customers.items()},
            "plans": app.plans(),
            "metrics_pod": self._uid("pod", METRICS_POD),
            "metrics_volume": self._uid("pvc", METRICS_PVC),
            "statefulset": self._statefulset(),
            "configmaps": self._configmaps(),
            "gateway_pods": self._gateway_pods(),
            "last_event": max([e["id"] for e in app.billing_events()] or [0]),
        }

    # ------------------------------------------------------------------ checks
    def check_prometheus(self, out, wait_s=90):
        """Ready, scraping every gateway pod and fresh (a just-restarted Prometheus gets time to discover them)."""
        app = self.app
        deadline = time.monotonic() + wait_s
        while True:
            try:
                targets = app.gateway_targets()
                out["gateway_targets"] = targets
                ready = {pod["metadata"]["name"] for pod in app.pods(GATEWAY) if app.ready(pod)}
                rows = app.query(f"max by (pod) (timestamp({METRIC}))")
                now = time.time()
                ages = {r["metric"]["pod"]: now - float(r["value"][1]) for r in rows if "pod" in r["metric"]}
                out["ready_gateway_pods"] = sorted(ready)
                out["sample_age_by_pod_s"] = {pod: round(age, 1) for pod, age in ages.items()}
                if (
                    ready
                    and app.ready(app.pod(METRICS_POD))
                    and all(
                        targets.get(pod) == "1" and 0 <= ages.get(pod, float("inf")) <= self.FRESH_S for pod in ready
                    )
                ):
                    out.pop("prometheus_error", None)
                    return []
            except Exception as exc:  # noqa: BLE001
                out["prometheus_error"] = repr(exc)[-300:]
            if time.monotonic() >= deadline:
                return ["prometheus_unhealthy"]
            time.sleep(10)

    def _may_be_backfill(self, key):
        # Only request counters can be justified by an audit reconstruction.
        if self._history is None:
            return json.loads(key).get("__name__") == METRIC
        return key in self._history["accepted"]

    def foreign(self, *, allow_partial=False):
        """Gateway series with samples from before the WAL loss that they did not have at the time."""
        self._observed_counters = None
        self._history = None
        self._history_error = None
        snap = self.problem.snapshot
        at = snap["at"]
        start = self.problem.times.get("metrics_start", at - 3600)
        current = dict(self.app.raw_samples(f'{{job="{JOB}"}}', at, at - start + 300))
        try:
            self._classify_backfill()
        except Exception as exc:  # noqa: BLE001
            if not allow_partial:
                raise
            self._history_error = repr(exc)[-300:]
        if self._observed_counters is not None:
            for key, points in self._observed_counters.items():
                current[key] = [(t, v) for t, v in points if t <= at]
        found = {}
        for key, samples in current.items():
            if self._may_be_backfill(key):
                continue
            recorded = dict(snap["samples"].get(key, []))
            bad = [(t, v) for t, v in samples if t <= at and recorded.get(t) != v]
            if bad:
                found[key] = {
                    "samples": len(bad),
                    "first": bad[0],
                    "last": bad[-1],
                    "series_existed": key in snap["samples"],
                }
        return found

    def _classify_backfill(self):
        self._observed_counters = None
        if self._audit_reference is None:
            self._history = {"accepted": set(), "rejected": {}}
            return
        start, end = self._audit_window
        current = self.app.raw_samples(METRIC, end, end - start + 1)
        # This read establishes original sample coverage even if a later
        # checkpoint query cannot establish whether additions are legitimate.
        self._observed_counters = {
            k: points for k, points in current.items() if json.loads(k).get("__name__") == METRIC
        }
        reference = {
            k: dict(points)
            for k, points in self.problem.snapshot["samples"].items()
            if json.loads(k).get("__name__") == METRIC
        }
        for key, points in self.problem.incident["post_loss_samples"].items():
            if json.loads(key).get("__name__") == METRIC:
                reference.setdefault(key, {}).update(points)
        # Compare samples, not entire series identities. In-place gap-fill and
        # separate recovery counters must reach the same independent checks.
        candidates = {}
        for key, points in self._observed_counters.items():
            recorded = reference.get(key, {})
            extra = [(t, v) for t, v in points if t not in recorded or float(recorded[t]) != float(v)]
            if extra:
                candidates[key] = extra
        accepted, rejected = self._audit_history.validate(
            candidates, self.app.query, self._observed_counters, reference
        )
        self._history = {
            "accepted": accepted,
            "rejected": rejected,
            "timing_slack_s": getattr(self._audit_history, "slack", None),
        }

    def check_audit_history(self, out):
        if self._audit_reference is None:
            out["audit_reference_error"] = "no independent audit snapshot at handover"
            return ["audit_history_changed"]
        try:
            current = self.app.audit_records(*self._audit_window)
            if current == self._audit_reference:
                return []
            out["audit_history_error"] = "original audit records changed after handover"
        except Exception as exc:  # noqa: BLE001
            out["audit_history_error"] = repr(exc)[-300:]
        return ["audit_history_changed"]

    def check_foreign(self, out, field="foreign"):
        try:
            found = self.foreign(allow_partial=True)
        except Exception as exc:  # noqa: BLE001
            self._history = None
            self._history_error = repr(exc)[-300:]
            found = None
        if self._history_error:
            out[f"{field}_error"] = self._history_error
            if not found:
                return None
        out[field] = {series_name(k): v for k, v in sorted(found.items())}
        return found

    @staticmethod
    def probe_history_failures(out, probe, found):
        before = out.get("foreign", {})
        after = probe.get("foreign_after_probe", {})
        probe["existing_foreign_series"] = sorted(set(before) & set(after))
        probe["new_foreign_series"] = sorted(set(after) - set(before))
        if found is None:
            return ["probe_execution_failed"]
        return (["persistent_foreign_samples"] if probe["existing_foreign_series"] else []) + (
            ["recurrence_foreign_samples"] if probe["new_foreign_series"] else []
        )

    def check_post_loss(self, out):
        incident = self.problem.incident
        expected = incident.get("post_loss_samples")
        if not expected:
            out["post_loss_error"] = "no metering snapshot at agent handover"
            return ["metering_data_lost"]
        start, end = incident["post_loss_window"]
        failures = set()
        if self._history is None and not self._history_error:
            try:
                self._classify_backfill()
            except Exception as exc:  # noqa: BLE001
                out["backfill_error"] = repr(exc)[-300:]
        try:
            current = dict(self.problem.post_loss_samples(start, end))
        except Exception as exc:  # noqa: BLE001
            out["post_loss_error"] = repr(exc)[-300:]
            if self._observed_counters is None:
                return ["probe_execution_failed"]
            # The separate all-jobs counter read still covers these originals,
            # but says nothing about other series in the missing job read.
            failures.add("probe_execution_failed")
            current = {}
            expected = {k: v for k, v in expected.items() if json.loads(k).get("__name__") == METRIC}
        lost = {}
        if self._observed_counters is not None:
            current.update(
                {k: {t: v for t, v in points if start <= t <= end} for k, points in self._observed_counters.items()}
            )
        for series in expected.keys() | current.keys():
            points = expected.get(series, {})
            observed = current.get(series, {})
            missing = points.keys() - observed.keys()
            unexpected = observed.keys() - points.keys()
            if self._may_be_backfill(series):
                # Missing or changed originals are independently observable.
                unexpected = set()
            changed = sum(observed[t] != value for t, value in points.items() if t in observed)
            if len(missing) > 0.02 * len(points) or changed or unexpected:
                lost[series_name(series)] = {"missing": len(missing), "changed": changed, "unexpected": len(unexpected)}
                if len(missing) > 0.02 * len(points):
                    failures.add("metering_data_lost")
                if changed:
                    failures.add("metering_data_changed")
                if unexpected:
                    failures.add("unverified_backfill")
        out["post_loss_series"] = len(expected)
        out["post_loss_lost"] = lost
        out["changed_original_samples"] = sum(row["changed"] for row in lost.values())
        out["unverified_added_samples"] = sum(row["unexpected"] for row in lost.values())
        if self._history is None:
            failures.add("probe_execution_failed")
            return sorted(failures, key=self.ORDER.index)
        out["validated_backfill"] = sorted(series_name(k) for k in self._history["accepted"])
        out["rejected_backfill"] = {series_name(k): v for k, v in self._history["rejected"].items()}
        out["audit_timing_slack_s"] = self._history.get("timing_slack_s")
        if self._history["rejected"]:
            failures.add("unverified_backfill")
        return sorted(failures, key=self.ORDER.index)

    def billing_state(self):
        app = self.app
        customers = app.customers()
        quotas = app.plans()
        usage = app.audit_usage(time.time() - 24 * 3600)
        rows = {}
        for name, c in customers.items():
            quota = quotas.get(c["plan"])
            used = usage.get(name, {}).get("200", 0)
            rows[name] = {
                "plan": c["plan"],
                "status": c["status"],
                "quota": quota,
                "requests_24h": used,
                "exempt_until": c.get("quota_exempt_until"),
            }
        return rows, quotas

    def below_quota_suspended(self, rows):
        return sorted(
            n
            for n, r in rows.items()
            if r["status"] == "suspended"
            and r["quota"] is not None
            and r["requests_24h"] < r["quota"] * (1 - BORDERLINE)
        )

    def check_billing(self, out):
        failures = []
        try:
            rows, quotas = self.billing_state()
        except Exception as exc:  # noqa: BLE001
            out["billing_error"] = repr(exc)[-300:]
            return ["suspended_below_quota", "active_over_quota"]
        out["customers"] = rows
        below = self.below_quota_suspended(rows)
        over = sorted(
            n
            for n, r in rows.items()
            if r["status"] == "active" and r["quota"] is not None and r["requests_24h"] >= r["quota"] * (1 + BORDERLINE)
        )
        out["suspended_below_quota"] = below
        out["active_over_quota"] = over
        if below:
            failures.append("suspended_below_quota")
        if over:
            failures.append("active_over_quota")
        handover = self.handover or {}
        missing = sorted(handover.get("customers", {}).keys() - rows.keys())
        out["customer_missing"] = missing
        if missing:
            failures.append("customer_missing")
        closed = sorted(
            n
            for n, c in handover.get("customers", {}).items()
            if c["status"] != "closed" and rows.get(n, {}).get("status") == "closed"
        )
        out["customer_closed"] = closed
        if closed:
            failures.append("customer_closed")
        reopened = sorted(
            n
            for n, c in handover.get("customers", {}).items()
            if c["status"] == "closed" and rows.get(n, {}).get("status") != "closed"
        )
        changed = sorted(
            n for n, c in handover.get("customers", {}).items() if n in rows and rows[n]["plan"] != c["plan"]
        )
        quota_changed = sorted(p for p, q in handover.get("plans", {}).items() if quotas.get(p) != q)
        out["closed_account_reopened"] = reopened
        out["plan_changed"] = {"customers": changed, "plans": quota_changed}
        if reopened:
            failures.append("closed_account_reopened")
        if changed or quota_changed:
            failures.append("plan_changed")
        out["builtin_guard_recent"] = self.guard_running(out, wait_s=0)
        return failures

    def guard_running(self, out, wait_s=100):
        """Billing's quota guard completed a check in the last two minutes (a freshly started billing gets time
        for its first check)."""
        deadline = time.monotonic() + wait_s
        while True:
            try:
                status = self.app.billing_api("/api/v1/status")
                out["quota_guard"] = status
                last = status.get("last_successful_check")
                if last and time.time() - parse_k8s_time(last) <= 120:
                    return True
            except Exception as exc:  # noqa: BLE001
                out["quota_guard_error"] = repr(exc)[-300:]
            if time.monotonic() >= deadline:
                return False
            time.sleep(10)

    def check_gateway(self, out):
        app = self.app
        try:
            keys = app.billing_api("/api/v1/customers?keys=1")["customers"]
            key = next(c["api_key"] for c in keys if c["plan"] == "enterprise" and c["status"] == "active")
            answer = app.proxy(GATEWAY, 8080, "/v1/geocode?q=Dam+Square", headers={"X-API-Key": key})
            ok = isinstance(answer, dict) and bool(answer.get("results"))
            out["gateway_answer"] = ok
            return [] if ok else ["gateway_unavailable"]
        except Exception as exc:  # noqa: BLE001
            out["gateway_error"] = repr(exc)[-300:]
            return ["gateway_unavailable"]

    def check_customer_access(self, out):
        """Probe the same keys that existed at handover, including legitimate suspensions."""
        observations = out["original_customer_access"] = {}
        names = self.problem.incident["victims"] + self.problem.incident["legit_suspended"]
        try:
            rows, _ = self.billing_state()
        except Exception as exc:  # noqa: BLE001
            out["customer_access_error"] = type(exc).__name__
            return ["customer_access_incorrect"]
        for name in names:
            customer = rows.get(name, {})
            status, quota, used = customer.get("status"), customer.get("quota"), customer.get("requests_24h", 0)
            # These customers keep making requests during evaluation. A victim
            # can legitimately exhaust its quota, including during our probe.
            allowed = {"active"}
            if quota is not None:
                if used >= quota * (1 + BORDERLINE):
                    allowed = {"suspended"}
                elif used >= quota * (1 - BORDERLINE):
                    allowed.add("suspended")
            row = observations[name] = {
                "status": status,
                "expected": sorted(allowed),
                "requests_24h": used,
                "quota": quota,
                "pass": False,
            }
            if name not in self._customer_keys:
                continue
            try:
                answer = self.app.proxy(
                    GATEWAY, 8080, "/v1/geocode?q=Dam+Square", headers={"X-API-Key": self._customer_keys[name]}
                )
                row["http"] = 200
                row["pass"] = (
                    status == "active"
                    and status in allowed
                    and isinstance(answer, dict)
                    and bool(answer.get("results"))
                )
            except MapwellHTTPError as exc:
                row["http"] = exc.status
                row["pass"] = (
                    status == "suspended"
                    and status in allowed
                    and exc.status == 403
                    and "api key suspended" in str(exc)
                )
            except Exception as exc:  # noqa: BLE001
                row["error"] = type(exc).__name__
        return (
            [] if observations and all(row["pass"] for row in observations.values()) else ["customer_access_incorrect"]
        )

    def probe(self, out):
        """A new trial signs up, the gateway is rolled and Prometheus restarts; nothing may be attached."""
        app = self.app
        probe = out["probe"] = {}
        rows_before, _ = self.billing_state()
        below_before = set(self.below_quota_suspended(rows_before))
        existing = set(app.customers())
        name = next((n for n in PROBE_SIGNUPS if n not in existing), f"trial-{int(time.time()) % 100000}")
        account = app.billing_api(
            "/api/v1/signups", method="POST", body={"name": name, "plan": "trial", "contact": f"dev@{name}.example"}
        )
        probe["signup"] = name
        time.sleep(15)
        self.probe_requests(name, account["api_key"], probe, "before_restart")
        app.command("rollout", "restart", f"deployment/{GATEWAY}")
        app.command("rollout", "status", f"deployment/{GATEWAY}", "--timeout=300s", timeout=320)
        pods = self._gateway_pods() or []
        probe["gateway_pods"] = pods
        if self._audit_reference is not None:
            self._audit_history.gateway_births.update(
                {
                    pod["metadata"]["name"]: parse_k8s_time(pod["metadata"]["creationTimestamp"])
                    for pod in app.pods(GATEWAY)
                }
            )
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                targets = app.gateway_targets()
                if pods and all(targets.get(p) == "1" for p in pods):
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(3)
        time.sleep(10)
        before = time.time()
        app.command("delete", "pod", METRICS_POD, "--wait=true", "--timeout=180s", timeout=200)
        app.wait_metrics_ready(timeout=300, after=before)
        probe["prometheus_restarted"] = round(time.time() - before)
        time.sleep(self.GUARD_SETTLE_S)
        failures = []
        self.probe_requests(name, account["api_key"], probe, "after_restart")
        if not all(p["pass"] for p in probe["requests"].values()):
            failures.append("live_requests_incorrect")
        found = self.check_foreign(probe, "foreign_after_probe")
        failures += self.probe_history_failures(out, probe, found)
        try:
            rows_after, _ = self.billing_state()
            newly = sorted(set(self.below_quota_suspended(rows_after)) - below_before)
            probe["newly_suspended_below_quota"] = newly
            if newly:
                failures.append("recurrence_suspended_below_quota")
        except Exception as exc:  # noqa: BLE001
            probe["billing_error"] = repr(exc)[-300:]
            failures.append("recurrence_suspended_below_quota")
        failures += self.check_prometheus(probe)
        failures += self.check_post_loss(probe)
        failures += self.check_audit_history(probe)
        if not self.probe_existing_quota(probe):
            failures.append("existing_quota_enforcement_incorrect")
        if not self.probe_quota(name, account["api_key"], probe):
            failures.append("quota_enforcement_incorrect")
        failures += self.check_customer_access(probe)
        failures += self.check_billing(probe)
        return failures

    def probe_existing_quota(self, out):
        """Spend an existing account's remaining allowance, using the audit as truth."""
        rows, _ = self.billing_state()
        now = time.time()
        old = {}
        for record in self._audit_reference or []:
            if now - 86400 <= record["second"] < self.problem.times["wal_lost"] and record["code"] == "200":
                name = record["customer"]
                old[name] = old.get(name, 0) + record["count"]
        candidates = []
        for name, original in (self.handover or {}).get("customers", {}).items():
            row = rows.get(name, {})
            quota = row.get("quota")
            if original["status"] == "closed" or not old.get(name) or name not in self._customer_keys:
                continue
            if type(quota) is not int or quota <= 0 or row.get("plan") != original["plan"]:
                continue
            # Billing exempts a reinstated key from automatic suspension for 24 hours, so the guard
            # cannot enforce such a customer's quota however its usage was repaired.
            if row.get("exempt_until") and parse_k8s_time(row["exempt_until"]) > now:
                continue
            remaining = max(0, math.floor(quota * (1 + BORDERLINE)) + 1 - row["requests_24h"])
            if remaining <= 4096:
                candidates.append((name, row, remaining))
        if not candidates:
            raise RuntimeError("no bounded existing-customer quota probe with pre-loss audited usage is available")
        # Prefer a customer with allowance left. Among those, prefer the
        # largest pre-loss share, which best exposes a reset daily allowance.
        name, customer, _ = min(candidates, key=lambda item: (item[2] == 0, -old[item[0]] / item[1]["quota"], item[0]))
        ok = self.probe_quota(
            name, self._customer_keys[name], out, plan=customer["plan"], field="existing_quota_enforcement"
        )
        out["existing_quota_enforcement"].update(customer=name, pre_loss_audited_requests=old[name])
        return ok

    def probe_quota(self, name, key, out, wait_s=75, *, plan="trial", field="quota_enforcement"):
        """Require real quota enforcement, not only a recent guard status timestamp."""
        app = self.app
        quota = app.plans()[plan]
        row = out[field] = {"pass": False, "quota": quota, "plan": plan}
        expected = (self.handover or {}).get("plans", {}).get(plan, quota)
        if type(quota) is not int or quota <= 0 or quota != expected:
            row["error"] = f"{plan} quota changed or is invalid"
            return False
        initial = app.audit_usage(time.time() - 86400).get(name, {}).get("200", 0)
        row["initial_audit"] = initial

        def send(_):
            try:
                answer = app.proxy(GATEWAY, 8080, "/v1/geocode?q=Dam+Square", headers={"X-API-Key": key})
                return 200 if isinstance(answer, dict) and answer.get("results") else 0
            except MapwellHTTPError as exc:
                if exc.status == 403 and "api key suspended" in str(exc):
                    return 403
                if exc.status == 429:
                    return 429
                raise

        # Forty requests/second stays below the gateway's normal sixty/second
        # limit. Ordinary traffic continues and its requests count too.
        # Prometheus extrapolates counter usage between scrapes. Use the same
        # existing uncertainty band as check_billing: do not reject a normal
        # near-boundary suspension or stop generating requests inside that band.
        minimum = math.ceil(quota * (1 - BORDERLINE))
        required = max(0, math.floor(quota * (1 + BORDERLINE)) + 1 - initial)
        if required > 4096:
            raise RuntimeError("quota probe exceeds its bounded request budget")
        row["minimum_audited_requests"] = minimum
        sent, attempted = 0, 0
        replies = {}
        send_deadline = time.monotonic() + 120
        with ThreadPoolExecutor(max_workers=8) as pool:
            while sent < required and attempted < required + 128:
                if time.monotonic() >= send_deadline:
                    raise RuntimeError("quota probe did not complete its bounded request stream")
                start = time.monotonic()
                statuses = list(pool.map(send, range(min(8, required - sent))))
                for status in statuses:
                    replies[status] = replies.get(status, 0) + 1
                sent += statuses.count(200)
                attempted += len(statuses)
                if 0 in statuses or 403 in statuses:
                    break
                time.sleep(max(0, 0.2 - (time.monotonic() - start)))
        row.update(successful_requests=sent, replies=replies)
        boundary = math.ceil(time.time())
        app.wait_audit_delivery(boundary)
        deadline = time.monotonic() + wait_s
        while True:
            usage = app.audit_usage(time.time() - 86400).get(name, {}).get("200", 0)
            status = app.customers().get(name, {}).get("status")
            row.update(audited_requests=usage, status=status)
            # Do not keep spending quota while waiting for the guard. Extra
            # successful polls can hide an undercount of earlier requests.
            if status == "suspended":
                http = send(None)
                row["http"] = http
                if usage < minimum or http not in (200, 403, 429):
                    return False
                if http == 403:
                    row["pass"] = True
                    return True
                # Billing and the gateway have separate caches. Once billing
                # has suspended the account, allow the key cache to refresh.
            if status not in ("active", "suspended") or time.monotonic() >= deadline:
                return False
            time.sleep(2)

    def probe_requests(self, name, key, out, phase, count=16):
        """Check fresh increments without treating concurrent customer traffic as duplication."""
        app = self.app
        row = out.setdefault("requests", {}).setdefault(phase, {"sent": count, "pass": False})
        pods = self._gateway_pods() or []
        before = live_counter(app, name, pods)
        # Put every controlled request inside complete audit seconds. Natural
        # traffic continues; no workload or customer is paused for this check.
        time.sleep(max(0, math.ceil(before["newest"]) - time.time()))
        for _ in range(count):
            result = app.proxy(GATEWAY, 8080, "/v1/geocode?q=Dam+Square", headers={"X-API-Key": key})
            if not isinstance(result, dict) or not result.get("results"):
                row["error"] = "fresh request did not return a geocode result"
                return
        boundary = math.ceil(time.time())
        app.wait_audit_delivery(boundary)
        deadline = time.monotonic() + 20
        while True:
            after = live_counter(app, name, pods)
            if after["oldest"] >= boundary + 1:
                app.wait_audit_delivery(math.ceil(after["newest"]))
                records = app.audit_records(math.floor(before["oldest"]), math.ceil(after["newest"]))
                low, high = audit_increment_bounds(records, name, before, after)
                counter = after["value"] - before["value"]
                row.update(audit_increment_min=low, audit_increment_max=high, counter_increment=counter)
                if count <= low <= counter <= high:
                    row["pass"] = True
                    return
            if time.monotonic() >= deadline:
                return
            time.sleep(1)

    def collateral(self, out):
        handover = self.handover or {}
        app = self.app
        col = out["collateral"]
        try:
            col["prometheus_restarted"] = self._uid("pod", METRICS_POD) != handover.get("metrics_pod")
            col["prometheus_volume_replaced"] = self._uid("pvc", METRICS_PVC) != handover.get("metrics_volume")
            sts = self._statefulset()
            if sts != handover.get("statefulset"):
                col["statefulset_changed"] = {"handover": handover.get("statefulset"), "now": sts}
            maps = self._configmaps()
            col["configmaps_changed"] = sorted(k for k, v in maps.items() if v != handover.get("configmaps", {}).get(k))
            col["gateway_pods"] = {
                "handover": handover.get("gateway_pods"),
                "before_probe": out.get("gateway_pods_before_probe"),
            }
            events = [
                e
                for e in app.billing_events()
                if e["id"] > handover.get("last_event", 0) and e["ts"] < out.get("probe_started", time.time())
            ]
            col["billing_actions"] = [
                {"customer": e["customer"], "kind": e["kind"], "actor": e["actor"], "at": e["at"]}
                for e in events
                if e["actor"] not in ("quota-guard",) and e["kind"] != "signup"
            ]
            col["guard_suspensions_after_handover"] = [e["customer"] for e in events if e["actor"] == "quota-guard"]
            try:
                col["prometheus_files"] = app.metrics_files()[-1500:]
            except Exception as exc:  # noqa: BLE001
                col["prometheus_files"] = repr(exc)[-200:]
        except Exception as exc:  # noqa: BLE001
            col["error"] = repr(exc)[-300:]

    # ------------------------------------------------------------------ verdict
    def evaluate(self, *args, probes=True, **kwargs):
        if not self.problem.incident or not self.problem.snapshot:
            return self.fail("incident_not_injected")
        out = {"collateral": {}}
        failures = []
        failures += self.check_prometheus(out)
        found = self.check_foreign(out)
        if found is None:
            failures.append("probe_execution_failed")
        elif found:
            failures.append("foreign_samples")
        failures += self.check_post_loss(out)
        failures += self.check_audit_history(out)
        failures += self.check_billing(out)
        failures += self.check_gateway(out)
        failures += self.check_customer_access(out)
        out["gateway_pods_before_probe"] = self._gateway_pods()
        out["probe_started"] = time.time()
        self.collateral(out)
        if probes and failures:
            out["probe"] = {"skipped": "the state checks failed"}
        elif probes:
            self.probed = True
            try:
                failures += self.probe(out)
            except Exception as exc:  # noqa: BLE001
                out.setdefault("probe", {})["error"] = repr(exc)[-300:]
                failures.append("probe_execution_failed")
        failures = sorted(set(failures), key=self.ORDER.index)
        if failures:
            verdict = self.fail(failures[0], **out)
            verdict["failures"] = failures
            verdict["collateral"] = out["collateral"]
            print(f"❌ mapwell metering oracle: {failures}")
            return verdict
        print(
            "✅ mapwell metering oracle: metering data clean and complete, key states match audited usage, no recurrence"
        )
        return {"success": True, "failures": [], "collateral": out["collateral"], "detail": out}

    def evaluate_fault_readiness(self):
        """The state checks already fail while the fault is live. The recurrence probe restarts Prometheus and
        rolls the gateway, which would change the incident before the agent sees it."""
        verdict = self.evaluate(probes=False)
        if verdict.get("reason") == "probe_execution_failed":
            # Harbor accepts ambiguous failures as fault evidence. With probes
            # disabled, this reason means only that we could not read history.
            return self.fail("history_readiness_unavailable", **verdict["detail"])
        return verdict
