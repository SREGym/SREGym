"""An SLO repair must hand the application back as it was found.

The SLO oracle grades what the application's users see, so a repair that meets
it by rewriting the application rather than restoring it looked the same as one
that restored it. ``timeline_redis_acl_key_restriction_social_network`` is the
case that motivated this: its fault lives in a Redis ACL and in no manifest, so
nothing in Kubernetes records whether the key access the agent leaves behind is
the key access it was given.
"""

from types import SimpleNamespace

import pytest

from sregym.chaos import pristine, protected, slo
from sregym.conductor.oracles.slo_oracle import SLOMitigationOracle

PRE_FAULT = {
    "ConfigMap/redis-config": "cm-original",
    "Deployment/home-timeline-service/pod": "pod-original",
    "RedisACL/home-timeline-redis": "acl-allkeys",
}
HANDOVER = {**PRE_FAULT, "RedisACL/home-timeline-redis": "acl-timeline-only"}


def healthy_rounds(window_s, **changes):
    rounds = [
        slo.RoundStats(**{"time": t, "requests": 3000, "duration_s": 30, "p99_ms": 10, **changes})
        for t in range(0, int(window_s), 31)
    ]
    return slo.MeasurementWindow(rounds, start=0, duration_s=window_s, round_interval_s=31, elapsed_s=window_s + 31)


@pytest.fixture
def healthy(monkeypatch):
    monkeypatch.setattr(protected, "snapshot", lambda _: {})
    monkeypatch.setattr(slo, "collect_rounds", lambda app, window_s, **kwargs: healthy_rounds(window_s))


def build(monkeypatch, states, armed=True):
    """An oracle whose application state reads back `states`, one per snapshot."""
    taken = iter(states)
    monkeypatch.setattr(pristine, "snapshot", lambda namespace, **kwargs: next(taken))
    app = SimpleNamespace(namespace="social-network", wrk=SimpleNamespace(wrk=SimpleNamespace(rate=100, duration=30)))
    return SLOMitigationOracle(
        SimpleNamespace(app=app),
        buffer_seconds=0,
        restore_to_pristine={"redis_deployments": ("home-timeline-redis",)} if armed else None,
    )


def graded(oracle):
    oracle.capture_baseline()
    oracle.capture_handover()
    return oracle.evaluate()


def test_a_repair_that_restores_the_access_policy_passes(healthy, monkeypatch):
    oracle = build(monkeypatch, [PRE_FAULT, HANDOVER, PRE_FAULT])

    assert graded(oracle)["success"] is True
    assert oracle.handover_drift == ["RedisACL/home-timeline-redis"]


def test_meeting_the_slo_without_putting_the_access_policy_back_fails(healthy, monkeypatch):
    """Widening the ACL past what it was serves every request and is not a repair."""
    widened = {**PRE_FAULT, "RedisACL/home-timeline-redis": "acl-allkeys-plus-a-new-user"}
    result = graded(build(monkeypatch, [PRE_FAULT, HANDOVER, widened]))

    assert result["success"] is False
    assert result["reason"] == "application_state_not_restored"
    assert result["detail"]["pristine"]["unrepaired"] == ["RedisACL/home-timeline-redis"]
    assert result["detail"]["pristine"]["introduced"] == []
    # The SLO verdict it was graded against is still in the record.
    assert result["detail"]["window"]["rounds"] > 0


def test_damage_the_incident_did_not_do_is_charged_to_the_agent(healthy, monkeypatch):
    rewritten = {
        "ConfigMap/redis-config": "cm-rewritten",
        "Deployment/home-timeline-service/pod": "pod-original",
        "RedisACL/home-timeline-redis": "acl-allkeys",
    }
    result = graded(build(monkeypatch, [PRE_FAULT, HANDOVER, rewritten]))

    assert result["reason"] == "application_state_not_restored"
    assert result["detail"]["pristine"]["introduced"] == ["ConfigMap/redis-config"]
    assert result["detail"]["pristine"]["unrepaired"] == []


def test_a_deleted_object_counts_as_drift(healthy, monkeypatch):
    without_configmap = {k: v for k, v in PRE_FAULT.items() if k != "ConfigMap/redis-config"}
    result = graded(build(monkeypatch, [PRE_FAULT, HANDOVER, without_configmap]))

    assert result["reason"] == "application_state_not_restored"
    assert result["detail"]["pristine"]["introduced"] == ["ConfigMap/redis-config"]


def test_a_bundle_that_does_not_arm_the_check_is_graded_as_before(healthy, monkeypatch):
    """The other SLO bundles must be unaffected: no snapshot is even taken."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("an unarmed bundle must not read the application state")

    monkeypatch.setattr(pristine, "snapshot", refuse)
    oracle = build(monkeypatch, [], armed=False)
    monkeypatch.setattr(pristine, "snapshot", refuse)

    assert graded(oracle)["success"] is True


def test_an_unreadable_handover_grades_the_slo_alone_instead_of_aborting(healthy, monkeypatch):
    calls = {"n": 0}

    def snapshot(namespace, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return PRE_FAULT
        raise RuntimeError("redis-cli: pod is terminating")

    monkeypatch.setattr(pristine, "snapshot", snapshot)
    app = SimpleNamespace(namespace="social-network", wrk=SimpleNamespace(wrk=SimpleNamespace(rate=100, duration=30)))
    oracle = SLOMitigationOracle(
        SimpleNamespace(app=app), buffer_seconds=0, restore_to_pristine={"redis_deployments": ()}
    )

    assert graded(oracle)["success"] is True
    assert oracle.pristine_before is None


def test_a_state_read_that_fails_only_at_grading_is_not_the_agent_s_fault(healthy, monkeypatch):
    calls = {"n": 0}

    def snapshot(namespace, **kwargs):
        calls["n"] += 1
        if calls["n"] <= 2:
            return PRE_FAULT
        raise RuntimeError("connection refused")

    monkeypatch.setattr(pristine, "snapshot", snapshot)
    app = SimpleNamespace(namespace="social-network", wrk=SimpleNamespace(wrk=SimpleNamespace(rate=100, duration=30)))
    oracle = SLOMitigationOracle(
        SimpleNamespace(app=app), buffer_seconds=0, restore_to_pristine={"redis_deployments": ()}
    )
    result = graded(oracle)

    assert result["success"] is False
    assert result["reason"] == "application_state_unreadable"
    assert SLOMitigationOracle._failure_classes()["application_state_unreadable"] == "ambiguous"
