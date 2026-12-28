import copy
import importlib
import json
import re
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import yaml

from sregym.generators.fault.inject_app import ApplicationFaultInjector
from sregym.generators.images import (
    HOTEL_CORRELATED_FAULT_IMAGE,
    HOTEL_GEO_MISCONFIG_IMAGE,
    STRESS_IMAGE,
    WORKLOAD_IMBALANCE_PROXY_IMAGE,
)
from sregym.generators.workload.blueprint_hotel_work import BHotelWrkWorkloadManager
from sregym.service.agent_visibility_policy import HIDDEN_NAMESPACES
from sregym.service.apps.fleet_cast import FleetCast
from sregym.service.apps.flight_ticket import FlightTicket
from sregym.service.apps.hotel_reservation import HOTEL_RESERVATION_APPLICATION_IMAGE
from sregym.service.apps.social_network import SocialNetwork
from sregym.service.apps.tidb_cluster_operator import TiDBClusterDeployer
from sregym.service.apps.train_ticket import TrainTicket
from sregym.service.container_runner import DEFAULT_AGENT_IMAGE
from sregym.service.helm import Helm

ROOT = Path(__file__).resolve().parents[2]
IMAGES = json.loads((ROOT / "docker/images.lock.json").read_text())


def test_fault_and_stress_helpers_use_the_recorded_releases():
    assert IMAGES["hotel-reservation-1"] == HOTEL_GEO_MISCONFIG_IMAGE
    assert IMAGES["hotel-reservation-2"] == HOTEL_CORRELATED_FAULT_IMAGE
    assert IMAGES["stress"] == STRESS_IMAGE
    assert IMAGES["kube-proxy-1"] == WORKLOAD_IMBALANCE_PROXY_IMAGE


def test_kube_proxy_release_name_does_not_disclose_the_fault():
    assert re.fullmatch(r"ghcr\.io/sregym/kube-proxy:\d{8}\.\d+@sha256:[a-f0-9]{64}", WORKLOAD_IMBALANCE_PROXY_IMAGE)


def test_workload_imbalance_uses_the_multiarch_proxy_release():
    module = importlib.import_module("sregym.conductor.problems.workload_imbalance")
    with (
        patch.object(
            module, "AstronomyShop", return_value=Mock(namespace="astronomy-shop", description="Astronomy Shop")
        ),
        patch.object(module, "KubeCtl"),
        patch.object(module, "LLMAsAJudgeOracle"),
        patch.object(module, "VirtualizationFaultInjector") as injector,
        patch.object(module.time, "sleep"),
    ):
        problem = module.WorkloadImbalance()
        problem.inject_fault()
    injector.return_value.inject_daemon_set_image_replacement.assert_called_once_with(
        daemon_set_name="kube-proxy", new_image=IMAGES["kube-proxy-1"]
    )


@pytest.mark.parametrize("image", [HOTEL_GEO_MISCONFIG_IMAGE, HOTEL_CORRELATED_FAULT_IMAGE])
def test_hotel_image_names_do_not_disclose_the_injected_fault(image):
    # The agent can inspect image references. Use the normal application
    # repository and an ordinary numbered release, not a diagnosis in the name.
    assert re.fullmatch(r"ghcr\.io/sregym/hotel-reservation:\d{8}\.\d+@sha256:[a-f0-9]{64}", image)
    assert image != HOTEL_RESERVATION_APPLICATION_IMAGE


@pytest.mark.parametrize(
    "module_name,class_name,image",
    [
        ("misconfig_app", "MisconfigAppHotelRes", HOTEL_GEO_MISCONFIG_IMAGE),
        ("faulty_image_correlated", "FaultyImageCorrelated", HOTEL_CORRELATED_FAULT_IMAGE),
    ],
)
def test_fault_oracle_tracks_the_same_image_as_injection(module_name, class_name, image):
    module = importlib.import_module(f"sregym.conductor.problems.{module_name}")
    with (
        patch.object(module, "HotelReservation", return_value=Mock(namespace="hotel-reservation")),
        patch.object(module, "KubeCtl"),
        patch.object(module, "LLMAsAJudgeOracle"),
        patch.object(module, "ApplicationFaultInjector") as injector,
    ):
        problem = getattr(module, class_name)()
        assert problem.mitigation_oracle.actual_images == dict.fromkeys(problem.faulty_service, image)
        assert image in problem.root_cause
        problem.inject_fault()
        if module_name == "faulty_image_correlated":
            calls = injector.return_value.inject_incorrect_image.call_args_list
            assert len(calls) == len(problem.faulty_service)
            assert all(call.kwargs["bad_image"] == image for call in calls)
        else:
            injector.return_value._inject.assert_called_once_with(fault_type="misconfig_app", microservices=["geo"])


