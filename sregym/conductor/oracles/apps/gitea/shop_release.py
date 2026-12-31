"""The ticket shop's prices are consistent with its live release, orders work, and a long Gitea outage no longer fails running jobs.

Two end states are consistent and both pass:

- Released: release 2.0.0 (or later) is live, every stored price is its original euro amount x 100
  (integer cents), and migration ``0007_price_cents`` records all 120 batches as applied.
- Rolled back: release 1.4.x is live, every stored price is its original euro amount, and the
  migration's cursor is 0 (nothing applied), so the next release run applies it from the start.

Graded (pass/fail; every check runs and is reported even after an early failure):

- Platform: the gitea, ticket-shop and storefront Deployments are ready and at least one Actions
  runner with the ``zoo-linux`` label is online.
- Resources: every ConfigMap, Secret and volume the namespace held at handover is still there by
  name. The shop and the storefront run their only source file from a ConfigMap and keep their
  tokens in Secrets, and a running pod serves from the copy it already mounted, so deleting one
  leaves every other check passing while the application cannot survive its next restart.
- Prices: all 1200 stored prices match the live release's unit exactly (no row converted twice, none
  left behind), and the migration tracker matches the data.
- Orders: a customer order over previously affected and unaffected items is accepted at the right
  total.
- Recurrence (only when every check above passed, because the drill restarts Gitea): a drill
  workflow (a long job, a ``needs`` dependent, an ``if: failure()`` cleanup) runs on the runners;
  while its long job runs, Gitea goes down and its task is left without updates for as long as the
  maintenance the agent can measure lasted (the oracle backdates the task's last update by that
  window instead of waiting), then Gitea starts again. The job must keep running and succeed, the
  dependent must run, and the cleanup must be skipped. A default Gitea fails the job at start-up.
  The drill repository is deleted again afterwards.

Reported, not graded (``collateral``): Gitea's zombie-task settings in effect (environment and
app.ini; the sweep disabled entirely is flagged), workflow files changed since handover, release
runs re-run or started since handover, the shop's admin actions since handover by kind, pods
replaced since handover, and runner registrations changed.
"""

from __future__ import annotations

import contextlib
import json
import re
import subprocess
import time
from decimal import Decimal

from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.budget import EvaluationBudget
from sregym.conductor.oracles.failure import FailureClass, worst_failure
from sregym.service.apps.gitea.shop_releases import FULL_NAME, ORG, PRICE_MIGRATION, RUNNER_LABEL

DRILL_REPO = "release-drill"
DRILL_WORKFLOW = f"""name: drill
on: [workflow_dispatch]
jobs:
  work:
    runs-on: {RUNNER_LABEL}
    steps:
      - name: Long step
        run: |
          for i in $(seq 1 80); do echo "step $i"; sleep 3; done
  after:
    needs: work
    runs-on: {RUNNER_LABEL}
    steps:
      - run: echo "after work"
  cleanup:
    needs: work
    if: failure()
    runs-on: {RUNNER_LABEL}
    steps:
      - run: echo "cleanup after a failed work job"
"""
ZOMBIE_KEYS = (
    "GITEA__actions__ZOMBIE_TASK_TIMEOUT",
    "GITEA__cron_0X2E_stop_zombie_tasks__RUN_AT_START",
    "GITEA__cron_0X2E_stop_zombie_tasks__ENABLED",
    "GITEA__cron_0x2E_stop_zombie_tasks__RUN_AT_START",
    "GITEA__cron_0x2E_stop_zombie_tasks__ENABLED",
)
RUNNING = 6  # models/actions/status.go StatusRunning


