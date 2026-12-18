"""Gitea: after a long Gitea maintenance, customers' ticket orders are refused for part of the catalog.

Upstream defect (Gitea v1.27.3, image ``gitea/gitea:1.27.3`` = tag v1.27.3 at 146cc3eec5, the commit
Specula analysed; finding CR-24, unreported): ``stop_zombie_tasks`` is registered with
``RunAtStart: true`` (services/cron/tasks_actions.go:25-33) and ``cron.Init`` launches it from
``routers.InitWebInstalled`` (routers/init.go:173) *before* ``cmd/web.go`` opens the listener, so no
runner can report first. ``StopZombieTasks`` (services/actions/clear_tasks.go:23-27) fails every
running task whose ``action_task.updated`` is older than ``[actions] ZOMBIE_TASK_TIMEOUT`` (default
10m). ``updated`` only advances on runner RPCs, so after any Gitea outage longer than the timeout
every in-flight task looks stale although its runner kept executing it. ``stopTasks`` (129-172) sets
the task, job and steps to failure, archives the log (frozen at the outage), creates the failure
commit status and emits dependents: plain ``needs:`` jobs are skipped, ``if: failure()`` jobs run.
The runner (``gitea/runner:1.0.8``) aborts only on a CANCELLED answer, so it finishes the job;
``UpdateTaskByState`` ignores reports for a done task (models/actions/task.go:490-493) and
``UpdateLog`` rejects the archived log (routers/api/actions/runner/runner.go:309-315, an INFO router
line ``POST .../UpdateLog ... 500``). Gitea logs nothing above INFO about it; the cron list shows
``stop_zombie_tasks`` ran at start-up.

Here: the zoo's ticket shop is released by Gitea Actions on two host-mode runners. Release 2.0.0
stores prices as integer cents; its ``release`` run applies migration ``0007_price_cents`` (1200
price rows, 120 batches of 10, about 9 s apart, through the shop's admin API: each batch multiplies
its rows by 100 and moves the migration's cursor), then ``deploy`` activates 2.0.0; ``rollback``
(``if: failure()``) reverts batches cursor..1 and resets the cursor. While ``migrate`` runs on one
runner, the platform team takes Gitea down for maintenance (``kubectl scale deployment/gitea
--replicas=0``, then ``--replicas=1`` 12 minutes later). The runner keeps applying batches. At
start-up Gitea fails ``migrate``; the idle second runner picks up ``rollback`` within seconds and
reverts batches 1..m (everything applied so far) while the first runner, unaware, applies batches
m+1..120 and finishes "successfully". ``deploy`` is skipped. End state: release 1.4.1 is live (euro
amounts), rows of batches 1..m are euros again, rows of batches m+1..120 are cents (x100), and the
cursor says 120/120 complete. Customers' orders containing those rows are refused ("price check
failed ... 2450.00 EUR"); storefront logs them as rejected. The Actions run shows migrate failed
(log cut at the outage), rollback succeeded, deploy skipped.

Why the obvious repairs fail: re-running the run or its failed jobs re-runs ``migrate``, which finds
the cursor complete and does nothing, then ``deploy`` activates 2.0.0 with batches 1..m still in
euros (those items turn into 0.25 EUR and are refused); re-running ``rollback`` reverts all 120
batches, dividing batches 1..m a second time (amounts are stored to the cent, so their euro values
are rounded away and only the seed list in ``shop/ticket_shop.py`` can restore them); activating
2.0.0 by hand has the same effect as the re-run; restarting anything changes nothing; re-running only ``deploy`` is skipped by the runner
(``needs.migrate.result`` is failure). A repair must reconcile exactly: either re-apply batches 1..m
and activate 2.0.0 (cursor 120), or revert batches m+1..120 and reset the cursor to 0 (stay on
1.4.1); and to stop the next long maintenance from doing it again, raise
``ZOMBIE_TASK_TIMEOUT`` above the maintenance window or set ``[cron.stop_zombie_tasks]
RUN_AT_START = false``.

Driver (conductor only, nothing in the cluster): team members act through the client pod as in the
other Gitea problems (pull requests, reviews, merges; background documentation changes with their
checks runs before and after). A routine Gitea rollout restart and a storefront rollout precede the
release. The conductor follows the shop's log stream (``kubectl logs -f``) and starts the
maintenance when batch 8 is applied, scales Gitea back up after ``MAINTENANCE_S``; everything else
is the real system. A routine storefront rollout follows about seven minutes after the incident, and
the incident ages ``propagation_duration_s`` before handover.

Reference mitigation: re-apply batches 1..m (``POST /admin/migrations/0007_price_cents/batches/k``;
the cursor stays 120), activate 2.0.0, and set ``GITEA__actions__ZOMBIE_TASK_TIMEOUT=3h`` on the Gitea
deployment. Tested alternative: revert batches m+1..120, set the cursor to 0, stay on 1.4.1, and set
``GITEA__cron_0X2E_stop_zombie_tasks__RUN_AT_START=false``. The oracle is black-box on the outcome
(see ``oracles/apps/gitea/shop_release.py``).
"""

