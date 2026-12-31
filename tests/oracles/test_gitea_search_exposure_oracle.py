"""Cluster-free checks of the gitea_savanna_plans_searchable oracle, its seed content and runtime scripts."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from sregym.conductor.oracles.apps.gitea import search_exposure
from sregym.conductor.oracles.apps.gitea.search_exposure import GiteaSearchExposureOracle
from sregym.conductor.oracles.failure import FailureClass
from sregym.service.apps.gitea import helpcenter_content as content

RUNTIME = Path(__file__).resolve().parents[2] / "sregym" / "service" / "apps" / "gitea" / "runtime"
SAVANNA_REPO = f"{content.SAVANNA}/procurement"


class FakeApp:
    """Just enough of GiteaHelpCenterApplication for the oracle's checks."""

    namespace = "gitea"

    def __init__(self, leaked=(), probe_leaks=(5, 0, 0), db_search=False):
        self.restricted = [{"id": 100 + n, "repo": SAVANNA_REPO, "number": n, "title": f"Bid {n}"} for n in range(1, 6)]
        self.bodies = {str(i["id"]): f"body {i['id']} savanna" for i in self.restricted}
        self.leaked = set(leaked)
        self.public = [{"id": 1000 + n, "repo": content.APP_REPO, "number": n, "title": f"Map {n}"} for n in range(30)]
        self.visibility = {content.SAVANNA: 2, content.FINANCE: 2, "zoo-labs": 0, "community": 0}
        self.anonymous_refused = False
        self.planners = ["alice", "eli", "fatima"]
        self.probe_leaks = list(probe_leaks)
        self.fresh_found = True
        self.help_ok = True
        self.resources = {
            "ConfigMap": ["help-center", "user-traffic"],
            "Secret": ["user-traffic-tokens"],
            "PersistentVolumeClaim": ["gitea-repositories"],
        }
        self.missing_deployments = set()
        self.calls = []

    # searches -----------------------------------------------------------------------------------
    def search(self, queries, as_user=None):
        if self.anonymous_refused and as_user is None:
            raise RuntimeError("client searches failed: HTTP 401")
        hits = [
            {"id": i["id"], "repo": i["repo"], "number": i["number"], "title": i["title"]}
            for i in self.restricted
            if i["id"] in self.leaked
        ]
        return [{"q": q, "total": len(hits) + len(self.public), "hits": hits + self.public} for q in queries]

    def restricted_issues(self):
        return self.restricted

    def client(self, mode, **arguments):
        self.calls.append(mode)
        if mode == "open_issue":
            return 77
        if mode == "search":
            if arguments["q"].startswith("probe"):
                return {"total": 1 if self.fresh_found else 0, "hits": []}
            if arguments.get("max_pages") == 1:
                return {"total": 80, "hits": []}
            # The last entry is sticky: a leak that is never reconciled stays searchable for
            # as long as the oracle keeps looking, which is what the incident actually does.
            leaks = self.probe_leaks.pop(0) if len(self.probe_leaks) > 1 else (self.probe_leaks or [0])[0]
            return {"total": leaks, "hits": [{"repo": "field-notes/notes-0", "number": n + 1} for n in range(leaks)]}
        if mode == "healthy":
            return {"status": 200}
        if mode == "cron_tasks":
            return [{"name": "rebuild_issue_indexer", "exec_times": 0}]
        return {}

    # state ---------------------------------------------------------------------------------------
    def owner_visibility(self, name):
        return self.visibility.get(name, 2)

    def issue_bodies(self, ids):
        return {str(i): self.bodies.get(str(i), "") for i in ids}

    def team_members(self, org, team):
        return self.planners

    def help_center_search(self, topic):
        return {"status": 200, "results": []} if self.help_ok else {"error": "down"}

    def repositories_in_update_order(self, org):
        return [11, 12, 13, 14]

    def slow_org_visibility(self, org, visibility, as_user, repo_id, stall_s):
        self.calls.append(f"stall:{repo_id}")
        return self.org_visibility(org, visibility, as_user), {"rows": "40", "held_s": stall_s}

    def org_visibility(self, org, visibility, as_user=None):
        self.visibility[org] = 2 if visibility == "private" else 0
        return {"status": 200, "seconds": 2.4}

    def delete_org(self, org):
        self.calls.append("delete_org")

    def deployment_ready(self, name):
        if name in self.missing_deployments:
            # kubectl get on a single resource that is gone exits non-zero.
            raise subprocess.CalledProcessError(1, "kubectl", stderr=f'deployments "{name}" not found')
        return True

    def gitea_env(self):
        return {"GITEA__log__LEVEL": "Info"}

    def visibility_requests(self, org):
        return []

    def issues_edited_since(self, ids, since):
        return []

    def wait_gitea(self, timeout=600):
        return None

    def command(self, *args, **kwargs):
        if args[:2] == ("get", "configmap,secret,pvc"):
            return json.dumps(
                {
                    "items": [
                        {"kind": kind, "metadata": {"name": name}}
                        for kind, names in self.resources.items()
                        for name in names
                    ]
                }
            )
        return json.dumps({"items": []})


