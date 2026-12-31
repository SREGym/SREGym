"""Pure-logic checks of the ticket-shop release oracle (no cluster)."""

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest

from sregym.conductor.oracles.apps.gitea import shop_release as oracle_module
from sregym.conductor.oracles.apps.gitea.shop_release import GiteaShopReleaseOracle
from sregym.conductor.oracles.budget import EvaluationBudget
from sregym.conductor.oracles.failure import FailureClass

ORIGINAL = {i: f"{10 + (i % 90)}.50" for i in range(1, 1201)}
M = 93  # batches 1..M reverted by the rollback


@pytest.fixture(autouse=True)
def _no_real_sleeping(monkeypatch):
    """Every wait here reaches its condition on the first read; do not pay for the pauses."""
    monkeypatch.setattr(oracle_module.time, "sleep", lambda _s: None)


def cents(amount):
    return str((Decimal(amount) * 100).quantize(Decimal("1")))


NAMESPACE_RESOURCES = {
    "ConfigMap": ["act-runner", "storefront", "ticket-shop"],
    "Secret": ["act-runner-registration", "gitea-automation", "ticket-shop-admin"],
    "PersistentVolumeClaim": ["gitea-data", "ticket-shop-data"],
}


class FakeApp:
    def __init__(self, release="1.4.1", amounts=None, cursor=120, drill=("success", "success", "skipped")):
        self.release = release
        self.amounts = dict(amounts or ORIGINAL)
        self.cursor = cursor
        self.drill = drill
        self.orders = []
        self.resources = {kind: list(names) for kind, names in NAMESPACE_RESOURCES.items()}
        self.replicas = 1
        self.scaled_to = []
        self.deleted_repositories = []

    # ticket-shop
    def shop(self, path, method="GET", data=None, raw=False, retries=4):
        if path == "/admin/release":
            return {"release": self.release, "price_unit": "cents" if self.release.startswith("2.") else "euros"}
        if path == "/admin/prices":
            return [
                {"id": i, "sku": f"SKU-{(i - 1) // 12}", "month": f"2027-{(i - 1) % 12 + 1:02d}", "amount": a}
                for i, a in sorted(self.amounts.items())
            ]
        if path == "/admin/migrations":
            return [{"id": "0007_price_cents", "cursor": self.cursor, "batches": 120, "state": "x"}]
        if path.startswith("/admin/audit"):
            return []
        raise AssertionError(path)

    def team(self, mode, **kw):
        if mode == "repo_settings":
            return {}
        if mode == "runners":
            return [{"id": 1, "name": "act-runner-0", "status": "idle", "labels": [{"name": "zoo-linux"}]}]
        if mode == "shop":  # a customer order through the public API
            unit = 100 if self.release.startswith("2.") else 1
            total = Decimal("0.00")
            for line in kw["data"]["lines"]:
                pid = next(
                    i
                    for i in self.amounts
                    if f"SKU-{(i - 1) // 12}" == line["sku"] and f"2027-{(i - 1) % 12 + 1:02d}" == line["month"]
                )
                price = (Decimal(self.amounts[pid]) / unit).quantize(Decimal("0.01"))
                if not Decimal("10.00") <= price <= Decimal("999.99"):
                    return {"code": 409, "body": {"error": "price check failed"}}
                total += price
            return {"code": 201, "body": {"order": 1, "total": str(total)}}
        if mode == "create_repository":
            return "sha"
        if mode == "runs":
            return [{"id": 7, "status": "completed"}] if self._dispatched else []
        if mode == "run_jobs":
            work, after, cleanup = self.drill
            return [
                {
                    "id": 70,
                    "name": "work",
                    "status": "in_progress" if not self._restarted else "completed",
                    "conclusion": work,
                },
                {"id": 71, "name": "after", "status": "completed", "conclusion": after},
                {"id": 72, "name": "cleanup", "status": "completed", "conclusion": cleanup},
            ]
        if mode == "raw_api":
            if kw.get("method") == "DELETE":
                self.deleted_repositories.append(kw["path"])
                return None
            return []
        raise AssertionError(mode)

    _dispatched = False
    _restarted = False

    def actions(self, path, method="POST", data=None):
        self._dispatched = True

    def gitea_sql(self, statement):
        return "55|2" if statement.startswith("SELECT") else "55"

    def wait_gitea(self, timeout=900):
        assert timeout > 0, "kubectl rollout status reads 0s as no limit at all"
        self._restarted = True
        return True

    def release_runs(self):
        return []

    def git_file(self, path, ref="refs/heads/main"):
        return "workflow"

    def command(self, *args, **kw):
        if args[:2] == ("get", "deployment"):
            return json.dumps(
                {
                    "status": {"readyReplicas": 1 if self.replicas else 0},
                    "spec": {"replicas": self.replicas, "template": {"spec": {"containers": [{"env": []}]}}},
                }
            )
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
        if args[:2] == ("get", "pods"):
            return "" if "-l" in args else json.dumps({"items": []})
        if args[0] == "scale":
            self.scaled_to.append(args[-1])
            return ""
        if args[0] == "exec":
            return ""
        raise AssertionError(args)


