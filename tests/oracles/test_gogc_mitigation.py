from types import SimpleNamespace

import pytest

from sregym.conductor.oracles.compound import CompoundedOracle
from sregym.conductor.oracles.failure import FailureClass
from sregym.conductor.oracles.gogc_mitigation import GOGCMitigationOracle


def _deployment(name, *gogc_values):
    containers = [
        SimpleNamespace(name=f"c{i}", env=[] if value is None else [SimpleNamespace(name="GOGC", value=value)])
        for i, value in enumerate(gogc_values)
    ]
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        spec=SimpleNamespace(template=SimpleNamespace(spec=SimpleNamespace(containers=containers))),
    )


def _problem(*deployments):
    kubectl = SimpleNamespace(list_deployments=lambda namespace: SimpleNamespace(items=list(deployments)))
    return SimpleNamespace(
        namespace="hotel",
        kubectl=kubectl,
        wrk=SimpleNamespace(deployment_name="wlgen"),
    )


def test_injected_gogc_fails_as_agent_error():
    result = GOGCMitigationOracle(_problem(_deployment("frontend", "1"), _deployment("search", None))).evaluate()
    assert result["success"] is False
    assert result["reason"] == "gogc_still_aggressive"
    assert result["failure_class"] == FailureClass.AGENT_ERROR
    assert result["detail"]["containers"] == ["frontend/c0=1"]


@pytest.mark.parametrize("value", [None, "100", "25", "200", "off", "OFF", " 50 ", "garbage"])
def test_removed_or_sane_gogc_passes(value):
    assert GOGCMitigationOracle(_problem(_deployment("frontend", value))).evaluate()["success"] is True


def test_load_generator_is_not_graded():
    assert GOGCMitigationOracle(_problem(_deployment("wlgen", "1"))).evaluate()["success"] is True


def test_any_aggressive_container_fails():
    problem = _problem(_deployment("frontend", "100", "10"))
    assert GOGCMitigationOracle(problem).evaluate()["success"] is False


def test_problem_skips_alert_wait_while_gogc_is_aggressive():
    class Alerts(GOGCMitigationOracle):
        called = False

        def evaluate(self, *args, **kwargs):
            Alerts.called = True
            return {"success": True}

    problem = _problem(_deployment("frontend", "1"))
    oracle = CompoundedOracle(
        problem,
        stop_on_failure_reasons=frozenset({"gogc_still_aggressive"}),
        gogc=GOGCMitigationOracle(problem),
        alerts=Alerts(problem),
    )
    result = oracle.evaluate()
    assert result["success"] is False
    assert Alerts.called is False


def test_gc_problem_grades_gogc_before_alerts(monkeypatch):
    from sregym.conductor.problems import gc_capacity_degradation as module

    monkeypatch.setattr(module, "KubeCtl", lambda: None)
    monkeypatch.setattr(module, "BlueprintHotelReservation", lambda: SimpleNamespace(namespace="hotel"))
    monkeypatch.setattr(module.Problem, "__init__", lambda self, app: setattr(self, "namespace", app.namespace))
    monkeypatch.setattr(module.GCCapacityDegradation, "build_structured_root_cause", lambda self, **kw: "root cause")
    problem = module.GCCapacityDegradation()
    assert list(problem.mitigation_oracle.oracles) == ["gogc", "alerts"]
    assert "gogc_still_aggressive" in problem.mitigation_oracle.stop_on_failure_reasons


def test_a_passing_check_does_not_halve_the_compound_accuracy():
    # Oracles in this repository report accuracy out of 100, and a compound
    # weights its children by importance. Reporting 1.0 for a pass would have
    # capped a fully mitigated gc_capacity_degradation at about 50.
    problem = _problem(_deployment("frontend", "100"))

    class Alerts(GOGCMitigationOracle):
        def evaluate(self, *args, **kwargs):
            return {"success": True}

    oracle = CompoundedOracle(problem, gogc=GOGCMitigationOracle(problem), alerts=Alerts(problem))
    assert oracle.evaluate() == {
        "success": True,
        "accuracy": 100.0,
        "oracles": [
            {"success": True, "name": "gogc"},
            {"success": True, "name": "alerts"},
        ],
    }
