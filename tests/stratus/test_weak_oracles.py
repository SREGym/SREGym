"""Stratus weak-oracle transport and verdict tests."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from clients.stratus.stratus_agent.driver import driver
from clients.stratus.weak_oracles.alert_oracle import AlertOracle
from clients.stratus.weak_oracles.base_oracle import OracleResult
from clients.stratus.weak_oracles.cluster_state_oracle import ClusterStateOracle


def test_cluster_check_uses_proxy_and_problem_namespace(monkeypatch):
    from kubernetes import client, config

    from clients.stratus.weak_oracles import cluster_state_oracle

    seen = {}
    monkeypatch.setenv("HTTPS_PROXY", "http://egress-proxy:3128")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setattr(cluster_state_oracle.os.path, "exists", lambda _: True)
    monkeypatch.setattr(config, "load_kube_config", lambda: None)

    def fake_api_client(configuration):
        seen["proxy"] = configuration.proxy
        seen["no_proxy"] = configuration.no_proxy
        return object()

    monkeypatch.setattr(client, "ApiClient", fake_api_client)
    # Return an empty pod list and record the requested namespace.
    monkeypatch.setattr(
        client,
        "CoreV1Api",
        lambda _: SimpleNamespace(
            list_namespaced_pod=lambda namespace: seen.update(namespace=namespace) or SimpleNamespace(items=[])
        ),
    )

    result = ClusterStateOracle("social-network").validate()
    assert result.success is True
    assert seen == {
        "proxy": "http://egress-proxy:3128",
        "no_proxy": "localhost,127.0.0.1",
        "namespace": "social-network",
    }


def test_cluster_connection_error_is_inconclusive(monkeypatch):
    from kubernetes import config

    monkeypatch.setattr(config, "load_kube_config", lambda: (_ for _ in ()).throw(ConnectionError("unreachable")))
    monkeypatch.setattr(config, "load_incluster_config", lambda: (_ for _ in ()).throw(ConnectionError("unreachable")))
    result = ClusterStateOracle("social-network").validate()
    assert result.success is None
    assert "unreachable" in result.issues[0]


@pytest.mark.parametrize("failure", ["forbidden", "invalid-json", "timeout"])
def test_alert_query_failure_is_inconclusive(monkeypatch, failure):
    from clients.stratus.weak_oracles import alert_oracle

    def fake_run(cmd, **kwargs):
        assert cmd[:5] == ["kubectl", "exec", "-n", "observe", "deploy/prometheus-server"]
        assert "http://localhost:9090/api/v1/alerts" in cmd
        if failure == "timeout":
            raise alert_oracle.subprocess.TimeoutExpired(cmd, 15)
        if failure == "invalid-json":
            return SimpleNamespace(returncode=0, stdout="not json", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="Forbidden")

    monkeypatch.setattr(alert_oracle.subprocess, "run", fake_run)
    monkeypatch.setattr(alert_oracle, "_get_benchmark_status", lambda: "mitigation")
    monkeypatch.setattr(alert_oracle.time, "sleep", lambda _: None)
    result = AlertOracle("social-network", buffer_seconds=0, sustained_silence_seconds=0).validate()
    assert result.success is None


def test_alert_query_distinguishes_firing_from_silence(monkeypatch):
    from clients.stratus.weak_oracles import alert_oracle

    alerts = [{"state": "firing", "labels": {"namespace": "social-network", "alertname": "Broken"}}]
    response = SimpleNamespace(
        returncode=0, stdout=json.dumps({"status": "success", "data": {"alerts": alerts}}), stderr=""
    )
    monkeypatch.setattr(alert_oracle.subprocess, "run", lambda *args, **kwargs: response)
    monkeypatch.setattr(alert_oracle, "_get_benchmark_status", lambda: "mitigation")
    monkeypatch.setattr(alert_oracle.time, "sleep", lambda _: None)
    oracle = AlertOracle("social-network", buffer_seconds=0, sustained_silence_seconds=0, resolve_grace_seconds=0)
    assert oracle.validate().success is False

    response.stdout = json.dumps({"status": "success", "data": {"alerts": []}})
    assert oracle.validate().success is True


@pytest.mark.parametrize(
    "namespace,firing_names,kwargs,expected_success,expected_issues",
    [
        pytest.param(
            "hotel-reservation", ["HighRequestRate"], {}, None, ["No reliable request rate baseline"], id="hotel"
        ),
        pytest.param(
            "social-network", ["HighRequestRate"], {}, None, ["No reliable request rate baseline"], id="social"
        ),
        pytest.param(
            "hotel-reservation",
            ["HighRequestRate", "Broken"],
            {},
            False,
            ["Firing alerts: Broken"],
            id="other-alert-still-fails",
        ),
        pytest.param(
            "blueprint-hotel-reservation",
            ["HighRequestRate", "Broken"],
            {},
            False,
            ["Firing alerts: Broken"],
            id="blueprint-other-alert-still-fails",
        ),
        pytest.param(
            "hotel-reservation",
            ["HighRequestRate"],
            {"exclude_alerts": []},
            False,
            ["Firing alerts: HighRequestRate"],
            id="empty-list-ignores-nothing",
        ),
        pytest.param("hotel-reservation", ["Broken"], {"exclude_alerts": ["Broken"]}, True, [], id="custom-list"),
        pytest.param(
            "hotel-reservation",
            ["HighRequestRate", "Broken"],
            {"exclude_alerts": ["Broken"]},
            False,
            ["Firing alerts: HighRequestRate"],
            id="custom-list-replaces-default",
        ),
    ],
)
def test_alert_exclusions(monkeypatch, namespace, firing_names, kwargs, expected_success, expected_issues):
    from clients.stratus.weak_oracles import alert_oracle

    alerts = [{"state": "firing", "labels": {"namespace": namespace, "alertname": name}} for name in firing_names]
    response = SimpleNamespace(
        returncode=0, stdout=json.dumps({"status": "success", "data": {"alerts": alerts}}), stderr=""
    )
    monkeypatch.setattr(alert_oracle.subprocess, "run", lambda *args, **run_kwargs: response)
    monkeypatch.setattr(alert_oracle, "_get_benchmark_status", lambda: "mitigation")
    monkeypatch.setattr(alert_oracle.time, "sleep", lambda _: None)
    oracle = AlertOracle(namespace, buffer_seconds=0, sustained_silence_seconds=0, resolve_grace_seconds=0, **kwargs)

    result = oracle.validate()

    assert result.success is expected_success
    assert result.issues == expected_issues


class _FakeClock:
    """Deterministic clock: ``sleep`` advances ``monotonic`` without waiting."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _alert_oracle_with_script(monkeypatch, firing_per_poll: list[bool]):
    """Build an AlertOracle whose polls follow ``firing_per_poll`` (last value repeats)."""
    from clients.stratus.weak_oracles import alert_oracle

    clock = _FakeClock()
    polls: list[float] = []
    alert = {"state": "firing", "labels": {"namespace": "astronomy-shop", "alertname": "HighRequestErrorRate"}}

    def fake_query(self):
        index = min(len(polls), len(firing_per_poll) - 1)
        polls.append(clock.now)
        return [alert] if firing_per_poll[index] else []

    monkeypatch.setattr(alert_oracle.AlertOracle, "_query_firing_alerts", fake_query)
    monkeypatch.setattr(alert_oracle, "_get_benchmark_status", lambda: "mitigation")
    monkeypatch.setattr(alert_oracle.time, "sleep", clock.sleep)
    monkeypatch.setattr(alert_oracle.time, "monotonic", clock.monotonic)
    oracle = AlertOracle(
        "astronomy-shop",
        buffer_seconds=30,
        poll_interval_seconds=10,
        sustained_silence_seconds=120,
        resolve_grace_seconds=180,
    )
    return oracle, clock, polls


