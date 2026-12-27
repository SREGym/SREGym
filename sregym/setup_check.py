"""Check that this machine can run a benchmark before a run starts.

A benchmark run discovers most setup problems late: a kind node without
/run/udev fails during OpenEBS setup, a cluster without the Calico
adminnetworkpolicy tier fails when the egress boundary is installed, and a
missing judge credential fails after the agent image is built. ``--check-setup``
runs those same checks up front, in a few seconds, and says how to fix each
one. It does not change the machine or the cluster: the only things it
creates are two short-lived containers (started with --rm and
--pull=never) and one temp folder, which it removes afterwards.

Run it with the flags you would pass to a benchmark run::

    uv run main.py --agent codex --model gpt-5 --profile svelte --check-setup
"""

from __future__ import annotations

import difflib
import json
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from clients.harness.bedrock import is_bedrock_model
from clients.opencode.opencode_agent import PROVIDER_ENV_VARS
from sregym.codex_auth import read_codex_auth
from sregym.profile import SVELTE
from sregym.service.provider_endpoints import is_bedrock_profile, opencode_provider, uses_agent_api

REPO_ROOT = Path(__file__).resolve().parent.parent

# docs/SREGym-Lite.md: minimum machine for the Lite suite on kind.
MIN_CPUS = 8
MIN_MEMORY_GB = 16
MIN_DISK_GB = 100
# Memory a Docker VM should leave for the host itself.
HOST_RESERVE_GB = 4

# Host ports a run listens on, with the variable that moves each one.
HOST_PORTS = (("API_PORT", 8000), ("MCP_SERVER_PORT", 9954), ("K8S_PROXY_PORT", 16443))

# Agents that authenticate with a CLI subscription rather than a LiteLLM model key.
SUBSCRIPTION_CREDENTIALS = {
    "codex": ("OPENAI_API_KEY",),
    "claudecode": ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
    "claudecode_radar": ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"),
    "copilot": ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"),
    "cursor": ("CURSOR_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"),
}
# Runs inside a throwaway agent container. A refused connection proves the
# packets reached the host (nothing listens before a run starts); a timeout
# means a firewall on the host dropped them.
_REACH_SCRIPT = """
import socket, sys
for port in sys.argv[1:]:
    s = socket.socket()
    s.settimeout(3)
    try:
        s.connect(("host.docker.internal", int(port)))
        state = "open"
    except ConnectionRefusedError:
        state = "open"
    except OSError as exc:
        state = "blocked" if isinstance(exc, TimeoutError) or "timed out" in str(exc) else "error:" + str(exc)
    finally:
        s.close()
    print(port, state)
"""

# Hosts every deploy downloads from: the chart repos and manifests of the
# stack each run installs (Prometheus, Loki, OpenEBS), the GitHub hosts that
# serve their chart archives, and the registries that serve container images.
# tests/test_setup_check.py fails if that deploy code starts using a host that
# is missing here. Apps and options can add more (e.g. --noise uses Chaos Mesh).
DOWNLOAD_HOSTS = (
    "github.com",
    "release-assets.githubusercontent.com",
    "prometheus-community.github.io",
    "grafana.github.io",
    "openebs.github.io",
    "ghcr.io",
    "registry-1.docker.io",
)
# --noise installs Chaos Mesh from its own chart repo.
NOISE_HOSTS = ("charts.chaos-mesh.org",)
NETWORK_TIMEOUT_S = 5
# A lookup slower than this rarely fails alone, but Helm and image pulls make
# many of them during a deploy, and some will time out.
SLOW_DNS_S = 1.0

# Agents that need no model at all.
MODEL_FREE_AGENTS = {"autosubmit", "debug", "demo"}