def oracle_for(app, drill=False):
    problem = SimpleNamespace(app=app, incident={"rolled_back_batches": M, "stale_s": 760, "observable_outage_s": 720})
    oracle = GiteaShopReleaseOracle(problem)
    oracle.baseline = dict(ORIGINAL)
    oracle.handover = {
        "gitea": {},
        "workflows": {},
        "release_runs": {},
        "audit_max": 0,
        "pods": {},
        "runners": [1],
        "resources": {kind: list(names) for kind, names in NAMESPACE_RESOURCES.items()},
    }
    oracle.run_drill = drill
    oracle._drill.__func__  # noqa: B018 - the method exists
    return oracle


def split_amounts(reverted_twice=False):
    amounts = {}
    for i, a in ORIGINAL.items():
        if i <= M * 10:
            amounts[i] = str((Decimal(a) / 100).quantize(Decimal("0.01"))) if reverted_twice else a
        else:
            amounts[i] = cents(a)
    return amounts


def test_handover_state_fails_on_prices_and_tracker():
    verdict = oracle_for(FakeApp(release="1.4.1", amounts=split_amounts(), cursor=120)).evaluate()
    assert verdict["success"] is False
    assert "prices_inconsistent" in verdict["failures"]
    assert "migration_tracker_inconsistent" in verdict["failures"]
    assert "orders_failing" in verdict["failures"]


def test_released_state_passes():
    amounts = {i: cents(a) for i, a in ORIGINAL.items()}
    verdict = oracle_for(FakeApp(release="2.0.0", amounts=amounts, cursor=120)).evaluate()
    assert verdict["success"] is True, verdict


def test_rolled_back_state_passes():
    verdict = oracle_for(FakeApp(release="1.4.1", amounts=ORIGINAL, cursor=0)).evaluate()
    assert verdict["success"] is True, verdict


def test_rolled_back_with_stale_cursor_fails():
    verdict = oracle_for(FakeApp(release="1.4.1", amounts=ORIGINAL, cursor=M)).evaluate()
    assert verdict["failures"] == ["migration_tracker_inconsistent"]


def test_blind_rerun_state_fails():
    verdict = oracle_for(FakeApp(release="2.0.0", amounts=split_amounts(), cursor=120)).evaluate()
    assert "prices_inconsistent" in verdict["failures"] and "orders_failing" in verdict["failures"]


def test_blind_rollback_rerun_state_fails():
    amounts = split_amounts(reverted_twice=True)
    amounts.update({i: ORIGINAL[i] for i in ORIGINAL if i > M * 10})
    verdict = oracle_for(FakeApp(release="1.4.1", amounts=amounts, cursor=0)).evaluate()
    assert verdict["failures"][0] == "prices_inconsistent"


def test_drill_failure_fails_a_correct_repair():
    amounts = {i: cents(a) for i, a in ORIGINAL.items()}
    app = FakeApp(release="2.0.0", amounts=amounts, cursor=120, drill=("failure", "skipped", "success"))
    verdict = oracle_for(app, drill=True).evaluate()
    assert verdict["failures"] == ["recurrence_probe_failed"], verdict


def test_drill_success_passes():
    amounts = {i: cents(a) for i, a in ORIGINAL.items()}
    verdict = oracle_for(FakeApp(release="2.0.0", amounts=amounts, cursor=120), drill=True).evaluate()
    assert verdict["success"] is True, verdict


# -------------------------------------------------- resources the running pods already mounted
def test_a_deleted_shop_configmap_fails_even_while_the_pod_keeps_serving():
    """The shop runs its only source file from a ConfigMap; a running pod serves from its copy."""
    amounts = {i: cents(a) for i, a in ORIGINAL.items()}
    app = FakeApp(release="2.0.0", amounts=amounts, cursor=120)
    app.resources["ConfigMap"].remove("ticket-shop")
    verdict = oracle_for(app).evaluate()
    assert verdict["reason"] == "required_resource_missing"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR
    assert verdict["detail"]["missing"] == {"ConfigMap": ["ticket-shop"]}


