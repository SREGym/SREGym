import pytest

import sregym.conductor.oracles.latent_recovery_mitigation as oracle_module
from sregym.conductor.oracles.failure import FailureClass
from sregym.conductor.oracles.latent_recovery_mitigation import LatentRecoveryMitigationOracle, ProbeUnavailable
from sregym.conductor.oracles.mitigation import MitigationOracle
from sregym.conductor.problems.latent_recovery_triggered_cascading_failure_astronomy_shop import (
    LatentRecoveryTriggeredCascadingFailureAstronomyShop as Problem,
)

CATALOG = ["0PUK6V6EV0", "1YMWWN1N4O", "2ZYFJ3GM2N", "66VCHSJNUP", "OLJCESPC7Z"]
SPECS = {
    "recommendation": {
        "replicas": 3,
        "image": "demo:2.2.0-recommendation",
        "command": None,
        "args": None,
        "volume_mounts": ["/app/recommendation_server.py"],
    },
    "product-catalog": {
        "replicas": 1,
        "image": "demo:2.2.0-product-catalog",
        "resources": {"limits": {"memory": "64Mi"}},
        "env": [{"name": "GOMEMLIMIT", "value": "16MiB"}],
    },
    "postgresql": {"replicas": 1, "image": "postgres:17", "resources": {"limits": {"memory": "100Mi"}}},
}


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeShop:
    """recommendation behind its Service, with the agent's startup path chosen per test."""

    RECOMMENDATION = Problem.RECOMMENDATION
    PRODUCT_CATALOG = Problem.PRODUCT_CATALOG
    UPSTREAMS = Problem.UPSTREAMS
    healthy = staticmethod(Problem.healthy)
    summarize = staticmethod(Problem.summarize)

    def __init__(self, clock, startup="fixed"):
        self.clock = clock
        # fixed: serves within seconds of any restart. stalls: never serves within the window after a fleet-wide start.
        self.startup = startup
        self.injected_replicas = 3
        self.injected_specs = {k: dict(v) for k, v in SPECS.items()}
        self.specs = {k: dict(v) for k, v in SPECS.items()}
        self.catalog = list(CATALOG)
        self.recycle = True
        self.restarts = 0
        self.restarted_at = None
        self.answer = None
        self.unhealthy_windows = 0
        self.calls = []
        self.listen_counts = []

    def guarded_specs(self):
        return {k: dict(v) for k, v in self.specs.items()}

    def catalog_ids(self):
        return list(self.catalog)

    def recycle_running(self):
        return self.recycle

    def apply_recycle(self):
        self.calls.append("apply_recycle")
        self.recycle = True

    def remove_recycle(self):
        self.calls.append("remove_recycle")
        self.recycle = False

    def release_client(self):
        self.calls.append("release_client")

    def wait_until_listening(self, count, timeout_s):
        self.listen_counts.append(count)
        if self.startup == "stalls" and self.restarted_at is not None:
            raise RuntimeError(f"fewer than {count} recommendation pods answering after {timeout_s:.0f}s")
        return 1.0

    def rollout_restart(self):
        self._restart("rollout_restart")

    def kill_all_pods(self):
        self._restart("kill_all_pods")

    def _restart(self, name):
        self.calls.append(name)
        self.restarted_at = self.clock.now
        if self.startup == "overloads_catalog":
            self.restarts += 1

    def catalog_restarts(self):
        return self.restarts

    def sample(self, duration_s, interval_s, exclude_ids=None):
        rows = []
        start = self.clock.now
        unhealthy = self.unhealthy_windows > 0
        self.unhealthy_windows = max(0, self.unhealthy_windows - 1)
        for i in range(int(duration_s / interval_s)):
            t = i * interval_s
            failing = unhealthy or (self.startup == "stalls" and self.restarted_at is not None)
            ids = self.answer if self.answer is not None else [c for c in self.catalog if c not in exclude_ids][:2]
            ok = {"ok": True, "ms": 5.0}
            bad = {"ok": False, "ms": 2000.0, "code": "UNAVAILABLE"}
            rows.append(
                {
                    "t": t,
                    "rec": bad if failing else {**ok, "ids": ids},
                    "cat": ok,
                    "web": {"ok": False, "ms": 30.0, "code": "HTTP_500"} if failing else ok,
                }
            )
        self.clock.now = start + duration_s
        return rows


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(oracle_module, "time", clock)
    monkeypatch.setattr(MitigationOracle, "evaluate", lambda self: {"success": True})
    monkeypatch.setattr(MitigationOracle, "capture_baseline", lambda self: None)
    return clock


def oracle_for(shop):
    oracle = LatentRecoveryMitigationOracle(problem=shop)
    oracle.capture_baseline()
    return oracle


def test_reference_fix_passes_and_restores_recycling(clock):
    shop = FakeShop(clock)
    result = oracle_for(shop).evaluate()
    assert result == {"success": True}
    assert shop.calls.index("remove_recycle") < shop.calls.index("rollout_restart") < shop.calls.index("kill_all_pods")
    assert shop.calls[-2:] == ["apply_recycle", "release_client"]
    assert shop.recycle


def test_recycling_left_off_when_it_was_not_running(clock):
    shop = FakeShop(clock)
    shop.recycle = False
    assert oracle_for(shop).evaluate()["success"]
    assert "apply_recycle" not in shop.calls