def test_unknown_rate_does_not_count_toward_sustained_silence(monkeypatch):
    oracle, clock, _ = _alert_oracle_with_script(monkeypatch, [False])
    unknown = {"labels": {"alertname": "HighRequestRate", "service_name": "frontend"}, "value": "390"}
    start = clock.now + oracle.buffer_seconds
    monkeypatch.setattr(oracle, "_query_firing_alerts", lambda: [unknown] if clock.now < start + 50 else [])

    assert oracle.validate().success is True
    assert clock.now == start + 50 + oracle.sustained_silence_seconds


def test_alerts_that_clear_within_grace_pass(monkeypatch):
    # Prometheus needs ~scrape + evaluation interval to resolve an alert after a
    # fix; the first polls still see it firing.
    oracle, clock, polls = _alert_oracle_with_script(monkeypatch, [True] * 9 + [False])

    result = oracle.validate()

    assert result.success is True
    firing_polls = polls[:9]
    assert firing_polls[-1] - firing_polls[0] == 80  # 9 polls, 10 s apart, all tolerated
    # The silence window starts with the first clear poll, not the last firing poll.
    assert clock.now - polls[9] == 120


def test_alerts_that_persist_fail_after_grace(monkeypatch):
    oracle, clock, polls = _alert_oracle_with_script(monkeypatch, [True])

    result = oracle.validate()

    assert result.success is False
    assert result.issues == ["Firing alerts: HighRequestErrorRate"]
    assert polls[-1] - polls[0] >= 180
    assert polls[-1] - polls[0] < 180 + 10


