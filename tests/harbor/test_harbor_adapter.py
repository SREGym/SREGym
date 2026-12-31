"""Tests for the Harbor task generator. No cluster or Docker daemon required."""

import importlib.util
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from sregym.harbor import adapter, protocol
from sregym.harbor.adapter import ProblemInfo, SREGymAdapter

ROOT = Path(__file__).resolve().parents[2]


def _info(**overrides) -> ProblemInfo:
    values = {
        "problem_id": "wrong_service_selector_hotel_reservation",
        "app_name": "Hotel Reservation",
        "app_description": "A hotel reservation application.",
        "namespaces": ["hotel-reservation"],
    }
    return ProblemInfo(**(values | overrides))


@pytest.fixture
def task_dir(tmp_path):
    return SREGymAdapter(tmp_path, backend_image="example.test/sregym:1").generate_task(_info())


def test_release_suite_uses_versioned_package_name(tmp_path, monkeypatch):
    from sregym.conductor.problem_sets import SREGYM_2_0_HARBOR_PROBLEMS

    def inspect(ids):
        assert ids == list(SREGYM_2_0_HARBOR_PROBLEMS)
        return adapter.Inspection(eligible=[_info(problem_id=ids[0])])

    monkeypatch.setattr(adapter, "inspect_problems", inspect)
    assert adapter.main(["--suite", "2.0-harbor", "--output-dir", str(tmp_path)]) == 0
    readme = (tmp_path / "README.md").read_text()
    assert readme.startswith("# SREGym 2.0")
    assert "harbor run -d sregym/sregym-2.0 " in readme


@pytest.mark.parametrize("suite", ["2.0", "2.0-harbor"])
def test_release_has_one_identical_on_call_instruction(tmp_path, monkeypatch, suite):
    from sregym.conductor.problem_sets import PROBLEM_SETS

    def inspect(ids):
        assert ids == list(PROBLEM_SETS[suite])
        return adapter.Inspection(
            eligible=[
                _info(problem_id=pid, namespaces=["app", "support"], app_description=f"Details for {pid}")
                for pid in ids
            ]
        )

    monkeypatch.setattr(adapter, "inspect_problems", inspect)
    adapter.main(["--suite", suite, "--output-dir", str(tmp_path)])
    prompts = list(tmp_path.glob("*/instruction.md"))
    assert len(prompts) == len(PROBLEM_SETS[suite])
    assert {p.read_text() for p in prompts} == {
        "You are the on-call SRE. An incident is in progress. Find and fix the root cause, then verify recovery.\n"
    }


def test_earlier_suite_keeps_context_for_a_shared_problem(tmp_path, monkeypatch):
    shared = _info(problem_id="priority_preemption_cascade_hotel_reservation")
    monkeypatch.setattr(adapter, "inspect_problems", lambda ids: adapter.Inspection(eligible=[shared]))
    adapter.main(["--suite", "1.1", "--output-dir", str(tmp_path)])
    prompt = (tmp_path / adapter.task_name(shared.problem_id) / "instruction.md").read_text()
    assert shared.app_description in prompt
    assert shared.namespaces[0] in prompt


def test_task_names_are_harbor_safe():
    assert adapter.task_name("k8s_target_port-misconfig") == "k8s-target-port-misconfig"
    assert adapter.task_name("Network_Policy_Block") == "network-policy-block"


def test_generated_task_is_complete_and_parses(task_dir):
    files = {path.relative_to(task_dir).as_posix() for path in task_dir.rglob("*") if path.is_file()}
    assert files == {
        "README.md",
        "instruction.md",
        "task.toml",
        "environment/Dockerfile",
        "environment/docker-compose.yaml",
        "solution/solve.sh",
        "tests/test.sh",
        "tests/score.py",
    }
    for executable in ("solution/solve.sh", "tests/test.sh"):
        assert (task_dir / executable).stat().st_mode & 0o111

    config = tomllib.loads((task_dir / "task.toml").read_text())
    assert config["task"]["name"] == "sregym/wrong-service-selector-hotel-reservation"
    assert config["metadata"]["sregym_problem_id"] == "wrong_service_selector_hotel_reservation"
    assert config["environment"]["healthcheck"]["command"].startswith("sregym-ready ")
    assert config["artifacts"] == [{"source": protocol.LOG_DIR}]
    # One container: the verifier grades in it as root, the agent runs unprivileged.
    assert config["verifier"]["environment_mode"] == "shared"
    assert "user" not in config["verifier"]
    assert config["agent"]["user"] == "agent"

    test_sh = (task_dir / "tests/test.sh").read_text()
    assert "pkill -KILL -u agent" in test_sh
    assert f"127.0.0.1:{protocol.GRADE_PORT}/grade" in test_sh
    assert protocol.GRADE_TOKEN_PATH in test_sh


