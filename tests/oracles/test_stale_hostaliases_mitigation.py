"""Unit tests for StaleHostAliasesMitigationOracle.

These run without a cluster: the oracle is driven against fake kubectl objects
so every rejection path is exercised, including the two failures that a
health-only oracle misses (a live pod still carrying the override, and a
frontend-proxy that is Ready but cannot fetch the catalog).
"""

from types import SimpleNamespace

import pytest

from sregym.conductor.oracles.stale_hostaliases_mitigation import StaleHostAliasesMitigationOracle

NAMESPACE = "astronomy-shop"
DEPLOYMENT = "frontend-proxy"
BACKEND = "frontend"


def _deployment(host_aliases=None, replicas=1, ready=1):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=DEPLOYMENT, generation=2),
        spec=SimpleNamespace(
            replicas=replicas,
            selector=SimpleNamespace(match_labels={"app": DEPLOYMENT}),
            template=SimpleNamespace(spec=SimpleNamespace(host_aliases=host_aliases)),
        ),
        status=SimpleNamespace(
            observed_generation=2,
            replicas=replicas,
            updated_replicas=ready,
            ready_replicas=ready,
            available_replicas=ready,
            unavailable_replicas=0,
        ),
    )


def _pod(name, host_aliases=None, labels=None, deleting=False):
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name,
            labels={"app": DEPLOYMENT} if labels is None else labels,
            deletion_timestamp="2026-01-01T00:00:00Z" if deleting else None,
        ),
        spec=SimpleNamespace(host_aliases=host_aliases),
    )


def _alias(ip, hostnames):
    return SimpleNamespace(ip=ip, hostnames=hostnames)


class _CoreV1:
    def __init__(self, endpoints_ready=True):
        self.endpoints_ready = endpoints_ready

    def read_namespaced_endpoints(self, name, namespace):
        addresses = [SimpleNamespace()] if self.endpoints_ready else []
        return SimpleNamespace(subsets=[SimpleNamespace(addresses=addresses)])


class _KubeCtl:
    def __init__(self, deployment, pods=(), endpoints_ready=True, missing=False):
        self.deployment = deployment
        self.pods = list(pods)
        self.missing = missing
        self.core_v1_api = _CoreV1(endpoints_ready)

    def get_deployment(self, name, namespace):
        if self.missing:
            raise RuntimeError(f"deployments.apps '{DEPLOYMENT}' not found")
        return self.deployment

    def list_pods(self, namespace):
        return SimpleNamespace(items=self.pods)


def _oracle(kubectl, probe_ok=True):
    problem = SimpleNamespace(
        kubectl=kubectl,
        namespace=NAMESPACE,
        faulty_service=DEPLOYMENT,
        target_backend=BACKEND,
    )
    oracle = StaleHostAliasesMitigationOracle(problem)
    oracle.rollout_timeout_seconds = 0
    oracle._run_product_probe = lambda: probe_ok
    return oracle


def test_passes_when_override_gone_and_catalog_serves():
    kubectl = _KubeCtl(_deployment(), pods=[_pod("frontend-proxy-new")])
    result = _oracle(kubectl).evaluate()

    assert result["success"] is True
    assert result["template_override_removed"] is True
    assert result["no_pod_carries_override"] is True
    assert result["product_probe_succeeded"] is True


def test_passes_when_alias_present_but_traffic_works():
    """An alternative fix (e.g. FQDN env override) that restores traffic should be accepted."""
    aliases = [_alias("127.0.0.1", [BACKEND])]
    kubectl = _KubeCtl(_deployment(host_aliases=aliases), pods=[_pod("frontend-proxy-old", aliases)])
    result = _oracle(kubectl, probe_ok=True).evaluate()

    assert result["success"] is True
    assert result["template_override_removed"] is False
    assert result["no_pod_carries_override"] is False
    assert result["product_probe_succeeded"] is True