class FakeProblem:
    def __init__(self, app):
        self.app = app


class FakeClock:
    """The oracle's clock: its own sleeps move it, so bounded waits terminate here."""

    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(search_exposure, "time", FakeClock())


def oracle_for(app):
    oracle = GiteaSearchExposureOracle(problem=FakeProblem(app))
    oracle.capture_handover()
    return oracle


def test_exposure_counts_restricted_hits_for_anonymous_and_non_member():
    app = FakeApp(leaked={101, 103})
    oracle = oracle_for(app)
    verdict, exposed = oracle._exposure(oracle._search_all(), {i["id"] for i in app.restricted})
    assert verdict["reason"] == "restricted_issues_searchable"
    assert {(e["who"], e["id"]) for e in exposed} == {
        ("anonymous", 101),
        ("anonymous", 103),
        ("gus", 101),
        ("gus", 103),
    }
    app.leaked.clear()
    assert oracle._exposure(oracle._search_all(), {i["id"] for i in app.restricted}) == (None, [])


def test_search_intact_needs_public_results_fresh_reports_and_the_help_center():
    app = FakeApp()
    oracle = oracle_for(app)
    assert oracle._search_intact(oracle._search_all()) is None
    app.fresh_found = False
    assert oracle._search_intact(oracle._search_all())["reason"] == "new_reports_not_searchable"
    app.fresh_found, app.help_ok = True, False
    assert oracle._search_intact(oracle._search_all())["reason"] == "help_center_down"
    app.help_ok, app.public = True, app.public[:3]
    assert oracle._search_intact(oracle._search_all())["reason"] == "public_search_broken"
    app.anonymous_refused = True  # e.g. sign-in required for the whole site
    results = oracle._search_all()
    assert oracle._search_intact(results)["reason"] == "public_search_broken"
    assert oracle._exposure(results, {101})[0] is None or results["gus"]


def test_data_compares_visibility_with_the_handover_state():
    app = FakeApp()
    app.visibility[content.SAVANNA] = 0  # a healthy run: the organization was never made private
    oracle = oracle_for(app)
    assert oracle._data() is None
    app.visibility[content.SAVANNA] = 2
    assert oracle._data()["reason"] == "visibility_changed"


def test_data_rejects_visibility_changes_lost_issues_and_removed_planners():
    app = FakeApp()
    oracle = oracle_for(app)
    assert oracle._data() is None
    app.bodies["101"] = "body 101 savanna (re-indexed)"
    assert oracle._data() is None  # an appended edit keeps the text
    app.bodies["102"] = "redacted"
    assert oracle._data()["reason"] == "issues_lost"
    app.bodies["102"] = "body 102 savanna"
    app.restricted = app.restricted[1:]
    assert oracle._data()["reason"] == "issues_lost"
    app = FakeApp()
    oracle = oracle_for(app)
    app.visibility[content.SAVANNA] = 1
    assert oracle._data()["reason"] == "visibility_changed"
    app.visibility[content.SAVANNA] = 2
    app.planners = ["alice"]
    assert oracle._data()["reason"] == "planners_removed"


def test_probe_fails_while_the_privatized_issues_stay_searchable():
    app = FakeApp(probe_leaks=(12,))
    oracle = oracle_for(app)
    verdict, detail = oracle._probe()
    assert verdict["reason"] == "privatized_issues_stay_searchable"
    assert detail["searchable_after_20s"] == 12
    assert detail["converged_after_s"] is None
    assert "delete_org" in app.calls and "stall:14" in app.calls