class Status(StrEnum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"
    SKIP = "skip"


@dataclass
class CheckResult:
    name: str
    status: Status
    detail: str
    fix: str = ""


@dataclass
class SetupCheckOptions:
    agent: str = "stratus"
    model: str = "gpt-5"
    judge_model: str | None = None
    judge_backend: str = "api"
    profile: str = "full"
    internet_access: str = "filtered"
    use_external_harness: bool = False
    noise: bool = False
    problem: str | None = None
    live_judge: bool = True
    environment: dict[str, str] = field(default_factory=lambda: dict(os.environ))


Runner = Callable[[list[str], float], tuple[int, str]]


def run_command(argv: list[str], timeout: float = 20) -> tuple[int, str]:
    """Run a read-only command; never raise for a missing tool or a hang."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return 127, f"{argv[0]}: command not found"
    except subprocess.TimeoutExpired:
        return 124, f"{shlex.join(argv)} timed out after {timeout:g}s"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


class SetupChecker:
    def __init__(self, options: SetupCheckOptions, runner: Runner = run_command, repo_root: Path = REPO_ROOT):
        self.options = options
        self.run = runner
        self.repo_root = repo_root
        self.env = options.environment
        self._docker_ok: bool | None = None
        self._cluster_nodes: list[dict] | None = None
        self._agent_reg = None

    # ----------------------------------------------------------------- tooling

    def check_uv(self) -> CheckResult:
        required = _required_uv_version(self.repo_root / "pyproject.toml")
        code, out = self.run(["uv", "--version"], 10)
        if code != 0:
            return CheckResult("uv", Status.FAIL, "uv is not installed", "Install uv: https://docs.astral.sh/uv/")
        match = re.search(r"(\d+\.\d+\.\d+)", out)
        version = match.group(1) if match else "unknown"
        if required and match and not _satisfies(version, required):
            return CheckResult("uv", Status.FAIL, f"uv {version} (project requires {required})", "uv self update")
        return CheckResult("uv", Status.OK, f"uv {version}" + (f" (requires {required})" if required else ""))

    def check_submodule(self) -> CheckResult:
        apps = self.repo_root / "SREGym-applications"
        if apps.is_dir() and any(apps.iterdir()):
            return CheckResult("Applications submodule", Status.OK, "SREGym-applications is checked out")
        return CheckResult(
            "Applications submodule",
            Status.FAIL,
            "SREGym-applications is empty, so no application can be deployed",
            "git submodule update --init --recursive",
        )

    # ------------------------------------------------------------------ docker

    def check_docker(self) -> list[CheckResult]:
        code, out = self.run(["docker", "info", "--format", "{{json .}}"], 20)
        if code != 0:
            self._docker_ok = False
            fix = "Install Docker" if code == 127 else "Start the Docker daemon (or Docker Desktop/OrbStack)"
            # `docker info --format '{{json .}}'` prints an empty JSON document even when it fails.
            return [
                CheckResult("Docker", Status.FAIL, _first_message_line(out)[:200] or "Docker is not reachable", fix)
            ]
        self._docker_ok = True
        try:
            info = json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return [CheckResult("Docker", Status.OK, "Docker daemon is running")]

        results = [CheckResult("Docker", Status.OK, f"Docker {info.get('ServerVersion', '')} is running".strip())]
        cpus = int(info.get("NCPU") or 0)
        memory_gb = int(info.get("MemTotal") or 0) / 1024**3
        detail = f"{cpus} CPUs, {memory_gb:.1f} GB memory available to Docker"
        if cpus >= MIN_CPUS and memory_gb >= MIN_MEMORY_GB * 0.95:
            results.append(CheckResult("Machine size", Status.OK, detail))
        else:
            fix = f"SREGym-Lite needs at least {MIN_CPUS} CPUs and {MIN_MEMORY_GB} GB."
            host_gb = _host_memory_gb()
            vm = info.get("OperatingSystem") if _is_docker_vm(info) else None
            if vm and host_gb:
                # Leave the host room for its own desktop, browser, and the agent.
                target_gb = min(MIN_MEMORY_GB, host_gb - HOST_RESERVE_GB)
                detail += f" (this host has {host_gb:.0f} GB)"
                if memory_gb < target_gb * 0.9:
                    fix = f"Raise the memory limit in {vm} settings (Resources) to about {target_gb:.0f} GB. " + fix
                else:
                    fix = f"{vm} already has as much memory as this host can spare. " + fix
            if self.options.profile == SVELTE:
                fix += " --profile svelte is the right choice here; expect slower deploys."
            else:
                fix += " On a smaller machine use --profile svelte."
            results.append(CheckResult("Machine size", Status.WARN, detail, fix))

        root = info.get("DockerRootDir")
        if root and Path(root).exists():
            try:
                free_gb = shutil.disk_usage(root).free / 1024**3
            except OSError:
                free_gb = None
            if free_gb is not None:
                status = Status.OK if free_gb >= MIN_DISK_GB * 0.5 else Status.WARN
                fix = "" if status == Status.OK else f"Free disk space; images and volumes need up to {MIN_DISK_GB} GB"
                results.append(CheckResult("Disk space", status, f"{free_gb:.0f} GB free under {root}", fix))
        return results

    def check_agent_image(self) -> CheckResult:
        if not self._docker_ok:
            return CheckResult("Agent image", Status.SKIP, "Docker is not reachable")
        from sregym.service.container_runner import DEFAULT_AGENT_IMAGE

        image = self.env.get("SREGYM_AGENT_IMAGE") or DEFAULT_AGENT_IMAGE
        code, _ = self.run(["docker", "image", "inspect", image], 20)
        short = image.split("@")[0]
        if code == 0:
            return CheckResult("Agent image", Status.OK, f"{short} is available locally")
        return CheckResult(
            "Agent image",
            Status.WARN,
            f"{short} is not pulled yet; the first run will download it",
            f"Pre-pull it to save time: docker pull {image}",
        )

    # ----------------------------------------------------------------- cluster

    def check_cluster(self) -> CheckResult:
        code, out = self.run(["kubectl", "get", "nodes", "-o", "json"], 20)
        if code == 127:
            self._cluster_nodes = []
            return CheckResult("Kubernetes cluster", Status.FAIL, "kubectl is not installed", "Install kubectl")
        if code != 0:
            self._cluster_nodes = []
            return self._diagnose_unreachable_cluster(out)
        try:
            nodes = json.loads(out).get("items", [])
        except ValueError:
            nodes = []
        self._cluster_nodes = nodes
        ready = [n for n in nodes if _node_ready(n)]
        context = _first_line(self.run(["kubectl", "config", "current-context"], 10)[1])
        detail = f"{len(ready)}/{len(nodes)} nodes Ready" + (f" (context {context})" if context else "")
        if nodes and len(ready) == len(nodes):
            return CheckResult("Kubernetes cluster", Status.OK, detail)
        down = [n.get("metadata", {}).get("name", "") for n in nodes if not _node_ready(n)]
        if not nodes:
            return CheckResult("Kubernetes cluster", Status.FAIL, detail, "kubectl get nodes")
        detail += "; not Ready: " + ", ".join(down)
        code, out = self.run(["docker", "ps", "-a", "--filter", "status=exited", "--format", "{{.Names}}"], 15)
        stopped = [name for name in down if code == 0 and name in out.split()]
        if stopped:
            return CheckResult(
                "Kubernetes cluster", Status.FAIL, detail + " (container stopped)", "docker start " + " ".join(stopped)
            )
        return CheckResult("Kubernetes cluster", Status.FAIL, detail, f"kubectl describe node {down[0]}")

    def _diagnose_unreachable_cluster(self, error: str) -> CheckResult:
        name = "Kubernetes cluster"
        create = "Create the supported cluster: kind/setup_kind_cluster.sh (see kind/README.md)"
        context = _first_line(self.run(["kubectl", "config", "current-context"], 10)[1])
        if not context or "not set" in context:
            return self._no_current_context(name, create)
        detail = f"context {context}: {_summarize_kubectl_error(error)}"
        if context.startswith("kind-"):
            cluster = context.removeprefix("kind-")
            code, out = self.run(["kind", "get", "clusters"], 15)
            if code == 0 and cluster not in {line.strip() for line in out.splitlines()}:
                return CheckResult(
                    name, Status.FAIL, f"context {context} points to a kind cluster that no longer exists", create
                )
            code, out = self.run(
                [
                    "docker",
                    "ps",
                    "-a",
                    "--filter",
                    f"label=io.x-k8s.kind.cluster={cluster}",
                    "--format",
                    "{{.Names}} {{.State}}",
                ],
                15,
            )
            stopped = [line.split()[0] for line in out.splitlines() if line.strip() and "running" not in line]
            if code == 0 and stopped:
                return CheckResult(
                    name,
                    Status.FAIL,
                    f"{detail}; kind node containers are stopped",
                    "docker start " + " ".join(stopped),
                )
        return CheckResult(name, Status.FAIL, detail, "kubectl cluster-info; or " + create[0].lower() + create[1:])

    def _no_current_context(self, name: str, create: str) -> CheckResult:
        """No context selected: reconnect to a cluster that still exists before suggesting a new one."""
        detail = "kubectl has no current context"
        code, out = self.run(["kubectl", "config", "get-contexts", "-o", "name"], 10)
        contexts = [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else []
        code, out = self.run(["kind", "get", "clusters"], 15)
        clusters = [line.strip() for line in out.splitlines() if line.strip() and " " not in line] if code == 0 else []
        for cluster in clusters:
            if f"kind-{cluster}" in contexts:
                return CheckResult(name, Status.FAIL, detail, f"kubectl config use-context kind-{cluster}")
        if clusters:
            # The cluster runs, but kubeconfig lost its entry (for example, it was reset).
            return CheckResult(
                name,
                Status.FAIL,
                f"{detail}; kind cluster '{clusters[0]}' is running but missing from kubeconfig",
                f"kind export kubeconfig --name {clusters[0]}",
            )
        if contexts:
            return CheckResult(
                name, Status.FAIL, detail, "kubectl config use-context <name>; available: " + ", ".join(contexts)
            )
        return CheckResult(name, Status.FAIL, detail, create)

    def check_udev(self) -> CheckResult:
        name = "/run/udev on kind nodes"
        if self.options.profile == SVELTE:
            return CheckResult(name, Status.SKIP, "not needed with --profile svelte (no node-disk-manager)")
        if not self._cluster_nodes or not self._docker_ok:
            return CheckResult(name, Status.SKIP, "needs a reachable cluster and Docker")
        missing, checked = [], 0
        for node in (n.get("metadata", {}).get("name", "") for n in self._cluster_nodes):
            if not node:
                continue
            code, out = self.run(["docker", "exec", node, "test", "-d", "/run/udev"], 10)
            if code == 0:
                checked += 1
            elif "No such container" in out or code == 127:
                continue  # not a kind node; the check does not apply
            elif "is not running" in out:
                continue  # a stopped node is reported by the cluster check, not as missing /run/udev
            else:
                checked += 1
                missing.append(node)
        if not checked:
            return CheckResult(name, Status.SKIP, "cluster nodes are not kind containers")
        if missing:
            return CheckResult(
                name,
                Status.FAIL,
                f"missing on {', '.join(missing)}; OpenEBS node-disk-manager will not start",
                "Recreate the cluster with kind/kind-config.yaml (it mounts /run/udev), or use --profile svelte",
            )
        return CheckResult(name, Status.OK, f"mounted on all {checked} kind nodes")

    def check_calico_tier(self) -> CheckResult:
        name = "Calico adminnetworkpolicy tier"
        if self.options.internet_access != "filtered" or self.options.use_external_harness:
            return CheckResult(name, Status.SKIP, "only needed for --internet-access filtered")
        if not self._cluster_nodes:
            return CheckResult(name, Status.SKIP, "needs a reachable cluster")
        code, out = self.run(["kubectl", "get", "tiers.crd.projectcalico.org", "adminnetworkpolicy", "-o", "name"], 15)
        if code == 0:
            return CheckResult(name, Status.OK, "present; filtered internet access can be enforced")
        return CheckResult(
            name,
            Status.FAIL,
            "missing; filtered internet access needs Calico 3.29+",
            "Recreate the cluster with kind/setup_kind_cluster.sh, or run with --internet-access open",
        )

    # ------------------------------------------------------------- agent/model

    def check_agent(self) -> list[CheckResult]:
        from sregym.agent_registry import REGISTRY_ENV, list_agents, registry_path

        try:
            path = registry_path(self.repo_root)
        except FileNotFoundError as exc:
            return [
                CheckResult("Agent", Status.FAIL, str(exc), f"Point {REGISTRY_ENV} at an existing file or unset it")
            ]
        agents = list_agents(path)
        reg = agents.get(self.options.agent)
        self._agent_reg = reg
        if reg is None:
            return [
                CheckResult(
                    "Agent",
                    Status.FAIL,
                    f"'{self.options.agent}' is not in {path.name}",
                    "Choose one of: " + ", ".join(sorted(agents)),
                )
            ]
        results = [CheckResult("Agent", Status.OK, f"'{reg.name}' is registered")]
        if self.options.internet_access == "filtered" and not self.options.use_external_harness:
            results.append(self._check_filtered_provider(reg))
        results.append(self._check_agent_credentials())
        return results

    def check_problem(self) -> CheckResult:
        """Is --problem a registered problem id? A run stops on an unknown one only after starting up."""
        name = "Problem"
        problem = self.options.problem
        if not problem:
            return CheckResult(name, Status.SKIP, "no --problem given")
        try:
            known = _known_problem_ids()
        except Exception as exc:  # noqa: BLE001 - a registry import error should not hide the other checks
            return CheckResult(name, Status.WARN, f"could not load the problem registry: {_first_line(str(exc))[:160]}")
        if problem in known:
            return CheckResult(name, Status.OK, f"'{problem}' is a registered problem")
        close = difflib.get_close_matches(problem, known, n=3, cutoff=0.6)
        fix = (
            "Did you mean: " + ", ".join(close)
            if close
            else "List the problem ids in sregym/conductor/problems/registry.py"
        )
        return CheckResult(name, Status.FAIL, f"'{problem}' is not a registered problem", fix)

    def _agent_endpoint_rules(self, reg):
        from sregym.service.internet_policy import InternetPolicy
        from sregym.service.provider_endpoints import provider_endpoint_rules

        policy = InternetPolicy.from_mode("filtered", agent_name=reg.name, model_id=self.options.model)
        subscription = reg.name == "codex" and read_codex_auth(self.env).uses_subscription
        return provider_endpoint_rules(policy, self.env, codex_subscription_auth=subscription)

    def _check_filtered_provider(self, reg) -> CheckResult:
        name = "Filtered network allowlist"
        if not reg.container_isolation:
            return CheckResult(
                name, Status.FAIL, f"'{reg.name}' does not run in a container", "Use --internet-access open"
            )
        try:
            rules = self._agent_endpoint_rules(reg)
        except ValueError as exc:
            return CheckResult(name, Status.FAIL, str(exc), "Set AGENT_API_BASE or use --internet-access open")
        hosts = sorted({_endpoint_label(r.host, r.port) for r in rules})
        return CheckResult(name, Status.OK, "agent may reach: " + (", ".join(hosts) or "local services only"))

    def _check_agent_credentials(self) -> CheckResult:
        name = "Agent credentials"
        agent, model = self.options.agent, self.options.model
        if agent in MODEL_FREE_AGENTS:
            return CheckResult(name, Status.SKIP, f"'{agent}' does not call a model")
        if _is_opencode_local_model(agent, model):
            # opencode_agent.py needs only the base URL; servers such as Ollama take no key.
            if self.env.get("AGENT_API_BASE"):
                return CheckResult(name, Status.OK, f"AGENT_API_BASE set for {model} (no key needed)")
            return CheckResult(
                name,
                Status.FAIL,
                f"{model} needs AGENT_API_BASE",
                "export AGENT_API_BASE=http://localhost:11434/v1 (your local model server)",
            )
        if agent == "opencode":
            try:
                provider = opencode_provider(model)
            except ValueError as exc:
                return CheckResult(name, Status.FAIL, str(exc))
            if provider == "amazon-bedrock":
                return _aws_credentials(name, model, self.env)
            keys = PROVIDER_ENV_VARS[provider]
            if not keys:
                return CheckResult(name, Status.OK, f"{provider} does not require a key")
            if provider == "azure" and not self.env.get("AZURE_RESOURCE_NAME"):
                return CheckResult(name, Status.FAIL, "Azure needs AZURE_RESOURCE_NAME")
            # Project, region and feature flags are configuration, not credentials.
            credentials = [key for key in keys if key.endswith(("_KEY", "_TOKEN", "_CREDENTIALS"))]
            if not any(self.env.get(key, "").strip() for key in credentials):
                return CheckResult(name, Status.FAIL, f"{model} needs {' or '.join(credentials)}")
            return CheckResult(name, Status.OK, f"OpenCode credentials found for {provider}")
        if agent == "copilot" and self.env.get("COPILOT_PROVIDER_BASE_URL", "").strip():
            if self.env.get("COPILOT_PROVIDER_API_KEY", "").strip():
                return CheckResult(name, Status.OK, "COPILOT_PROVIDER_API_KEY is set")
            return CheckResult(name, Status.WARN, "Copilot endpoint configured without a key (local servers only)")
        if self.env.get("AGENT_API_BASE", "").strip() and uses_agent_api(agent, model):
            if self.env.get("AGENT_API_KEY", "").strip():
                return CheckResult(name, Status.OK, "AGENT_API_KEY set for the configured agent endpoint")
            if agent in {"stratus", "mini-sre"} and model.startswith(("ollama/", "ollama_chat/")):
                return CheckResult(name, Status.OK, "Ollama endpoint configured (no key needed)")
            return CheckResult(
                name, Status.FAIL, "AGENT_API_BASE is set but AGENT_API_KEY is not", "export AGENT_API_KEY=..."
            )
        if agent in {"claudecode", "codex"} and is_bedrock_model(model):
            return _aws_credentials(name, model, self.env)
        if agent == "codex":
            auth = read_codex_auth(self.env)
            if auth.has_credentials:
                kind = "subscription login" if auth.uses_subscription else "stored API key"
                return CheckResult(name, Status.OK, f"Codex {kind} found")
            # A selected profile masks the host API key, even when its login is unusable.
            if auth.path is not None:
                return CheckResult(
                    name,
                    Status.FAIL,
                    "No usable credentials in the selected Codex auth.json",
                    "Run codex login for this profile or select an empty CODEX_HOME directory to use OPENAI_API_KEY",
                )
        if agent in SUBSCRIPTION_CREDENTIALS:
            names = SUBSCRIPTION_CREDENTIALS[agent]
            if any(self.env.get(v) for v in names):
                return CheckResult(name, Status.OK, f"{next(v for v in names if self.env.get(v))} is set")
            fix = (
                "Set OPENAI_API_KEY or select a logged-in CODEX_HOME"
                if agent == "codex"
                else "export " + " or ".join(names)
            )
            return CheckResult(name, Status.FAIL, f"no credentials found for '{agent}'", fix)
        key = self.env.get("AGENT_API_KEY") if uses_agent_api(agent, model) else None
        return _litellm_credentials(name, model, self.env, key)

    def check_judge(self) -> CheckResult:
        name = "Judge"
        opts = self.options
        if opts.use_external_harness:
            return CheckResult(name, Status.SKIP, "not used with --use-external-harness")
        if opts.judge_backend != "api":
            # Reuse the run's credential rule with the environment being checked.
            from sregym.service.judge_runtime import _subscription_environment

            try:
                _subscription_environment(opts.judge_backend, self.env)
            except ValueError as exc:
                return CheckResult(
                    name, Status.FAIL, str(exc), f"Log in to {opts.judge_backend} or use --judge-backend api"
                )
            return CheckResult(name, Status.OK, f"{opts.judge_backend} subscription credentials found")

        judge_model = opts.judge_model or opts.model
        env = self.env
        # Mirror main._configure_model_environment(): the judge inherits the agent endpoint when
        # --judge-model is not set or is an OpenCode local model, which also gets a placeholder key.
        local_judge = _is_opencode_local_model(opts.agent, judge_model)
        inherits = not opts.judge_model or local_judge
        base = env.get("JUDGE_API_BASE") or (env.get("AGENT_API_BASE") if inherits else None)
        key = env.get("JUDGE_API_KEY") or (env.get("AGENT_API_KEY") if inherits else None)
        if local_judge:
            if not base:
                return CheckResult(
                    name,
                    Status.FAIL,
                    f"{judge_model} as the judge needs AGENT_API_BASE or JUDGE_API_BASE",
                    "export AGENT_API_BASE=http://localhost:11434/v1 (your local model server)",
                )
            key = key or "dummy"
            judge_model = f"openai/{judge_model.split('/', 1)[1]}"
        if base:
            if not key and not judge_model.startswith(("ollama/", "ollama_chat/")):
                return CheckResult(
                    name, Status.FAIL, f"judge endpoint {base} has no API key", "export JUDGE_API_KEY=..."
                )
            source = f"{judge_model} via {base}"
        else:
            creds = _litellm_credentials(name, judge_model, env, key)
            if creds.status == Status.FAIL:
                return creds
            source = judge_model
        if not opts.live_judge:
            return CheckResult(name, Status.OK, f"credentials found for {source} (not contacted)")
        return self._ping_judge(judge_model, source, base, key)

    def _ping_judge(
        self, judge_model: str, source: str, base: str | None = None, key: str | None = None
    ) -> CheckResult:
        """Send the same one-line request the run's judge preflight sends, to the same endpoint."""
        name = "Judge"
        judge_env = {"JUDGE_MODEL_ID": judge_model}
        judge_env.update({k: v for k, v in (("JUDGE_API_BASE", base), ("JUDGE_API_KEY", key)) if v})
        try:
            from unittest import mock

            from llm_backend.init_backend import get_llm_backend_for_judge

            with mock.patch.dict(os.environ, judge_env):
                backend = get_llm_backend_for_judge()
                # One attempt: the backend's retries turn every error, a wrong key included, into
                # "Max retries exceeded" after about 30 seconds and drop the provider's message.
                backend.retry = False
                backend.inference("Say ok.", system_prompt="Reply with exactly 'ok'.")
        except Exception as exc:  # noqa: BLE001 - every failure here is a reportable finding
            return CheckResult(
                name,
                Status.FAIL,
                f"{source} did not answer: {_first_line(str(exc))[:200]}",
                "Check the API key first, then credit/quota and --judge-model, or use --judge-backend codex",
            )
        return CheckResult(name, Status.OK, f"{source} answered a test request")

    # ------------------------------------------------------------------- ports

    def check_ports(self) -> CheckResult:
        ports = [(variable, int(self.env.get(variable) or default)) for variable, default in HOST_PORTS]
        # The API binds API_BIND_HOST like check_api_port_available(); the other two can listen on
        # every interface, and a wildcard bind conflicts with a listener on any address.
        api_host = self.env.get("API_BIND_HOST", "0.0.0.0")
        busy = [
            (variable, port)
            for variable, port in ports
            if _port_in_use(port, api_host if variable == "API_PORT" else "0.0.0.0")
        ]
        if busy:
            listed = ", ".join(f"{port} ({variable})" for variable, port in busy)
            fix = "Stop the other process or set the listed variable to a free port"
            # Since check_api_port_available() a run refuses to start when the API port is taken.
            # A run replaces a leftover SREGym port-forward on the MCP port itself, so the others warn.
            if any(variable == "API_PORT" for variable, _ in busy):
                return CheckResult("Host ports", Status.FAIL, f"already in use: {listed}; the run would not start", fix)
            return CheckResult("Host ports", Status.WARN, f"already in use: {listed}", fix)
        return CheckResult("Host ports", Status.OK, ", ".join(str(port) for _, port in ports) + " are free")

    def check_host_reachable(self) -> CheckResult:
        """Can an agent container open a connection back to the host's run ports?

        Containerized agents reach the run's API, MCP server, and Kubernetes
        proxy at host.docker.internal. A host firewall such as ufw drops that
        traffic on native Docker Engine, and the agent then waits silently
        until the agent timeout.
        """
        name = "Container to host"
        reg = self._agent_reg
        if self.options.use_external_harness or (reg is not None and not reg.container_isolation):
            return CheckResult(name, Status.SKIP, "the agent does not run in a container")
        if not self._docker_ok:
            return CheckResult(name, Status.SKIP, "Docker is not reachable")
        from sregym.service.container_runner import DEFAULT_AGENT_IMAGE

        image = self.env.get("SREGYM_AGENT_IMAGE") or DEFAULT_AGENT_IMAGE
        ports = {variable: int(self.env.get(variable) or default) for variable, default in HOST_PORTS}
        command = shlex.join(["python3", "-c", _REACH_SCRIPT, *map(str, ports.values())])
        code, out = self.run(
            ["docker", "run", "--rm", "--pull=never", *self._agent_network_args(), image, command],
            60,
        )
        if code != 0 and re.search(r"No such image|Unable to find image", out, re.IGNORECASE):
            return CheckResult(name, Status.SKIP, "agent image is not pulled yet, so this was not tested")
        states = dict(line.split(" ", 1) for line in out.splitlines() if re.match(r"^\d+ \S", line))
        if code != 0 or len(states) != len(ports):
            return CheckResult(name, Status.WARN, "could not test: " + (_first_line(out) or f"exit {code}"))
        blocked = [port for port in map(str, ports.values()) if states.get(port) == "blocked"]
        errors = [f"{port} ({state[6:]})" for port, state in states.items() if state.startswith("error:")]
        if blocked:
            listed = ", ".join(blocked)
            return CheckResult(
                name,
                Status.FAIL,
                f"connections from containers to host.docker.internal:{listed} time out; "
                "the agent could not reach the run API and would wait until --agent-timeout",
                _firewall_fix(blocked, self.run),
            )
        if errors:
            return CheckResult(name, Status.WARN, "could not reach host.docker.internal: " + "; ".join(errors))
        return CheckResult(name, Status.OK, f"agent containers can reach host ports {', '.join(states)}")

    def _agent_network_args(self) -> list[str]:
        """The network a run gives the agent container, as in ContainerRunner.

        Filtered agents sit on a bridge network behind the egress proxy. In open mode on Linux
        the agent uses the host network, where traffic to the host stays local and a firewall
        such as ufw does not drop it, so testing from a bridge there would report a false block.
        """
        if self.options.internet_access != "filtered" and platform.system() != "Darwin":
            return ["--network=host", "--add-host=host.docker.internal:host-gateway"]
        return ["--network=bridge", "--add-host=host.docker.internal:host-gateway"]

    def check_temp_mounts(self) -> CheckResult:
        """Can Docker mount folders from the temp directory into a container?

        A run copies credentials, the kubeconfig, and proxy certificates into
        fresh temp folders and mounts them into the agent container. Docker
        Desktop shares only the paths listed in its File Sharing settings,
        which on Linux do not include /tmp by default.
        """
        name = "Temp folder mounts"
        reg = self._agent_reg
        if self.options.use_external_harness or (reg is not None and not reg.container_isolation):
            return CheckResult(name, Status.SKIP, "the agent does not run in a container")
        if not self._docker_ok:
            return CheckResult(name, Status.SKIP, "Docker is not reachable")
        from sregym.service.container_runner import DEFAULT_AGENT_IMAGE

        image = self.env.get("SREGYM_AGENT_IMAGE") or DEFAULT_AGENT_IMAGE
        probe = Path(tempfile.mkdtemp(prefix="sregym-setup-check-"))
        try:
            (probe / "probe").write_text("ok")
            code, out = self.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--pull=never",
                    "--network=none",
                    "-v",
                    f"{probe}:/sregym-setup-check:ro",
                    image,
                    "cat /sregym-setup-check/probe",
                ],
                60,
            )
        finally:
            shutil.rmtree(probe, ignore_errors=True)
        root = probe.parent
        if code == 0 and "ok" in out:
            return CheckResult(name, Status.OK, f"Docker can mount folders from {root}")
        if re.search(r"No such image|Unable to find image", out, re.IGNORECASE):
            return CheckResult(name, Status.SKIP, "agent image is not pulled yet, so this was not tested")
        if re.search(r"mounts denied|not shared from the host", out, re.IGNORECASE):
            return CheckResult(
                name,
                Status.FAIL,
                f"Docker refuses to mount folders from {root}, where a run puts the agent's credentials "
                "and kubeconfig; the agent preflight would fail with 'mounts denied'",
                f"Add {root} under Docker Desktop -> Settings -> Resources -> File sharing, or use a temp "
                "folder Docker already shares: mkdir -p ~/.cache/sregym-tmp && export TMPDIR=~/.cache/sregym-tmp",
            )
        return CheckResult(name, Status.WARN, "could not test: " + (_first_line(out) or f"exit {code}"))

    def check_internet(self) -> CheckResult:
        """Can this machine reach the hosts a deploy downloads charts and images from?

        Helm and the kind nodes fetch from these hosts while the app deploys, so
        missing or unreliable DNS only shows up minutes into a run.
        """
        name = "Internet access"
        proxy = next((self.env[v] for v in ("HTTPS_PROXY", "https_proxy") if self.env.get(v)), None)
        if proxy:
            return CheckResult(
                name,
                Status.SKIP,
                f"traffic goes through the proxy {_without_credentials(proxy)}, so this was not tested",
            )
        endpoints = list(dict.fromkeys([*((host, 443) for host in DOWNLOAD_HOSTS), *self._run_specific_hosts()]))
        with ThreadPoolExecutor(max_workers=len(endpoints)) as pool:
            probes = pool.map(lambda endpoint: _probe_host(*endpoint), endpoints)
            results = {_endpoint_label(*endpoint): probe for endpoint, probe in zip(endpoints, probes, strict=True)}
        failed = {host: error for host, (error, _) in results.items() if error}
        if failed:
            listed = "; ".join(f"{host}: {error}" for host, error in failed.items())
            dns = all("resolve" in error for error in failed.values())
            fix = (
                "DNS is not answering. Check your network or DNS server (resolvectl status), then retry"
                if dns
                else "Check your network, VPN or firewall; a run downloads charts and images and calls the model API"
            )
            return CheckResult(name, Status.FAIL, f"cannot reach {listed}", fix)
        slowest_host, (_, slowest) = max(results.items(), key=lambda item: item[1][1])
        if slowest > SLOW_DNS_S:
            return CheckResult(
                name,
                Status.WARN,
                f"DNS is slow: looking up {slowest_host} took {slowest:.1f}s",
                "Helm chart and image downloads may time out during deploy. Check your DNS server "
                "(resolvectl status) or switch to a faster one",
            )
        return CheckResult(name, Status.OK, f"reached {len(results)} hosts this run needs: " + ", ".join(results))

    def _run_specific_hosts(self) -> list[tuple[str, int]]:
        """Endpoints this run needs beyond every deploy's: the agent's model API and --noise."""
        hosts = [(host, 443) for host in NOISE_HOSTS] if self.options.noise else []
        reg = self._agent_reg
        if reg is None or self.options.agent in MODEL_FREE_AGENTS or self.options.use_external_harness:
            return hosts
        # The filtered-mode allowlist names exactly the model hosts the agent calls; it
        # applies in open mode too, where the agent calls the same API without a filter.
        try:
            rules = self._agent_endpoint_rules(reg)
        except ValueError:
            return hosts  # unknown provider: reported by the allowlist check
        # Keep each rule's port: a custom AGENT_API_BASE such as http://localhost:8080/v1 is not on 443.
        return hosts + sorted({(r.host, r.port) for r in rules if r.host != "host.docker.internal"})

    # --------------------------------------------------------------------- run

    def run_all(self) -> list[CheckResult]:
        results: list[CheckResult] = []
        results.append(self.check_uv())
        results.append(self.check_submodule())
        results.extend(self.check_docker())
        results.append(self.check_agent_image())
        results.append(self.check_cluster())
        results.append(self.check_udev())
        results.append(self.check_calico_tier())
        results.append(self.check_problem())
        results.extend(self.check_agent())
        results.append(self.check_judge())
        results.append(self.check_ports())
        results.append(self.check_host_reachable())
        results.append(self.check_temp_mounts())
        results.append(self.check_internet())
        return results