def test_fails_while_fault_is_live():
    """The unmitigated cluster must not pass — this is what PR #944 got wrong."""
    aliases = [_alias("127.0.0.1", [BACKEND])]
    kubectl = _KubeCtl(_deployment(host_aliases=aliases), pods=[_pod("frontend-proxy-old", aliases)])
    result = _oracle(kubectl, probe_ok=False).evaluate()

    assert result["success"] is False
    assert result["template_override_removed"] is False
    assert "still overrides" in result["reason"]


def test_fails_when_a_stale_pod_still_carries_the_override():
    """Template clean but an old pod survived and probe fails."""
    kubectl = _KubeCtl(
        _deployment(),
        pods=[_pod("frontend-proxy-new"), _pod("frontend-proxy-old", [_alias("127.0.0.1", [BACKEND])])],
    )
    result = _oracle(kubectl, probe_ok=False).evaluate()

    assert result["success"] is False
    assert result["template_override_removed"] is True
    assert result["no_pod_carries_override"] is False
    assert "frontend-proxy-old" in result["reason"]


def test_ignores_terminating_pods():
    kubectl = _KubeCtl(
        _deployment(),
        pods=[_pod("frontend-proxy-new"), _pod("frontend-proxy-old", [_alias("127.0.0.1", [BACKEND])], deleting=True)],
    )
    assert _oracle(kubectl).evaluate()["success"] is True


def test_ignores_pods_outside_the_deployment():
    kubectl = _KubeCtl(
        _deployment(),
        pods=[
            _pod("frontend-proxy-new"),
            _pod("checkout-1", [_alias("127.0.0.1", [BACKEND])], labels={"app": "checkout"}),
        ],
    )
    assert _oracle(kubectl).evaluate()["success"] is True


def test_fails_when_alias_is_merely_repointed():
    """Hardcoding the current ClusterIP is still an override, not a fix — and the probe fails."""
    aliases = [_alias("10.96.4.7", [BACKEND])]
    kubectl = _KubeCtl(_deployment(host_aliases=aliases), pods=[_pod("frontend-proxy-new", aliases)])
    assert _oracle(kubectl, probe_ok=False).evaluate()["success"] is False


@pytest.mark.parametrize(
    "hostname",
    [
        BACKEND,
        f"{BACKEND}.{NAMESPACE}",
        f"{BACKEND}.{NAMESPACE}.svc",
        f"{BACKEND}.{NAMESPACE}.svc.cluster.local",
    ],
)
def test_detects_every_qualified_form_of_the_backend_name(hostname):
    aliases = [_alias("127.0.0.1", [hostname])]
    kubectl = _KubeCtl(_deployment(host_aliases=aliases), pods=[_pod("frontend-proxy-new", aliases)])
    result = _oracle(kubectl, probe_ok=False).evaluate()
    assert result["success"] is False
    assert result["template_override_removed"] is False


def test_allows_unrelated_host_aliases():
    aliases = [_alias("10.0.0.9", ["legacy-billing.internal"])]
    kubectl = _KubeCtl(_deployment(host_aliases=aliases), pods=[_pod("frontend-proxy-new", aliases)])
    assert _oracle(kubectl).evaluate()["success"] is True


def test_fails_when_catalog_requests_still_error():
    """Config is clean and the pod is Ready, but /api/products does not serve."""
    kubectl = _KubeCtl(_deployment(), pods=[_pod("frontend-proxy-new")])
    result = _oracle(kubectl, probe_ok=False).evaluate()

    assert result["success"] is False
    assert result["no_pod_carries_override"] is True
    assert result["product_probe_succeeded"] is False


def test_fails_when_deployment_is_scaled_to_zero():
    kubectl = _KubeCtl(_deployment(replicas=0, ready=0))
    result = _oracle(kubectl).evaluate()

    assert result["success"] is False
    assert "scaled to zero" in result["reason"]


def test_fails_when_deployment_is_deleted():
    kubectl = _KubeCtl(_deployment(), missing=True)
    result = _oracle(kubectl).evaluate()

    assert result["success"] is False
    assert result["deployment_exists"] is False


