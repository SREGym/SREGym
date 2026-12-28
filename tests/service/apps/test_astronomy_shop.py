from pathlib import Path
from unittest.mock import Mock, call, patch

import yaml

from sregym.service.apps import astronomy_shop
from sregym.service.apps.astronomy_shop import AstronomyShop
from sregym.service.helm import Helm

CHART = Path(__file__).resolve().parents[3] / "SREGym-applications/astronomy-shop/charts/opentelemetry-demo"


def _app(architectures: set[str]) -> AstronomyShop:
    app = AstronomyShop.__new__(AstronomyShop)
    app.namespace = "astronomy-shop"
    app.logger = Mock()
    app.kubectl = Mock()
    app.kubectl.get_node_architectures.return_value = architectures
    app.helm_configs = {
        "release_name": "astronomy-shop",
        "chart_path": "/tmp/opentelemetry-demo",
        "namespace": "astronomy-shop",
    }
    return app


def test_deploy_registers_chart_repositories_and_applies_arm64_values():
    app = _app({"arm64"})

    with (
        patch.object(astronomy_shop, "is_svelte", return_value=False),
        patch.object(Helm, "add_repo") as add_repo,
        patch.object(Helm, "install") as install,
        patch.object(Helm, "assert_if_deployed"),
    ):
        app.deploy()

    add_repo.assert_has_calls([call(name, url) for name, url in AstronomyShop._HELM_REPOSITORIES.items()])
    extra_args = install.call_args.kwargs["extra_args"]
    assert str(AstronomyShop._VALUES_DIR / "astronomy-shop-arm64.yaml") in extra_args


def test_deploy_does_not_apply_arm64_values_to_x86_cluster():
    app = _app({"amd64"})

    with (
        patch.object(astronomy_shop, "is_svelte", return_value=False),
        patch.object(Helm, "add_repo"),
        patch.object(Helm, "install") as install,
        patch.object(Helm, "assert_if_deployed"),
    ):
        app.deploy()

    extra_args = install.call_args.kwargs["extra_args"]
    assert str(AstronomyShop._VALUES_DIR / "astronomy-shop-arm64.yaml") not in extra_args


def test_svelte_values_override_full_profile_sidecar_settings():
    app = _app({"arm64"})

    with (
        patch.object(astronomy_shop, "is_svelte", return_value=True),
        patch.object(Helm, "add_repo"),
        patch.object(Helm, "install") as install,
        patch.object(Helm, "assert_if_deployed"),
    ):
        app.deploy()

    extra_args = install.call_args.kwargs["extra_args"]
    fixes_values = str(AstronomyShop._VALUES_DIR / "astronomy-shop-fixes.yaml")
    arm64_values = str(AstronomyShop._VALUES_DIR / "astronomy-shop-arm64.yaml")
    svelte_values = str(AstronomyShop._VALUES_DIR / "astronomy-shop-svelte.yaml")
    assert extra_args.index(arm64_values) < extra_args.index(svelte_values)
    assert extra_args.index(fixes_values) < extra_args.index(svelte_values)


def test_full_profile_caps_ui_descriptors_without_increasing_memory():
    values = yaml.safe_load((AstronomyShop._VALUES_DIR / "astronomy-shop-fixes.yaml").read_text())
    ui = values["components"]["flagd"]["sidecarContainers"][0]
    assert ui["name"] == "flagd-ui"
    assert ui["resources"]["limits"]["memory"] == "250Mi"


def test_flagd_service_exposes_ofrep_beside_grpc():
    # The 2.2.0 load-generator evaluates flags over OFREP (port 8016 unless
    # FLAGD_OFREP_PORT says otherwise). The chart keeps the gRPC port under
    # service.port, so the fix adds OFREP through ports and both are rendered.
    fixes = yaml.safe_load((AstronomyShop._VALUES_DIR / "astronomy-shop-fixes.yaml").read_text())
    assert fixes["components"]["flagd"]["ports"] == [{"name": "ofrep", "value": 8016}]
    upstream = yaml.safe_load((CHART / "values.yaml").read_text())
    assert upstream["components"]["flagd"]["service"]["port"] == 8013
    assert "ports" not in upstream["components"]["flagd"]


def test_arm_go_services_have_memory_headroom():
    values = yaml.safe_load((AstronomyShop._VALUES_DIR / "astronomy-shop-arm64.yaml").read_text())
    for name in ("product-catalog", "checkout"):
        service = values["components"][name]
        assert service["resources"]["limits"]["memory"] == "64Mi"
        assert service["envOverrides"] == [{"name": "GOMEMLIMIT", "value": "48MiB"}]


def test_ui_fix_coexists_with_upstream_memory_fixes():
    source = (AstronomyShop._VALUES_DIR / "astronomy-shop-fixes.yaml").read_text()
    # Duplicate YAML mappings silently discard one side of a merge in safe_load.
    root = yaml.compose(source)
    assert sum(key.value == "components" for key, _ in root.value) == 1
    components = yaml.safe_load(source)["components"]
    assert {"flagd", "accounting", "ad", "fraud-detection", "kafka"} <= components.keys()
    assert "@sha256:" in components["accounting"]["imageOverride"]["tag"]
    for name, heap in (("ad", "200m"), ("fraud-detection", "180m")):
        overrides = {env["name"]: env["value"] for env in components[name]["envOverrides"]}
        assert "-javaagent:" in overrides["JAVA_TOOL_OPTIONS"]
        assert f"-Xmx{heap}" in overrides["JAVA_TOOL_OPTIONS"]
        assert "-XX:ActiveProcessorCount=2" in overrides["JAVA_TOOL_OPTIONS"]
        assert components[name]["resources"]["requests"]["memory"] == "300Mi"
        assert components[name]["resources"]["limits"]["memory"] == "512Mi"
    assert components["kafka"]["resources"]["requests"]["memory"] == "600Mi"
    assert components["kafka"]["resources"]["limits"]["memory"] == "1Gi"