# ----------------------------------------------------------------------- helpers


def _firewall_fix(ports: list[str], run: Runner) -> str:
    ufw_active = run(["systemctl", "is-active", "ufw"], 10)[1].strip() == "active"
    allow = f"sudo ufw allow from 172.16.0.0/12 to any port {','.join(ports)} proto tcp"
    if ufw_active:
        return f"ufw is active and drops this traffic. Allow Docker's networks to reach these ports: {allow}"
    return f"A host firewall drops traffic from Docker networks. Allow 172.16.0.0/12 to TCP {', '.join(ports)}"


def _known_problem_ids() -> list[str]:
    """Every problem id a run accepts for --problem.

    ProblemRegistry() ends by creating a KubeCtl, which exits the process when there is no
    kubeconfig. The ids do not need the cluster, so stand in for it: this check must still
    work, and report, when the cluster is the thing that is broken.
    """
    from unittest import mock

    from sregym.conductor.problems import registry

    with mock.patch.object(registry, "KubeCtl"):
        return registry.ProblemRegistry().get_problem_ids(all=True)


def _is_opencode_local_model(agent: str, model: str) -> bool:
    """Same rule as main._is_opencode_local_model()."""
    return agent == "opencode" and model.startswith("local/")


def _first_line(text: str) -> str:
    return next((line.strip() for line in (text or "").splitlines() if line.strip()), "")