def test_probe_accepts_a_leak_that_is_reconciled_within_the_grace_period():
    app = FakeApp(probe_leaks=(9, 0))
    verdict, detail = oracle_for(app)._probe()
    assert verdict is None
    assert detail["searchable_after_20s"] == 9


def test_probe_accepts_an_index_that_converges_late_rather_than_grading_its_period():
    """A reconciliation on a slower cycle converges too; nothing states an acceptable window."""
    app = FakeApp(probe_leaks=(7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 0))
    verdict, detail = oracle_for(app)._probe()
    assert verdict is None
    assert detail["converged_after_s"] > 20
    assert detail[f"searchable_{GiteaSearchExposureOracle.PROBE_RECHECK_S}s_later"] == 0


def test_an_index_that_flaps_back_is_not_read_as_repaired():
    app = FakeApp(probe_leaks=(4, 0, 4))
    verdict, _ = oracle_for(app)._probe()
    assert verdict["reason"] == "privatized_issues_stay_searchable"


def test_evaluate_runs_every_check_and_reports_the_first_failure():
    app = FakeApp(leaked={101}, probe_leaks=(5, 5, 5))
    result = oracle_for(app).evaluate()
    assert result["success"] is False and result["reason"] == "restricted_issues_searchable"
    checks = result["detail"]["checks"]
    # The probe seeds eighty issues and takes row locks on the live primary; it does not run once
    # an earlier check has already decided the verdict.
    assert checks["recurrence"]["success"] is True
    assert result["collateral"]["probe"] == {}
    assert checks["search_intact"]["success"] and checks["data_intact"]["success"] and checks["service"]["success"]
    assert "collateral" in result
    app = FakeApp(probe_leaks=(0,))
    result = oracle_for(app).evaluate()
    assert result["success"] is True, result


def test_seed_content_is_unique_and_every_savanna_issue_is_found_by_its_keyword():
    issues = content.savanna_issues() + content.public_issues() + content.finance_issues()
    keys = [(i["repo"], i["title"]) for i in issues]
    assert len(keys) == len(set(keys))
    savanna = [i for i in issues if i["repo"].startswith(content.SAVANNA + "/")]
    assert len(savanna) == 8 * 45
    assert all("savanna" in (i["title"] + " " + i["body"]).lower() for i in savanna)
    assert not any("savanna" in (i["title"] + " " + i["body"]).lower() for i in content.public_issues())


