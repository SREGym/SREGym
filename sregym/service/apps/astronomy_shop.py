"""Interface to the OpenTelemetry Astronomy Shop application"""

import json
import time
from pathlib import Path
from typing import Any

from sregym.generators.workload.image_client import start_image_client, stop_image_client, wait_for_images
from sregym.generators.workload.locust import LocustWorkloadManager
from sregym.paths import ASTRONOMY_SHOP_METADATA
from sregym.profile import is_svelte
from sregym.service.apps.base import Application
from sregym.service.helm import Helm
from sregym.service.kubectl import KubeCtl


class AstronomyShop(Application):
    _HELM_REPOSITORIES = {
        "open-telemetry": "https://open-telemetry.github.io/opentelemetry-helm-charts",
        "jaegertracing": "https://jaegertracing.github.io/helm-charts",
        "prometheus-community": "https://prometheus-community.github.io/helm-charts",
        "grafana": "https://grafana.github.io/helm-charts",
        "opensearch": "https://opensearch-project.github.io/helm-charts/",
    }
    _VALUES_DIR = Path(__file__).resolve().parent / "values"
    _FLAGD_CONFIGMAP = "flagd-config"
    _FLAGD_CONFIG_KEY = "demo.flagd.json"
    _FLAGD_DEPLOYMENT = "flagd"
    _VARIANT_ON = "on"
    _VARIANT_OFF = "off"
    # Problems that need product images fetched (see image_client) turn this on before the workload starts.
    image_client_enabled = False
    postgres_memory_limit: str | None = None

    def __init__(self):
        super().__init__(ASTRONOMY_SHOP_METADATA)
        self.load_app_json()
        self.kubectl = KubeCtl()
        self.create_namespace()

    def load_app_json(self):
        super().load_app_json()
        metadata = self.get_app_json()
        self.app_name = metadata["Name"]
        self.description = metadata["Desc"]
        self.frontend_service = "frontend-proxy"
        self.frontend_port = 8080

        self._FLAGD_CONFIGMAP = metadata.get("FlagdConfigMap", self._FLAGD_CONFIGMAP)
        self._FLAGD_CONFIG_KEY = metadata.get("FlagdConfigKey", self._FLAGD_CONFIG_KEY)
        self._FLAGD_DEPLOYMENT = metadata.get("FlagdDeployment", self._FLAGD_DEPLOYMENT)

    def deploy(self):
        """Deploy the Helm configurations."""
        self.kubectl.create_namespace_if_not_exist(self.namespace)

        # A fresh Helm installation has no repository aliases configured. The
        # local chart pins dependencies from these repositories, so register
        # them before Helm attempts to vendor missing subcharts.
        for name, url in self._HELM_REPOSITORIES.items():
            Helm.add_repo(name, url)

        extra_args = [
            # Disable bundled Prometheus to avoid ClusterRole conflict with central
            # Prometheus in the observe namespace (ClusterRoles are cluster-wide)
            "--set",
            "prometheus.enabled=false",
            "--set-string",
            "components.load-generator.envOverrides[0].name=LOCUST_BROWSER_TRAFFIC_ENABLED",
            "--set-string",
            "components.load-generator.envOverrides[0].value=false",
            # Keeps the collector's exporters consistent with the components that
            # are actually deployed; see the file's own comments.
            "-f",
            str(self._VALUES_DIR / "astronomy-shop-fixes.yaml"),
        ]
        node_architectures = self.kubectl.get_node_architectures()
        if any(arch in {"arm64", "aarch64"} for arch in node_architectures):
            # The upstream limits are below the observed steady-state memory
            # usage of two ARM64 containers and cause deterministic OOM kills.
            extra_args += ["-f", str(self._VALUES_DIR / "astronomy-shop-arm64.yaml")]
        if is_svelte():
            extra_args += ["-f", str(self._VALUES_DIR / "astronomy-shop-svelte.yaml")]
            self.logger.info("[svelte] Dropping bundled OpenSearch, Grafana and Jaeger from astronomy-shop")

        if self.postgres_memory_limit:
            extra_args += [
                "--set-string",
                f"components.postgresql.resources.limits.memory={self.postgres_memory_limit}",
            ]

        self.helm_configs["extra_args"] = extra_args

        Helm.install(**self.helm_configs)
        Helm.assert_if_deployed(self.helm_configs["namespace"])

    def _read_flagd_config(self) -> dict[str, Any]:
        """
        Returns contents of demo.flagd.json from the flagd config map.
        """
        raw = self.kubectl.exec_command(f"kubectl get configmap {self._FLAGD_CONFIGMAP} -n {self.namespace} -o json")
        configmap = json.loads(raw)
        return json.loads(configmap["data"][self._FLAGD_CONFIG_KEY])

    def _write_flagd_config(self, config: dict[str, Any]) -> None:
        """
        Writes demo.flagd.json to the flagd config map and restarts flagd.
        """
        updated_data = {self._FLAGD_CONFIG_KEY: json.dumps(config, indent=2)}
        self.kubectl.create_or_update_configmap(self._FLAGD_CONFIGMAP, self.namespace, updated_data)
        self.kubectl.exec_command(f"kubectl rollout restart deployment/{self._FLAGD_DEPLOYMENT} -n {self.namespace}")
        # Avoid racy executions where ConfigMap is updated but the flagd pod is reloading
        self.kubectl.exec_command(
            f"kubectl rollout status deployment/{self._FLAGD_DEPLOYMENT} -n {self.namespace} --timeout=60s"
        )

    def set_flag(self, flag_name: str, enabled: bool) -> None:
        """
        Enables/disables a flagd feature flag (on/off).
        """
        config = self._read_flagd_config()

        try:
            flag = config["flags"][flag_name]
        except KeyError as e:
            raise ValueError(f"Feature flag '{flag_name}' not found in flagd config.") from e

        desired = self._VARIANT_ON if enabled else self._VARIANT_OFF
        if flag.get("defaultVariant") == desired:
            return

        flag["defaultVariant"] = self._VARIANT_ON if enabled else self._VARIANT_OFF
        self._write_flagd_config(config)

    def get_flag_status(self, flag_name: str) -> bool:
        """
        Returns True if the flag is 'on', or False otherwise.
        """
        config = self._read_flagd_config()

        try:
            flag = config["flags"][flag_name]
            return flag.get("defaultVariant") == self._VARIANT_ON
        except KeyError as e:
            raise ValueError(f"Feature flag '{flag_name}' not found in flagd config.") from e

    def delete(self):
        """Delete the Helm configurations."""
        try:
            stop_image_client(self.kubectl)
        finally:
            Helm.uninstall(**self.helm_configs)
            self.kubectl.delete_namespace(self.helm_configs["namespace"])
            self.kubectl.wait_for_namespace_deletion(self.namespace)

    def cleanup(self):
        # The previous problem may have left the client in the shared namespace.
        try:
            stop_image_client(self.kubectl)
        finally:
            Helm.uninstall(**self.helm_configs)
            self.kubectl.delete_namespace(self.helm_configs["namespace"])
            if hasattr(self, "wrk"):
                self.kubectl.delete_job(label="job=workload", namespace=self.namespace)

    def create_workload(self):
        self.wrk = LocustWorkloadManager(
            namespace=self.namespace,
            locust_url="load-generator:8089",
        )

    def start_workload(self):
        if not hasattr(self, "wrk"):
            self.create_workload()
        self.wrk.start()
        if self.image_client_enabled:
            start_image_client(self.namespace)
            evidence = wait_for_images(self.kubectl, after=time.time(), timeout=120)
            self.logger.info("[WORKLOAD] Product images ready: %s", evidence)

    def stop_workload(self):
        if hasattr(self, "wrk"):
            self.wrk.stop()
        if self.image_client_enabled:
            stop_image_client(self.kubectl)


# Run this code to test installation/deletion
# if __name__ == "__main__":
#     shop = AstronomyShop()
#     shop.deploy()
#     shop.delete()