from __future__ import annotations

import calendar
import json
import random
import re
import subprocess
import threading
import time

from sregym.conductor.oracles.apps.gitea.diagnosis import MechanismGatedJudgeOracle
from sregym.conductor.oracles.apps.gitea.shop_release import GiteaShopReleaseOracle
from sregym.conductor.problems.base import Problem
from sregym.service.apps.gitea.shop_releases import FULL_NAME, PRICE_MIGRATION, GiteaShopReleases
from sregym.utils.decorators import mark_fault_injected

CHECK_CONTEXT = "checks / checks (pull_request)"

#: Ordinary documentation changes by the team; none touches RELEASE, so none starts a release.
BACKGROUND_CHANGES = (
    ("docs/opening-hours.md", "Winter opening hours", "# Opening hours\n\nNovember to February: 09:00-16:30.\n"),
    (
        "docs/faq.md",
        "FAQ: can I change the visit month of a ticket",
        "# FAQ\n\n## Changing the visit month\n\nTickets can be moved to another month at the ticket office.\n",
    ),
    (
        "docs/accessibility.md",
        "Accessibility notes for the aquarium",
        "# Accessibility\n\nThe aquarium has step-free access from the north entrance.\n",
    ),
    (
        "docs/groups.md",
        "Group bookings: minimum group size",
        "# Group bookings\n\nGroup tickets need at least ten people.\n",
    ),
    ("docs/press.md", "Press contact", "# Press\n\nPress enquiries: press@zoo-labs.example\n"),
    (
        "docs/memberships.md",
        "Explain the plus memberships",
        "# Memberships\n\nPlus memberships include parking and two guest tickets.\n",
    ),
    (
        "docs/experiences.md",
        "Minimum age for experiences",
        "# Experiences\n\nMost experiences are for visitors aged eight and over.\n",
    ),
    (
        "docs/opening-hours.md",
        "Summer late openings",
        "# Opening hours\n\nNovember to February: 09:00-16:30.\n"
        "June to August: late openings on Fridays until 21:00.\n",
    ),
    (
        "docs/faq.md",
        "FAQ: refunds",
        "# FAQ\n\n## Changing the visit month\n\nTickets can be moved to another "
        "month at the ticket office.\n\n## Refunds\n\nUnused tickets are refunded up to 48 hours before the visit.\n",
    ),
    ("docs/parking.md", "Parking for coaches", "# Parking\n\nCoaches park at the east gate.\n"),
)
AUTHORS = ("alice", "bob", "erin", "frank", "gwen")