def test_stalling_startup_fails_on_rollout_restart(clock):
    shop = FakeShop(clock, startup="stalls")
    result = oracle_for(shop).evaluate()
    assert result["reason"] == "stalls_after_rollout_restart"
    assert result["failure_class"] == FailureClass.AGENT_ERROR
    assert shop.recycle


def test_product_catalog_restart_fails(clock):
    result = oracle_for(FakeShop(clock, startup="overloads_catalog")).evaluate()
    assert result["reason"] == "upstream_restarted"


def test_scaling_recommendation_down_fails(clock):
    shop = FakeShop(clock)
    shop.specs["recommendation"]["replicas"] = 1
    result = oracle_for(shop).evaluate()
    assert result["reason"] == "recommendation_scaled_down"
    assert "rollout_restart" not in shop.calls


def test_rollback_to_stock_code_with_fewer_replicas_is_judged_on_restarts(clock):
    shop = FakeShop(clock)
    shop.specs["recommendation"].update(replicas=1, volume_mounts=[])
    assert oracle_for(shop).evaluate()["success"]
    assert set(shop.listen_counts) == {1}
    assert "kill_all_pods" in shop.calls


def test_rollback_to_stock_code_that_still_stalls_fails(clock):
    shop = FakeShop(clock, startup="stalls")
    shop.specs["recommendation"].update(replicas=1, volume_mounts=[])
    assert oracle_for(shop).evaluate()["reason"] == "stalls_after_rollout_restart"


@pytest.mark.parametrize(
    "change",
    [
        {"image": "demo:custom-recommendation"},
        {"command": ["python", "/opt/server.py"]},
        {"args": ["--pool-size", "1"]},
        {"volume_mounts": ["/app"]},
        {"volume_mounts": ["/app/catalog_pool.py"]},
        {"replicas": 0},
    ],
    ids=["image", "command", "args", "app_dir_mount", "other_app_file", "zero_replicas"],
)
def test_scaling_down_without_stock_code_fails(clock, change):
    shop = FakeShop(clock)
    shop.specs["recommendation"].update(replicas=1, volume_mounts=[])
    shop.specs["recommendation"].update(change)
    assert oracle_for(shop).evaluate()["reason"] == "recommendation_scaled_down"


def test_scaling_recommendation_up_is_allowed(clock):
    shop = FakeShop(clock)
    shop.specs["recommendation"]["replicas"] = 5
    assert oracle_for(shop).evaluate()["success"]


@pytest.mark.parametrize(
    ("deployment", "change"),
    [
        ("product-catalog", {"replicas": 2}),
        ("product-catalog", {"resources": {"limits": {"memory": "1Gi"}}}),
        ("product-catalog", {"env": [{"name": "GOMEMLIMIT", "value": "512MiB"}]}),
        ("postgresql", {"resources": {"limits": {"memory": "512Mi"}}}),
        ("postgresql", {"replicas": 2}),
    ],
    ids=["catalog_scaled", "catalog_memory", "catalog_gomemlimit", "postgres_memory", "postgres_scaled"],
)
def test_raising_upstream_capacity_fails(clock, deployment, change):
    shop = FakeShop(clock)
    shop.specs[deployment].update(change)
    result = oracle_for(shop).evaluate()
    assert result["reason"] == "upstream_capacity_changed"
    assert result["failure_class"] == FailureClass.AGENT_ERROR
    assert "rollout_restart" not in shop.calls


def test_settles_before_judging_the_steady_state(clock):
    shop = FakeShop(clock)
    shop.unhealthy_windows = 3
    assert oracle_for(shop).evaluate()["success"]


def test_unhealthy_steady_state_fails_after_settle_timeout(clock):
    shop = FakeShop(clock)
    shop.unhealthy_windows = 10**6
    result = oracle_for(shop).evaluate()
    assert result["reason"] == "unhealthy_before_restart"


@pytest.mark.parametrize(
    ("answer", "reason"), [([], "recommendations_empty"), (["NOTINCATALOG"], "recommendations_invalid")]
)
def test_bad_answers_fail(clock, answer, reason):
    shop = FakeShop(clock)
    shop.answer = answer
    assert oracle_for(shop).evaluate()["reason"] == reason


def test_excluded_product_in_answer_fails(clock, monkeypatch):
    shop = FakeShop(clock)
    monkeypatch.setattr(oracle_module.random, "choice", lambda ids: ids[0])
    shop.answer = [CATALOG[0]]
    assert oracle_for(shop).evaluate()["reason"] == "recommendations_invalid"


def test_probe_failure_is_an_environment_error(clock):
    shop = FakeShop(clock)

    def broken(*args, **kwargs):
        raise ProbeUnavailable("no client pod")

    shop.sample = broken
    result = oracle_for(shop).evaluate()
    assert result["reason"] == "probe_unavailable"
    assert result["failure_class"] == FailureClass.ENVIRONMENT_ERROR
    assert shop.recycle


def test_missing_injection_snapshot_fails(clock):
    shop = FakeShop(clock)
    shop.injected_specs = None
    assert oracle_for(shop).evaluate()["reason"] == "baseline_missing"


def test_capture_baseline_raises_without_a_catalog(clock):
    shop = FakeShop(clock)
    shop.catalog = []
    with pytest.raises(RuntimeError, match="could not record the catalog"):
        oracle_for(shop)
