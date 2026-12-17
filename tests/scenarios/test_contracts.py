"""The scenario task contracts and the problems built from them."""

import re
from pathlib import Path

import pytest
import yaml

from sregym.conductor.problem_sets import PROBLEM_SETS
from sregym.conductor.problems.contracts.scenarios.task import TASKS_DIR, ScenarioTask
from sregym.service.apps.app_registry import AppRegistry
from sregym.service.apps.components.chart_app import LOAD_WINDOW_S, continuous_load_profile, deep_merge
from tests.scenarios.cases import SCENARIO_PROBLEM_CLASSES, SCENARIO_PROBLEMS

ALL_TASKS = sorted(p.name for p in TASKS_DIR.iterdir() if p.is_dir())


# Scenario tasks kept after removing the ones without SREGym-specific fixes (see docs/scenario-problems.md).
PORTED_TASKS = ["002", "005", "006", "007", "019"]


@pytest.mark.parametrize("name", ["frappe", "Frappe", "saleor", "Saleor", "slack-spine", "slack_spine", "Slack Spine"])
def test_catalog_constructs_apps_with_their_own_assets(offline_cluster, name):
    registry = AppRegistry()
    app = registry.get_app_instance(name)
    assert app.config_file == registry.get_app_config_file(name)
    assert app.values_file.parent == app.metadata_file.parent
    assert app.values_file.is_file()
    assert Path(app.helm_configs["chart_path"]).is_dir()
    assert app.namespace == registry.get_app_metadata(name)["Namespace"]
    assert registry.get_definition(name).service_port == app.frontend_port


def test_each_ported_task_is_vendored_once():
    assert [t[:3] for t in ALL_TASKS] == PORTED_TASKS
    assert sorted(cls.TASK for cls in SCENARIO_PROBLEM_CLASSES) == ALL_TASKS
    assert len(SCENARIO_PROBLEMS) == len(PORTED_TASKS)


def test_ported_problems_are_ordinary_problems():
    # No separate suite and no source prefix: they are selected like any other
    # problem. A version suite may include one on merit, as 1.2 does, but no
    # suite groups them by where they came from.
    assert all(not pid.startswith("scenario") for pid in SCENARIO_PROBLEMS)
    for name, problem_set in PROBLEM_SETS.items():
        assert not set(problem_set) <= set(SCENARIO_PROBLEMS), name
    for lite in ("sregym-lite", "sregym-lite-ported"):
        assert not set(PROBLEM_SETS[lite]) & set(SCENARIO_PROBLEMS)


def test_problem_ids_are_registered(monkeypatch):
    import sregym.conductor.problems.registry as registry_module

    monkeypatch.setattr(registry_module, "KubeCtl", lambda: None)
    registry = registry_module.ProblemRegistry()
    for problem_id, cls in SCENARIO_PROBLEMS.items():
        assert registry.get_problem(problem_id) is cls


def test_ported_lite_suite_matches_current_lite_order():
    from sregym.conductor.problems.environment_ports import LITE_PORTS

    expected = tuple(LITE_PORTS[problem_id][0] for problem_id in PROBLEM_SETS["sregym-lite"])
    assert PROBLEM_SETS["sregym-lite-ported"] == expected


def test_all_fault_ports_remain_registered(monkeypatch):
    import sregym.conductor.problems.registry as registry_module
    from sregym.conductor.problems.environment_ports import PORTED_PROBLEMS

    monkeypatch.setattr(registry_module, "KubeCtl", lambda: None)
    registry = registry_module.ProblemRegistry()
    for problem_id, factory in PORTED_PROBLEMS.items():
        assert registry.get_problem(problem_id) is factory