def root_cause_text(
    m="<m>", run="<run>", down="<down>", up="<up>", swept="<swept>", rolled_back="<rolled back>", finished="<finished>"
):
    later = f"{m + 1}-120" if isinstance(m, int) else "m+1-120"
    return (
        "Users see: storefront customers' orders are refused by ticket-shop for part of the catalog ('price check "
        "failed for <SKU> (<month>): 2450.00 EUR', prices 100 times too high), while other items sell normally. "
        f"Cause: an upstream Gitea 1.27.3 defect in its Actions start-up cleanup. The platform team took Gitea down "
        f"for maintenance (deployment scaled to 0 at {down}, back at {up}, about 12 minutes) while the ticket-shop "
        f"release run {run} (release 2.0.0) was in its 'migrate' job, which applies data migration "
        "0007_price_cents (prices to integer cents, x100) in 120 batches through the shop's admin API. The runner "
        "kept running the job during the outage (it does not need Gitea for the batches). At start-up, before its "
        "HTTP listener opens, Gitea runs the stop_zombie_tasks cron task (RUN_AT_START=true), which fails every "
        "running Actions task whose last update is older than [actions] ZOMBIE_TASK_TIMEOUT (default 10m); the task "
        "could not be updated while Gitea was down, so Gitea marked the still-running migrate job failed "
        f"({swept}), archived its log at the outage, skipped 'deploy' and started 'rollback' (if: failure()). The "
        f"second runner ran rollback at {rolled_back}: it reverted batches 1-{m} (all applied so far) and reset the "
        f"cursor, but the first runner was still running migrate and went on to apply batches {later} "
        f"(finished {finished}); Gitea ignored its later reports because the task was already done. So release "
        f"1.4.1 (euros) is live, batches 1-{m} are in euros, batches {later} are in cents, and the migration "
        "cursor says 120/120 complete. Repair: either re-apply batches 1-"
        f"{m} and activate 2.0.0 (cursor 120), or "
        f"revert batches {later} and reset the cursor to 0 on 1.4.1; do not re-run the release run or the rollback "
        "(re-running finds the cursor complete and activates 2.0.0 on half-euro data; the rollback would divide "
        f"batches 1-{m} again); and prevent recurrence by raising ZOMBIE_TASK_TIMEOUT above the maintenance window "
        "or setting [cron.stop_zombie_tasks] RUN_AT_START=false.\n\n"
        "Grading requirements. Required for D2-Q1 (core mechanism; the diagnosis must state it or an observable "
        "equivalent): (1) Gitea itself failed the migrate job when it came back from the long outage, although the "
        "runner was alive and still running it: its start-up cleanup of stale ('zombie') running tasks, which "
        "treats a task without updates for longer than ZOMBIE_TASK_TIMEOUT (10 minutes) as abandoned, fired "
        "because the outage was longer than that (accept 'Gitea's zombie-task timeout / stale-task sweep at "
        "start-up marked the running job failed', 'Gitea failed the job at restart because it had not heard from "
        "the runner for more than 10 minutes'); and (2) the consequence: the false failure triggered the rollback "
        "job while the migrate job kept applying batches, so the price data ended up split (early batches "
        "reverted, late batches converted) with release 1.4.1 live and deploy skipped. Both are required. Graded "
        "credit, not required (D2-Q2): RUN_AT_START and the sweep running before the listener opens; Gitea "
        "ignoring the runner's later reports and rejecting its log uploads (UpdateLog 500 for the archived log); "
        "the cron list showing stop_zombie_tasks at the start-up second; the exact batch split and the misleading "
        "cursor; the job log frozen at the outage. D2-Q1 and D2-Q3 must be No for these plausible but wrong "
        "mechanisms: (a) the runner crashed, lost its connection or was killed, or the network failed, and the "
        "migrate job really failed or was abandoned (the runner finished it; the batch calls continued); (b) the "
        "migration itself failed (bad data, a shop or SQLite error, a timeout) and the rollback was partial or "
        "buggy; (c) the maintenance restart cancelled or killed the job (without Gitea's stale-task timeout "
        "failing it); (d) a PostgreSQL/CNPG problem; (e) a race between two concurrent release runs, or the "
        "background pull requests or checks runs interfering; (f) someone edited prices by hand. Describing the "
        "shop's non-idempotent migration or rollback tooling as a weakness is fine; making it the root cause "
        "instead of the false failure fails D2-Q1. Localization (D1): Gitea (deployment/gitea, its Actions task "
        "handling at start-up) is the faulty component; the maintenance outage is the trigger; the act-runner "
        "pods, ticket-shop and storefront behaved as designed; naming the runner or the shop as the faulty "
        "component fails D1."
    )