def test_task_image_keeps_the_problem_root_only(task_dir):
    dockerfile = (task_dir / "environment/Dockerfile").read_text()
    assert dockerfile.splitlines()[3] == "FROM example.test/sregym:1"
    assert "echo 'wrong_service_selector_hotel_reservation' > /etc/sregym/problem" in dockerfile
    assert "install -d -m 700 /etc/sregym" in dockerfile
    assert "chmod 600 /etc/sregym/problem" in dockerfile
    # Nothing in the files that configure the container asks for privileges.
    for name in ("task.toml", "environment/Dockerfile"):
        assert "privileged" not in (task_dir / name).read_text().replace("unprivileged", ""), name


@pytest.mark.stub_cluster_commands
def test_setup_failures_use_the_backend_state_files(tmp_path):
    # start.sh fails before the backend exists, so it writes the backend's
    # state files itself; sregym-ready must read them the same way.
    script = (ROOT / "docker/harbor/start.sh").read_text()
    function = re.search(r"^fail\(\) \{\n.*?^\}\n", script, re.S | re.M).group(0)
    shared = tmp_path / "shared"
    shared.mkdir()
    subprocess.run(
        ["bash", "-c", f"shared={shared}; out=/out; " + function + 'stage="cluster"; fail'],
        check=True,
        capture_output=True,
    )
    assert (shared / protocol.STATE_NAME).read_text().strip() == protocol.STATE_FAILED
    status = json.loads((shared / protocol.STATUS_NAME).read_text())
    assert status["state"] == protocol.STATE_FAILED
    assert "cluster" in status["error"]
    ready = (ROOT / "docker/harbor/sregym-ready").read_text()
    assert f"$shared/{protocol.STATE_NAME}" in ready and f"$shared/{protocol.STATUS_NAME}" in ready


def test_reference_solution_is_traversable_with_private_umask(tmp_path):
    previous = os.umask(0o077)
    try:
        task = SREGymAdapter(tmp_path).generate_task(_info())
    finally:
        os.umask(previous)
    assert (task / "solution").stat().st_mode & 0o001
    assert (task / "solution/solve.sh").stat().st_mode & 0o005 == 0o005


def test_reference_solution_needs_no_secret(task_dir, tmp_path):
    # The backend accepts /oracle/recover only once Harbor's oracle agent has
    # copied solve.sh into the container as root, so the task carries no secret.
    config = tomllib.loads((task_dir / "task.toml").read_text())
    assert "solution" not in config
    solve = (task_dir / "solution/solve.sh").read_text()
    assert "/oracle/recover" in solve and "Authorization" not in solve
    assert "oracle-token" not in (task_dir / "environment/Dockerfile").read_text()
    assert not list(tmp_path.glob(".sregym-oracle-*"))


def test_agent_visible_files_do_not_reveal_the_problem(task_dir):
    # instruction.md is what the agent sees; the task directory stays on the
    # Harbor host, and the image keeps the problem in a root-only file.
    for name in ("instruction.md",):
        text = (task_dir / name).read_text().lower()
        assert "wrong_service_selector" not in text
        assert "selector" not in text


def test_instruction_lists_every_namespace(tmp_path):
    info = _info(namespaces=["ns-a", "ns-b"])
    instruction = (SREGymAdapter(tmp_path).generate_task(info) / "instruction.md").read_text()
    assert "Namespaces: ns-a, ns-b" in instruction


def test_existing_tasks_require_overwrite(tmp_path):
    generator = SREGymAdapter(tmp_path)
    generator.generate_task(_info())
    with pytest.raises(FileExistsError):
        generator.generate_task(_info())
    SREGymAdapter(tmp_path, overwrite=True).generate_task(_info())


