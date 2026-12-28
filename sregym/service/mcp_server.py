import hashlib
import json
import logging
import os
import signal
import socket
import subprocess
import time

import requests
import yaml

from sregym.paths import BASE_PARENT_DIR, MCP_SERVER_K8S
from sregym.service.kubectl import WAIT_FOR_POD_READY_TIMEOUT, KubeCtl
from sregym.service.kubernetes_access_policy import pod_policy_id, restricted_cluster_role
from sregym.service.rollout import deployment_rollout_complete

logger = logging.getLogger("all.sregym.mcp_server")
MCP_ROLLOUT_TIMEOUT_SECONDS = int(os.getenv("MCP_ROLLOUT_TIMEOUT_SECONDS", str(WAIT_FOR_POD_READY_TIMEOUT)))
MCP_ROLLOUT_ATTEMPTS = int(os.getenv("MCP_ROLLOUT_ATTEMPTS", "2"))
MCP_ROLLOUT_RETRY_DELAY_SECONDS = int(os.getenv("MCP_ROLLOUT_RETRY_DELAY_SECONDS", "5"))
# Readiness window for a new forward. An in-flight health probe and the
# polling interval can extend the total wait beyond this window.
PORT_FORWARD_READY_TIMEOUT = int(os.getenv("PORT_FORWARD_READY_TIMEOUT", "20"))


# Only files from the MCP image's runtime allowlist belong here. Never project
# the conductor, task definitions or grading code into the agent's cluster.
_POLICY_MODULES = (
    "mcp_server/sregym_mcp_server.py",
    "sregym/service/k8s_proxy.py",
    "sregym/service/kubernetes_access_policy.py",
)
_POLICY_VOLUME = "mcp-pod-policy"


def _pod_policy(baseline: str) -> tuple[dict[str, str], str]:
    """Return the immutable ConfigMap payload and its content revision."""
    data = {path.rsplit("/", 1)[1]: (BASE_PARENT_DIR / path).read_text() for path in _POLICY_MODULES}
    # Keep the repair fingerprint in the hidden ConfigMap. The agent can
    # inspect the Deployment and its literal environment values.
    data["baseline"] = baseline
    revision = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:20]
    return data, revision


