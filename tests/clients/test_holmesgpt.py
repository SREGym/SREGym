"""Tests for the HolmesGPT client: prompts, stage handling, submissions, configuration and transcript."""

import fcntl
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from clients.holmesgpt import driver, runner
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

    def fake_process(command, *, timeout):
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
    monkeypatch.setattr(holmes, "version", lambda: "0.0-test")
    monkeypatch.setattr(driver, "run_process", fake_process)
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


def test_large_results_live_for_both_stages_only(run, monkeypatch):
    fake_process = driver.run_process
    saved = []

    def check_workspace(command, *, timeout):
        request = json.loads(Path(command[2]).read_text())
        results = Path(request["tool_results_dir"])
        assert results.is_dir() and not results.is_relative_to(run.logs_dir)
        if saved:
            assert saved[0].read_text() == "diagnosis"
            assert saved[0].parent != results
        path = results / "bash_call_0.txt"
        path.write_text(request["stage"])
        saved.append(path)
        fake_process(command, timeout=timeout)

    monkeypatch.setattr(driver, "run_process", check_workspace)
    run.run()
    assert len(saved) == 2 and not any(path.exists() for path in saved)


def test_diagnosis_timeout_still_attempts_mitigation(run):
    run.behaviour["diagnosis"] = subprocess.TimeoutExpired("holmes", 600)

    run.run()

    assert run.submitted == [("diagnosis", ""), ("mitigation", "")]
    assert run.outcome["diagnosis"] == "timeout"
    assert run.prompts["mitigation"]["history"] is None
    assert "ns1" in run.prompts["mitigation"]["prompt"]


@pytest.mark.parametrize("answer", ["", "  \n", None])
def test_empty_diagnosis_is_not_sent_to_the_judge(run, answer):
    run.behaviour["diagnosis"] = answer
    run.run()
    assert run.submitted == [("diagnosis", ""), ("mitigation", "")]
    assert run.outcome["diagnosis"] == "empty"


def test_short_budget_submits_before_deadline(run, monkeypatch):
    monkeypatch.setattr(driver, "get_status", lambda: {"stage": run.stages[0], "agent_remaining_seconds": 8})
    run.run()
    assert run.prompts == {}
    assert run.outcome == {"diagnosis": "timeout", "mitigation": "timeout"}
    assert run.submitted == [("diagnosis", ""), ("mitigation", "")]


def test_diagnosis_only_gets_full_budget(run, monkeypatch):
    def status():
        assert not run.submitted, "driver should not wait for the final grade"
        return {"stage": "diagnosis", "agent_remaining_seconds": 1030}

    monkeypatch.setattr(driver, "get_status", status)
    monkeypatch.setattr(driver, "get_app", lambda: dict(APP, stages=["diagnosis"]))
    run.run()
    assert run.limits == {"diagnosis": pytest.approx(1000)}
    assert run.submitted == [("diagnosis", "diagnosis answer")]


def test_missing_status_does_not_reset_deadline(run, monkeypatch):
    statuses = iter([{"agent_remaining_seconds": 90}, {}])
    monkeypatch.setattr(driver, "get_status", lambda: next(statuses))
    assert run.seconds_left() == pytest.approx(60)
    run.deadline -= 45
    assert run.seconds_left() == pytest.approx(15, abs=0.1)


@pytest.mark.parametrize("share", ["1.01", "-0.1", "nan"])
def test_invalid_diagnosis_share(monkeypatch, tmp_path, share):
    monkeypatch.setenv("HOLMES_DIAGNOSIS_SHARE", share)
    with pytest.raises(ValueError, match="HOLMES_DIAGNOSIS_SHARE"):
        driver.HolmesRun(tmp_path, "test")


@pytest.mark.parametrize("wait", [True, False])
def test_stage_exit_stops_running_tool(tmp_path, wait):
    # A running tool holds this lock. Killing just the runner leaves the lock held.
    lock = tmp_path / "tool.lock"
    script = """
import fcntl, subprocess, sys
with open(sys.argv[1], "w") as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
    child = subprocess.Popen(["sleep", "10"], pass_fds=(handle.fileno(),))
    handle.write("started")
    handle.flush()
    child.wait()
"""
    command = [sys.executable, "-c", script, str(lock)]
    if wait:
        with pytest.raises(subprocess.TimeoutExpired):
            driver.run_process(command, timeout=2)
    else:
        command[2] = script.replace("child.wait()", "pass")
        driver.run_process(command, timeout=2)
    with lock.open() as handle:
        assert handle.read() == "started"
        deadline = time.monotonic() + 1
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    pytest.fail("tool still holds its lock after stage exit")
                time.sleep(0.01)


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