def _summarize_kubectl_error(text: str) -> str:
    """Reduce kubectl's multi-line client-go noise to the part a person needs."""
    text = text or ""
    match = re.search(r'Get \\?"(https?://[^/"\\]+)', text) or re.search(r"connection to the server (\S+) was", text)
    server = match.group(1) if match else "the API server"
    for needle, message in (
        ("connection refused", f"{server} refused the connection"),
        ("was refused", f"{server} refused the connection"),
        ("i/o timeout", f"{server} did not answer"),
        ("no such host", f"{server} does not resolve"),
        ("Unauthorized", "credentials were rejected"),
        ("certificate", "TLS certificate was rejected"),
    ):
        if needle in text:
            return message
    # `kubectl -o json` prints an empty list before its error; skip the JSON.
    return _first_message_line(text)[:160] or "not reachable"


def _first_message_line(text: str) -> str:
    """First line of command output that is not JSON, which tools print alongside their errors."""
    return next(
        (line.strip() for line in (text or "").splitlines() if line.strip() and line.strip()[0] not in '{}[]"'), ""
    )


def _host_memory_gb() -> float | None:
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1024**3
    except (ValueError, OSError, AttributeError):
        return None


def _is_docker_vm(info: dict) -> bool:
    system = str(info.get("OperatingSystem", ""))
    return any(name in system for name in ("Docker Desktop", "OrbStack", "Colima", "Rancher Desktop"))