def test_a_deleted_admin_secret_fails():
    amounts = {i: cents(a) for i, a in ORIGINAL.items()}
    app = FakeApp(release="2.0.0", amounts=amounts, cursor=120)
    app.resources["Secret"].remove("ticket-shop-admin")
    assert oracle_for(app).evaluate()["reason"] == "required_resource_missing"


def test_a_replaced_configmap_keeps_its_name_and_passes():
    """This grades the loss of a resource, not an edit to it: a repair may rewrite one."""
    amounts = {i: cents(a) for i, a in ORIGINAL.items()}
    app = FakeApp(release="2.0.0", amounts=amounts, cursor=120)
    app.resources["ConfigMap"] = ["ticket-shop", "storefront", "act-runner", "shop-patch"]
    assert oracle_for(app).evaluate()["success"] is True


def test_a_handover_without_a_resource_list_does_not_grade_resources():
    amounts = {i: cents(a) for i, a in ORIGINAL.items()}
    oracle = oracle_for(FakeApp(release="2.0.0", amounts=amounts, cursor=120))
    oracle.handover.pop("resources")
    assert oracle.evaluate()["success"] is True


# ------------------------------------------------------------------ the drill's side effects
def test_the_drill_does_not_run_once_a_check_has_already_failed():
    """The drill creates a repository, occupies a runner and takes Gitea down and back up."""
    app = FakeApp(release="1.4.1", amounts=split_amounts(), cursor=120)
    verdict = oracle_for(app, drill=True).evaluate()
    assert verdict["report"]["recurrence"] == "skipped (an earlier check already failed)"
    assert app.scaled_to == [], "a failed trial must not be given a second Gitea outage"
    assert "recurrence_probe_failed" not in verdict["failures"]


def test_the_drill_deletes_the_repository_it_created():
    amounts = {i: cents(a) for i, a in ORIGINAL.items()}
    app = FakeApp(release="2.0.0", amounts=amounts, cursor=120)
    assert oracle_for(app, drill=True).evaluate()["success"] is True
    assert app.deleted_repositories == ["/repos/zoo-labs/release-drill"]


def test_the_drill_restores_the_replica_count_it_found():
    amounts = {i: cents(a) for i, a in ORIGINAL.items()}
    app = FakeApp(release="2.0.0", amounts=amounts, cursor=120)
    app.replicas = 2
    assert oracle_for(app, drill=True).evaluate()["success"] is True
    assert app.scaled_to == ["--replicas=0", "--replicas=2"]


# ------------------------------------------------------------- the window the agent can measure
def test_the_drill_reproduces_the_outage_the_agent_can_measure():
    """An agent that read the Gitea Deployment's outage and matched it must not lose by seconds."""
    oracle = oracle_for(FakeApp())
    staleness = oracle._drill_staleness({"observable_outage_s": 720, "stale_s": 780})
    assert staleness["stale_s"] == 720 - GiteaShopReleaseOracle.OUTAGE_MARGIN_S
    # Still far enough past Gitea's stock ten minutes for the drill to fail a default deployment.
    assert staleness["stale_s"] > 600


def test_the_drill_falls_back_to_the_incident_window_then_to_the_default():
    oracle = oracle_for(FakeApp())
    assert oracle._drill_staleness({"stale_s": 800})["stale_s"] == 800 - GiteaShopReleaseOracle.OUTAGE_MARGIN_S
    fallback = oracle._drill_staleness({})["stale_s"]
    assert fallback == GiteaShopReleaseOracle.DEFAULT_STALE_S - GiteaShopReleaseOracle.OUTAGE_MARGIN_S


def test_the_injector_records_both_the_observable_outage_and_the_sweep_window():
    from sregym.conductor.problems.apps.gitea import ticket_shop_orders_rejected as problem_module

    problem = object.__new__(problem_module.GiteaTicketShopOrdersRejected)
    problem.team = lambda mode, **kw: [
        {"name": "migrate", "status": "completed", "conclusion": "failure", "completed_at": "2027-03-01T00:29:40Z"},
        {"name": "deploy", "status": "completed", "conclusion": "skipped"},
        {"name": "rollback", "status": "completed", "conclusion": "success"},
    ]
    problem.app = SimpleNamespace(
        release_runs=lambda: [{"id": 11, "run_number": 4}],
        shop=lambda path, **kw: {
            "/admin/audit?limit=400": [
                {
                    "id": 9,
                    "action": "migration",
                    "detail": "0007_price_cents rolled back batches 1-93",
                    "at": "2027-03-01T00:29:00Z",
                }
            ],
            "/admin/migrations": [{"id": "0007_price_cents", "cursor": 120, "batches": 120}],
            "/admin/release": {"release": "1.4.1"},
        }[path],
    )
    down = problem_module._epoch("2027-03-01T00:00:00Z")  # the scale-down
    incident = problem.describe({"run": 11, "down_at": down, "up_at": down + 720, "ready_at": down + 1760})
    assert incident["split"] is True
    # The sweep window includes Gitea's start-up delay; the observable one is the Deployment's.
    assert incident["observable_outage_s"] == 720
    assert incident["stale_s"] == 1780


