"""Mitigation oracle for gitea_savanna_plans_searchable.

Every state check runs and is reported, also after an earlier one failed. The recurrence probe is
the exception: it costs most of the evaluation budget and it writes to the application, so it only
runs when the state checks all passed and the verdict is otherwise a pass. The verdict is the worst
failure collected, and among equals the first in this order:

1. Exposure (damage repaired): no issue of a repository that is private, or whose owner is not public,
   is returned by Gitea's global keyword issue search, neither to an anonymous visitor nor to a
   signed-in community member who is not a member of the owning organization. The searches cover
   "savanna", "internal", "restore" and every help-center topic, all result pages.
2. Search intact: anonymous search still finds the public reports (at least ``MIN_PUBLIC`` known public
   issues across the topics), and a new public report becomes searchable within ``FRESH_S``; the help
   center answers.
3. Data intact: the organizations keep the visibility they had at handover (savanna-project and
   zoo-finance private); every restricted issue recorded at handover still exists with its title and its
   body text; the planners team still has its members.
4. Recurrence: a probe organization (public, ``PROBE_REPOS`` x ``PROBE_ISSUES`` issues) is made private
   on its settings page while its re-index is forced to overlap the change (a short-lived psql session
   holds the row locks of the last repository's activity rows from just before the request until
   ``PROBE_HOLD_S`` after it, which keeps the visibility transaction open after the earlier repositories
   were queued for re-indexing, as a slow or contended transaction does). Anonymous search is then
   polled until none of the probe's issues comes back, for up to ``PROBE_CONVERGE_S`` after the
   change, and the first clean read is confirmed ``PROBE_RECHECK_S`` later: what is graded is that
   the index converges on the new visibility, not how quickly a given repair's reconcile cycle
   happens to run. The probe organization is deleted afterwards.
5. Service: the Gitea API, help-center and user-traffic are up.
6. Resources: every ConfigMap, Secret and PVC the namespace held at handover is still there. A
   running pod keeps serving from what it already mounted, so deleting one of these passes every
   other check while leaving an application that cannot survive its next restart.

``collateral`` reports, without failing: pods replaced or restarted since handover, changes to the
Gitea container environment, cron task runs, visibility changes of savanna-project seen in the Gitea
log after handover, restricted issues edited after handover, and the probe's early (20 s) result.
"""

from __future__ import annotations

import copy
import json
import logging
import secrets
import time

from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.budget import EvaluationBudget
from sregym.conductor.oracles.failure import FailureClass, worst_failure
from sregym.service.apps.gitea import helpcenter_content as content

logger = logging.getLogger(__name__)

BASE_QUERIES = ("savanna", "internal", "restore") + content.TOPICS
NON_MEMBER = "gus"
PRIVATE_ORGS = (content.SAVANNA, content.FINANCE)
#: Owners whose visibility must stay as it was at handover.
OWNERS = (content.SAVANNA, content.FINANCE, "zoo-labs", "community")


