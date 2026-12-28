"""Tests for the HolmesGPT client: prompts, stage handling, submissions, configuration and transcript."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from clients.holmesgpt import driver
from clients.holmesgpt.runner import CACHE_CHECK_CALLS, CacheNotWorkingError, Transcript, enable_openai_cache

APP = {"app_name": "Shop", "namespaces": ["ns1"], "descriptions": "A {braced} description", "stages": None}


@pytest.fixture
def run(monkeypatch, tmp_path):
    """A HolmesRun with a fake conductor. ``run.behaviour`` maps a stage to an answer or an exception."""
    monkeypatch.setenv("SREGYM_ARTIFACT_ID", "anon_test")
    holmes = driver.HolmesRun(tmp_path, "gpt-test")
    holmes.behaviour = {}
    holmes.prompts, holmes.limits, holmes.submitted = {}, {}, []
    stages = ["diagnosis", "mitigation", "done"]

    def fake_process(command, *, timeout=None, **_kwargs):
        if command[1] == "-c":
            return SimpleNamespace(stdout="0.0-test\n")
        request = json.loads(Path(command[2]).read_text())
        stage = request["stage"]
        holmes.prompts[stage], holmes.limits[stage] = request, timeout
        result = holmes.behaviour.get(stage, f"{stage} answer")
        if isinstance(result, Exception):
            raise result
        with open(request["output"], "w") as handle:
            json.dump({"result": result, "messages": [{"role": "assistant", "content": result}]}, handle)

    def fake_post(url, json, timeout):
        assert json["stage"] == stages.pop(0)
        holmes.submitted.append((json["stage"], json["solution"]))
        return SimpleNamespace(raise_for_status=lambda: None)

    holmes.stages = stages
    monkeypatch.setattr(driver.subprocess, "run", fake_process)
    monkeypatch.setattr(driver.requests, "post", fake_post)
    monkeypatch.setattr(driver, "get_status", lambda: {"stage": stages[0], "agent_remaining_seconds": 1030})
    monkeypatch.setattr(driver, "get_app", lambda: APP)
    return holmes


def test_answer_is_the_diagnosis_and_mitigation_continues_the_conversation(run):
    run.run()

    assert run.submitted == [("diagnosis", "diagnosis answer"), ("mitigation", "")]
    assert run.limits == {"diagnosis": pytest.approx(600), "mitigation": pytest.approx(1000)}
    assert "A {braced} description" in run.prompts["diagnosis"]["prompt"]
    assert run.prompts["diagnosis"]["history"] is None
    history = json.loads(Path(run.prompts["mitigation"]["history"]).read_text())
    assert history == [{"role": "assistant", "content": "diagnosis answer"}]
    assert "ns1" not in run.prompts["mitigation"]["prompt"]


def test_diagnosis_timeout_still_attempts_mitigation(run):
    run.behaviour["diagnosis"] = subprocess.TimeoutExpired("holmes", 600)

    run.run()

    assert run.submitted == [("diagnosis", driver.NO_DIAGNOSIS_TIMEOUT), ("mitigation", "")]
    assert run.prompts["mitigation"]["history"] is None
    assert "ns1" in run.prompts["mitigation"]["prompt"]


def test_holmesgpt_failure_submits_nothing(run):
    run.behaviour["diagnosis"] = subprocess.CalledProcessError(1, "holmes")

    with pytest.raises(subprocess.CalledProcessError):
        run.run()

    assert run.submitted == []


def test_mitigation_only_run_describes_the_application(run):
    del run.stages[0]

    run.run()

    assert run.submitted == [("mitigation", "")]
    assert "ns1" in run.prompts["mitigation"]["prompt"]


def test_prompts_name_nothing_sregym_specific():
    for text in (driver.SYSTEM, driver.DIAGNOSE, driver.MITIGATE, driver.MITIGATE_ONLY_INTRO):
        for word in ("sregym", "benchmark", "graded", "judge", "oracle", "hotel", "astronomy"):
            assert word not in text.lower()


def test_config_uses_sregym_observability_and_custom_endpoint(monkeypatch):
    monkeypatch.setenv("MCP_SERVER_URL", "http://host:9954")
    monkeypatch.setenv("AGENT_API_BASE", "http://llm/v1")
    config = driver.holmes_config()

    assert config["api_base"] == "http://llm/v1"
    assert config["toolsets"]["internet"] == {"enabled": False}
    urls = {name: server["config"]["url"] for name, server in config["mcp_servers"].items()}
    assert urls == {
        "app_prometheus": "http://host:9954/prometheus/sse",
        "app_loki": "http://host:9954/loki/sse",
        "app_jaeger": "http://host:9954/jaeger/sse",
    }

    monkeypatch.setenv("HOLMES_USE_SREGYM_MCP", "0")
    assert "mcp_servers" not in driver.holmes_config()


def test_children_cannot_write_core_dumps(monkeypatch):
    limits = []
    monkeypatch.setattr(driver.resource, "setrlimit", lambda *args: limits.append(args))

    driver.disable_core_dumps()

    assert limits == [(driver.resource.RLIMIT_CORE, (0, 0))]


def test_results_sum_the_recorded_calls(run, tmp_path):
    for _ in range(2):
        run.log("model_call", usage={"input_tokens": 10, "output_tokens": 2}, cost_usd=0.01)

    run.write_results(0)

    (path,) = tmp_path.glob("holmesgpt_results_anon_test_*.json")
    results = json.loads(path.read_text())
    assert (results["model_calls"], results["estimated_cost_usd"]) == (2, 0.02)
    assert results["usage_metrics"]["total_tokens"] == 24


class FakeLLM:
    def __init__(self, error=None):
        self.error = error

    def completion(self, messages, **_kwargs):
        if self.error:
            raise self.error
        message = SimpleNamespace(model_dump=lambda **_: {"role": "assistant", "content": "hi"})
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])


def _stats(_response, cached=None):
    return SimpleNamespace(
        prompt_tokens=5,
        completion_tokens=1,
        cached_tokens=cached,
        cache_creation_tokens=None,
        reasoning_tokens=0,
        total_cost=0.0,
    )


def _read(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_transcript_records_each_message_once(tmp_path):
    path = tmp_path / "t.jsonl"
    llm = FakeLLM()
    Transcript(path, "diagnosis", resumed=False).wrap(llm, _stats)
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]

    llm.completion(messages)
    messages += [{"role": "assistant", "content": "hi"}, {"role": "tool", "tool_call_id": "c1", "content": "out"}]
    llm.completion(messages)

    assert [(r["type"], r["message"].get("role")) for r in _read(path)] == [
        ("message", "system"),
        ("message", "user"),
        ("model_call", None),
        ("message", "tool"),
        ("model_call", None),
    ]


def test_resumed_transcript_skips_the_previous_stage(tmp_path):
    path = tmp_path / "t.jsonl"
    llm = FakeLLM()
    Transcript(path, "mitigation", resumed=True).wrap(llm, _stats)

    llm.completion([{"role": "user", "content": "old"}, {"role": "user", "content": "new"}])

    assert [r["message"]["content"] for r in _read(path)] == ["new", "hi"]


def test_failed_model_call_is_recorded(tmp_path):
    path = tmp_path / "t.jsonl"
    llm = FakeLLM(error=ValueError("bad key"))
    Transcript(path, "diagnosis", resumed=False).wrap(llm, _stats)

    with pytest.raises(ValueError):
        llm.completion([{"role": "user", "content": "u"}])

    assert _read(path)[-1]["error"] == "ValueError: bad key"


def test_run_without_cache_reads_is_stopped(tmp_path):
    path = tmp_path / "t.jsonl"
    llm = FakeLLM()
    Transcript(path, "diagnosis", resumed=False, require_cache=True).wrap(llm, _stats)

    for _ in range(CACHE_CHECK_CALLS - 1):
        llm.completion([{"role": "user", "content": "u"}])
    with pytest.raises(CacheNotWorkingError):
        llm.completion([{"role": "user", "content": "u"}])

    assert sum(record["type"] == "model_call" for record in _read(path)) == CACHE_CHECK_CALLS


@pytest.mark.parametrize(("require_cache", "cached"), [(True, 100), (False, 0)])
def test_run_continues_with_cache_reads_or_without_the_check(tmp_path, require_cache, cached):
    llm = FakeLLM()
    transcript = Transcript(tmp_path / "t.jsonl", "diagnosis", resumed=False, require_cache=require_cache)
    transcript.wrap(llm, lambda response: _stats(response, cached=cached))

    for _ in range(CACHE_CHECK_CALLS + 1):
        llm.completion([{"role": "user", "content": "u"}])


@pytest.mark.parametrize(
    ("model", "api_base", "expected"),
    [
        ("openai/gpt-6.1-terra", None, True),
        ("gpt-6.1-terra", None, True),
        ("openai/gpt-5.4", None, False),
        ("anthropic/gpt-6.1-terra", None, False),
        ("openai/gpt-6.1-terra", "http://llm/v1", False),
    ],
)
def test_automatic_cache_is_set_only_for_openai_models_that_have_it(monkeypatch, model, api_base, expected):
    hook = SimpleNamespace(
        supports_openai_prompt_cache_breakpoint=lambda name: name.startswith("gpt-6"),
        targets_openai_api=lambda base: base is None,
    )
    monkeypatch.setitem(sys.modules, "litellm.integrations.anthropic_cache_control_hook", hook)
    llm = SimpleNamespace(model=model, api_base=api_base, args={})

    assert enable_openai_cache(llm) is expected
    assert llm.args == ({"prompt_cache_options": {"mode": "implicit"}} if expected else {})