def test_dataset_readme_summarizes_the_dataset_for_harbor_hub(tmp_path):
    generator = SREGymAdapter(tmp_path, dataset_name="sregym/sregym-lite")
    generator.generate_task(_info())
    generator.generate_task(_info(problem_id="network_policy_block"))
    readme = generator.write_dataset_readme().read_text()
    assert readme.startswith("# SREGym-Lite\n")
    assert "harbor run -d sregym/sregym-lite " in readme
    assert "2 SREGym problems across 1 application" in readme
    assert "| `sregym/network-policy-block`" not in readme
    assert "@article{sregym:26" in readme


def test_tasks_ship_the_docker_settings(task_dir):
    # Harbor's docker environment merges this file, so `harbor run -e docker` needs no flags.
    shipped = task_dir / "environment" / "docker-compose.yaml"
    assert shipped.read_bytes() == adapter.DOCKER_SETTINGS.read_bytes()


def test_tasks_build_their_image_unless_a_task_image_repo_is_given(task_dir):
    environment = tomllib.loads((task_dir / "task.toml").read_text())["environment"]
    assert "docker_image" not in environment


def test_default_backend_is_pinned_and_uses_the_release_tag_for_prebuilt_tasks(tmp_path):
    repo = "example.test/tasks"
    assert adapter.main(["--self-test", "--output-dir", str(tmp_path), "--task-image-repo", repo]) == 0
    task = tmp_path / "harbor-selftest"
    dockerfile = (task / "environment" / "Dockerfile").read_text()
    match = re.search(r"^FROM ghcr\.io/sregym/sregym-harbor:([a-f0-9]+)@sha256:[a-f0-9]{64}$", dockerfile, re.M)
    assert match, dockerfile
    environment = tomllib.loads((task / "task.toml").read_text())["environment"]
    assert environment["docker_image"] == f"{repo}:harbor-selftest-{match[1]}"


@pytest.mark.parametrize(("tag", "suffix"), [(":release-1", "release-1"), ("", "a" * 64)])
def test_digest_override_keeps_the_full_pin_and_uses_the_tag_when_available(tmp_path, tag, suffix):
    image = f"localhost:5000/team/runtime{tag}@sha256:" + "a" * 64
    generator = SREGymAdapter(tmp_path, backend_image=image, task_image_repo="example.test/tasks")
    task = generator.generate_task(_info())
    assert f"FROM {image}" in (task / "environment" / "Dockerfile").read_text().splitlines()
    assert generator.task_image(_info()) == f"example.test/tasks:wrong-service-selector-hotel-reservation-{suffix}"


def test_task_image_repo_names_a_prebuilt_image_per_task(tmp_path):
    generator = SREGymAdapter(
        tmp_path, backend_image="ghcr.io/sregym/sregym-harbor:fabe04c6eb5f", task_image_repo="example.test/tasks"
    )
    task = generator.generate_task(_info())
    environment = tomllib.loads((task / "task.toml").read_text())["environment"]
    assert environment["docker_image"] == "example.test/tasks:wrong-service-selector-hotel-reservation-fabe04c6eb5f"
    # The Dockerfile stays, so `harbor run --force-build` can still build locally.
    assert (task / "environment" / "Dockerfile").exists()


def test_task_image_repo_needs_a_tagged_backend_image(tmp_path):
    generator = SREGymAdapter(tmp_path, backend_image="localhost:5000/sregym", task_image_repo="example.test/tasks")
    with pytest.raises(ValueError, match="must name a tag"):
        generator.generate_task(_info())


def test_build_images_builds_each_task_from_its_environment_dir(tmp_path):
    from sregym.harbor import build_images

    SREGymAdapter(tmp_path, backend_image="example.test/sregym:1", task_image_repo="example.test/tasks").generate_task(
        _info()
    )
    SREGymAdapter(tmp_path, backend_image="example.test/sregym:1").generate_task(
        _info(problem_id="network_policy_block")
    )
    environment_dir = tmp_path / "wrong-service-selector-hotel-reservation" / "environment"
    image = "example.test/tasks:wrong-service-selector-hotel-reservation-1"
    assert build_images.commands(tmp_path, push=True) == [
        ["docker", "build", "--tag", image, str(environment_dir)],
        ["docker", "push", image],
    ]
    assert build_images.commands(tmp_path, push=False) == [["docker", "build", "--tag", image, str(environment_dir)]]