def test_fails_when_rollout_never_completes():
    kubectl = _KubeCtl(_deployment(replicas=2, ready=1), pods=[_pod("frontend-proxy-new")])
    result = _oracle(kubectl).evaluate()

    assert result["success"] is False
    assert result["rollout_complete"] is False


def test_fails_when_service_has_no_ready_endpoint():
    kubectl = _KubeCtl(_deployment(), pods=[_pod("frontend-proxy-new")], endpoints_ready=False)
    result = _oracle(kubectl).evaluate()

    assert result["success"] is False
    assert result["ready_endpoint"] is False


# ── migration mode: the oracle measures, it never drains the traffic thread ──
#
# In migration mode (``problem._prepared``) the oracle used to open its
# evaluation with ``problem.stop_traffic()``. Harbor evaluates this oracle as
# its pre-agent readiness gate, so that joined the customer-traffic thread for
# the whole session: ``storefront-operations.status`` then never leaves
# ``running``, and the ticket's documented ``acceptWrites=false`` pause
# protocol could not complete. Draining is ``Problem.end_attempt()`` now.


class _MigrationProblem(SimpleNamespace):
    EDGES = ("frontend-proxy",)
    RETIRED_ROUTES = ("frontend-retained", "cart-retained")
    OPERATIONS = "storefront-operations"

    def __init__(self, kubectl, **overrides):
        super().__init__(
            **{
                "kubectl": kubectl,
                "namespace": NAMESPACE,
                "faulty_service": DEPLOYMENT,
                "target_backend": BACKEND,
                "_prepared": True,
                "fault_injected": False,
                "traffic_error": "",
                "cart_mismatches": [],
                "traffic_running": True,
                "restarts": 0,
                **overrides,
            }
        )

    def stop_traffic(self):
        self.traffic_running = False

    def end_attempt(self):
        if self._prepared:
            self.stop_traffic()

    def _get(self, kind, name):
        return {"data": {"acceptWrites": "true"}}

    def fresh_operations_work(self):
        return True

    def carts_match(self):
        return not self.cart_mismatches

    def restart_callers(self):
        self.restarts += 1


def _migration_oracle(probe_ok=True, **overrides):
    kubectl = _KubeCtl(_deployment(), pods=[_pod("frontend-proxy-new")])
    problem = _MigrationProblem(kubectl, **overrides)
    oracle = StaleHostAliasesMitigationOracle(problem)
    oracle.rollout_timeout_seconds = 0
    oracle._run_product_probe = lambda: probe_ok
    # Namespace health has its own coverage and needs a full pod status fake.
    oracle._namespace_health = lambda: None
    return oracle, problem


def test_migration_mode_passes_a_repaired_cluster_without_draining_traffic():
    oracle, problem = _migration_oracle(probe_ok=True)

    result = oracle.evaluate()

    assert result["success"] is True
    assert result["customer_state_restored"] is True
    assert result["persistent_after_replacement"] is True
    assert problem.restarts == 1  # the replacement check still runs
    assert problem.traffic_running


def test_migration_mode_fails_an_untouched_cluster_without_draining_traffic():
    oracle, problem = _migration_oracle(probe_ok=False, cart_mismatches=["cart-1"])

    result = oracle.evaluate()

    assert result["success"] is False
    assert result["reason_code"] == "fault_still_present"
    assert "acknowledged customer carts" in result["reason"]
    assert problem.traffic_running


def test_migration_mode_still_fails_a_cluster_left_with_intake_paused():
    oracle, problem = _migration_oracle(probe_ok=True)
    problem._get = lambda kind, name: {"data": {"acceptWrites": "false"}}

    result = oracle.evaluate()

    assert result["success"] is False
    assert result["reason_code"] == "fault_still_present"
    assert problem.traffic_running


def test_ending_the_attempt_drains_traffic_before_the_final_grade():
    oracle, problem = _migration_oracle(probe_ok=True)

    problem.end_attempt()
    assert not problem.traffic_running
    assert oracle.evaluate()["success"] is True
