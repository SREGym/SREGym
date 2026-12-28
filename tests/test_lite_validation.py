import importlib.util
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def validator():
    path = Path(__file__).parent / "integration" / "validate_problem.py"
    spec = importlib.util.spec_from_file_location("lite_validator_for_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _conductor(monkeypatch, validator):
    problem = Mock(propagation_duration_s=0)
    del problem.recover_for_grading
    problem.namespace = "test-app"
    problem.mitigation_oracle.evaluate.side_effect = [{"success": False}, {"success": True}]
    conductor = Mock()
    conductor.problems.PROBLEM_REGISTRY = {"problem": lambda: problem}
    conductor.problems.get_problem_instance.return_value = problem
    monkeypatch.setattr(validator, "Conductor", Mock(return_value=conductor))
    return conductor, problem


def test_success_requires_oracle_transition_and_cleanup(monkeypatch, validator):
    conductor, problem = _conductor(monkeypatch, validator)
    passed, stages = validator.validate("problem", 0, 0, 0, deploy_loki=True)
    assert passed
    assert all(stage.status == validator.PASS for stage in stages.values())
    assert validator.Conductor.call_args.kwargs["config"].deploy_loki
    problem.mitigation_oracle.capture_baseline.assert_called_once()
    problem.inject_fault.assert_called_once()
    problem.mitigation_oracle.capture_handover.assert_called_once()
    problem.recover_fault.assert_called_once()
    problem.app.cleanup.assert_called_once()
    conductor.kubectl.wait_for_namespace_deletion.assert_called_once_with("test-app")
    conductor.mcp_server.stop_port_forward.assert_called_once()
    conductor.stop_k8s_proxy.assert_called_once()


def test_reference_repair_keeps_load_until_verification(monkeypatch, validator):
    _, problem = _conductor(monkeypatch, validator)
    events = []
    problem.recover_for_grading = Mock(side_effect=lambda: events.append("repair"))
    problem.app.cleanup.side_effect = lambda: events.append("cleanup")

    def grade():
        events.append("grade")
        return {"success": "repair" in events}

    problem.mitigation_oracle.evaluate.side_effect = grade
    passed, _ = validator.validate("problem", 0, 0, 0)
    assert passed
    assert events == ["grade", "repair", "grade", "cleanup"]
    problem.recover_fault.assert_not_called()


def test_partial_injection_attempts_recovery_before_cleanup(monkeypatch, validator):
    conductor, problem = _conductor(monkeypatch, validator)
    problem.inject_fault.side_effect = RuntimeError("partially injected")
    passed, stages = validator.validate("problem", 0, 0, 0)
    assert not passed
    assert stages["inject"].status == validator.FAIL
    problem.recover_fault.assert_called_once()
    problem.app.cleanup.assert_called_once()
    conductor.mcp_server.stop_port_forward.assert_called_once()


def test_cleanup_failure_is_not_reported_as_a_pass(monkeypatch, validator):
    conductor, problem = _conductor(monkeypatch, validator)
    problem.app.cleanup.side_effect = RuntimeError("namespace stuck")
    passed, stages = validator.validate("problem", 0, 0, 0)
    assert not passed
    assert stages["cleanup"].status == validator.FAIL
    conductor.mcp_server.stop_port_forward.assert_called_once()


def test_oracle_exception_does_not_count_as_detecting_fault(validator):
    oracle = Mock()
    oracle.evaluate.side_effect = RuntimeError("probe cannot run")
    matched, checks, result = validator._poll_oracle(oracle, False, 0, 0)
    assert not matched
    assert checks == 1
    assert result["success"] is None


def test_failed_recovery_still_cleans_up_application_and_proxies(monkeypatch, validator):
    conductor, problem = _conductor(monkeypatch, validator)
    problem.inject_fault.side_effect = RuntimeError("partially injected")
    problem.recover_fault.side_effect = RuntimeError("cannot recover")
    passed, stages = validator.validate("problem", 0, 0, 0)
    assert not passed
    assert stages["cleanup"].status == validator.FAIL
    problem.app.cleanup.assert_called_once()
    conductor.mcp_server.stop_port_forward.assert_called_once()
    conductor.stop_k8s_proxy.assert_called_once()


def test_failed_port_forward_cleanup_still_stops_proxy(monkeypatch, validator):
    conductor, problem = _conductor(monkeypatch, validator)
    conductor.mcp_server.stop_port_forward.side_effect = RuntimeError("cannot stop")
    passed, stages = validator.validate("problem", 0, 0, 0)
    assert not passed
    assert stages["cleanup"].status == validator.FAIL
    conductor.stop_k8s_proxy.assert_called_once()


def test_destructive_grader_gets_fresh_recovery_only_when_requested(monkeypatch, validator):
    conductor, original = _conductor(monkeypatch, validator)
    original.mitigation_oracle.validation_requires_fresh_recovery = True
    fresh = Mock(namespace=original.namespace, propagation_duration_s=0)
    del fresh.recover_for_grading
    fresh.mitigation_oracle.evaluate.return_value = {"success": True}
    conductor.problems.get_problem_instance.side_effect = [original, fresh]
    passed, _ = validator.validate("problem", 0, 0, 0)
    assert passed
    original.mitigation_oracle.evaluate.assert_called_once()
    original.recover_fault.assert_not_called()
    assert conductor.problem is fresh
    fresh.mitigation_oracle.capture_baseline.assert_called_once()
    fresh.inject_fault.assert_called_once()
    fresh.mitigation_oracle.capture_handover.assert_called_once()
    fresh.recover_fault.assert_called_once()
    fresh.mitigation_oracle.evaluate.assert_called_once()
    fresh.app.cleanup.assert_called_once()


def test_validator_captures_problem_evidence_before_each_oracle_snapshot(monkeypatch, validator):
    conductor, original = _conductor(monkeypatch, validator)
    original.mitigation_oracle.validation_requires_fresh_recovery = True
    fresh = Mock(namespace=original.namespace, propagation_duration_s=5)
    fresh.mitigation_oracle.evaluate.return_value = {"success": True}
    conductor.problems.get_problem_instance.side_effect = [original, fresh]
    events = []
    monkeypatch.setattr(validator.time, "sleep", lambda seconds: events.append(("wait", seconds)))

    def configure(problem, name):
        # Mapwell's oracle reads a window populated by the preceding problem hook.
        incident = {}
        problem.inject_fault.side_effect = lambda: events.append(("inject", name))
        problem.capture_agent_handover.side_effect = lambda: incident.update(post_loss_window=name)
        problem.mitigation_oracle.capture_handover.side_effect = lambda: events.append(
            ("snapshot", incident["post_loss_window"])
        )

    configure(original, "initial")
    configure(fresh, "fresh")
    passed, _ = validator.validate("problem", 0, 0, 0)
    assert passed
    assert events == [
        ("inject", "initial"),
        ("snapshot", "initial"),
        ("inject", "fresh"),
        ("wait", 5),
        ("snapshot", "fresh"),
    ]