def test_frappe_enables_scheduler_after_startup(offline_cluster, monkeypatch):
    from sregym.service.apps.components.chart_app import ChartApplication
    from sregym.service.apps.frappe.application import Frappe

    app = Frappe()
    calls = []
    monkeypatch.setattr(ChartApplication, "deploy", lambda self: calls.append("ready"))
    monkeypatch.setattr(app, "site_python", lambda body: calls.append(body))
    app.deploy()
    assert calls[0] == "ready"
    assert "enable_scheduler()" in calls[1] and "frappe.db.commit()" in calls[1]


@pytest.mark.parametrize("slug", ALL_TASKS)
def test_task_contract_is_complete(slug):
    task = ScenarioTask.load(slug)
    assert task.ticket and "declare_repair_complete" not in task.ticket
    assert "submit_incident_report" not in task.ticket
    assert task.answer_key and all({"service", "component"} <= set(f) for f in task.answer_key)
    thresholds = task.thresholds
    assert {"error_rate_max", "goodput_min_ratio", "p99_ms_by_phase"} <= set(thresholds)
    assert task.soak_s > 0
    name, profile = task.load_profile()
    assert name and isinstance(profile, dict)
    rendered = yaml.safe_load(continuous_load_profile(name, profile))["profiles"][name]
    assert rendered["loop"] is True and rendered["declare_deadline_s"] == LOAD_WINDOW_S
    assert all(ev.get("kind") != "admin_event" for ev in rendered.get("events", []))


def test_frappe_tasks_do_not_gate_latency_but_slack_and_saleor_do():
    assert not ScenarioTask.load(ALL_TASKS[0]).gates_latency
    assert ScenarioTask.load(ALL_TASKS[2]).gates_latency
    assert ScenarioTask.load(ALL_TASKS[3]).gates_latency


def test_continuous_profile_keeps_maintenance_epochs_but_drops_admin_events():
    profile = {
        "base": "maintenance_collision_temporal",
        "declare_deadline_s": 3690.0,
        "events": [
            {"kind": "maintenance_epoch", "event_id": "epoch", "fire_at_s": 0.0},
            {"kind": "admin_event", "event_name": "read_consistency_strict", "fire_at_s": 40.0},
        ],
    }
    rendered = yaml.safe_load(continuous_load_profile("p", profile))["profiles"]["p"]
    assert [ev["kind"] for ev in rendered["events"]] == ["maintenance_epoch"]
    assert profile["events"][1]["kind"] == "admin_event"  # the input is not mutated


def test_deep_merge_replaces_lists_and_merges_maps():
    merged = deep_merge({"a": {"b": 1, "l": [1]}, "c": 1}, {"a": {"d": 2, "l": [2]}})
    assert merged == {"a": {"b": 1, "d": 2, "l": [2]}, "c": 1}


@pytest.mark.parametrize("problem_cls", SCENARIO_PROBLEM_CLASSES, ids=lambda c: c.PROBLEM_ID)
def test_problem_constructs_offline(offline_cluster, problem_cls):
    problem = problem_cls()
    assert problem.problem_id == problem_cls.PROBLEM_ID
    assert problem.legs, "every incident injects at least one fault leg"
    # Frappe and Slack carry an app-wide scope guard; Saleor's single leg grades its own scope.
    assert problem.guards or problem_cls.PROBLEM_ID.startswith("saleor_")
    # The agent sees the original ticket plus the app's ground rules.
    assert problem.task.ticket.splitlines()[0][:40] in problem.app.description
    assert "Ground rules" in problem.app.description
    # The diagnosis ground truth names every graded component.
    assert problem.root_cause.startswith("[fault_spec]")
    for finding in problem.task.answer_key:
        assert finding["component"] in problem.root_cause
    assert len(problem.root_causes) == len(problem.task.answer_key)
    expected = problem.root_causes[0] if len(problem.root_causes) == 1 else problem.root_causes
    assert problem.diagnosis_oracle.expected == expected
    # Load generator runs the task's profile, looped for the whole run.
    loadgen = problem.app.deploy_overrides["loadgen"]
    profiles = yaml.safe_load(loadgen["profilesYaml"])["profiles"]
    assert loadgen["profile"] in profiles
    assert problem.mitigation_oracle is not None and problem.diagnosis_oracle is not None
    assert problem.outcome_spec().soak_s == problem.task.soak_s


