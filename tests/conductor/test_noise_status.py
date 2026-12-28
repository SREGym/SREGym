"""A run that requested noise must not be reported complete without it."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sregym.conductor import conductor as conductor_module
from sregym.generators.noise.manager import NoiseStartError
from tests.conductor.test_submission_lifecycle import _conductor


@pytest.fixture
def noise(monkeypatch):
    noise = Mock(experiments_applied=2, experiments_failed=0)
    monkeypatch.setattr(conductor_module, "get_noise_manager", lambda: noise)
    return noise


def _finished_conductor(enable_noise=True):
    conductor = _conductor()
    conductor.config.enable_noise = enable_noise
    conductor.results = {"Diagnosis": {"success": True}, "Mitigation": {"success": True}}
    conductor.submission_stage = "done"
    return conductor


def test_attempt_with_noise_is_complete_and_records_the_counts(noise):
    conductor = _finished_conductor()

    assert conductor.finalize_attempt_status() == "complete"
    assert conductor.results["noise_experiments_applied"] == 2
    assert conductor.results["noise_experiments_failed"] == 0


@pytest.mark.parametrize(
    ("applied", "failed", "error", "status"),
    [
        (0, 2, None, "incomplete"),  # Every experiment was rejected.
        (1, 1, None, "complete"),
        (0, 0, None, "complete"),  # Finished before the first injection.
        (2, 0, "NoiseStartError: not ready", "incomplete"),  # Missing in a later stage.
    ],
)
def test_attempt_status_depends_on_whether_noise_ran(noise, applied, failed, error, status):
    noise.experiments_applied, noise.experiments_failed = applied, failed
    conductor = _finished_conductor()
    if error:
        conductor.results["noise_error"] = error

    assert conductor.finalize_attempt_status() == status
    assert conductor.results.get("incomplete_reason") == (None if status == "complete" else "noise_not_injected")


def test_attempt_without_noise_does_not_touch_the_noise_manager(monkeypatch):
    monkeypatch.setattr(conductor_module, "get_noise_manager", Mock(side_effect=AssertionError))

    assert _finished_conductor(enable_noise=False).finalize_attempt_status() == "complete"


def test_failed_restart_between_stages_lets_the_agent_finish_but_is_recorded(noise):
    noise.start.side_effect = NoiseStartError("Chaos Mesh is not ready")
    conductor = _conductor(
        diagnosis_evaluation=lambda _solution: {"success": True},
        mitigation_evaluation=lambda _solution: {"success": True},
    )
    conductor.config.enable_noise = True

    async def run():
        for stage in ("diagnosis", "mitigation"):
            await conductor.submit(stage, expected_stage=stage)
            await conductor.wait_for_submission_evaluations(timeout=2)

    asyncio.run(run())

    assert conductor.results["Mitigation"] == {"success": True}
    assert conductor.finalize_attempt_status() == "incomplete"
    assert conductor.results["noise_error"] == "NoiseStartError: Chaos Mesh is not ready"


def test_noise_that_cannot_start_fails_the_deploy_before_the_fault(monkeypatch, noise):
    noise.start.side_effect = NoiseStartError("Chaos Mesh is not ready")
    conductor = _conductor()
    conductor.config = SimpleNamespace(enable_noise=True, baseline_override_s=0)
    conductor.problem_id = "problem"
    conductor.submission_stage = "done"
    app = SimpleNamespace(namespace="application", name="app")
    conductor.problems = SimpleNamespace(get_problem_instance=lambda _problem_id: SimpleNamespace(app=app))
    monkeypatch.setattr(conductor_module, "DetectionOracle", lambda _problem: object())
    for name in (
        "dependency_check",
        "get_problem_stages",
        "_build_stage_sequence",
        "_preflight_active_oracles",
        "fix_kubernetes",
        "undeploy_app",
        "reconcile_leftovers",
        "deploy_app",
    ):
        monkeypatch.setattr(conductor, name, lambda *_args: None)
    advance = Mock()
    monkeypatch.setattr(conductor, "_advance_to_next_stage", advance)

    with pytest.raises(NoiseStartError):
        asyncio.run(conductor.start_problem())

    advance.assert_not_called()
    assert conductor.results == {
        "noise_requested": True,
        "noise_error": "NoiseStartError: Chaos Mesh is not ready",
    }
