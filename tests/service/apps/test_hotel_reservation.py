from pathlib import Path

import yaml

from sregym.service.apps.hotel_reservation import HotelReservation


def test_tracing_uses_the_central_collector_without_changing_source(offline_kubectl):
    app = HotelReservation()
    source = {
        path.relative_to(app.k8s_deploy_path): path.read_text() for path in Path(app.k8s_deploy_path).rglob("*.yaml")
    }
    traced = set()
    with app._rendered_deployment_configs() as rendered_path:
        for relative, original in source.items():
            expected = yaml.safe_load(original)
            actual = yaml.safe_load((rendered_path / relative).read_text())
            name = expected.get("metadata", {}).get("name")
            if expected.get("kind") == "Deployment" and name in app.services:
                container = expected["spec"]["template"]["spec"]["containers"][0]
                container["args"] = ["-jaegeraddr", "otel-collector.observe.svc.cluster.local:6831"]
                traced.add(name)
            assert actual == expected

    assert traced == app.services
    assert not rendered_path.exists()
    assert all((Path(app.k8s_deploy_path) / path).read_text() == content for path, content in source.items())


def test_standard_rate_policy_has_headroom_above_the_default_workload(offline_kubectl):
    app = HotelReservation()
    deployment_path = Path(app.k8s_deploy_path) / "rate" / "rate-deployment.yaml"
    deployment = yaml.safe_load(deployment_path.read_text())
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    env = {item["name"]: item["value"] for item in container["env"]}

    assert env["RATE_BACKEND_QPS_LIMIT"] == "500"


def test_deployment_env_overrides_are_rendered_without_changing_source(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    deployment_path = source / "rate.yaml"
    original = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: rate
spec:
  template:
    spec:
      containers:
        - name: hotel-reserv-rate
          command: [rate]
          args: ["-consuladdr", "consul:8500"]
          env:
            - name: JAEGER_SAMPLE_RATIO
              value: \"1\"
            - name: RATE_BACKEND_QPS_LIMIT
              value: \"500\"
"""
    deployment_path.write_text(original)

    app = HotelReservation.__new__(HotelReservation)
    app.k8s_deploy_path = source
    app.deployment_env_overrides = {
        "rate": {
            "hotel-reserv-rate": {
                "RATE_BACKEND_QPS_LIMIT": "20",
                "RATE_QUEUE_CAPACITY": "256",
            }
        }
    }

    with app._rendered_deployment_configs() as rendered_path:
        rendered = yaml.safe_load((Path(rendered_path) / "rate.yaml").read_text())
        env = rendered["spec"]["template"]["spec"]["containers"][0]["env"]
        assert {item["name"]: item["value"] for item in env} == {
            "JAEGER_SAMPLE_RATIO": "1",
            "RATE_BACKEND_QPS_LIMIT": "20",
            "RATE_QUEUE_CAPACITY": "256",
        }
        assert rendered["spec"]["template"]["spec"]["containers"][0]["args"] == [
            "-consuladdr",
            "consul:8500",
            "-jaegeraddr",
            "otel-collector.observe.svc.cluster.local:6831",
        ]

    assert deployment_path.read_text() == original


def test_deployment_env_overrides_reject_unknown_targets(tmp_path):
    app = HotelReservation.__new__(HotelReservation)
    app.k8s_deploy_path = tmp_path
    app.deployment_env_overrides = {"missing": {"container": {"SETTING": "value"}}}

    try:
        with app._rendered_deployment_configs():
            pass
    except RuntimeError as exc:
        assert "deployment/missing:container" in str(exc)
    else:
        raise AssertionError("missing override target was accepted")


def test_deploy_puts_no_fault_script_configmap_or_mount_in_the_cluster(offline_kubectl, monkeypatch):
    """The deployed namespace must not tell the agent that faults are planted scripts.

    ``failure-admin-{geo,rate}`` used to be created on every deploy and mounted
    at ``/scripts`` in the two MongoDB pods, holding ``remove-admin-mongo.sh``
    and the matching revoke/mitigate scripts. Agents read them and learned the
    shape of the benchmark rather than anything about the incident.
    """
    app = HotelReservation()
    configmaps: dict[str, dict] = {}
    commands: list[str] = []
    rendered: dict[str, str] = {}

    monkeypatch.setattr(app, "create_namespace", lambda: None)
    monkeypatch.setattr(
        app.kubectl,
        "create_or_update_configmap",
        lambda name, namespace, data: configmaps.__setitem__(name, data),
    )
    monkeypatch.setattr(
        app.kubectl,
        "apply_configs",
        lambda namespace, config_path: rendered.update(
            {str(path.relative_to(config_path)): path.read_text() for path in Path(config_path).rglob("*.yaml")}
        ),
    )
    monkeypatch.setattr(app.kubectl, "exec_command", lambda command, **kwargs: commands.append(command) or "")
    monkeypatch.setattr(app.kubectl, "wait_for_ready", lambda *args, **kwargs: None)

    app.deploy()

    assert set(configmaps) == {"mongo-rate-script", "mongo-geo-script"}
    assert rendered, "deploy applied no manifests"

    fault_scripts = {path.name for path in Path(app.script_dir).glob("*admin*mongo.sh")}
    assert fault_scripts, "the fault scripts the ConfigMaps used to carry are missing from the repository"
    written = "\n".join([*(key for data in configmaps.values() for key in data), *rendered.values()])
    assert not [script for script in fault_scripts if script in written]
    assert "failure-admin" not in written
    assert "/scripts" not in written

    assert not [command for command in commands if "failure" in command or "/scripts" in command]


def test_mongo_fault_injection_does_not_need_an_in_cluster_script_configmap(monkeypatch):
    """The injector pipes the script over stdin, so the cluster need not hold it."""
    from sregym.generators.fault.inject_app import ApplicationFaultInjector

    injector = ApplicationFaultInjector.__new__(ApplicationFaultInjector)
    injector.namespace = "hotel-reservation"
    injector.mongo_service_pod_map = {"mongodb-rate": "rate", "mongodb-geo": "geo"}

    calls: list[tuple[str, str | None]] = []

    class RecordingKubeCtl:
        def list_pods(self, namespace):
            class Meta:
                name = "mongodb-geo-0"

            class Pod:
                metadata = Meta()

            return type("PodList", (), {"items": [Pod()]})()

        def exec_command(self, command, input_data=None, **kwargs):
            calls.append((command, input_data))
            return ""

    injector.kubectl = RecordingKubeCtl()
    injector.inject_storage_user_unregistered(["mongodb-geo"])

    piped = [input_data for _, input_data in calls if input_data]
    assert piped, "the injector sent no script"
    assert all("/scripts/" not in command for command, _ in calls)
    assert any("db.dropUser" in script or "admin" in script for script in piped)