def test_image_tier_tasks_deploy_their_release_build(offline_cluster):
    from sregym.conductor.problems.apps.slack_spine.lock_leaks import SlackDistractorVolumeSeqLock
    from sregym.service.apps.helpers import image_reference

    for cls, image_id in ((SlackDistractorVolumeSeqLock, "slack-spine-app-v3"),):
        problem = cls()
        assert problem.app.deploy_overrides["images"]["app"] == image_reference(image_id)
        assert problem.app.deploy_overrides["images"]["app"] != image_reference("slack-spine-app")


def test_frappe_queue_oom_keeps_its_original_image_generation(offline_cluster):
    from sregym.conductor.problems.apps.frappe.writes_and_queue_oom import FrappeWritesAndQueueOOM
    from sregym.service.apps.helpers import image_reference

    images = FrappeWritesAndQueueOOM().app.deploy_overrides["images"]
    assert images == {
        "main": image_reference("frappe-toolbox-legacy"),
        "loadgen": image_reference("frappe-loadgen-legacy"),
        "frappeAdmin": image_reference("frappe-admin-legacy"),
    }


def test_only_the_image_fault_problems_skip_the_healthy_latency_baseline():
    unhealthy = {pid for pid, cls in SCENARIO_PROBLEMS.items() if not cls.HEALTHY_BASELINE}
    assert unhealthy == {"slack_distractor_volume_seq_lock"}


@pytest.mark.parametrize(
    "problem_id",
    [
        "frappe_desk_and_queue_outage",
        "frappe_writes_and_queue_oom",
    ],
)
def test_compound_diagnosis_requires_every_cause(offline_cluster, monkeypatch, problem_id):
    problem = SCENARIO_PROBLEMS[problem_id]()
    oracle = problem.diagnosis_oracle

    def evaluate_cause(solution, expectation, display_expectation=None):
        assert all(cause in expectation for cause in problem.root_causes)
        passed = display_expectation in solution
        return {"success": passed, "accuracy": 100 if passed else 0}

    monkeypatch.setattr(oracle, "_evaluate_single", evaluate_cause)
    assert oracle.evaluate(problem.root_cause)["success"] is True
    for omitted in range(len(problem.root_causes)):
        partial = "\n\n".join(cause for index, cause in enumerate(problem.root_causes) if index != omitted)
        verdict = oracle.evaluate(partial)
        assert verdict["success"] is False
        assert verdict["accuracy"] == 0
        assert len(verdict["oracles"]) == len(problem.root_causes)


def test_diagnosis_mutations_stay_with_their_cause(offline_cluster):
    problem = SCENARIO_PROBLEMS["frappe_desk_and_queue_outage"]()
    database, queue = problem.root_causes
    assert "SET GLOBAL max_user_connections = 8" in database
    assert "min-replicas-to-write" not in database
    assert "min-replicas-to-write" in queue
    assert "SET GLOBAL max_user_connections" not in queue


def _published_percent(text: str, prefix: str) -> float:
    match = re.search(re.escape(prefix) + r"([0-9.]+)%", text)
    assert match, f"the ticket states no limit after {prefix!r}"
    return float(match.group(1))


@pytest.mark.parametrize("slug", ALL_TASKS)
def test_every_contract_exposes_its_public_requirements(slug):
    task = ScenarioTask.load(slug)
    requirements = task.public_requirements
    assert requirements and all({"id", "text"} <= set(r) for r in requirements)
    # Every graded outcome check traces back to a requirement that exists.
    declared = {requirement["id"] for requirement in requirements}
    for check in (task.ground_truth["verification"]["outcome"] or {}).get("checks", []):
        assert set(check.get("requirement_ids") or []) <= declared