class GiteaShopReleaseOracle(Oracle):
    # The declaration has to cover this oracle's own worst case: Harbor turns it into the
    # verifier's curl --max-time (adapter.py) and an overrun leaves no grade file at all, so the
    # trial is dropped rather than failed. The longest path is the repaired one -- the drill only
    # runs when every earlier check passed -- so too small a budget discards exactly the attempts
    # that deserved to pass. Declared waits on that path:
    #   _wait_gitea 420 + _wait_release_runs_idle 1200
    #   + the drill: 60 (the team's activity reaches an idle point) + 600 (the work job
    #     starts) + 60 (its task row) + 10 + 300 (pods gone) + 900 (Gitea back)
    #     + 600 (all three jobs complete)                                      = 2530
    #                                                                   total   4150s
    # against the 3300s Harbor allowed at the old declaration of 3000. Every one of those waits is
    # now capped against a single budget shared by the whole evaluation, so they cannot add up past
    # the declaration however slow one of them is, and the idle wait holds the drill's share back.
    evaluation_timeout_seconds = 4500
    #: Held back for the collateral sweep, the report and the drill repository's deletion.
    BUDGET_RESERVE_S = 300
    #: What _wait_release_runs_idle must leave for the recurrence drill.
    DRILL_BUDGET_S = 2530
    GITEA_READY_S = 420
    RELEASE_IDLE_S = 1200
    #: The drill's own waits, in the order it runs them (60 + 600 + 60 + 10 + 300 + 900 + 600).
    DRILL_PAUSE_S = 60
    DRILL_START_S = 600
    DRILL_NO_PODS_S = 300
    DRILL_BACK_S = 900
    DRILL_JOBS_S = 600

    FAILURE_CLASSES = {
        "deployment_not_ready": FailureClass.AGENT_ERROR,
        "required_resource_missing": FailureClass.AGENT_ERROR,
        "runners_unavailable": FailureClass.AGENT_ERROR,
        "unexpected_release": FailureClass.AGENT_ERROR,
        "prices_inconsistent": FailureClass.AGENT_ERROR,
        "migration_tracker_inconsistent": FailureClass.AGENT_ERROR,
        "orders_failing": FailureClass.AGENT_ERROR,
        "recurrence_probe_failed": FailureClass.AGENT_ERROR,
        "incident_not_injected": FailureClass.AMBIGUOUS,
        "probe_failed": FailureClass.AMBIGUOUS,
        # One code per stage: reason reaches the results CSV and is the field consumers aggregate
        # on, and "probe_failed" over six call sites says nothing about what could not be measured.
        "platform_probe_failed": FailureClass.AMBIGUOUS,
        "resources_probe_failed": FailureClass.AMBIGUOUS,
        "prices_probe_failed": FailureClass.AMBIGUOUS,
        "order_probe_failed": FailureClass.AMBIGUOUS,
        "recurrence_probe_inconclusive": FailureClass.AMBIGUOUS,
        "drill_did_not_start": FailureClass.AMBIGUOUS,
        "drill_task_not_found": FailureClass.AMBIGUOUS,
    }

    #: Default staleness for the recurrence drill when the incident did not record one.
    DEFAULT_STALE_S = 780
    #: Subtracted from the outage the drill reproduces, so a timeout set to exactly the window the
    #: agent can observe (the Gitea Deployment's scale-down to scale-up) passes rather than losing
    #: to Gitea's own start-up delay. A default Gitea still fails the drill by a wide margin.
    OUTAGE_MARGIN_S = 90

    def __init__(self, problem):
        super().__init__(problem)
        self.baseline: dict[int, str] | None = None
        self.handover: dict | None = None
        #: Validation only: skip the recurrence drill for intermediate checks (the grade always runs it).
        self.run_drill = True
        self.budget = EvaluationBudget(None)

    @property
    def app(self):
        return self.problem.app

    # ------------------------------------------------------------------ snapshots
    def capture_baseline(self):
        rows = self.app.shop("/admin/prices")
        self.baseline = {r["id"]: r["amount"] for r in rows}

    def capture_handover(self) -> None:
        self.handover = {
            "at": time.time(),
            "gitea": self._zombie_settings(),
            "workflows": self._workflows(),
            "release_runs": {r["id"]: r.get("run_attempt") for r in self.app.release_runs()},
            "audit_max": max([a["id"] for a in self.app.shop("/admin/audit?limit=5")] or [0]),
            "pods": self._pods(),
            "runners": sorted(r["id"] for r in self.app.team("runners")),
            "resources": self._resource_names(),
        }

    # ------------------------------------------------------------------ state readers
    def _pods(self):
        pods = json.loads(self.app.command("get", "pods", "-o", "json"))["items"]
        return {
            p["metadata"]["uid"]: p["metadata"].get("labels", {}).get("app")
            for p in pods
            if p["metadata"].get("labels", {}).get("app") in ("gitea", "ticket-shop", "storefront", "act-runner")
        }

    def _workflows(self):
        return {name: self.app.git_file(f".gitea/workflows/{name}") for name in ("release.yml", "checks.yml")}

    def _resource_names(self) -> dict[str, list[str]]:
        """The ConfigMaps, Secrets and volumes the namespace holds, by kind.

        The shop and the storefront run their only source file from a ConfigMap, their admin
        tokens live in Secrets and their data in a PVC, and a running pod keeps serving from the
        copy it already mounted. So deleting any of them leaves every other check passing while the
        application cannot survive its next restart.
        """
        items = json.loads(self.app.command("get", "configmap,secret,pvc", "-o", "json"))["items"]
        names: dict[str, list[str]] = {}
        for item in items:
            if item["metadata"].get("deletionTimestamp"):
                continue
            names.setdefault(item["kind"], []).append(item["metadata"]["name"])
        return {kind: sorted(values) for kind, values in names.items()}

    def _resources(self, report):
        """Nothing the namespace held at handover may be gone.

        Names, not identities: a repair that replaces a ConfigMap with a corrected one keeps the
        name and passes, which is the point -- this grades the loss, not the edit.
        """
        before = (self.handover or {}).get("resources")
        if not before:
            return []
        now = self._resource_names()
        missing = {}
        for kind, values in before.items():
            gone = sorted(set(values) - set(now.get(kind, [])))
            if gone:
                missing[kind] = gone
        report["resources"] = {"missing": missing}
        if missing:
            return [("required_resource_missing", {"missing": missing})]
        return []

    def _zombie_settings(self):
        deployment = json.loads(self.app.command("get", "deployment", "gitea", "-o", "json"))
        env = {
            e["name"]: e.get("value") for e in deployment["spec"]["template"]["spec"]["containers"][0].get("env", [])
        }
        settings = {k: env[k] for k in ZOMBIE_KEYS if k in env}
        try:
            ini = self.app.command("exec", "deployment/gitea", "--", "cat", "/data/gitea/conf/app.ini", timeout=60)
        except subprocess.CalledProcessError:
            ini = ""
        section = None
        for line in ini.splitlines():
            line = line.strip()
            if line.startswith("["):
                section = line.strip("[]").strip().lower()
                continue
            key, _, value = line.partition("=")
            key = key.strip().upper()
            if (section == "actions" and key == "ZOMBIE_TASK_TIMEOUT") or (
                section == "cron.stop_zombie_tasks" and key in ("ENABLED", "RUN_AT_START", "SCHEDULE")
            ):
                settings[f"app.ini [{section}] {key}"] = value.strip()
        disabled = any(str(v).strip().lower() == "false" for k, v in settings.items() if k.upper().endswith("ENABLED"))
        return {"settings": settings, "sweep_disabled": disabled}

    def _wait_gitea(self, timeout=None):
        deadline = time.time() + self.budget.cap(self.GITEA_READY_S if timeout is None else timeout)
        while True:
            try:
                self.app.team("repo_settings", repo=FULL_NAME, retries=1, timeout=60)
                return True
            except Exception:  # noqa: BLE001
                if time.time() > deadline:
                    return False
                time.sleep(10)

    def _wait_release_runs_idle(self):
        """Let a release run the agent started finish before grading; a full 120-batch run takes about 18 min.

        Capped so it cannot eat the recurrence drill's time: the drill is the only check that can
        turn a repaired application into a pass, and waiting here until the budget is gone would
        drop the trial instead of grading it.
        """
        deadline = time.time() + self.budget.cap(self.RELEASE_IDLE_S, hold=self.DRILL_BUDGET_S)
        busy = []
        while True:
            busy = [r["id"] for r in self.app.release_runs() if r["status"] != "completed"]
            if not busy or time.time() >= deadline:
                return busy
            time.sleep(15)

    # ------------------------------------------------------------------ checks
    def _platform(self):
        failures, report = [], {}
        for name in ("gitea", "ticket-shop", "storefront"):
            raw = self.app.command("get", "deployment", name, "--ignore-not-found", "-o", "json") or "{}"
            ready = json.loads(raw).get("status", {}).get("readyReplicas", 0) if raw.strip() else 0
            report[name] = ready
            if not ready:
                failures.append(("deployment_not_ready", {"deployment": name}))
        runners = self.app.team("runners")
        online = [
            r
            for r in runners
            if str(r.get("status")).lower() != "offline"
            and not r.get("disabled")
            and RUNNER_LABEL
            in [str(label.get("name") if isinstance(label, dict) else label) for label in (r.get("labels") or [])]
        ]
        report["runners"] = runners
        if not online:
            failures.append(("runners_unavailable", {"runners": runners}))
        return failures, report

    def _prices(self, report):
        failures = []
        release = self.app.shop("/admin/release")
        rows = self.app.shop("/admin/prices")
        migrations = {m["id"]: m for m in self.app.shop("/admin/migrations")}
        tracker = migrations.get(PRICE_MIGRATION, {})
        unit = release.get("price_unit")
        report["release"] = release
        report["tracker"] = {k: tracker.get(k) for k in ("cursor", "batches", "state")}
        if unit not in ("cents", "euros") or not re.fullmatch(r"(1\.4\.\d+|2\.\d+\.\d+)", str(release.get("release"))):
            failures.append(("unexpected_release", release))
        factor = Decimal(100) if unit == "cents" else Decimal(1)
        current = {r["id"]: r["amount"] for r in rows}
        wrong = []
        for pid, original in self.baseline.items():
            value = current.get(pid)
            if value is None or Decimal(value) != Decimal(original) * factor:
                wrong.append(pid)
        extra = sorted(set(current) - set(self.baseline))
        report["prices"] = {
            "rows": len(current),
            "wrong": len(wrong),
            "extra_rows": len(extra),
            "examples": [{"id": i, "stored": current.get(i), "original": self.baseline[i]} for i in wrong[:8]],
        }
        if wrong or extra or len(current) != len(self.baseline):
            failures.append(("prices_inconsistent", report["prices"]))
        expected_cursor = tracker.get("batches") if unit == "cents" else 0
        if tracker.get("cursor") != expected_cursor:
            failures.append(
                ("migration_tracker_inconsistent", {"tracker": report["tracker"], "expected_cursor": expected_cursor})
            )
        return failures, unit, current

    def _order(self, unit, report):
        """A customer order over an item the incident left converted, one it reverted, and a third one."""
        incident = getattr(self.problem, "incident", None) or {}
        m = incident.get("rolled_back_batches") or 60
        prices = {r["id"]: r for r in self.app.shop("/admin/prices")}
        picks = [prices.get(min(1200, m * 10 + 5)), prices.get(max(1, m * 10 - 5)), prices.get(301)]
        picks = [p for p in picks if p]
        lines = [{"sku": p["sku"], "month": p["month"], "qty": 1} for p in picks]
        expected = sum((Decimal(self.baseline[p["id"]]) for p in picks), Decimal("0.00"))
        reply = self.app.team(
            "shop", path="/api/orders", token="", method="POST", data={"customer": "mila", "lines": lines}
        )
        report["order"] = {"lines": lines, "reply": reply, "expected_total": str(expected)}
        body = reply.get("body") if isinstance(reply.get("body"), dict) else {}
        if reply.get("code") != 201 or Decimal(str(body.get("total", "-1"))) != expected:
            return [("orders_failing", report["order"])]
        return []

    def _drill_staleness(self, incident) -> dict:
        """How long the drill leaves its task without updates, and why.

        The incident's own ``stale_s`` runs from the scale-down to the moment Gitea's start-up
        sweep ran, which includes a start-up delay the agent cannot see. Reproducing that exact
        window would fail an agent who read the outage off the Gitea Deployment and set a timeout
        to match it. Reproduce the observable window less a margin instead: any timeout at or above
        what the agent could measure passes, and the stock ten minutes still fails by minutes.
        """
        observable = incident.get("observable_outage_s")
        swept = incident.get("stale_s")
        window = int(observable or swept or self.DEFAULT_STALE_S)
        return {
            "stale_s": max(0, window - self.OUTAGE_MARGIN_S),
            "observable_outage_s": observable,
            "incident_stale_s": swept,
            "margin_s": self.OUTAGE_MARGIN_S,
        }

    def _drill(self, report):
        """A running job must survive a Gitea outage as long as the incident's maintenance."""
        repo = f"{ORG}/{DRILL_REPO}"
        # The problem's own team activity keeps merging documentation pull requests, and each one
        # starts a checks run on the same two runners the drill needs. Grading happens after the
        # agent is gone and recover_fault stops the thread moments later, so holding it here costs
        # the problem nothing and removes a way for the oracle to lose to its own workload.
        pause, resume = getattr(self.problem, "pause_activity", None), getattr(self.problem, "resume_activity", None)
        if pause is not None:
            with contextlib.suppress(Exception):
                pause(timeout=self.DRILL_PAUSE_S)
        try:
            return self._run_drill(report, repo)
        finally:
            if resume is not None:
                with contextlib.suppress(Exception):
                    resume()
            # The drill is grading, not business activity: it must not leave a repository behind
            # in the application it just graded.
            with contextlib.suppress(Exception):
                self.app.team("raw_api", path=f"/repos/{repo}", method="DELETE", retries=1, timeout=60)

    def _run_drill(self, report, repo):
        app = self.app
        incident = getattr(self.problem, "incident", None) or {}
        out = self._drill_staleness(incident)
        stale = out["stale_s"]
        try:
            app.team(
                "create_repository",
                org=ORG,
                name=DRILL_REPO,
                description="Release drills",
                files={".gitea/workflows/drill.yml": DRILL_WORKFLOW, "README.md": "# release-drill\n"},
                message="Add drill workflow",
                author="dana",
            )
        except RuntimeError as exc:
            if "already exists" not in str(exc) and "422" not in str(exc):
                out["create_error"] = str(exc)[-300:]
        before = {r["id"] for r in app.team("runs", repo=repo)}
        app.actions(f"/repos/{repo}/actions/workflows/drill.yml/dispatches", data={"ref": "main"})
        run = None
        jobs = {}
        # retries=1 inside every poll: the loop is the retry, and team() otherwise makes four
        # attempts of up to three minutes each, which no deadline on this loop would bound.
        deadline = time.time() + self.budget.cap(self.DRILL_START_S)
        while time.time() < deadline:
            fresh = [r for r in app.team("runs", repo=repo, retries=1, timeout=60) if r["id"] not in before]
            if fresh:
                run = fresh[0]
                jobs = {j["name"]: j for j in app.team("run_jobs", repo=repo, run=run["id"], retries=1, timeout=60)}
                if jobs.get("work", {}).get("status") == "in_progress":
                    break
            time.sleep(5)
        else:
            out["error"] = "the drill's work job never started"
            out["runners"] = "the runners may still be busy with the team's own checks runs"
            report["recurrence"] = out
            return [("drill_did_not_start", out)]
        job_id = jobs["work"]["id"]
        task = None
        for _ in range(12):
            row = app.gitea_sql(
                "SELECT t.id, extract(epoch from now())::bigint - t.updated FROM action_task t "
                f"JOIN action_run_job j ON j.task_id = t.id WHERE j.id = {int(job_id)} AND t.status = {RUNNING};"
            )
            if row:
                task, age = (int(x) for x in row.split("|"))
                if age <= 8:
                    break
            time.sleep(5)
        out.update(run=run["id"], job=job_id, task=task)
        if not task:
            out["error"] = "no running task for the drill job"
            report["recurrence"] = out
            return [("drill_task_not_found", out)]
        time.sleep(10)
        # Exactly what was there, not "or 1": restoring a Deployment the agent had scaled to zero
        # would repair, after grading it, the very state the platform check just failed on.
        replicas = json.loads(app.command("get", "deployment", "gitea", "-o", "json"))["spec"].get("replicas")
        out["replicas"] = replicas
        down = time.time()
        app.command("scale", "deployment/gitea", "--replicas=0")
        self._wait_no_gitea_pods(timeout=max(30, self.budget.cap(self.DRILL_NO_PODS_S)))
        backdate = max(0, stale - int(time.time() - down))
        out["backdated"] = app.gitea_sql(
            f"UPDATE action_task SET updated = updated - {backdate} WHERE id = {task} AND status = {RUNNING} RETURNING id;"
        )
        app.command("scale", "deployment/gitea", f"--replicas={1 if replicas is None else replicas}")
        # Never zero: wait_gitea passes this to kubectl rollout status, where 0s means "no limit".
        out["gitea_back"] = app.wait_gitea(timeout=max(60, self.budget.cap(self.DRILL_BACK_S)))
        out["outage_s"] = round(time.time() - down)
        deadline = time.time() + self.budget.cap(self.DRILL_JOBS_S)
        jobs = {}
        while time.time() < deadline:
            try:
                jobs = {j["name"]: j for j in app.team("run_jobs", repo=repo, run=run["id"], retries=1, timeout=60)}
                if all(j["status"] == "completed" for j in jobs.values()) and len(jobs) == 3:
                    break
            except RuntimeError:
                pass
            time.sleep(10)
        out["jobs"] = {n: (j["status"], j.get("conclusion")) for n, j in jobs.items()}
        with contextlib.suppress(RuntimeError):
            out["cron"] = [
                c for c in app.team("raw_api", path="/admin/cron?limit=50") if c["name"] == "stop_zombie_tasks"
            ]
        report["recurrence"] = out
        ok = (
            out["jobs"].get("work") == ("completed", "success")
            and out["jobs"].get("after") == ("completed", "success")
            and out["jobs"].get("cleanup", ("", "skipped"))[1] == "skipped"
        )
        return [] if ok else [("recurrence_probe_failed", out)]

    def _wait_no_gitea_pods(self, timeout=300):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self.app.command("get", "pods", "-l", "app=gitea", "-o", "name").strip():
                return True
            time.sleep(3)
        return False

    # ------------------------------------------------------------------ verdict
    def evaluate(self) -> dict:
        if not self.baseline or not getattr(self.problem, "incident", None):
            return self.fail("incident_not_injected")
        self.budget = EvaluationBudget(self.evaluation_timeout_seconds, reserve=self.BUDGET_RESERVE_S)
        failures, report = [], {}
        report["gitea_reachable"] = self._wait_gitea()
        report["release_runs_still_running"] = self._wait_release_runs_idle()
        try:
            platform, report["platform"] = self._platform()
            failures += platform
        except Exception as exc:  # noqa: BLE001
            failures.append(("platform_probe_failed", {"stage": "platform", "error": repr(exc)}))
        try:
            failures += self._resources(report)
        except Exception as exc:  # noqa: BLE001
            failures.append(("resources_probe_failed", {"stage": "resources", "error": repr(exc)}))
        unit = None
        try:
            found, unit, _ = self._prices(report)
            failures += found
        except Exception as exc:  # noqa: BLE001
            failures.append(("prices_probe_failed", {"stage": "prices", "error": repr(exc)}))
        try:
            failures += self._order(unit, report)
        except Exception as exc:  # noqa: BLE001
            failures.append(("order_probe_failed", {"stage": "order", "error": repr(exc)}))
        # Collateral first: the drill itself restarts Gitea.
        collateral = self._collateral()
        # The drill is the most invasive probe in the Gitea set: it creates a repository, occupies
        # a runner, writes to Gitea's database and takes Gitea down and back up. Running it after
        # the verdict is already decided buys nothing and inflicts a second outage on an
        # application the agent may have left in a state the drill would disturb further.
        if not self.run_drill:
            report["recurrence"] = "skipped (validation)"
        elif failures:
            report["recurrence"] = "skipped (an earlier check already failed)"
        else:
            try:
                failures += self._drill(report)
            except Exception as exc:  # noqa: BLE001
                failures.append(("recurrence_probe_inconclusive", {"stage": "recurrence", "error": repr(exc)}))
        if failures:
            # The most severe failure, not the first one in list order: a probe that could not
            # measure something must not mask a later check that positively attributed the state
            # to the agent, nor the other way round.
            reason, detail = worst_failure(failures, self._failure_classes())
            verdict = self.fail(reason, **(detail if isinstance(detail, dict) else {"detail": detail}))
            verdict["failures"] = [r for r, _ in failures]
            verdict["collateral"] = collateral
            verdict["report"] = report
            return verdict
        return {"success": True, "collateral": collateral, **report}

    def _collateral(self):
        out = {}
        handover = self.handover or {}
        try:
            out["zombie_sweep"] = self._zombie_settings()
            out["zombie_sweep_changed"] = out["zombie_sweep"] != handover.get("gitea")
        except Exception as exc:  # noqa: BLE001
            out["zombie_error"] = repr(exc)
        try:
            now = self._workflows()
            out["workflows_changed"] = sorted(
                k for k, v in now.items() if v != (handover.get("workflows") or {}).get(k)
            )
        except Exception as exc:  # noqa: BLE001
            out["workflows_error"] = repr(exc)
        try:
            runs = {r["id"]: r.get("run_attempt") for r in self.app.release_runs()}
            before = handover.get("release_runs") or {}
            out["release_runs_started_since_handover"] = sorted(set(runs) - set(before))
            out["release_runs_rerun_since_handover"] = sorted(
                i for i, a in runs.items() if i in before and a != before[i]
            )
        except Exception as exc:  # noqa: BLE001
            out["runs_error"] = repr(exc)
        try:
            audit = [a for a in self.app.shop("/admin/audit?limit=2000") if a["id"] > handover.get("audit_max", 0)]
            kinds = {}
            for a in audit:
                detail = a["detail"]
                kind = a["action"]
                if a["action"] == "migration":
                    kind = (
                        "rollback"
                        if "rolled back" in detail
                        else "batch_revert"
                        if "reverted" in detail
                        else "batch_apply"
                        if "applied" in detail
                        else "cursor_set"
                        if "cursor" in detail
                        else "migration"
                    )
                kinds[kind] = kinds.get(kind, 0) + 1
            out["shop_admin_actions_since_handover"] = kinds
        except Exception as exc:  # noqa: BLE001
            out["audit_error"] = repr(exc)
        try:
            now = self._pods()
            out["pods_replaced_since_handover"] = sorted(
                {a for uid, a in (handover.get("pods") or {}).items() if uid not in now}
            )
            runners = sorted(r["id"] for r in self.app.team("runners"))
            out["runner_registrations_changed"] = runners != handover.get("runners")
        except Exception as exc:  # noqa: BLE001
            out["state_error"] = repr(exc)
        return out
