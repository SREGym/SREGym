"""$SREGYM_MAX_DEPLOY_RETRIES sets how many deploy attempts main.py allows."""

import pytest

import main as benchmark_main


def test_the_default_is_three(monkeypatch):
    monkeypatch.delenv("SREGYM_MAX_DEPLOY_RETRIES", raising=False)
    assert benchmark_main._max_deploy_retries() == 3


@pytest.mark.parametrize("raw, expected", [("1", 1), ("7", 7)])
def test_the_environment_overrides_the_default(monkeypatch, raw, expected):
    monkeypatch.setenv("SREGYM_MAX_DEPLOY_RETRIES", raw)
    assert benchmark_main._max_deploy_retries() == expected


@pytest.mark.parametrize("raw", ["0", "-1", "2.5", "many", ""])
def test_a_value_that_allows_no_attempt_or_is_not_a_number_is_refused(monkeypatch, raw):
    monkeypatch.setenv("SREGYM_MAX_DEPLOY_RETRIES", raw)
    with pytest.raises(ValueError, match="SREGYM_MAX_DEPLOY_RETRIES"):
        benchmark_main._max_deploy_retries()