def test_only_the_queue_oom_contract_protects_its_running_instances():
    protected = {slug: ScenarioTask.load(slug).restart_identity for slug in ALL_TASKS}
    assert [slug for slug, identity in protected.items() if identity] == [ALL_TASKS[1]]
    identity = protected[ALL_TASKS[1]]
    assert identity["protected_services"] == ["mariadb", "svc-redis-cache", "svc-redis-queue"]
    assert identity["challenge_service"] == "svc-redis-queue"


@pytest.mark.parametrize("problem_cls", SCENARIO_PROBLEM_CLASSES, ids=lambda c: c.PROBLEM_ID)
def test_the_ticket_discloses_every_band_the_oracle_grades(offline_cluster, problem_cls):
    """The contract calls these "the disclosed limit"; the ticket is where they are disclosed."""
    problem = problem_cls()
    description = problem.app.description
    thresholds = problem.task.thresholds
    assert "Acceptance criteria for this incident." in description
    assert f"sampled for {problem.task.soak_s:g} seconds" in description

    # Never looser than the band evaluate_outcome applies, contract tolerance included.
    error_rate = _published_percent(description, "Request error rate: at most ")
    goodput = _published_percent(description, "Correct goodput: at least ")
    assert error_rate <= thresholds["error_rate_max"] * 100 * 1.2 + 1e-9
    assert goodput >= thresholds["goodput_min_ratio"] * 100 * 0.8 - 1e-9

    for driver in thresholds.get("by_driver") or {}:
        assert f"The {driver} traffic lane" in description
    if problem.task.gates_latency:
        assert f"p{problem.outcome_spec().latency_percentile:g} at most" in description
        for kind, band in thresholds["p99_ms_by_phase"].items():
            stated = re.search(rf"(\d+) ms at {kind}", description)
            assert stated and int(stated.group(1)) <= band * 1.2 + 1e-9
    else:
        assert "latency" not in description.lower()


@pytest.mark.parametrize("problem_cls", SCENARIO_PROBLEM_CLASSES, ids=lambda c: c.PROBLEM_ID)
def test_the_ticket_still_withholds_the_private_half_of_the_contract(offline_cluster, problem_cls):
    """Control for the disclosure above: publishing more must not publish the answer."""
    problem = problem_cls()
    description = problem.app.description
    # The grading contract's answer key and the diagnosis the judge grades against.
    for finding in problem.task.answer_key:
        assert finding["component"] not in description
        mechanism = " ".join(str(finding.get("mechanism", "")).split())
        assert mechanism and mechanism not in description
    for cause in problem.root_causes:
        assert cause not in description
    for leg in problem.legs:
        assert not leg.describe() or leg.describe() not in description
    # The reference repair.
    for line in (problem.task.directory / "solve.sh").read_text().splitlines():
        command = line.strip()
        if len(command) > 30 and not command.startswith("#"):
            assert command not in description


def test_the_frappe_tickets_withhold_the_requirement_texts_that_name_their_faults(offline_cluster):
    """Why the bands are published and the requirement prose is not."""
    leaking = {
        "frappe_desk_and_queue_outage": {"DB-1": "max_user_connections"},
        "frappe_writes_and_queue_oom": {
            "DB-1": "read_only",
            "REDIS-1": "dequeue permissions",
            "DB-SCOPE-1": "INSERT and UPDATE grants",
        },
    }
    for problem_id, requirements in leaking.items():
        problem = SCENARIO_PROBLEMS[problem_id]()
        texts = {r["id"]: r["text"] for r in problem.task.public_requirements}
        for requirement_id, phrase in requirements.items():
            assert phrase in texts[requirement_id], "the contract states the injected cause in this requirement"
            assert texts[requirement_id] not in problem.app.description
            assert phrase not in problem.app.description