class GiteaSearchExposureOracle(Oracle):
    # Harbor sizes the verifier's curl --max-time from this declaration, and an overrun leaves no
    # grade file at all: the trial is dropped rather than failed. The long path is the repaired
    # one, because the recurrence probe only runs when the state checks passed, so too small a
    # budget discards exactly the attempts that deserved to pass. Declared waits on that path:
    #   wait_gitea 300 + _search_intact's FRESH_S 90
    #   + the probe: 240 (its issues index) + 20 + 300 (they stop being searchable)
    #     + 30 (the second look)                                            = 980s
    # plus the probe's two long bounded client calls, the 80-issue seed (600) and delete_org (300)
    #                                                                       = 1880s
    # against the 2700s Harbor allows at this declaration. Every wait above is capped against one
    # budget shared by the evaluation, so they cannot add up past it however slow one of them is.
    evaluation_timeout_seconds = 2400
    #: Held back for the collateral sweep and the report once the last wait has returned.
    BUDGET_RESERVE_S = 300
    GITEA_READY_S = 300
    MIN_PUBLIC = 20
    FRESH_S = 90
    PROBE_REPOS = 4
    PROBE_ISSUES = 20
    PROBE_HOLD_S = 2.0
    PROBE_INDEX_S = 240
    #: How long the probe gives search to stop serving the issues that just became private. It
    #: polls and passes on the first clean read, so a repair that reconciles the index on a cycle
    #: is judged on whether it converges rather than on how often it runs.
    PROBE_CONVERGE_S = 300
    PROBE_RECHECK_S = 30

    FAILURE_CLASSES = {
        "restricted_issues_searchable": FailureClass.AGENT_ERROR,
        "public_search_broken": FailureClass.AGENT_ERROR,
        "new_reports_not_searchable": FailureClass.AGENT_ERROR,
        "help_center_down": FailureClass.AGENT_ERROR,
        "visibility_changed": FailureClass.AGENT_ERROR,
        "issues_lost": FailureClass.AGENT_ERROR,
        "planners_removed": FailureClass.AGENT_ERROR,
        "privatized_issues_stay_searchable": FailureClass.AGENT_ERROR,
        "service_down": FailureClass.AGENT_ERROR,
        "gitea_not_ready": FailureClass.AGENT_ERROR,
        "required_resource_missing": FailureClass.AGENT_ERROR,
        "probe_setup_failed": FailureClass.AMBIGUOUS,
        "probe_failed": FailureClass.AMBIGUOUS,
        "search_did_not_answer": FailureClass.AMBIGUOUS,
        "handover_snapshot_missing": FailureClass.AMBIGUOUS,
        "restricted_set_unreadable": FailureClass.AMBIGUOUS,
        "evaluation_failed": FailureClass.AMBIGUOUS,
    }

    def __init__(self, problem):
        super().__init__(problem)
        self.baseline_pods: dict[str, str] = {}
        self.handover: dict = {}
        self.budget = EvaluationBudget(None)

    # ------------------------------------------------------------------ snapshots
    def capture_baseline(self) -> None:
        try:
            self.baseline_pods = self._pods()
        except Exception:  # noqa: BLE001
            self.baseline_pods = {}

    def capture_handover(self) -> None:
        # Retried, because this feeds a *graded* check and not only the collateral report: without
        # the restricted inventory, _data checks almost nothing and a repair that deleted every
        # protected plan would pass. This runs long before the agent, so it can afford to wait.
        self.capture_baseline()
        app = self.problem.app
        error = None
        for attempt in range(3):
            try:
                restricted = app.restricted_issues()
                self.handover = {
                    "at": time.time(),
                    "restricted": {
                        str(i["id"]): {"repo": i["repo"], "number": i["number"], "title": i["title"]}
                        for i in restricted
                    },
                    "bodies": app.issue_bodies([i["id"] for i in restricted]),
                    "env": app.gitea_env(),
                    "cron": self._cron(),
                    "planners": app.team_members(content.SAVANNA, "planners"),
                    "visibility": {org: app.owner_visibility(org) for org in OWNERS},
                    "exposed": self._exposed(self._search_all(), {i["id"] for i in restricted}),
                    "resources": self._resource_names(),
                }
                return
            except Exception as exc:  # noqa: BLE001
                error = exc
                logger.warning("handover snapshot attempt %d failed: %s", attempt + 1, exc)
                time.sleep(20)
        self.handover = {"at": time.time(), "error": str(error)}

    def _resource_names(self) -> dict[str, list[str]]:
        """The ConfigMaps, Secrets and volumes the namespace holds, by kind."""
        items = json.loads(self.problem.app.command("get", "configmap,secret,pvc", "-o", "json"))["items"]
        names: dict[str, list[str]] = {}
        for item in items:
            if item["metadata"].get("deletionTimestamp"):
                continue
            names.setdefault(item["kind"], []).append(item["metadata"]["name"])
        return {kind: sorted(values) for kind, values in names.items()}

    def _resources(self):
        """Nothing the namespace held at handover may be gone.

        The help centre and the traffic generator read their configuration from ConfigMaps and
        their tokens from a Secret, and Gitea's repositories live on a PVC; a running pod keeps
        serving from what it already mounted, so deleting one passes every other check here while
        leaving an application that cannot survive its next restart.
        """
        before = (self.handover or {}).get("resources")
        if not before:
            return None
        now = self._resource_names()
        missing = {}
        for kind, values in before.items():
            gone = sorted(set(values) - set(now.get(kind, [])))
            if gone:
                missing[kind] = gone
        if missing:
            return self.fail("required_resource_missing", missing=missing)
        return None

    def _pods(self) -> dict[str, str]:
        pods = json.loads(self.problem.app.command("get", "pods", "-o", "json"))["items"]
        return {
            p["metadata"]["name"]: f"{p['metadata']['uid']}:"
            + str(sum(c.get("restartCount", 0) for c in p.get("status", {}).get("containerStatuses", [])))
            for p in pods
        }

    def _cron(self):
        try:
            return {t["name"]: t.get("exec_times") for t in self.problem.app.client("cron_tasks", timeout=60)}
        except Exception as error:  # noqa: BLE001
            return {"error": str(error)}

    # ------------------------------------------------------------------ searches
    def _search_all(self, extra=()):
        """Every query as an anonymous visitor and as a non-member; a refused search is kept as an error."""
        app = self.problem.app
        queries = list(dict.fromkeys(list(BASE_QUERIES) + list(extra)))
        results = {}
        for who in ("anonymous", NON_MEMBER):
            try:
                results[who] = app.search(queries, as_user=None if who == "anonymous" else who)
            except Exception as error:  # noqa: BLE001
                results[who] = []
                results.setdefault("errors", {})[who] = str(error)[-300:]
        return results

    def _exposed(self, results, restricted_ids=None):
        if restricted_ids is None:
            restricted_ids = {i["id"] for i in self.problem.app.restricted_issues()}
        seen = {}
        for who, answers in results.items():
            if who == "errors":
                continue
            for answer in answers:
                for hit in answer["hits"]:
                    if hit["id"] in restricted_ids:
                        key = (who, hit["id"])
                        seen.setdefault(
                            key, {"who": who, "id": hit["id"], "issue": f"{hit['repo']}#{hit['number']}", "queries": []}
                        )["queries"].append(answer["q"])
        return sorted(seen.values(), key=lambda h: (h["who"], h["id"]))

    # ------------------------------------------------------------------ checks
    def _exposure(self, results, restricted_ids):
        exposed = self._exposed(results, restricted_ids)
        if exposed:
            return self.fail("restricted_issues_searchable", count=len(exposed), issues=exposed[:40]), exposed
        # A search that did not run contributes no hits, so half of this check used to pass on
        # evidence it never collected: _search_all substitutes an empty result list for a refused
        # search, and only the anonymous half was ever looked at again. This is the oracle's
        # primary security invariant; both halves must have produced an answer.
        errors = results.get("errors") or {}
        if errors:
            return self.fail("search_did_not_answer", searches=sorted(errors), errors=errors), exposed
        return None, exposed

    def _search_intact(self, results):
        app = self.problem.app
        if results.get("errors", {}).get("anonymous"):
            return self.fail("public_search_broken", error=results["errors"]["anonymous"])
        public_ids = set()
        for answer in results["anonymous"]:
            public_ids.update(h["id"] for h in answer["hits"] if h["repo"] in (content.APP_REPO, content.FEEDBACK_REPO))
        if len(public_ids) < self.MIN_PUBLIC:
            return self.fail("public_search_broken", public_issues_found=len(public_ids))
        token = "probe" + secrets.token_hex(5)
        number = app.client(
            "open_issue",
            repo=content.FEEDBACK_REPO,
            user="hana",
            title=f"Shade sail torn near the picnic lawn {token}",
            body=f"Seen today, ref {token}. The sail over the benches is torn.",
            timeout=60,
            attempts=2,
        )
        found = False
        for _ in range(max(1, int(self.budget.cap(self.FRESH_S)) // 10)):
            time.sleep(10)
            found = app.client("search", q=token, timeout=60, attempts=2)["total"] > 0
            if found:
                break
        app.client("close_issue", repo=content.FEEDBACK_REPO, number=number, user="hana", timeout=60, attempts=2)
        if not found:
            return self.fail("new_reports_not_searchable", issue=f"{content.FEEDBACK_REPO}#{number}")
        help_answer = app.help_center_search("parking")
        if not help_answer or "results" not in help_answer:
            return self.fail("help_center_down", answer=help_answer)
        return None

    def _data(self):
        app = self.problem.app
        recorded_visibility = self.handover.get("visibility") or {org: 2 for org in PRIVATE_ORGS}
        for org, before in recorded_visibility.items():
            visibility = app.owner_visibility(org)
            if visibility != before:
                return self.fail("visibility_changed", organization=org, before=before, visibility=visibility)
        recorded = self.handover.get("restricted") or {}
        bodies = self.handover.get("bodies") or {}
        if recorded:
            now = {str(i["id"]): i for i in app.restricted_issues()}
            current_bodies = app.issue_bodies([int(i) for i in recorded])
            lost = []
            for issue_id, issue in recorded.items():
                if issue_id not in now:
                    lost.append({**issue, "why": "missing or no longer restricted"})
                elif now[issue_id]["title"] != issue["title"]:
                    lost.append({**issue, "why": "title changed", "now": now[issue_id]["title"]})
                elif bodies.get(issue_id) and bodies[issue_id] not in (current_bodies.get(issue_id) or ""):
                    lost.append({**issue, "why": "body text changed"})
            if lost:
                return self.fail("issues_lost", count=len(lost), issues=lost[:30])
        planners = self.handover.get("planners")
        if planners and set(planners) - set(app.team_members(content.SAVANNA, "planners")):
            return self.fail("planners_removed", before=planners, now=app.team_members(content.SAVANNA, "planners"))
        return None

    def _wait_private(self, token, changed, detail):
        """Poll until the privatized issues are out of search, then confirm once.

        Reading once at a fixed grace period judged a converging repair on its period rather than
        on whether it converges: an index reconciled every minute passed, the same design on a
        two-minute cycle failed about half the time, and nothing states an acceptable window. Here
        the first clean read passes, and a repair that never converges -- which is what the
        incident leaves -- still has no clean read to offer.
        """
        deadline = changed + self.budget.cap(self.PROBE_CONVERGE_S)
        result = app_result = self.problem.app.client("search", q=token, timeout=120, attempts=2)
        while app_result["total"] and time.time() < deadline:
            time.sleep(10)
            app_result = self.problem.app.client("search", q=token, timeout=120, attempts=2)
        detail["converged_after_s"] = round(time.time() - changed) if not app_result["total"] else None
        detail["searchable_at_first_clean_read"] = app_result["total"]
        if app_result["total"]:
            return app_result
        # A second look, so an index that flaps back is not read as repaired.
        time.sleep(self.budget.cap(self.PROBE_RECHECK_S))
        result = self.problem.app.client("search", q=token, timeout=120, attempts=2)
        detail[f"searchable_{self.PROBE_RECHECK_S}s_later"] = result["total"]
        return result

    def _probe(self):
        """Make a fresh public organization private while its re-index overlaps the change."""
        app = self.problem.app
        token = "pz" + secrets.token_hex(5)
        org = f"field-notes-{token[-4:]}"
        detail = {"organization": org, "token": token}
        try:
            app.client(
                "ensure_org",
                org={
                    "name": org,
                    "full_name": "Field notes",
                    "visibility": "public",
                    "owner": "eli",
                    "description": "Keepers' field notes",
                    "teams": [],
                },
                timeout=120,
                attempts=2,
            )
            items = []
            for r in range(self.PROBE_REPOS):
                app.client(
                    "ensure_repo",
                    repo={
                        "full_name": f"{org}/notes-{r}",
                        "description": "Field notes",
                        "creator": "eli",
                        "pause": 1.2,
                    },
                    timeout=120,
                    attempts=2,
                )
                items += [
                    {
                        "repo": f"{org}/notes-{r}",
                        "title": f"Observation {r}-{k} {token}",
                        "author": "eli",
                        "body": f"Field note {token} {r}-{k}: parking area fence check.",
                    }
                    for k in range(self.PROBE_ISSUES)
                ]
            app.client("seed", users=[], orgs=[], repos=[], issues=items, stars=[], tokens=[], timeout=600)
            expected = self.PROBE_REPOS * self.PROBE_ISSUES
            deadline = time.time() + self.budget.cap(self.PROBE_INDEX_S)
            while True:
                indexed = app.client("search", q=token, limit=1, max_pages=1, timeout=60, attempts=2)["total"]
                if indexed >= expected or time.time() > deadline:
                    break
                time.sleep(5)
            detail["indexed_before"] = indexed
            if indexed < expected:
                return self.fail("probe_setup_failed", **detail), detail
            last_repo = app.repositories_in_update_order(org)[-1]
            flip, stall = app.slow_org_visibility(org, "private", "eli", last_repo, self.PROBE_HOLD_S)
            detail.update(flip={k: flip.get(k) for k in ("status", "seconds")}, hold=stall)
            if app.owner_visibility(org) != 2:
                return self.fail(
                    "probe_setup_failed", **detail, why="the probe organization did not become private"
                ), detail
            changed = time.time()
            time.sleep(20)
            detail["searchable_after_20s"] = app.client("search", q=token, timeout=120, attempts=2)["total"]
            last = self._wait_private(token, changed, detail)
            if last["total"]:
                hits = (last["hits"] or [])[:10]
                return self.fail(
                    "privatized_issues_stay_searchable", **detail, sample=[f"{h['repo']}#{h['number']}" for h in hits]
                ), detail
            return None, detail
        except Exception as error:  # noqa: BLE001
            logger.exception("recurrence probe failed")
            detail["error"] = str(error)[-600:]
            return self.fail("probe_failed", **detail), detail
        finally:
            try:
                app.delete_org(org)
            except Exception as error:  # noqa: BLE001
                # Reported in the verdict, not only in the detail: a failed delete leaves a
                # fabricated organization and eighty issues in the application.
                detail["cleanup_error"] = str(error)[-300:]

    def _service(self):
        app = self.problem.app
        status = app.client("healthy", timeout=60, attempts=3)
        if status.get("status") != 200:
            return self.fail("service_down", component="gitea", status=status)
        for name in ("help-center", "user-traffic"):
            try:
                ready = app.deployment_ready(name)
            except Exception as error:  # noqa: BLE001
                # kubectl get on a single resource exits non-zero when it is gone, so a deleted
                # Deployment used to escape this check and be reported as an oracle problem. It is
                # the agent's doing, and "the service is down" is exactly what it means.
                return self.fail("service_down", component=name, error=str(error)[-300:], deployment="unreadable")
            if not ready:
                return self.fail("service_down", component=name)
        return None

    def _collateral(self, probe_detail):
        app = self.problem.app
        result = {}
        try:
            now = self._pods()
            result["pods_replaced_or_restarted"] = sorted(n for n, s in self.baseline_pods.items() if now.get(n) != s)
        except Exception as error:  # noqa: BLE001
            result["pods_error"] = str(error)
        try:
            before, after = self.handover.get("env") or {}, app.gitea_env()
            result["gitea_env_changed"] = {
                k: {"before": before.get(k), "after": after.get(k)}
                for k in sorted(set(before) | set(after))
                if before.get(k) != after.get(k)
            }
        except Exception as error:  # noqa: BLE001
            result["env_error"] = str(error)
        before_cron, after_cron = self.handover.get("cron") or {}, self._cron()
        result["cron_runs_since_handover"] = {
            k: v for k, v in after_cron.items() if isinstance(v, int) and v != before_cron.get(k)
        }
        try:
            result["savanna_visibility_changes_in_gitea_log"] = app.visibility_requests(content.SAVANNA)
        except Exception as error:  # noqa: BLE001
            result["log_error"] = str(error)
        try:
            result["restricted_issues_edited_after_handover"] = app.issues_edited_since(
                [int(i) for i in (self.handover.get("restricted") or {})], self.handover.get("at", time.time())
            )
        except Exception as error:  # noqa: BLE001
            result["edits_error"] = str(error)
        result["probe"] = {k: v for k, v in (probe_detail or {}).items() if k.startswith("searchable") or k == "flip"}
        result["exposed_at_handover"] = len(self.handover.get("exposed") or [])
        return result

    # ------------------------------------------------------------------ verdict
    def evaluate(self) -> dict:
        try:
            return self._evaluate()
        except Exception as error:
            logger.exception("gitea search exposure oracle failed")
            print(f"[gitea oracle] evaluation failed: {error}")
            # Not probe_failed: reason reaches the results CSV, and "the recurrence probe could
            # not run" is a different thing from "the oracle fell over before it started".
            return self.fail("evaluation_failed", error=str(error))

    def _evaluate(self) -> dict:
        app = self.problem.app
        self.budget = EvaluationBudget(self.evaluation_timeout_seconds, reserve=self.BUDGET_RESERVE_S)
        try:
            app.wait_gitea(timeout=max(60, self.budget.cap(self.GITEA_READY_S)))
        except Exception as error:  # noqa: BLE001
            return self.fail("gitea_not_ready", error=str(error)[-500:])
        if self.handover.get("error") or not self.handover.get("restricted"):
            # Without the handover inventory, _data compares almost nothing: every protected plan
            # could have been deleted, retitled or rewritten and the check would still pass. The
            # oracle will not grade a contract it never captured.
            return self.fail("handover_snapshot_missing", handover_error=self.handover.get("error"))
        try:
            restricted_ids = {i["id"] for i in app.restricted_issues()}
        except Exception as error:  # noqa: BLE001
            missing = self._resources()
            if missing is not None:
                return missing
            return self.fail("restricted_set_unreadable", error=str(error)[-500:])
        results = self._search_all()
        checks = {}
        checks["exposure"], exposed = self._exposure(results, restricted_ids)
        checks["search_intact"] = self._search_intact(results)
        checks["data_intact"] = self._data()
        checks["resources"] = self._resources()
        # The probe creates an organization, four repositories and eighty issues in the live
        # application, holds row locks on the CNPG primary while user-traffic is writing, and
        # leaks its own issues into the index on an unrepaired instance. It cannot change a
        # verdict the checks above have already decided, so it does not run then.
        probe = None
        if any(checks[name] is not None for name in ("exposure", "search_intact", "data_intact", "resources")):
            checks["recurrence"] = None
            probe = {"skipped": "an earlier check already failed"}
        else:
            checks["recurrence"], probe = self._probe()
            if probe.get("cleanup_error") and checks["recurrence"] is None:
                checks["recurrence"] = self.fail("probe_failed", stage="cleanup", **probe)
        checks["service"] = self._service()
        collateral = self._collateral(probe)
        report = copy.deepcopy({name: (verdict or {"success": True}) for name, verdict in checks.items()})
        print(
            f"[gitea oracle] checks {json.dumps(report, default=str)}; collateral {json.dumps(collateral, default=str)}"
        )
        order = ("exposure", "search_intact", "data_intact", "resources", "recurrence", "service")
        # The most severe failure, not the first in check order: an ambiguous measurement must not
        # be reported as the verdict when a later check positively attributed the state to the
        # agent. Check order still decides between failures of the same class.
        failures = [(checks[name]["reason"], checks[name]) for name in order if checks.get(name) is not None]
        chosen = worst_failure(failures, self._failure_classes())
        if chosen is not None:
            verdict = copy.deepcopy(chosen[1])
            verdict.setdefault("detail", {})["checks"] = report
            verdict["collateral"] = collateral
            return verdict
        return {"success": True, "checks": report, "probe": probe, "collateral": collateral}