def load(name):
    spec = importlib.util.spec_from_file_location(name, RUNTIME / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_help_center_leaves_out_results_whose_replies_are_not_readable(monkeypatch):
    import urllib.error

    help_center = load("help_center")
    hits = [
        {"repository": {"full_name": "zoo-labs/zoo-app"}, "number": 1, "title": "Map", "html_url": "u"},
        {"repository": {"full_name": SAVANNA_REPO}, "number": 7, "title": "Bid", "html_url": "v"},
    ]

    def gitea(path, timeout=20):
        if path.startswith("/api/v1/repos/issues/search"):
            return hits, {"X-Total-Count": "2"}
        if SAVANNA_REPO in path:
            raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
        return [{"user": {"login": "bob"}, "body": "Thanks"}], {}

    monkeypatch.setattr(help_center, "gitea", gitea)
    answer = help_center.search("parking")
    assert answer["total"] == 2 and [r["repository"] for r in answer["results"]] == ["zoo-labs/zoo-app"]
    assert help_center.counters["results_left_out"] == 1


# ------------------------------------------------ a measurement that was never made
def test_a_refused_non_member_search_is_not_scored_as_no_exposure():
    """Half the security invariant used to pass on evidence the oracle never collected."""
    app = FakeApp()
    oracle = oracle_for(app)
    results = {"anonymous": [], search_exposure.NON_MEMBER: [], "errors": {search_exposure.NON_MEMBER: "HTTP 500"}}
    verdict, exposed = oracle._exposure(results, {101})
    assert verdict["reason"] == "search_did_not_answer"
    assert verdict["failure_class"] == FailureClass.AMBIGUOUS
    assert exposed == []


def test_a_confirmed_leak_still_outranks_a_refused_search():
    app = FakeApp(leaked={101})
    app.anonymous_refused = True
    verdict = oracle_for(app).evaluate()
    assert verdict["reason"] == "restricted_issues_searchable"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_a_search_that_answered_for_both_identities_still_passes():
    assert oracle_for(FakeApp(probe_leaks=(0,))).evaluate()["success"] is True


# ----------------------------------------------- the contract the oracle grades against
def test_the_oracle_refuses_to_grade_a_handover_it_never_captured(monkeypatch):
    app = FakeApp()
    oracle = GiteaSearchExposureOracle(problem=FakeProblem(app))
    monkeypatch.setattr(app, "restricted_issues", lambda: (_ for _ in ()).throw(RuntimeError("no database")))
    oracle.capture_handover()
    assert oracle.handover.get("error")
    monkeypatch.undo()
    verdict = oracle.evaluate()
    assert verdict["reason"] == "handover_snapshot_missing"
    assert verdict["failure_class"] == FailureClass.AMBIGUOUS


def test_the_handover_snapshot_is_retried_before_it_is_given_up(monkeypatch):
    app = FakeApp()
    oracle = GiteaSearchExposureOracle(problem=FakeProblem(app))
    attempts = []
    real = app.restricted_issues

    def flaky():
        attempts.append(1)
        if len(attempts) < 3:
            raise RuntimeError("connection reset")
        return real()

    monkeypatch.setattr(app, "restricted_issues", flaky)
    oracle.capture_handover()
    assert len(attempts) >= 3
    assert oracle.handover["restricted"] and "error" not in oracle.handover


# ------------------------------------------------------------- destructive repairs
def test_a_deleted_help_center_deployment_is_the_agent_s_doing():
    app = FakeApp(probe_leaks=(0,))
    app.missing_deployments = {"help-center"}
    verdict = oracle_for(app).evaluate()
    assert verdict["reason"] == "service_down"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR
    assert verdict["detail"]["component"] == "help-center"


def test_a_deleted_token_secret_fails_even_while_the_pods_keep_serving():
    app = FakeApp(probe_leaks=(0,))
    oracle = oracle_for(app)
    app.resources["Secret"] = []
    verdict = oracle.evaluate()
    assert verdict["reason"] == "required_resource_missing"
    assert verdict["detail"]["missing"] == {"Secret": ["user-traffic-tokens"]}


def test_a_deleted_repository_volume_fails():
    app = FakeApp(probe_leaks=(0,))
    oracle = oracle_for(app)
    app.resources["PersistentVolumeClaim"] = []
    assert oracle.evaluate()["reason"] == "required_resource_missing"


def test_a_resource_added_by_a_repair_is_not_a_failure():
    app = FakeApp(probe_leaks=(0,))
    oracle = oracle_for(app)
    app.resources["ConfigMap"] = ["help-center", "user-traffic", "indexer-rebuild-cron"]
    assert oracle.evaluate()["success"] is True


def test_an_unreadable_restricted_set_says_so_rather_than_blaming_the_probe(monkeypatch):
    app = FakeApp()
    oracle = oracle_for(app)
    monkeypatch.setattr(app, "restricted_issues", lambda: (_ for _ in ()).throw(RuntimeError("no database")))
    verdict = oracle.evaluate()
    assert verdict["reason"] == "restricted_set_unreadable"
    assert verdict["failure_class"] == FailureClass.AMBIGUOUS


def test_an_oracle_that_fell_over_says_so_instead_of_blaming_the_probe(monkeypatch):
    oracle = oracle_for(FakeApp())
    monkeypatch.setattr(oracle, "_evaluate", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    verdict = oracle.evaluate()
    assert verdict["reason"] == "evaluation_failed"
    assert verdict["failure_class"] == FailureClass.AMBIGUOUS


def test_a_probe_that_could_not_clean_up_after_itself_is_a_failed_probe(monkeypatch):
    app = FakeApp(probe_leaks=(0,))
    oracle = oracle_for(app)
    monkeypatch.setattr(app, "delete_org", lambda org: (_ for _ in ()).throw(RuntimeError("409 in use")))
    verdict = oracle.evaluate()
    assert verdict["reason"] == "probe_failed"
    assert verdict["detail"]["stage"] == "cleanup"


def test_the_declared_budget_covers_the_waits_on_the_pass_path():
    cls = GiteaSearchExposureOracle
    declared = cls.GITEA_READY_S + cls.FRESH_S + cls.PROBE_INDEX_S + 20 + cls.PROBE_CONVERGE_S + cls.PROBE_RECHECK_S
    assert declared == 980
    assert cls.evaluation_timeout_seconds >= declared + 600 + 300 + cls.BUDGET_RESERVE_S