def _node_ready(node: dict) -> bool:
    for condition in node.get("status", {}).get("conditions", []):
        if condition.get("type") == "Ready":
            return condition.get("status") == "True"
    return False


def _required_uv_version(pyproject: Path) -> str | None:
    try:
        data = tomllib.loads(pyproject.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return data.get("tool", {}).get("uv", {}).get("required-version")


def _satisfies(version: str, specifier: str) -> bool:
    try:
        from packaging.specifiers import SpecifierSet

        return version in SpecifierSet(specifier)
    except Exception:  # noqa: BLE001 - an unparsable spec should not block the report
        return True


# Runs in a child process with the environment being checked, so the lookup never touches this
# process's os.environ. Prints only the credential method and region, never the keys.
_AWS_CHAIN_PROBE = """
import json
import botocore.session
session = botocore.session.Session()
try:
    creds = session.get_credentials()
except Exception as exc:
    print(json.dumps({"error": str(exc)}))
else:
    print(json.dumps({"method": creds.method if creds else None, "region": session.get_config_variable("region")}))
"""


def _aws_credentials(name: str, model: str, env: dict[str, str]) -> CheckResult:
    """Bedrock signs with the AWS credential chain: env keys, a profile or SSO, or an instance role."""
    from clients.harness.bedrock import bedrock_region

    try:
        probe = subprocess.run(
            [sys.executable, "-I", "-c", _AWS_CHAIN_PROBE],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        found = json.loads(probe.stdout)
    except (subprocess.SubprocessError, ValueError) as exc:
        return CheckResult(name, Status.WARN, f"could not look up AWS credentials for {model}: {exc}")
    if found.get("error"):
        return CheckResult(
            name, Status.FAIL, f"{model}: AWS credentials failed to load: {found['error']}", "aws sso login"
        )
    if not found.get("method"):
        return CheckResult(
            name,
            Status.FAIL,
            f"{model} needs AWS credentials",
            "set AWS_PROFILE (and aws sso login), export AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY, or use an instance role",
        )
    region = bedrock_region(env) or env.get("AWS_REGION_NAME") or found.get("region")
    if not region:
        return CheckResult(name, Status.FAIL, f"{model} needs an AWS region", "export AWS_REGION=...")
    return CheckResult(name, Status.OK, f"AWS credentials ({found['method']}) for {model} in {region}")


def _litellm_credentials(name: str, model: str, env: dict[str, str], api_key: str | None = None) -> CheckResult:
    if is_bedrock_model(model) or is_bedrock_profile(model):
        return _aws_credentials(name, model, env)
    if api_key and api_key.strip():
        return CheckResult(name, Status.OK, f"Explicit API key set for {model}")
    try:
        from unittest import mock

        import litellm

        # validate_environment only reads os.environ, so evaluate it against the
        # environment being checked; patch.dict restores the real one afterwards.
        with mock.patch.dict(os.environ, env, clear=True):
            report = litellm.validate_environment(model)
    except Exception as exc:  # noqa: BLE001 - an unknown provider should warn, not crash the report
        return CheckResult(name, Status.WARN, f"could not work out the credentials for {model}: {exc}")
    missing = report.get("missing_keys") or []
    if missing:
        return CheckResult(name, Status.FAIL, f"{model} needs {', '.join(missing)}", f"export {missing[0]}=...")
    return CheckResult(name, Status.OK, f"credentials found for {model}")


def _without_credentials(url: str) -> str:
    """Drop user:password@ from a URL; people paste this output into issues."""
    return re.sub(r"(?<=://)[^/@\s]*@", "", url)


def _endpoint_label(host: str, port: int) -> str:
    return host if port == 443 else f"{host}:{port}"


def _probe_host(host: str, port: int = 443) -> tuple[str, float]:
    """Resolve a host and open a connection to its port; return (error or "", DNS seconds)."""
    start = time.monotonic()
    # getaddrinfo has no timeout of its own, so bound it from a worker thread, and do
    # not wait for that thread on the way out: a hung lookup must not hang the check.
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        addresses = pool.submit(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM).result(
            timeout=NETWORK_TIMEOUT_S
        )
    except TimeoutError:
        return f"does not resolve (DNS gave no answer in {NETWORK_TIMEOUT_S}s)", NETWORK_TIMEOUT_S
    except OSError as exc:
        return f"does not resolve ({exc.strerror or exc})", time.monotonic() - start
    finally:
        pool.shutdown(wait=False)
    dns_seconds = time.monotonic() - start
    family, kind, proto, _, address = addresses[0]
    try:
        with socket.socket(family, kind, proto) as sock:
            sock.settimeout(NETWORK_TIMEOUT_S)
            sock.connect(address)
    except OSError as exc:
        return f"port {port} unreachable ({exc.strerror or exc})", dns_seconds
    return "", dns_seconds


def _port_in_use(port: int, host: str = "0.0.0.0") -> bool:
    """Whether a run binding host:port would find it taken.

    On Linux a bind to the wildcard address conflicts with a listener on any address. macOS
    lets that SO_REUSEADDR bind succeed next to a 127.0.0.1 listener, so also try connecting
    to the loopback address, which finds such a listener on both systems.
    """
    return _bind_conflicts(port, host) or _accepts_connection(port)


def _bind_conflicts(port: int, host: str) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        # Like uvicorn, ignore a socket an earlier run left in TIME_WAIT.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return True
    return False


def _accepts_connection(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


# ----------------------------------------------------------------------- output

# Filled word badges rather than emoji or symbols: terminal fonts draw ✅ as a
# small dim outline, and a one-cell symbol is hard to read even on a colored
# block, while a colored word is visible at a glance.
_BADGES = {
    Status.OK: "[bold black on green] PASS [/]",
    Status.WARN: "[bold black on yellow] WARN [/]",
    Status.FAIL: "[bold white on red] FAIL [/]",
    Status.SKIP: "[dim] SKIP [/]",
}
_STYLES = {Status.OK: "green", Status.WARN: "yellow", Status.FAIL: "red", Status.SKIP: "dim"}


def render(results: Iterable[CheckResult], options: SetupCheckOptions, console=None) -> None:
    from rich.console import Console
    from rich.markup import escape
    from rich.table import Table

    console = console or Console()
    results = list(results)
    table = Table(
        title=(
            f"SREGym setup check — agent {options.agent}, model {options.model}, "
            f"profile {options.profile}, internet {options.internet_access}"
        ),
        show_lines=False,
        expand=False,
    )
    table.add_column("", width=6, no_wrap=True)
    table.add_column("Check", style="bold")
    # Fold rather than cut long words: fix lines hold commands such as a full image digest to copy.
    table.add_column("Result", overflow="fold")
    for r in results:
        # Details quote command output and error messages, which can contain
        # square brackets that Rich would otherwise read as markup.
        detail = f"[{_STYLES[r.status]}]{escape(r.detail)}[/]"
        if r.fix and r.status in (Status.FAIL, Status.WARN):
            detail += f"\n[cyan]→ {escape(r.fix)}[/]"
        table.add_row(_BADGES[r.status], escape(r.name), detail)
    console.print(table)

    fails = sum(r.status == Status.FAIL for r in results)
    warns = sum(r.status == Status.WARN for r in results)
    if fails:
        console.print(
            f"{_BADGES[Status.FAIL]} [red bold]{fails} blocker(s)[/], {warns} warning(s). "
            "Fix the blockers before starting a run."
        )
    elif warns:
        console.print(f"{_BADGES[Status.OK]} [green bold]Ready to run[/] with {warns} warning(s).")
    else:
        console.print(f"{_BADGES[Status.OK]} [green bold]Ready to run.[/]")


def run_setup_check(options: SetupCheckOptions, console=None) -> int:
    """Run every check, print the report, and return a process exit code."""
    results = SetupChecker(options).run_all()
    render(results, options, console)
    return 1 if any(r.status == Status.FAIL for r in results) else 0


if __name__ == "__main__":
    sys.exit(run_setup_check(SetupCheckOptions()))