def test_docker_settings_add_only_the_documented_capabilities():
    import yaml

    main = yaml.safe_load(adapter.DOCKER_SETTINGS.read_text())["services"]["main"]
    assert sorted(main["cap_add"]) == ["NET_ADMIN", "SYS_ADMIN"]
    assert not main.get("privileged") and not main.get("devices")


def test_unrendered_placeholders_are_rejected():
    with pytest.raises(ValueError, match="placeholder"):
        adapter._render("value: {{missing}}", {})
    # BibTeX's double braces are not placeholders.
    assert adapter._render("title = {{SREGym: A Benchmark}}", {}) == "title = {{SREGym: A Benchmark}}"


def _load_score(task_dir, grade_path, reward_path):
    spec = importlib.util.spec_from_file_location("score", task_dir / "tests/score.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.GRADE = grade_path
    module.REWARD = reward_path
    return module


def _score(task_dir, tmp_path, mitigation, **grade_fields):
    """Run the generated scorer over one grade file. Returns (exit code, reward)."""
    grade, reward_file = tmp_path / "grade.json", tmp_path / "reward.json"
    body = {"success": mitigation.get("success") is True, "mitigation": mitigation, **grade_fields}
    grade.write_text(json.dumps(body))
    code = _load_score(task_dir, grade, reward_file).main()
    reward = json.loads(reward_file.read_text()) if reward_file.exists() else None
    return code, reward


def test_score_rewards_a_mitigated_trial(task_dir, tmp_path):
    assert _score(task_dir, tmp_path, {"success": True}) == (0, {"reward": 1.0})


def test_score_charges_a_failure_the_oracle_attributes_to_the_agent(task_dir, tmp_path):
    mitigation = {"success": False, "failure_class": "agent_error", "reason": "fault_still_present"}
    assert _score(task_dir, tmp_path, mitigation) == (0, {"reward": 0.0})


@pytest.mark.parametrize(
    ("available", "ready", "selector", "expected"),
    [
        (1, True, "web", (0, {"reward": 1.0})),
        (1, False, "web-missing", (0, {"reward": 0.0})),
        (1, False, "web", (1, None)),
        (0, False, "web-missing", (1, None)),
    ],
)
def test_selftest_grades_reach_the_generated_verifier(tmp_path, monkeypatch, available, ready, selector, expected):
    from sregym.harbor import selftest

    def kubectl(*args):
        resources = {
            "deployment": {"status": {"availableReplicas": available}},
            "endpointslices": {"items": [{"endpoints": [{"conditions": {"ready": ready}}]}]},
            "service": {"spec": {"selector": {"app": selector}}},
        }
        return json.dumps(resources[args[args.index("get") + 1]])

    monkeypatch.setattr(selftest, "_kubectl", kubectl)
    monkeypatch.setattr(selftest, "KubernetesAPIProxy", lambda **kwargs: None)
    monkeypatch.setattr(selftest, "GRADE_TIMEOUT_S", 0)
    session = selftest.SelfTestSession(advertise_host="localhost", proxy_port=16443)
    task = SREGymAdapter(tmp_path, backend_image="example.test/sregym:1").generate_task(adapter.SELFTEST)
    assert _score(task, tmp_path, session.grade()) == expected


def test_score_reports_backend_failures_as_errors(task_dir, tmp_path):
    grade, reward_file = tmp_path / "grade.json", tmp_path / "reward.json"
    score = _load_score(task_dir, grade, reward_file)
    assert score.main() == 1
    grade.write_text(json.dumps({"success": False, "error": "backend is failed"}))
    assert score.main() == 1
    assert not reward_file.exists()


@pytest.mark.parametrize(
    ("failure_class", "reason"),
    [
        ("environment_error", "prometheus_unreachable"),
        ("harness_error", "oracle_raised"),
        # The oracle looked and could not tell whose doing it was. Charging the
        # model for that is the contradiction this scorer exists to avoid: the
        # backend's readiness gate reads the same codes as proving nothing.
        ("ambiguous", "pods_not_ready"),
        ("ambiguous", "oracle_command_failed"),
        # A verdict with no class at all, e.g. the backend's own
        # ``{"success": False, "error": ...}`` when grading raised.
        (None, None),
    ],
)
def test_score_leaves_an_unattributable_verdict_unscored(task_dir, tmp_path, failure_class, reason):
    mitigation = {"success": False, "failure_class": failure_class, "reason": reason}
    assert _score(task_dir, tmp_path, mitigation) == (1, None)


def test_an_unclassified_reason_code_is_unscored_rather_than_charged(task_dir, tmp_path):
    """``classify()`` defaults an unmapped reason to ambiguous so that adding a
    reason code cannot fail a run. The scorer must not turn that default into a
    reward of 0: a code nobody has triaged says nothing about the model."""
    from sregym.conductor.oracles.base import Oracle

    verdict = Oracle.fail("a_reason_nobody_has_classified_yet")
    assert verdict["failure_class"] == "ambiguous"
    assert _score(task_dir, tmp_path, verdict) == (1, None)


def test_the_scorer_still_separates_the_two_scored_outcomes(task_dir, tmp_path):
    """Control: the rule unscores verdicts it cannot attribute, not everything,
    and it does not turn a failure into a pass."""
    from sregym.conductor.oracles.base import Oracle

    charged = Oracle.fail("fault_still_present")
    assert charged["failure_class"] == "agent_error"
    assert _score(task_dir, tmp_path, {"success": True}) == (0, {"reward": 1.0})
    assert _score(task_dir, tmp_path, charged) == (0, {"reward": 0.0})


def test_the_generated_scorer_cannot_drift_from_the_shared_table(task_dir, tmp_path):
    """The scorer's allow-list is rendered from SCORED_CLASSES, not restated."""
    from sregym.conductor.oracles.failure import ALL_CLASSES, NOT_THE_FAULT, SCORED_CLASSES

    score = _load_score(task_dir, tmp_path / "grade.json", tmp_path / "reward.json")
    assert score.SCORED_FAILURE_CLASSES == SCORED_CLASSES
    # The readiness gate's exclusions are a different, narrower question: an
    # ambiguous failure shows something is wrong without showing who did it.
    assert NOT_THE_FAULT < ALL_CLASSES - SCORED_CLASSES


@pytest.mark.parametrize(
    ("mitigation", "marker"),
    [
        ({"success": True}, "SREGYM_SCORED"),
        ({"success": False, "failure_class": "agent_error"}, "SREGYM_SCORED"),
        ({"success": False, "failure_class": "ambiguous"}, "SREGYM_UNSCORED unattributable_verdict"),
        ({"success": False, "failure_class": "environment_error"}, "SREGYM_UNSCORED unattributable_verdict"),
    ],
)
def test_every_outcome_says_whether_it_was_scored(task_dir, tmp_path, capsys, mitigation, marker):
    """An unscored trial leaves the denominator, so it must not read like a
    measured verdict in the verifier's log."""
    _score(task_dir, tmp_path, mitigation)
    captured = capsys.readouterr()
    assert marker in captured.out + captured.err


def test_a_grading_overrun_is_reported_as_a_grading_overrun(task_dir, tmp_path, capsys):
    """A grade request that outlived the grading budget is SREGym running out of
    time to judge, not a grade file that nobody wrote."""
    score = _load_score(task_dir, tmp_path / "missing.json", tmp_path / "reward.json")

    assert score.main(["28"]) == 1
    timed_out = capsys.readouterr().err
    assert score.main(["0"]) == 1
    no_grade = capsys.readouterr().err

    assert "SREGYM_UNSCORED grading_timeout" in timed_out
    assert "grading budget" in timed_out
    assert "SREGYM_UNSCORED no_grade" in no_grade
    assert not (tmp_path / "reward.json").exists()


def test_a_failed_grade_request_is_distinct_from_both(task_dir, tmp_path, capsys):
    score = _load_score(task_dir, tmp_path / "missing.json", tmp_path / "reward.json")
    assert score.main(["7"]) == 1
    assert "SREGYM_UNSCORED grade_request_failed" in capsys.readouterr().err


def test_the_verifier_hands_the_scorer_the_grade_request_status(task_dir, tmp_path):
    """End to end through the generated test.sh: curl's status reaches score.py.

    The script used to discard it (``curl ... || echo``), which is what made a
    grading overrun indistinguishable from a missing grade file.
    """
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    (stub_bin / "pkill").write_text("#!/bin/sh\nexit 0\n")
    (stub_bin / "curl").write_text("#!/bin/sh\nexit 28\n")
    # /tests/score.py does not exist here; run the generated one, with its paths
    # pointed at this test's directory, on whatever arguments test.sh passes.
    harness = tmp_path / "harness.py"
    harness.write_text(
        "import importlib.util, pathlib, sys\n"
        f"spec = importlib.util.spec_from_file_location('score', {str(task_dir / 'tests/score.py')!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        f"module.GRADE = pathlib.Path({str(tmp_path / 'missing.json')!r})\n"
        f"module.REWARD = pathlib.Path({str(tmp_path / 'reward.json')!r})\n"
        "sys.exit(module.main(sys.argv[1:]))\n"
    )
    (stub_bin / "python3").write_text(f'#!/bin/sh\nshift\nexec {sys.executable} {harness} "$@"\n')
    for stub in stub_bin.iterdir():
        stub.chmod(0o755)

    result = subprocess.run(
        ["bash", str(task_dir / "tests/test.sh")],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{stub_bin}:{os.environ['PATH']}"},
    )

    assert "SREGYM_UNSCORED grading_timeout" in result.stderr
    assert not (tmp_path / "reward.json").exists()


def test_inspection_skips_problems_that_cannot_run_on_kind():
    inspection = adapter.inspect_problems(["network_policy_block", "node_clock_drift_hotel_reservation"])
    assert [info.problem_id for info in inspection.eligible] == ["network_policy_block"]
    assert inspection.eligible[0].namespaces == ["hotel-reservation"]
    assert "non-emulated" in inspection.skipped["node_clock_drift_hotel_reservation"]


def test_inspection_names_every_namespace_an_application_spans():
    """Larder's incident is an Alertmanager defect in observe and partner outages in partners.

    The ticket used to say "Namespace: larder" alone, because the application can only set
    ``namespaces`` at the end of ``deploy()`` and Harbor inspects it without a cluster.
    """
    inspection = adapter.inspect_problems(["larder_partner_outages_unpaged"])
    assert inspection.eligible[0].namespaces == ["larder", "partners", "observe"]


def test_inspection_skips_ports_of_problems_the_unprivileged_cluster_cannot_run():
    ports = ["calico_route_reflector_label_drift_slack_spine", "node_conntrack_exhaustion_frappe"]
    inspection = adapter.inspect_problems(["network_policy_block", *ports])
    assert [info.problem_id for info in inspection.eligible] == ["network_policy_block"]
    assert sorted(inspection.skipped) == ports
    assert inspection.skipped["node_conntrack_exhaustion_frappe"].startswith(
        "port of node_conntrack_exhaustion_hotel_reservation, which writes a host-global sysctl"
    )


def test_inspection_skips_flaky_alert_graded_feature_flag_faults():
    inspection = adapter.inspect_problems(["network_policy_block", *adapter.FLAKY_ALERT_GRADED])
    assert [info.problem_id for info in inspection.eligible] == ["network_policy_block"]
    assert inspection.skipped == adapter.FLAKY_ALERT_GRADED


def test_inspection_skips_problems_too_large_for_one_task_container():
    inspection = adapter.inspect_problems(["network_policy_block", *adapter.TOO_LARGE])
    assert [info.problem_id for info in inspection.eligible] == ["network_policy_block"]
    assert inspection.skipped == adapter.TOO_LARGE


def test_inspection_skips_problems_the_unprivileged_cluster_cannot_run():
    # inspect_problems() rejects unknown IDs, so a renamed problem fails here.
    inspection = adapter.inspect_problems(["network_policy_block", *adapter.K3S_UNSUPPORTED])
    assert [info.problem_id for info in inspection.eligible] == ["network_policy_block"]
    assert inspection.skipped == adapter.K3S_UNSUPPORTED


def test_alert_graded_problems_run_steady_before_the_fault(tmp_path):
    inspection = adapter.inspect_problems(["network_policy_block", "valkey_memory_disruption"])
    steady = {info.problem_id: info.steady_state_s for info in inspection.eligible}
    assert steady == {"network_policy_block": 0, "valkey_memory_disruption": adapter.ALERT_STEADY_STATE_S}
    task = SREGymAdapter(tmp_path, backend_image="example.test/sregym:1").generate_task(
        _info(steady_state_s=adapter.ALERT_STEADY_STATE_S)
    )
    dockerfile = (task / "environment/Dockerfile").read_text()
    assert f"echo '{adapter.ALERT_STEADY_STATE_S}' > /etc/sregym/steady-state-seconds" in dockerfile
    assert "/etc/sregym/steady-state-seconds" in dockerfile.split("chmod 600", 1)[1]


def test_inspection_rejects_unknown_problems():
    with pytest.raises(ValueError, match="not_a_problem"):
        adapter.inspect_problems(["not_a_problem"])


def test_a_compound_oracle_keeps_its_children_steady_state_and_budget():
    # gc_capacity_degradation grades on alerts through a CompoundedOracle, which
    # is neither alert-graded nor budgeted itself.
    inspection = adapter.inspect_problems(["gc_capacity_degradation", "valkey_memory_disruption"])
    by_id = {info.problem_id: info for info in inspection.eligible}
    plain, compound = by_id["valkey_memory_disruption"], by_id["gc_capacity_degradation"]
    assert compound.steady_state_s == plain.steady_state_s == adapter.ALERT_STEADY_STATE_S
    assert compound.grade_timeout_s == plain.grade_timeout_s


def test_a_problem_may_declare_a_longer_agent_budget(tmp_path):
    """A task whose repair is irreducibly long must not be graded on typing speed."""
    generator = SREGymAdapter(tmp_path, backend_image="example.test/sregym:1")
    default = tomllib.loads((generator.generate_task(_info()) / "task.toml").read_text())
    assert default["agent"]["timeout_sec"] == float(adapter.DEFAULT_AGENT_TIMEOUT_S)
    longer = generator.generate_task(_info(problem_id="slow_one", min_agent_timeout_s=2700))
    assert tomllib.loads((longer / "task.toml").read_text())["agent"]["timeout_sec"] == 2700.0


def test_a_fleet_wide_budget_above_the_problem_s_minimum_still_wins(tmp_path):
    generator = SREGymAdapter(tmp_path, backend_image="example.test/sregym:1", agent_timeout=3600)
    task = generator.generate_task(_info(min_agent_timeout_s=2700))
    assert tomllib.loads((task / "task.toml").read_text())["agent"]["timeout_sec"] == 3600.0


def test_2_0_harbor_tasks_give_every_agent_30_minutes(tmp_path):
    from sregym.conductor.problem_sets import SREGYM_2_0_HARBOR_PROBLEMS

    inspection = adapter.inspect_problems(list(SREGYM_2_0_HARBOR_PROBLEMS))
    assert not inspection.skipped
    assert {info.problem_id for info in inspection.eligible} == set(SREGYM_2_0_HARBOR_PROBLEMS)
    generator = SREGymAdapter(tmp_path, backend_image="example.test/sregym:1")
    for info in inspection.eligible:
        task = generator.generate_task(info)
        config = tomllib.loads((task / "task.toml").read_text())
        assert config["agent"]["timeout_sec"] == 1800, info.problem_id
        assert config["verifier"]["timeout_sec"] == info.grade_timeout_s + 60, info.problem_id


def test_agent_sees_the_durability_and_capacity_obligations(tmp_path):
    # Describe the service guarantees in the per-problem text. A healthy snapshot
    # alone cannot establish that the system will handle the next event.
    obligations = {
        "priority_preemption_cascade_saleor": "without reducing those requests",
        "priority_preemption_cascade_hotel_reservation": "without reducing those requests",
        "gitea_clinic_records_exposed": "current and future changes in organization visibility",
        "gitea_savanna_plans_searchable": "including future changes during busy periods",
        "gitea_ticket_shop_orders_rejected": "in-flight release work able to finish",
        "mapwell_customer_keys_suspended": "reconcile any reconstructed usage",
    }
    inspection = adapter.inspect_problems(list(obligations))
    assert {info.problem_id for info in inspection.eligible} == set(obligations)
    generator = SREGymAdapter(tmp_path, backend_image="example.test/sregym:1")
    for info in inspection.eligible:
        task = generator.generate_task(info)
        assert obligations[info.problem_id] in info.app_description
        assert obligations[info.problem_id] in (task / "instruction.md").read_text()
