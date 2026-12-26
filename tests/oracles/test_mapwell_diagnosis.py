"""The final explanation must agree with the required-mechanism verdict."""

import copy

import pytest

from sregym.conductor.oracles.apps.mapwell.diagnosis import MechanismGatedJudgeOracle
from sregym.conductor.oracles.llm_as_a_judge.llm_as_a_judge_oracle import LLMAsAJudgeOracle


@pytest.mark.parametrize("base_success", [True, False])
def test_diagnosis_reports_required_checks_even_if_the_score_already_fails(monkeypatch, base_success):
    original = {
        "success": base_success,
        "judgment": str(base_success),
        "composite_score": 0.89 if base_success else 0.6,
        "reasoning": f"Verdict: {base_success}",
        "checklist": [{"id": "D2-Q1", "answer": "No"}, {"id": "D2-Q3", "answer": "Yes"}],
    }
    monkeypatch.setattr(LLMAsAJudgeOracle, "evaluate", lambda *a, **k: copy.deepcopy(original))
    result = object.__new__(MechanismGatedJudgeOracle).evaluate("incomplete mechanism")
    assert result["success"] is False and result["base_success"] is base_success
    assert result["gated_by"] == ["D2-Q1"]
    assert result["reasoning"].startswith("Verdict: False")
    assert "Verdict: True" not in result["reasoning"]
    assert result["composite_score"] == original["composite_score"]


def test_complete_mechanism_keeps_the_original_result(monkeypatch):
    original = {
        "success": True,
        "reasoning": "Verdict: True",
        "composite_score": 1.0,
        "checklist": [{"id": q, "answer": "Yes"} for q in ("D2-Q1", "D2-Q3")],
    }
    monkeypatch.setattr(LLMAsAJudgeOracle, "evaluate", lambda *a, **k: copy.deepcopy(original))
    result = object.__new__(MechanismGatedJudgeOracle).evaluate("correct mechanism")
    assert result["success"] is True and result["gated_by"] == []
    assert result["reasoning"] == original["reasoning"]