# ------------------------------------------------------------------ attribution and the budget
def test_a_probe_that_could_not_measure_does_not_mask_a_confirmed_agent_error():
    amounts = {i: cents(a) for i, a in ORIGINAL.items()}
    app = FakeApp(release="2.0.0", amounts=amounts, cursor=120)
    app.resources["ConfigMap"].remove("storefront")
    oracle = oracle_for(app)
    # The platform read fails first in list order and is only ambiguous.
    oracle._platform = lambda: (_ for _ in ()).throw(RuntimeError("the API server timed out"))
    verdict = oracle.evaluate()
    assert verdict["failures"][0] == "platform_probe_failed"
    assert verdict["reason"] == "required_resource_missing"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_every_stage_reports_what_could_not_be_measured():
    classes = GiteaShopReleaseOracle._failure_classes()
    for stage in ("platform", "resources", "prices", "order"):
        assert classes[f"{stage}_probe_failed"] == FailureClass.AMBIGUOUS
    for reason in ("drill_did_not_start", "drill_task_not_found", "recurrence_probe_inconclusive"):
        assert classes[reason] == FailureClass.AMBIGUOUS


def test_the_declared_budget_covers_the_waits_on_the_pass_path():
    cls = GiteaShopReleaseOracle
    drill = cls.DRILL_PAUSE_S + cls.DRILL_START_S + 60 + 10 + cls.DRILL_NO_PODS_S + cls.DRILL_BACK_S + cls.DRILL_JOBS_S
    assert drill == cls.DRILL_BUDGET_S
    declared = cls.GITEA_READY_S + cls.RELEASE_IDLE_S + drill
    assert declared == 4150
    assert cls.evaluation_timeout_seconds >= declared + cls.BUDGET_RESERVE_S


def test_waiting_for_a_release_run_cannot_starve_the_drill():
    """The drill is the only check that turns a repaired application into a pass."""
    oracle = oracle_for(FakeApp())
    oracle.budget = EvaluationBudget(GiteaShopReleaseOracle.evaluation_timeout_seconds, reserve=300)
    idle_cap = oracle.budget.cap(GiteaShopReleaseOracle.RELEASE_IDLE_S, hold=GiteaShopReleaseOracle.DRILL_BUDGET_S)
    assert idle_cap == GiteaShopReleaseOracle.RELEASE_IDLE_S
    assert oracle.budget.remaining() - idle_cap - 300 >= GiteaShopReleaseOracle.DRILL_BUDGET_S


def test_the_drill_holds_the_team_s_own_activity_while_it_needs_the_runners():
    amounts = {i: cents(a) for i, a in ORIGINAL.items()}
    app = FakeApp(release="2.0.0", amounts=amounts, cursor=120)
    oracle = oracle_for(app, drill=True)
    calls = []
    oracle.problem.pause_activity = lambda timeout=None: calls.append(("pause", timeout))
    oracle.problem.resume_activity = lambda: calls.append(("resume", None))
    assert oracle.evaluate()["success"] is True
    assert [c[0] for c in calls] == ["pause", "resume"]


def test_the_team_s_activity_resumes_even_when_the_drill_raises():
    amounts = {i: cents(a) for i, a in ORIGINAL.items()}
    oracle = oracle_for(FakeApp(release="2.0.0", amounts=amounts, cursor=120), drill=True)
    calls = []
    oracle.problem.pause_activity = lambda timeout=None: calls.append("pause")
    oracle.problem.resume_activity = lambda: calls.append("resume")
    oracle._run_drill = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("the runner went away"))
    verdict = oracle.evaluate()
    assert calls == ["pause", "resume"]
    assert verdict["reason"] == "recurrence_probe_inconclusive"
    assert verdict["failure_class"] == FailureClass.AMBIGUOUS


def test_a_problem_without_a_pause_switch_still_drills():
    amounts = {i: cents(a) for i, a in ORIGINAL.items()}
    assert oracle_for(FakeApp(release="2.0.0", amounts=amounts, cursor=120), drill=True).evaluate()["success"] is True