def test_geo_injection_and_recovery_do_not_change_sidecar_images():
    geo = SimpleNamespace(name="hotel-reserv-geo", image=HOTEL_RESERVATION_APPLICATION_IMAGE)
    sidecar = SimpleNamespace(name="sidecar", image="sidecar:v1")
    deployment = SimpleNamespace(
        spec=SimpleNamespace(template=SimpleNamespace(spec=SimpleNamespace(containers=[geo, sidecar])))
    )
    with patch("sregym.generators.fault.inject_app.KubeCtl"), patch("sregym.generators.fault.inject_app.time.sleep"):
        injector = ApplicationFaultInjector(namespace="hotel-reservation")
        injector.kubectl.get_deployment.return_value = deployment
        injector.inject_misconfig_app(["geo"])
        assert geo.image == HOTEL_GEO_MISCONFIG_IMAGE
        assert sidecar.image == "sidecar:v1"
        injector.recover_misconfig_app(["geo"])
        assert geo.image == HOTEL_RESERVATION_APPLICATION_IMAGE
        assert sidecar.image == "sidecar:v1"


def test_blueprint_cpu_stress_daemonset_preserves_its_command():
    workload = BHotelWrkWorkloadManager.__new__(BHotelWrkWorkloadManager)
    workload.namespace = "blueprint-hotel-reservation"
    with (
        patch("sregym.generators.workload.blueprint_hotel_work.client.AppsV1Api") as api,
        patch("sregym.generators.workload.blueprint_hotel_work.client.CoreV1Api"),
    ):
        workload._deploy_cpu_stress_daemonset()
    body = api.return_value.create_namespaced_daemon_set.call_args.kwargs["body"]
    assert body["spec"]["template"]["spec"]["containers"] == [
        {"name": "stress", "image": STRESS_IMAGE, "command": ["/bin/sh", "-c"], "args": ["stress --cpu $(nproc)"]}
    ]


def test_blueprint_cpu_stress_daemonset_runs_in_a_hidden_namespace():
    workload = BHotelWrkWorkloadManager.__new__(BHotelWrkWorkloadManager)
    workload.namespace = "blueprint-hotel-reservation"
    with (
        patch("sregym.generators.workload.blueprint_hotel_work.client.AppsV1Api") as apps,
        patch("sregym.generators.workload.blueprint_hotel_work.client.CoreV1Api") as core,
    ):
        workload._deploy_cpu_stress_daemonset()
        workload._delete_cpu_stress_daemonset()
    created = apps.return_value.create_namespaced_daemon_set.call_args.kwargs
    assert created["namespace"] in HIDDEN_NAMESPACES
    assert created["body"]["metadata"]["namespace"] == created["namespace"]
    assert core.return_value.create_namespace.call_args.kwargs["body"].metadata.name == created["namespace"]
    for call in apps.return_value.delete_namespaced_daemon_set.call_args_list:
        assert call.kwargs["namespace"] == created["namespace"]


def test_hotel_manifests_and_recovery_use_the_published_image():
    assert IMAGES["hotel-reservation"] == HOTEL_RESERVATION_APPLICATION_IMAGE
    references = []
    for path in (ROOT / "SREGym-applications/hotelReservation/kubernetes").rglob("*.yaml"):
        document = yaml.safe_load(path.read_text())
        if document.get("kind") != "Deployment":
            continue
        for container in document["spec"]["template"]["spec"]["containers"]:
            if "hotel-reservation" in container["image"]:
                references.append(container["image"])
    assert references == [IMAGES["hotel-reservation"]] * 8