class MCPServer:
    kube_proxy_baseline: str = ""
    restrict_network_access: bool = False
    _mounted_revision: str = ""

    def __init__(self, *, restrict_network_access: bool = False):
        self.namespace = "sregym"
        self.service_name = "mcp-server"
        # Local end of the port-forward only. The in-cluster Service port stays
        # 9954 (see start_port_forward), so this can move without touching the
        # deployment.
        self.port = int(os.environ.get("MCP_SERVER_PORT", "9954"))
        self.port_forward_process = None
        self.kubectl = KubeCtl()
        self.restrict_network_access = restrict_network_access

    def _existing_deployment(self) -> dict | None:
        """Preserve custom settings even when a previous rollout is still pending."""
        result = self.kubectl.exec_command_checked(
            f"kubectl get deployment {self.service_name} -n {self.namespace} --ignore-not-found -o json", timeout=30
        )
        return json.loads(result) if result.strip() else None

    def _network_environment(self) -> dict[str, str]:
        value = str(self.restrict_network_access).lower()
        return {
            "RESTRICT_NETWORK_ACCESS": value,
            "MCP_POD_POLICY_REVISION": self._mounted_revision,
            # Older MCP images read this name. Keep it synchronized during upgrades.
            "BLOCK_WORKLOAD_CREATION": value,
        }

    def _mount_pod_policy(self, pod: dict, container: dict) -> dict:
        """Run the same policy as the local proxy, including on the pinned MCP image."""
        data, self._mounted_revision = _pod_policy(self.kube_proxy_baseline)
        name = f"{_POLICY_VOLUME}-{self._mounted_revision}"
        pod.setdefault("volumes", []).append({"name": _POLICY_VOLUME, "configMap": {"name": name}})
        checks = []
        for path in _POLICY_MODULES:
            key = path.rsplit("/", 1)[1]
            checks.append(f"{hashlib.sha256(data[key].encode()).hexdigest()}  /app/{path}")
            container.setdefault("volumeMounts", []).append(
                {
                    "name": _POLICY_VOLUME,
                    "mountPath": f"/app/{path}",
                    "subPath": key,
                    "readOnly": True,
                }
            )
        # Check the exact mounted bytes against the conductor's copy before
        # importing them, even if a same-name ConfigMap already existed.
        manifest = "\n".join(checks)
        container["command"] = [
            "/bin/sh",
            "-ec",
            f"sha256sum -c - >/dev/null <<'SUMS'\n{manifest}\nSUMS\nexec python -m mcp_server.sregym_mcp_server",
        ]
        return {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": name, "namespace": self.namespace, "labels": {"network-access": "restricted"}},
            "immutable": True,
            "data": data,
        }

    def _deployment_resources(self, *, existing: dict | None = None) -> list[dict]:
        """Configure the rendered manifests before any resource is applied."""
        rendered = self.kubectl.exec_command_checked(f"kubectl kustomize {MCP_SERVER_K8S}", timeout=30)
        resources = [body for body in yaml.safe_load_all(rendered) if body]
        policy = None
        deployment_index = None
        for index, body in enumerate(resources):
            if body["kind"] == "ClusterRole" and self.restrict_network_access:
                resources[index] = restricted_cluster_role(body)
            elif body["kind"] == "Deployment" and body["metadata"]["name"] == self.service_name:
                deployment_index = index
                if existing is not None:
                    # Strategic merge matches containers, volumes and environment
                    # entries by name and volume mounts by mountPath. Leave all
                    # operator-owned fields (including image and placement) out.
                    body["spec"] = {"template": {"spec": {"containers": [{"name": self.service_name}]}}}
                    if existing["spec"].get("replicas") == 0:
                        body["spec"]["replicas"] = 1
                else:
                    body["spec"]["progressDeadlineSeconds"] = max(
                        int(body["spec"].get("progressDeadlineSeconds") or 600),
                        MCP_ROLLOUT_TIMEOUT_SECONDS,
                    )
                pod = body["spec"]["template"]["spec"]
                for container in pod["containers"]:
                    if container["name"] == self.service_name:
                        policy = self._mount_pod_policy(pod, container)
                        network_env = self._network_environment()
                        container["env"] = [
                            entry for entry in container.get("env", []) if entry["name"] not in network_env
                        ] + [{"name": name, "value": value} for name, value in network_env.items()]
                        container["env"].append(
                            {
                                "name": "KUBE_PROXY_BASELINE",
                                "valueFrom": {
                                    "configMapKeyRef": {"name": policy["metadata"]["name"], "key": "baseline"}
                                },
                            }
                        )
                        if existing is not None:
                            self._clear_stale_env_sources(existing, container)
        if policy is None:
            raise RuntimeError("MCP deployment is missing its policy container")
        resources.insert(deployment_index, policy)
        return resources

    def _clear_stale_env_sources(self, existing: dict, container: dict) -> None:
        """Avoid retaining a conflicting value or reference under strategic merge."""
        containers = existing["spec"]["template"]["spec"]["containers"]
        current = next((c for c in containers if c["name"] == self.service_name), None)
        if current is None:
            raise RuntimeError("Existing MCP deployment is missing its policy container")
        previous = {e["name"]: e for e in current.get("env", [])}
        for entry in container["env"]:
            old = previous.get(entry["name"], {})
            if "value" in entry and "valueFrom" in old:
                entry["valueFrom"] = None
            elif "valueFrom" in entry:
                if "value" in old:
                    entry["value"] = None
                for key in old.get("valueFrom") or {}:
                    if key not in entry["valueFrom"]:
                        entry["valueFrom"][key] = None

    def _rollout_diagnostics(self) -> str:
        """Capture bounded diagnostics so a slow MCP bootstrap is debuggable."""
        commands = (
            f"kubectl get pods -n {self.namespace} -o wide",
            f"kubectl get events -n {self.namespace} --sort-by=.lastTimestamp",
        )
        output = []
        for command in commands:
            try:
                result = self.kubectl.exec_command_checked(command, timeout=10)
            except Exception as exc:
                result = f"diagnostic command failed: {type(exc).__name__}: {exc}"
            output.append(f"$ {command}\n{str(result)[-4000:]}")
        return "\n".join(output)

    def _wait_for_rollout(self) -> None:
        """Wait through one transient image-pull failure before failing MCP setup."""
        attempts = max(1, MCP_ROLLOUT_ATTEMPTS)
        command = (
            f"kubectl rollout status deployment/{self.service_name} -n {self.namespace} "
            f"--timeout={MCP_ROLLOUT_TIMEOUT_SECONDS}s"
        )
        for attempt in range(1, attempts + 1):
            try:
                self.kubectl.exec_command_checked(command, timeout=MCP_ROLLOUT_TIMEOUT_SECONDS + 10)
                return
            except RuntimeError as exc:
                diagnostics = self._rollout_diagnostics()
                if attempt == attempts:
                    raise RuntimeError(
                        f"MCP rollout did not become ready after {attempts} attempt(s): {exc}\n{diagnostics}"
                    ) from exc
                logger.warning(
                    "MCP rollout attempt %d/%d failed: %s\n%s",
                    attempt,
                    attempts,
                    exc,
                    diagnostics,
                )
                time.sleep(MCP_ROLLOUT_RETRY_DELAY_SECONDS)

    def deploy(self):
        """Apply the selected mode and wait for readiness before exposing MCP."""
        existing = self._existing_deployment()
        resources = self._deployment_resources(existing=existing)
        if existing is not None:
            deployment = next(r for r in resources if r["kind"] == "Deployment")
            # A previous installation can have stopped before creating the
            # Service. Restore missing dependencies without resetting live ones.
            present = self.kubectl.exec_command_checked(
                f"kubectl get service/{self.service_name} serviceaccount/{self.service_name} "
                f"-n {self.namespace} --ignore-not-found -o name",
                timeout=30,
            ).splitlines()
            resources = [
                r
                for r in resources
                if r["kind"] not in {"Namespace", "Deployment"}
                and f"{r['kind'].lower()}/{r['metadata']['name']}" not in present
            ]
        self.kubectl.exec_command_checked("kubectl apply -f -", input_data=yaml.safe_dump_all(resources), timeout=60)
        if existing is not None:
            self.kubectl.exec_command_checked(
                f"kubectl patch deployment/{self.service_name} -n {self.namespace} --type=strategic --patch-file=/dev/stdin",
                input_data=json.dumps({"spec": deployment["spec"]}),
                timeout=60,
            )

        self._wait_for_rollout()
        if existing is None or not deployment_rollout_complete(existing):
            self.kubectl.wait_for_ready(self.namespace)
        if not self._is_port_forward_healthy():
            self.start_port_forward()
            if not self._is_port_forward_healthy():
                self.stop_port_forward()
                raise RuntimeError("MCP server did not confirm the required pod privilege policy")
        logger.info("MCP server deployment and access policy are ready.")

    def is_port_in_use(self, port: int) -> bool:
        """Check if a local TCP port is already bound."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            return s.connect_ex(("127.0.0.1", port)) == 0

    def _forwarded_policy_id(self) -> str | None:
        """Read the active proxy's policy from the forwarded health endpoint."""
        base_url = f"http://127.0.0.1:{self.port}"
        try:
            resp = requests.get(f"{base_url}/healthz", timeout=5)
            resp.close()
            return resp.headers.get("X-Pod-Policy") if resp.status_code == 200 else None
        except requests.RequestException:
            return None

    def _is_port_forward_healthy(self) -> bool:
        # A forward may still reach the previous pod after a code-only rollout.
        revision = self._mounted_revision
        if not revision:  # A standalone forward has not rendered a deployment.
            _, revision = _pod_policy(self.kube_proxy_baseline)
        expected = pod_policy_id(self.restrict_network_access, self.kube_proxy_baseline, revision)
        return self._forwarded_policy_id() == expected

    def _kill_stale_port_forward(self):
        """Kill any existing kubectl port-forward process on our port."""
        if self.port_forward_process and self.port_forward_process.poll() is None:
            logger.info("Killing existing port-forward process to re-establish fresh connection.")
            self.stop_port_forward()
            self.port_forward_process = None

        # Also kill orphaned port-forward processes from previous runs that we
        # don't hold a handle to (e.g. the process survived a previous crash).
        if self.is_port_in_use(self.port):
            try:
                result = subprocess.run(f"lsof -ti tcp:{self.port}", shell=True, capture_output=True, text=True)
                for pid in result.stdout.strip().split():
                    if not pid.isdigit():
                        continue
                    if self._is_own_port_forward(pid):
                        logger.info(f"Killing orphaned process {pid} on port {self.port}")
                        try:
                            os.kill(int(pid), signal.SIGTERM)
                        except (ProcessLookupError, PermissionError) as e:
                            # It may have exited between lsof and here. Keep
                            # going: aborting would skip the remaining holders.
                            logger.debug(f"Could not signal PID {pid}: {e}")
                    else:
                        # The port belongs to something we did not start. Killing
                        # it would take out an unrelated service on the host, so
                        # leave it and let the retry loop report the conflict.
                        logger.warning(
                            f"Port {self.port} is held by PID {pid}, which is not a SREGym "
                            f"port-forward; leaving it alone. Set MCP_SERVER_PORT to use "
                            f"another port."
                        )
                time.sleep(1)
            except Exception as e:
                logger.warning(f"Failed to kill stale port-forward: {e}")

    def _process_cmdline(self, pid: str) -> str:
        """Return the full command line of `pid`, or "" if it cannot be read.

        Linux is read straight from procfs; `ps -o command=` is the portable
        fallback for macOS, where there is no /proc. `-ww` matters on procps,
        which otherwise truncates the output and could hide the part being
        matched on.

        procfs is not guaranteed even on Linux -- it may be unmounted in a
        minimal container, or mounted `hidepid=1|2` so another user's entries
        are unreadable -- so every failure, including an empty read, falls
        through to `ps` rather than being taken as "no such command line".
        """
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                # argv is NUL-separated and NUL-terminated; drop the terminator
                # so the join does not leave a trailing space.
                cmdline = fh.read().rstrip(b"\0").replace(b"\0", b" ").decode(errors="replace")
            if cmdline:
                return cmdline
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.debug(f"procfs unreadable for PID {pid}: {e}")

        try:
            return subprocess.run(
                ["ps", "-ww", "-p", pid, "-o", "command="],
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout
        except (OSError, subprocess.SubprocessError) as e:
            logger.warning(f"Could not inspect PID {pid}: {e}")
            return ""

    def _is_own_port_forward(self, pid: str) -> bool:
        """True if `pid` is a port-forward this class could have started.

        Recognising our own leaked processes is what makes reclaiming the port
        safe; without the check, any listener on it gets killed. An unreadable
        command line is treated as foreign, so the failure mode is a port
        conflict we report rather than someone else's process dying.
        """
        cmdline = self._process_cmdline(pid)
        return "port-forward" in cmdline and f"svc/{self.service_name}" in cmdline

    def _export_port_env(self):
        os.environ["MCP_SERVER_PORT"] = str(self.port)
        # Keep the URL in step with the port for callers that construct
        # an MCPServer directly (cli.py, external harnesses) and so
        # never pass through main.py's env setup.
        os.environ["MCP_SERVER_URL"] = f"http://127.0.0.1:{self.port}"

    def start_port_forward(self):
        """Starts port-forwarding to access the MCP server.

        Returns early when the port already serves traffic. The reclaim below
        is destructive, so running it before checking tore down a working
        forward and, when all three attempts then failed, left none at all.
        Reusing another object's forward does not transfer ownership, so
        `stop_port_forward` will not end that borrowed forward.
        """
        if self._is_port_forward_healthy():
            logger.info(f"Port-forward on {self.port} is already serving; leaving it in place.")
            self._export_port_env()
            return

        for attempt in range(3):
            # Also reclaim forwards left by earlier runs before each retry.
            self._kill_stale_port_forward()

            if self.is_port_in_use(self.port):
                logger.debug(
                    f"Port {self.port} is already in use. Attempt {attempt + 1} of 3. Retrying in 3 seconds..."
                )
                time.sleep(3)
                continue

            command = [
                "kubectl",
                "port-forward",
                f"svc/{self.service_name}",
                f"{self.port}:9954",
                "-n",
                self.namespace,
                "--address",
                "0.0.0.0",
            ]
            self.port_forward_process = subprocess.Popen(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            # Accept the forward once it serves traffic, not once the process
            # exists. `kubectl port-forward` stays alive while forwarding to a
            # pod that is not ready, so `poll() is None` accepted a socket that
            # connects and never answers, and every later call paid its full
            # timeout against it.
            #
            # Polled to a deadline rather than checked once: a pod that passed
            # its rollout can still take a few seconds before the SSE endpoint
            # answers, and one check three seconds in would tear down a
            # forward that was about to work.
            healthy = False
            deadline = time.monotonic() + PORT_FORWARD_READY_TIMEOUT
            while time.monotonic() < deadline:
                if self.port_forward_process.poll() is not None:
                    break  # the process exited; nothing left to wait for
                if self._is_port_forward_healthy():
                    healthy = True
                    break
                time.sleep(2)

            if healthy:
                self._export_port_env()
                logger.info(f"Port forwarding established at {self.port}. MCP_SERVER_PORT set.")
                break

            state = "alive" if self.port_forward_process.poll() is None else "exited"
            logger.warning(
                f"Port forwarding did not serve within the {PORT_FORWARD_READY_TIMEOUT}s ready window "
                f"(process {state}). Retrying..."
            )
            self.stop_port_forward()
            self.port_forward_process = None
        else:
            logger.warning("Failed to establish port forwarding after multiple attempts.")

    def stop_port_forward(self):
        """Stops the kubectl port-forward command and cleans up resources."""
        if self.port_forward_process:
            self.port_forward_process.terminate()
            try:
                self.port_forward_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                logger.warning("Port-forward process did not terminate in time, killing...")
                self.port_forward_process.kill()
                self.port_forward_process.wait(timeout=5)

            if self.port_forward_process.stdout:
                self.port_forward_process.stdout.close()
            if self.port_forward_process.stderr:
                self.port_forward_process.stderr.close()

            logger.info("Port forwarding for MCP server stopped.")