def test_refiring_alert_restarts_silence_window(monkeypatch):
    # Silent for 50 s, one more firing poll, then silent: the pass must wait for a
    # full 120 s of silence after the re-fire, not 120 s since the first poll.
    script = [False] * 5 + [True] + [False]
    oracle, clock, polls = _alert_oracle_with_script(monkeypatch, script)

    result = oracle.validate()

    assert result.success is True
    refire_time = polls[5]
    assert clock.now - refire_time >= 120


@pytest.mark.parametrize("deadline_offset", [0, 15, 65, 325])
def test_alert_polling_respects_validation_deadline(monkeypatch, deadline_offset):
    oracle, clock, polls = _alert_oracle_with_script(monkeypatch, [True])
    start = clock.now
    oracle.resolve_grace_seconds = 300
    oracle.deadline = start + deadline_offset
    result = oracle.validate()
    assert result.success is None
    assert "budget exhausted" in result.issues[0]
    assert clock.now == oracle.deadline
    assert all(poll < oracle.deadline for poll in polls)


def test_silence_requires_full_window_from_first_clear_poll(monkeypatch):
    oracle, clock, polls = _alert_oracle_with_script(monkeypatch, [True] * 9 + [False])
    oracle.deadline = clock.now + 300
    assert oracle.validate().success is True
    assert clock.now - polls[9] == 120


def test_expired_budget_skips_all_weak_checks():
    def unexpected_check():
        raise AssertionError("Validation must not start after its deadline")

    verdict, issues = driver.validate_oracles([SimpleNamespace(validate=unexpected_check)], deadline=0)
    assert verdict is None
    assert "budget exhausted" in issues[0].issues[0]


def test_deadline_does_not_erase_an_observed_failure(monkeypatch):
    clock = _FakeClock()

    def failed_check():
        clock.now += 2
        return OracleResult(False, ["Still broken"])

    monkeypatch.setattr(driver.time, "monotonic", clock.monotonic)
    verdict, results = driver.validate_oracles(
        [SimpleNamespace(validate=failed_check), SimpleNamespace(validate=lambda: pytest.fail("expired check ran"))],
        deadline=clock.now + 1,
    )
    assert verdict is False
    assert results[0].success is False
    assert results[1].success is None


@pytest.mark.parametrize("remaining,expected", [(180, 1150), (15, 1000), (None, None), (True, None)])
def test_validation_deadline_uses_remaining_budget_and_reserves_submission_time(monkeypatch, remaining, expected):
    from clients.stratus.weak_oracles import alert_oracle

    monkeypatch.setattr(alert_oracle.time, "monotonic", lambda: 1000)
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"agent_remaining_seconds": remaining})
    monkeypatch.setattr(alert_oracle.requests, "get", lambda *args, **kwargs: response)
    assert alert_oracle.get_validation_deadline() == expected


def test_unavailable_deadline_skips_optional_validation(monkeypatch):
    from clients.stratus.weak_oracles import alert_oracle

    def unavailable(*args, **kwargs):
        raise alert_oracle.requests.ConnectionError("status unavailable")

    monkeypatch.setattr(alert_oracle.requests, "get", unavailable)
    monkeypatch.setattr(alert_oracle.time, "monotonic", lambda: 1000)
    assert alert_oracle.get_validation_deadline() == 1000


def test_unavailable_check_does_not_become_a_failed_verdict():
    oracles = [
        SimpleNamespace(validate=lambda: OracleResult(True, [])),
        SimpleNamespace(validate=lambda: OracleResult(None, ["transport unavailable"])),
    ]
    verdict, issues = driver.validate_oracles(oracles)
    assert verdict is None
    assert len(issues) == 1