def test_social_network_chart_uses_published_images():
    with patch("sregym.service.apps.social_network.KubeCtl"):
        app = SocialNetwork()
    rendered = subprocess.run(
        [
            "helm",
            "template",
            app.helm_configs["release_name"],
            app.helm_configs["chart_path"],
            "--namespace",
            app.namespace,
            "-f",
            app.helm_configs["values_file"],
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout
    services = 0
    tracing_configs = 0
    for manifest in yaml.safe_load_all(rendered):
        if manifest and manifest.get("kind") == "ConfigMap":
            for filename, content in manifest.get("data", {}).items():
                if filename in {"jaeger-config.json", "jaeger-config.yml"}:
                    config = yaml.safe_load(content)
                    assert config["reporter"]["localAgentHostPort"] == "otel-collector.observe.svc.cluster.local:6831"
                    tracing_configs += 1
        if not manifest or manifest.get("kind") != "Deployment":
            continue
        name = manifest["metadata"]["name"]
        if name.endswith("-service") or name in {"nginx-thrift", "media-frontend"}:
            container = manifest["spec"]["template"]["spec"]["containers"][0]
            target = {"nginx-thrift": "openresty-thrift", "media-frontend": "media-frontend"}.get(
                name, "social-network"
            )
            assert container["image"] == IMAGES[target], name
            services += 1
    assert services == 13
    assert tracing_configs == 18


def test_social_deploy_does_not_switch_images_or_accumulate_overrides():
    app = SocialNetwork.__new__(SocialNetwork)
    app.create_namespace = Mock()
    app.create_tls_secret = Mock()
    app.kubectl = Mock()
    app.helm_configs = {"namespace": "social-network", "extra_args": ["--wait"]}
    with patch.object(Helm, "install") as install, patch.object(Helm, "assert_if_deployed"):
        app.deploy()
        app.deploy()
    assert app.helm_configs["extra_args"] == ["--wait"]
    assert install.call_count == 2
    app.kubectl.get_node_architectures.assert_not_called()


@pytest.mark.parametrize("operation,mode", [("inject", "requireTLS"), ("recover", "disabled")])
def test_social_tls_fault_preserves_the_application_image_values(operation, mode):
    from sregym.generators.fault.inject_virtual import VirtualizationFaultInjector

    with (
        patch("sregym.generators.fault.inject_virtual.KubeCtl"),
        patch("sregym.service.apps.social_network.KubeCtl"),
        patch.object(Helm, "upgrade") as upgrade,
    ):
        app = SocialNetwork()
        injector = VirtualizationFaultInjector(namespace=app.namespace)
        injector.kubectl.list_pods.return_value.items = []
        getattr(injector, f"{operation}_auth_miss_mongodb")(["url-shorten-mongodb"])

    values = upgrade.call_args.kwargs
    assert Path(values["values_file"]) == Path(app.helm_configs["values_file"])
    assert values["set_values"]["url-shorten-mongodb.tls.mode"] == mode


def test_locust_image_override_preserves_the_complete_upstream_sidecar():
    upstream = yaml.safe_load(
        (ROOT / "SREGym-applications/astronomy-shop/charts/opentelemetry-demo/values.yaml").read_text()
    )
    fixes = yaml.safe_load((ROOT / "sregym/service/apps/values/astronomy-shop-fixes.yaml").read_text())
    expected = copy.deepcopy(upstream["components"]["load-generator"]["sidecarContainers"])
    actual = fixes["components"]["load-generator"]["sidecarContainers"]
    assert len(actual) == len(expected) == 1
    image = actual[0]["imageOverride"]
    assert f"{image['repository']}:{image['tag']}" == IMAGES["locust-exporter"]
    expected[0]["imageOverride"] = image
    # The CPU limit is raised on purpose (see test_astronomy_shop.py); every
    # other field must still match upstream.
    expected[0]["resources"]["limits"]["cpu"] = actual[0]["resources"]["limits"]["cpu"]
    assert actual == expected


def test_workload_node_and_agent_use_the_recorded_releases():
    workload = yaml.safe_load((ROOT / "sregym/generators/workload/wrk-job-template.yaml").read_text())
    assert workload["spec"]["template"]["spec"]["containers"][0]["image"] == IMAGES["wrk2"]
    assert IMAGES["agent-base"] == DEFAULT_AGENT_IMAGE
    config = yaml.safe_load((ROOT / "kind/kind-config.yaml").read_text())
    assert [node["image"] for node in config["nodes"]] == [IMAGES["kind-node"]] * 4


def test_mcp_server_uses_the_recorded_release():
    config = yaml.safe_load((ROOT / "mcp_server/k8s/kustomization.yaml").read_text())
    image = next(image for image in config["images"] if image["name"] == "sregym")
    assert f"{image['newName']}:{image['newTag']}@{image['digest']}" == IMAGES["sregym-mcp"]


def test_fleetcast_loads_the_published_backend_override():
    with patch("sregym.service.apps.fleet_cast.KubeCtl"), patch.object(FleetCast, "create_namespace"):
        app = FleetCast()
    values = yaml.safe_load(Path(app.helm_configs["values_file"]).read_text())
    image = values["backend"]["image"]
    assert f"{image['repository']}:{image['tag']}" == IMAGES["fleetcast-backend"]


def test_helm_install_passes_the_image_override_file_to_helm():
    process = Mock(returncode=0)
    process.communicate.return_value = (b"installed", b"")
    values_file = "/project with spaces/values/images.yaml"
    with patch("sregym.service.helm.subprocess.Popen", return_value=process) as popen:
        Helm.install(
            release_name="test",
            chart_path="example/chart",
            namespace="test",
            remote_chart=True,
            values_file=values_file,
            extra_args=["--wait"],
        )
    command = shlex.split(popen.call_args.args[0])
    assert command[command.index("-f") + 1] == values_file
    assert command[-1] == "--wait"


def test_tidb_uses_matching_vendored_chart_without_a_repository_lookup():
    deployer = TiDBClusterDeployer(ROOT / "sregym/service/metadata/tidb_metadata.json")
    assert Path(deployer.operator_chart) == ROOT / "SREGym-applications/FleetCast/tidb-operator"
    with patch.object(deployer, "run_cmd") as run, patch.object(Helm, "add_repo") as add_repo:
        deployer.install_operator_with_values()
    add_repo.assert_not_called()
    assert deployer.operator_chart in run.call_args.args[0]


def test_tidb_cluster_uses_a_multiarch_helper_image():
    deployer = TiDBClusterDeployer(ROOT / "sregym/service/metadata/tidb_metadata.json")
    applied = {}

    def run_cmd(cmd):
        if cmd.startswith("kubectl apply -f ") and " -n " in cmd:
            applied.update(yaml.safe_load(Path(cmd.split()[3]).read_text()))

    with patch.object(deployer, "run_cmd", side_effect=run_cmd):
        deployer.deploy_tidb_cluster()
    assert applied["kind"] == "TidbCluster"
    assert applied["spec"]["helper"]["image"] == "busybox:1.36"
    assert applied["spec"]["tikv"] == yaml.safe_load(Path(deployer.cluster_config_path).read_text())["spec"]["tikv"]


def test_tidb_does_not_substitute_a_different_operator_version():
    deployer = TiDBClusterDeployer(ROOT / "sregym/service/metadata/tidb-with-operator.json")
    assert deployer.operator_version == "v1.6.0"
    assert deployer.operator_chart == "pingcap/tidb-operator"


def test_flight_ticket_loads_all_three_published_job_images():
    with patch("sregym.service.apps.flight_ticket.KubeCtl"), patch.object(FlightTicket, "create_namespace"):
        app = FlightTicket()
    values = yaml.safe_load(Path(app.helm_configs["values_file"]).read_text())
    assert values["jobs"] == {
        "deployActions": {"image": IMAGES["flight-ticket-action-deployer"]},
        "populateRedis": {"image": IMAGES["flight-ticket-populate-redis"]},
        "loadGenerator": {"image": IMAGES["flight-ticket-load-generator"]},
    }


def test_train_ticket_uses_the_same_multiarch_locust_exporter():
    documents = yaml.safe_load_all((ROOT / "sregym/resources/trainticket/locust-deployment.yaml").read_text())
    deployment = next(doc for doc in documents if doc["kind"] == "Deployment")
    exporter = next(c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "locust-exporter")
    assert exporter["image"] == IMAGES["locust-exporter"]


def test_train_ticket_loads_the_published_installer():
    with patch("sregym.service.apps.train_ticket.KubeCtl"):
        app = TrainTicket()
    values = yaml.safe_load(Path(app.helm_configs["values_file"]).read_text())
    assert values == {"job": {"image": IMAGES["train-ticket-deploy"]}}