def test_config_uses_sregym_observability_without_saving_endpoint(monkeypatch):
    monkeypatch.setenv("MCP_SERVER_URL", "http://host:9954")
    monkeypatch.setenv("AGENT_API_BASE", "http://llm/v1")
    config = driver.holmes_config()

    assert "api_base" not in config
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


@pytest.mark.parametrize("content", [None, "", "  \n"])
def test_empty_final_completion_detected_before_holmes_substitution(tmp_path, content):
    message = SimpleNamespace(model_dump=lambda **_: {"role": "assistant", "content": content})
    response = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])
    llm = SimpleNamespace(completion=lambda messages: response)
    transcript = Transcript(tmp_path / "t.jsonl", "diagnosis", resumed=False)
    transcript.wrap(llm, _stats)
    llm.completion([])
    assert transcript.empty_answer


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


def test_transcript_keeps_each_occurrence_of_a_reused_tool_id(tmp_path):
    path = tmp_path / "t.jsonl"
    messages = []
    for stage in ("diagnosis", "mitigation"):
        llm = FakeLLM()
        Transcript(path, stage, resumed=bool(messages)).wrap(llm, _stats)
        messages.append({"role": "user", "content": stage})
        llm.completion(messages)
        for output in ("one", "two"):
            messages.append({"role": "assistant", "tool_calls": [{"id": "call_0"}]})
            messages.append({"role": "tool", "tool_call_id": "call_0", "content": output})
            llm.completion(messages)
        messages.append({"role": "assistant", "content": "done"})
    results = [(r["stage"], r["message"]["content"]) for r in _read(path) if r["message"].get("role") == "tool"]
    assert results == [("diagnosis", "one"), ("diagnosis", "two"), ("mitigation", "one"), ("mitigation", "two")]


@pytest.mark.parametrize("base", ["", "https://example.test/v1"])
def test_dedicated_key_reaches_preflight_and_model_without_being_saved(monkeypatch, base):
    monkeypatch.setenv("AGENT_API_KEY", "dedicated")
    monkeypatch.setenv("AGENT_API_BASE", base)
    monkeypatch.setenv("AGENT_MODEL_ID", "openai/gpt-4o")
    calls = []
    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=lambda **kw: calls.append(kw)))
    runner.preflight()
    assert calls[0]["api_key"] == "dedicated"
    assert calls[0].get("api_base") == (base or None)
    assert "dedicated" not in json.dumps(driver.holmes_config())
    assert runner.model_api_key() == "dedicated"


@pytest.mark.parametrize("key", [None, "dedicated"])
def test_mistral_base_does_not_replace_native_credentials(monkeypatch, key):
    monkeypatch.delenv("AGENT_API_BASE", raising=False)
    monkeypatch.setenv("AGENT_MODEL_ID", "mistral/mistral-large-latest")
    monkeypatch.setenv("MISTRAL_API_BASE", "https://host.test/v1")
    monkeypatch.setenv("MISTRAL_API_KEY", "native")
    monkeypatch.setenv("AGENT_API_KEY", key or "")
    assert runner.model_api_base() == "https://host.test/v1"
    assert runner.model_api_key() == key
    monkeypatch.setenv("AGENT_MODEL_ID", "openai/gpt-4o")
    assert runner.model_api_base() is None


@pytest.mark.parametrize("preflight", [True, False])
def test_sdk_diagnostics_do_not_leak_provider_response(monkeypatch, capsys, preflight):
    def fail():
        print("echoed key", file=sys.stderr)
        print("provider URL")
        exc = ValueError("secret")
        exc.status_code = 401
        raise exc

    monkeypatch.setattr(sys, "argv", ["runner.py", "--preflight" if preflight else "request.json"])
    monkeypatch.setattr(runner, "preflight" if preflight else "main", fail)
    with pytest.raises(SystemExit) as exit_info:
        runner.run_cli()
    assert exit_info.value.code == "HolmesGPT failed: ValueError (HTTP 401)"
    assert capsys.readouterr() == ("", "")


def test_failed_model_call_is_recorded(tmp_path):
    path = tmp_path / "t.jsonl"
    llm = FakeLLM(error=ValueError("bad key"))
    Transcript(path, "diagnosis", resumed=False).wrap(llm, _stats)

    with pytest.raises(ValueError):
        llm.completion([{"role": "user", "content": "u"}])

    assert _read(path)[-1]["error"] == "ValueError"
    assert "bad key" not in path.read_text()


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