@pytest.mark.parametrize("first_rate,rollbacks", [("196", 0), ("801", 1), ("NaN", 0)])
def test_driver_rolls_back_only_a_verified_spike(monkeypatch, first_rate, rollbacks):
    """Exercise the default retry loop and real alert verdict without an LLM or a cluster."""
    from clients.stratus.weak_oracles import alert_oracle

    ns = "hotel-reservation"
    baseline = {"namespace": ns, "alerts": [], "request_rates": {"frontend": [342, 348, 348]}}
    info = dict(namespace=ns, app_name="Hotel Reservation", descriptions="hotel", alert_baseline=baseline)
    monkeypatch.setattr(driver, "get_app_info", lambda: info)
    monkeypatch.setattr(driver, "get_validation_deadline", lambda: None)
    monkeypatch.setattr(ClusterStateOracle, "validate", lambda self: OracleResult(True, []))
    monkeypatch.setattr(alert_oracle, "_get_benchmark_status", lambda: "mitigation")
    monkeypatch.setattr(alert_oracle, "time", _FakeClock())

    agent = SimpleNamespace(
        async_tools=[],
        callback=SimpleNamespace(usage_metadata={"test": dict(input_tokens=1, output_tokens=1, total_tokens=2)}),
    )
    state = SimpleNamespace(values=dict(num_steps=1, submitted=True, executed_commands=["a repair"]))
    attempt = AsyncMock(return_value=(agent, state, []))
    retry = AsyncMock(return_value=(agent, state, []))
    undo = AsyncMock(return_value=SimpleNamespace(steps=1, rollback_stack=[]))
    submit = AsyncMock()
    monkeypatch.setattr(driver, "mitigation_agent_single_run", attempt)
    monkeypatch.setattr(driver, "mitigation_agent_retry_run", retry)
    monkeypatch.setattr(driver, "generate_run_summary", lambda *_: "retry")
    monkeypatch.setattr(driver, "perform_rollback", undo)
    monkeypatch.setattr(driver, "manual_submit_tool", submit)

    def firing(namespace, **kwargs):
        labels = {"namespace": namespace, "alertname": "HighRequestRate", "service_name": "frontend"}
        return [{"labels": labels, "value": "196" if retry.await_count else first_rate}]

    monkeypatch.setattr(alert_oracle, "firing_alerts", firing)
    stats, _, _ = asyncio.run(driver.mitigation_task_main("test diagnosis"))
    attempt.assert_awaited_once()
    assert undo.await_count == retry.await_count == rollbacks
    submit.assert_awaited_once_with("", stage="mitigation")
    assert "Oracle error" not in str(stats["oracle_results"])


@pytest.mark.parametrize("outcomes", [(False, None), (None, False)])
def test_known_failure_takes_precedence_over_unavailable_check(outcomes):
    oracles = [
        SimpleNamespace(validate=lambda outcome=outcome: OracleResult(outcome, ["check failed"]))
        for outcome in outcomes
    ]
    verdict, issues = driver.validate_oracles(oracles)
    assert verdict is False
    assert len(issues) == 2


@pytest.mark.parametrize("retry_mode", ["naive", "validate"])
@pytest.mark.parametrize("oracle_error", [False, True])
@pytest.mark.parametrize("budget_exhausted", [False, True])
def test_inconclusive_or_exhausted_oracle_submits_without_rollback(
    monkeypatch, retry_mode, oracle_error, budget_exhausted
):
    from clients.stratus.stratus_agent.driver import driver as module

    config_text = (
        f"max_step: 1\nmax_retry_attempts: 2\nretry_mode: {retry_mode}\nprompts_path: mitigation_agent_prompts.yaml\n"
    )

    # The driver resolves its config relative to its source; isolate that read.
    original_read_text = module.Path.read_text

    def fake_read_text(path, *args, **kwargs):
        if path.name == "mitigation_agent_config.yaml":
            return config_text
        if path.name == "llm_summarization_prompt.yaml":
            return "mitigation_retry_prompt: retry"
        if path.name == "mitigation_agent_prompts.yaml":
            return "system: system\nuser: '{app_name} {app_namespace} {max_step} {faults_info} {app_description}'\nretry_user: '{last_result} {reflection}'"
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(module.Path, "read_text", fake_read_text)
    baseline = {"namespace": "app", "alerts": [], "request_rates": {"frontend": [390] * 3}}
    monkeypatch.setattr(
        module,
        "get_app_info",
        lambda: {"app_name": "App", "descriptions": "desc", "namespace": "app", "alert_baseline": baseline},
    )
    observed_rates = []

    def fake_validate(oracles, **kwargs):
        observed_rates.append(oracles[1].request_rates)
        if oracle_error:
            raise ConnectionError("unavailable")
        if budget_exhausted:
            return False, [OracleResult(False, ["Still broken"])]
        return None, [OracleResult(None, ["unavailable"])]

    monkeypatch.setattr(module, "validate_oracles", fake_validate)
    monkeypatch.setattr(module, "get_validation_deadline", lambda: 0 if budget_exhausted else None)
    calls = []

    async def fake_agent(_):
        calls.append("agent")
        agent = SimpleNamespace(
            callback=SimpleNamespace(
                usage_metadata={"model": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
            )
        )
        state = SimpleNamespace(values={"num_steps": 1, "submitted": True, "executed_commands": []})
        return agent, state, []

    async def fake_submit(*args, **kwargs):
        calls.append("submit")

    async def fake_rollback(*args, **kwargs):
        calls.append("rollback")

    monkeypatch.setattr(module, "mitigation_agent_single_run", fake_agent)
    monkeypatch.setattr(module, "manual_submit_tool", fake_submit)
    monkeypatch.setattr(module, "perform_rollback", fake_rollback)
    asyncio.run(module.mitigation_task_main("diagnosis"))
    assert calls == ["agent", "submit"]
    assert observed_rates == [baseline["request_rates"]]