def test_valkey_cart_survives_exec_of_valkey_cli_in_its_cgroup():
    # valkey_auth_disruption injects with `kubectl exec ... valkey-cli`; at the
    # chart default of 20Mi the server was OOMKilled and lost the runtime password.
    values = yaml.safe_load((AstronomyShop._VALUES_DIR / "astronomy-shop-fixes.yaml").read_text())
    limit = values["components"]["valkey-cart"]["resources"]["limits"]["memory"]
    assert limit.endswith("Mi") and int(limit[:-2]) >= 64


def test_product_catalog_has_headroom_above_gomemlimit():
    # The chart caps product-catalog at 20Mi with GOMEMLIMIT 16MiB; one run saw
    # an OOMKill that failed /api/products/* with no injected fault behind it.
    values = yaml.safe_load((AstronomyShop._VALUES_DIR / "astronomy-shop-fixes.yaml").read_text())
    limit = values["components"]["product-catalog"]["resources"]["limits"]["memory"]
    assert limit.endswith("Mi") and int(limit[:-2]) >= 64


def test_product_catalog_waits_for_postgresql():
    # product-catalog exits when PostgreSQL is not yet listening on 5432, which
    # gives it restarts on a fresh deployment before any fault is injected.
    values = yaml.safe_load((AstronomyShop._VALUES_DIR / "astronomy-shop-fixes.yaml").read_text())
    (init,) = values["components"]["product-catalog"]["initContainers"]
    assert init["name"] == "wait-for-postgresql"
    assert "nc -z" in init["command"][2] and "postgresql 5432" in init["command"][2]


def test_frontend_proxy_envoy_prefers_ipv4():
    # Envoy's STRICT_DNS default (AUTO, IPv6-first) can walk host search domains
    # on AAAA lookups and dial an unreachable external address (503 UF).
    values = yaml.safe_load((AstronomyShop._VALUES_DIR / "astronomy-shop-fixes.yaml").read_text())
    script = values["components"]["frontend-proxy"]["command"][2]
    assert "dns_lookup_family: V4_PREFERRED" in script
    assert "exec envoy -c envoy.yaml" in script


def test_grafana_sidecar_is_not_chronically_throttled():
    # At the chart's 100m CPU limit the sidecar keeps ContainerCPUThrottling firing.
    values = yaml.safe_load((AstronomyShop._VALUES_DIR / "astronomy-shop-fixes.yaml").read_text())
    resources = values["grafana"]["sidecar"]["resources"]
    assert resources["requests"]["cpu"] == "100m"
    assert resources["limits"]["cpu"] == "1000m"


def test_locust_exporter_sidecar_is_not_chronically_throttled():
    # The sidecar is the only CPU-limited container in the load-generator pod, so
    # it alone decides the pod-scoped ContainerCPUThrottling alert.
    values = yaml.safe_load((AstronomyShop._VALUES_DIR / "astronomy-shop-fixes.yaml").read_text())
    sidecar = values["components"]["load-generator"]["sidecarContainers"][0]
    assert sidecar["name"] == "locust-exporter"
    cpu = sidecar["resources"]["limits"]["cpu"]
    assert cpu.endswith("m") and int(cpu[:-1]) >= 200


def test_busybox_init_containers_reuse_the_node_image():
    # busybox:latest implies imagePullPolicy Always, so every pod start pulled from Docker Hub
    # and a failed pull left pods stuck in Init, hiding the injected fault. A list override
    # replaces the chart's list, so each copied one must match the chart's apart from the
    # pull policy, and a copy the chart has since dropped or changed would quietly revive it.
    upstream = yaml.safe_load((CHART / "values.yaml").read_text())["components"]
    fixes = yaml.safe_load((AstronomyShop._VALUES_DIR / "astronomy-shop-fixes.yaml").read_text())["components"]

    def busybox(components):
        return {
            name
            for name, component in components.items()
            if any(c["image"].startswith("busybox") for c in component.get("initContainers") or [])
        }

    assert busybox(upstream), "the chart no longer has busybox init containers; drop this override"
    assert busybox(upstream) <= busybox(fixes)
    for name in busybox(fixes):
        containers = fixes[name]["initContainers"]
        for c in containers:
            if c["image"].startswith("busybox"):
                assert c["imagePullPolicy"] == "IfNotPresent", name
        if name == "product-catalog":
            continue
        chart = upstream.get(name, {}).get("initContainers")
        assert chart, f"{name}: the chart dropped this init container, drop the override"
        assert containers == [{**c, "imagePullPolicy": "IfNotPresent"} for c in chart], name


def test_postgres_capacity_is_scoped_to_the_requested_deployment():
    for limit in (None, "512Mi"):
        app = _app({"amd64"})
        if limit:
            app.postgres_memory_limit = limit
        with (
            patch.object(astronomy_shop, "is_svelte", return_value=False),
            patch.object(Helm, "add_repo"),
            patch.object(Helm, "install") as install,
            patch.object(Helm, "assert_if_deployed"),
        ):
            app.deploy()

        args = install.call_args.kwargs["extra_args"]
        overrides = [a for a in args if a.startswith("components.postgresql.resources.limits.memory=")]
        assert overrides == (["components.postgresql.resources.limits.memory=512Mi"] if limit else [])