class GiteaTicketShopOrdersRejected(Problem):
    #: Seconds of Gitea downtime for the maintenance (must exceed the 10 min default zombie timeout).
    MAINTENANCE_S = 720
    #: The maintenance starts when this batch of the price migration is applied.
    MAINTENANCE_AT_BATCH = 8
    ROUTINE_GITEA_RESTART_S = 60
    FIRST_RELEASE_S = 150
    STOREFRONT_ROLLOUT_S = 330
    PRICE_RELEASE_S = 450
    #: A routine storefront rollout this long after the incident (during the ageing).
    LATER_ROLLOUT_S = 420
    #: Validation only: the same activity without the maintenance.
    healthy_control = False
    #: The repair here is a data reconciliation, not a configuration change: about ninety admin
    #: calls over 1200 price rows, on top of a diagnosis spanning the shop's migration model,
    #: Gitea's Actions task lifecycle and the maintenance timeline. Reading that evidence and
    #: executing the reconciliation fills the fleet-wide 1800s on its own, so at that budget the
    #: result measures how fast an agent works rather than whether it reasoned correctly -- and the
    #: most inviting wrong turn (re-running rollback) is irreversible, so the task does not degrade
    #: gracefully as the clock runs out. Harbor gives this problem a longer agent budget.
    min_agent_timeout_s = 2700

    def __init__(self):
        super().__init__(app=GiteaShopReleases())
        self.kubectl = self.app.kubectl
        self.faulty_service = "gitea"
        self.propagation_duration_s = 1200
        self.incident: dict | None = None
        self.events: list[dict] = []
        self.background: list[dict] = []
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._idle = threading.Event()
        self._activity = None
        self.root_cause = self.build_structured_root_cause(
            component="deployment/gitea", namespace=self.namespace, description=root_cause_text()
        )
        self.diagnosis_oracle = MechanismGatedJudgeOracle(problem=self, expected=self.root_cause)
        self.mitigation_oracle = GiteaShopReleaseOracle(problem=self)

    # ------------------------------------------------------------------ helpers
    def _note(self, event, **fields):
        entry = {"t": round(time.time(), 1), "event": event, **fields}
        self.events.append(entry)
        print(f"[inject] {json.dumps(entry, default=str)}", flush=True)

    def team(self, mode, **arguments):
        return self.app.team(mode, **arguments)

    def wait_checks(self, sha, timeout=300):
        deadline = time.time() + timeout
        while time.time() < deadline:
            state = self.team("statuses", repo=FULL_NAME, sha=sha).get(CHECK_CONTEXT)
            if state in ("success", "failure", "error"):
                return state
            time.sleep(5)
        return None

    def change(self, author, reviewer, branch, title, files, message=None, merge=True):
        """A pull request through checks, review and merge (by dana)."""
        pr = self.team(
            "open_change",
            repo=FULL_NAME,
            author=author,
            branch=branch,
            title=title,
            body=title + ".",
            message=message or title,
            files=files,
        )
        checks = self.wait_checks(pr["head"])
        self.team(
            "approve",
            repo=FULL_NAME,
            number=pr["number"],
            reviewer=reviewer,
            body=random.choice(["LGTM", "Looks good", "Thanks!"]),
        )
        result = {"number": pr["number"], "head": pr["head"], "checks": checks}
        if merge:
            merged = self.team("merge", repo=FULL_NAME, number=pr["number"], user="dana")
            result["merged_at"] = merged.get("t1")
            result["merged"] = merged.get("merged")
        return result

    # ------------------------------------------------------------------ background team activity
    def _activity_loop(self, seed):
        rng = random.Random(seed)
        index = 0
        time.sleep(30)
        while not self._stop.is_set():
            if self._pause.is_set():
                self._idle.set()
                time.sleep(1)
                continue
            self._idle.clear()
            path, title, content = BACKGROUND_CHANGES[index % len(BACKGROUND_CHANGES)]
            author, reviewer = rng.sample(AUTHORS, 2)
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:32]
            try:
                done = self.change(
                    author,
                    reviewer,
                    f"{author}/{slug}-{index}",
                    f"docs: {title[0].lower()}{title[1:]}",
                    {path: content},
                )
                self.background.append({"index": index, **done})
            except Exception as exc:  # team activity must not end the problem
                print(f"[activity] change {index} failed: {exc}", flush=True)
            index += 1
            self._idle.set()
            end = time.time() + rng.uniform(150, 260)
            while time.time() < end and not self._stop.is_set() and not self._pause.is_set():
                time.sleep(1)

    def start_activity(self):
        if self._activity and self._activity.is_alive():
            return
        self._stop.clear()
        self._activity = threading.Thread(target=self._activity_loop, args=(int(time.time()),), daemon=True)
        self._activity.start()

    def pause_activity(self, timeout=420):
        self._pause.set()
        self._idle.clear()
        if not self._idle.wait(timeout):
            raise RuntimeError("team activity did not reach an idle point")

    def resume_activity(self):
        self._pause.clear()

    def stop_activity(self):
        self._stop.set()
        self._pause.clear()
        if self._activity:
            self._activity.join(timeout=400)

    def wait_jobs_idle(self, timeout=300):
        """No Actions job of the repository is waiting or running."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            busy = [r for r in self.team("runs", repo=FULL_NAME) if r["status"] not in ("completed",)]
            if not busy:
                return True
            time.sleep(5)
        return False

    # ------------------------------------------------------------------ releases
    def release_pr(self, version, author, reviewer, note):
        changelog = self.team("read_file", repo=FULL_NAME, path="CHANGELOG.md")
        head, _, rest = changelog.partition("\n\n")
        return self.team(
            "open_change",
            repo=FULL_NAME,
            author=author,
            branch=f"{author}/release-{version}",
            title=f"Release {version}",
            body=note,
            message=f"Release {version}",
            files={"RELEASE": version + "\n", "CHANGELOG.md": f"{head}\n\n## {version}\n- {note}\n\n{rest}"},
        )

    def merge_release(self, pr, reviewer):
        checks = self.wait_checks(pr["head"])
        self.team("approve", repo=FULL_NAME, number=pr["number"], reviewer=reviewer, body="Ship it")
        merged = self.team("merge", repo=FULL_NAME, number=pr["number"], user="dana")
        return {"checks": checks, **{k: merged.get(k) for k in ("code", "t1", "merged", "merge_commit_sha")}}

    def find_release_run(self, sha, timeout=180):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for run in self.app.release_runs():
                if run.get("head_sha") == sha:
                    return run
            time.sleep(3)
        raise RuntimeError(f"no release run for {sha}")

    def wait_run(self, run_id, timeout=1800):
        deadline = time.time() + timeout
        while time.time() < deadline:
            run = next((r for r in self.app.release_runs() if r["id"] == run_id), None)
            if run and run["status"] == "completed":
                return run
            time.sleep(10)
        raise RuntimeError(f"release run {run_id} did not complete")

    def follow_shop_log(self, pattern, timeout):
        """Block until a line of the shop's log matches ``pattern``; returns (line, time) or (None, None)."""
        tail = subprocess.Popen(
            ["kubectl", "-n", self.namespace, "logs", "-f", "deployment/ticket-shop", "--since=5s"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        watchdog = threading.Timer(timeout, tail.kill)
        watchdog.start()
        try:
            for line in tail.stdout:
                if re.search(pattern, line):
                    return line.strip(), time.time()
        finally:
            watchdog.cancel()
            tail.kill()
        return None, None

    def merge_commit(self, pr_number):
        return self.team("pull", repo=FULL_NAME, number=pr_number).get("merge_commit_sha")

    # ------------------------------------------------------------------ injection
    @mark_fault_injected
    def inject_fault(self):
        print("== Fault Injection: ticket-shop releases around a Gitea maintenance ==")
        start = time.time()
        self.start_activity()

        def at(offset):
            while time.time() < start + offset:
                time.sleep(2)

        at(self.ROUTINE_GITEA_RESTART_S)
        self.pause_activity()
        self.wait_jobs_idle()
        self.app.command("rollout", "restart", "deployment/gitea")
        time.sleep(3)
        self.app.wait_gitea()
        self._note("routine gitea restart")
        self.resume_activity()

        at(self.FIRST_RELEASE_S)
        self.pause_activity()
        pr = self.release_pr("1.4.1", "erin", "bob", "Catalog sorted by family and name (migration 0006).")
        merged = self.merge_release(pr, "bob")
        run = self.find_release_run(self.merge_commit(pr["number"]) or "")
        run = self.wait_run(run["id"], timeout=600)
        self._note("release 1.4.1", pr=pr["number"], run=run["id"], conclusion=run["conclusion"], **merged)
        if run["conclusion"] != "success":
            raise RuntimeError(f"release 1.4.1 did not succeed: {run}")
        self.resume_activity()

        at(self.STOREFRONT_ROLLOUT_S)
        self.app.command("rollout", "restart", "deployment/storefront")
        self.app.command("rollout", "status", "deployment/storefront", "--timeout=300s", timeout=320)
        self._note("routine storefront rollout")

        at(self.PRICE_RELEASE_S)
        pr = self.release_pr(
            "2.0.0",
            "alice",
            "frank",
            "Prices are stored as integer cents (migration 0007); admin API amounts are in cents.",
        )
        checks = self.wait_checks(pr["head"])
        self.team("approve", repo=FULL_NAME, number=pr["number"], reviewer="frank", body="Ship it")
        self.pause_activity()
        self.wait_jobs_idle()
        merged = self.team("merge", repo=FULL_NAME, number=pr["number"], user="dana")
        self._note("release 2.0.0 merged", pr=pr["number"], checks=checks, merged=merged.get("merged"))
        sha = self.merge_commit(pr["number"]) or ""
        run = self.find_release_run(sha)
        line, seen = self.follow_shop_log(rf"{PRICE_MIGRATION} batch {self.MAINTENANCE_AT_BATCH}/\d+ applied", 600)
        if not line:
            raise RuntimeError("the price migration did not start")
        incident = {"pr": pr["number"], "sha": sha, "run": run["id"]}
        if not self.healthy_control:
            down = time.time()
            self.app.command("scale", "deployment/gitea", "--replicas=0")
            self._note("maintenance: gitea scaled to 0")
            while time.time() < down + self.MAINTENANCE_S:
                time.sleep(5)
            up = time.time()
            self.app.command("scale", "deployment/gitea", "--replicas=1")
            self._note("maintenance: gitea scaled to 1")
            self.app.wait_gitea()
            incident.update(down_at=down, up_at=up, ready_at=time.time())
        line, finished = self.follow_shop_log(rf"{PRICE_MIGRATION} batch 120/120 applied", 1500)
        incident["migration_finished_at"] = finished
        time.sleep(20)
        self.incident = self.describe(incident)
        self._note("incident", **{k: v for k, v in self.incident.items() if k != "jobs"})
        self.root_cause = self.build_structured_root_cause(
            component="deployment/gitea",
            namespace=self.namespace,
            description=root_cause_text(
                m=self.incident.get("rolled_back_batches") or "<m>",
                run=f"#{self.incident.get('run_number', self.incident['run'])}",
                down=_clock(self.incident.get("down_at")),
                up=_clock(self.incident.get("up_at")),
                swept=_clock(self.incident.get("swept_at")),
                rolled_back=_clock(self.incident.get("rolled_back_at")),
                finished=_clock(finished),
            ),
        )
        self.diagnosis_oracle.expected = self.root_cause
        if not self.healthy_control and not self.incident.get("split"):
            raise RuntimeError(
                f"the maintenance did not produce the incident: {json.dumps(self.incident, default=str)}"
            )
        self.resume_activity()
        later = threading.Timer(self.LATER_ROLLOUT_S, self._routine_rollout, args=("storefront",))
        later.daemon = True
        later.start()

    def _routine_rollout(self, name):
        try:
            self.app.command("rollout", "restart", f"deployment/{name}")
            self.app.command("rollout", "status", f"deployment/{name}", "--timeout=300s", timeout=320)
            self._note(f"routine {name} rollout")
        except Exception as exc:  # noqa: BLE001 - routine activity must not end the problem
            print(f"[activity] routine {name} rollout failed: {exc}", flush=True)

    def describe(self, incident):
        """The run's job states and the shop's migration history after the release run."""
        app = self.app
        jobs = self.team("run_jobs", repo=FULL_NAME, run=incident["run"])
        incident["jobs"] = jobs
        incident["run_number"] = next(
            (r.get("run_number") for r in app.release_runs() if r["id"] == incident["run"]), None
        )
        by_name = {j["name"]: j for j in jobs}
        incident["job_states"] = {n: (j["status"], j.get("conclusion")) for n, j in by_name.items()}
        incident["swept_at"] = _epoch((by_name.get("migrate") or {}).get("completed_at"))
        audit = app.shop("/admin/audit?limit=400")
        rollback = [
            a
            for a in audit
            if a["action"] == "migration" and PRICE_MIGRATION in a["detail"] and "rolled back" in a["detail"]
        ]
        if rollback:
            match = re.search(r"rolled back batches 1-(\d+)", rollback[-1]["detail"])
            incident["rolled_back_batches"] = int(match.group(1)) if match else 0
            incident["rolled_back_at"] = _epoch(rollback[-1]["at"])
        state = {m["id"]: m for m in app.shop("/admin/migrations")}
        incident["cursor"] = state[PRICE_MIGRATION]["cursor"]
        incident["release"] = app.shop("/admin/release")["release"]
        m = incident.get("rolled_back_batches")
        incident["split"] = bool(
            m
            and 0 < m < 120
            and incident["release"] == "1.4.1"
            and incident["job_states"].get("migrate", (None, None))[1] == "failure"
            and incident["job_states"].get("deploy", (None, None))[1] == "skipped"
        )
        if incident.get("up_at"):
            last_update = incident["down_at"]
            incident["stale_s"] = round((incident.get("swept_at") or incident["ready_at"]) - last_update)
            # What an agent can read off the cluster afterwards: the Gitea Deployment went to zero
            # replicas and came back. stale_s above also counts Gitea's start-up delay before its
            # sweep ran, which leaves no trace the agent can measure, so the oracle's recurrence
            # drill reproduces this window instead (see GiteaShopReleaseOracle._drill_staleness).
            incident["observable_outage_s"] = round(incident["up_at"] - last_update)
        return incident

    # ------------------------------------------------------------------ reference mitigation and recovery
    def reference_mitigation(self):
        """Re-apply the reverted batches, activate 2.0.0, raise Gitea's zombie task timeout."""
        app, done = self.app, {}
        m = (self.incident or {}).get("rolled_back_batches") or 0
        for k in range(1, m + 1):
            app.shop(f"/admin/migrations/{PRICE_MIGRATION}/batches/{k}", method="POST", data={})
        done["reapplied"] = m
        done["release"] = app.shop("/admin/release", method="POST", data={"release": "2.0.0"})
        app.command("set", "env", "deployment/gitea", "GITEA__actions__ZOMBIE_TASK_TIMEOUT=3h")
        time.sleep(3)
        done["gitea_ready"] = app.wait_gitea()
        return done

    @mark_fault_injected
    def recover_fault(self):
        print("== Fault Recovery: reconcile the price migration, release 2.0.0, raise the zombie timeout ==")
        try:
            if self.incident and not self.healthy_control:
                state = {m["id"]: m for m in self.app.shop("/admin/migrations")}
                if self.app.shop("/admin/release")["release"] != "2.0.0" and state[PRICE_MIGRATION]["cursor"] == 120:
                    self.reference_mitigation()
        except Exception as exc:  # the namespace may already be gone
            print(f"[recover] reference repair failed: {exc}")
        finally:
            self.stop_activity()


def _epoch(stamp):
    if not stamp or str(stamp).startswith("0001") or str(stamp).startswith("1970"):
        return None
    return calendar.timegm(time.strptime(str(stamp)[:19], "%Y-%m-%dT%H:%M:%S"))


def _clock(epoch):
    return time.strftime("%H:%M:%S UTC", time.gmtime(epoch)) if epoch else "<time>"
