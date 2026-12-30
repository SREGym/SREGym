"""Generate Harbor tasks from SREGym problems.

Usage:
    uv run python -m sregym.harbor.adapter --output-dir datasets/sregym
    uv run python -m sregym.harbor.adapter --suite sregym-lite --output-dir datasets/sregym-lite
    uv run python -m sregym.harbor.adapter --task-ids network_policy_block incorrect_image

Each generated task is one unprivileged container built on the SREGym Harbor
image (``docker/harbor``): a four-node k3s cluster, the backend that deploys the
problem and grades it with the problem's mitigation oracle, and the agent, which
runs as an unprivileged user. See ``sregym/harbor/backend.py`` and
``docs/harbor.md``.

Problem metadata is read by constructing each problem against a placeholder
kubeconfig, so no cluster is needed. Problems that cannot run in the per-task
KIND cluster, or cannot be graded, are skipped with the reason reported.
"""

import argparse
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

from sregym.harbor import protocol, selftest

TEMPLATE_DIR = Path(__file__).parent / "task-template"
DATASET_README = Path(__file__).parent / "dataset-readme.md"
ON_CALL_INSTRUCTION = (
    "You are the on-call SRE. An incident is in progress. Find and fix the root cause, then verify recovery.\n"
)
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BACKEND_IMAGE = (
    "ghcr.io/sregym/sregym-harbor:610b5cf3e1c5@sha256:3178d3785502997f173ef2aa92471aa858e34e51ab869dfccc7919d928d96dab"
)
# Docker settings shipped in every task (see the file's comment).
DOCKER_SETTINGS = REPO_ROOT / "docker" / "harbor" / "local-docker.yaml"
# SREGym's own runner gives agents 1800s per attempt.
DEFAULT_AGENT_TIMEOUT_S = 1800
# Task container resources. Measured on plain Docker with no limits, the
# largest working sets were about 9 GB (Astronomy Shop) and the k3s volume grew
# to 17 GB; every generated task was validated at this size. Daytona refuses
# more than 4 CPUs / 8 GiB unless the organization's limits are raised.
DEFAULT_CPUS = 8
DEFAULT_MEMORY_MB = 16384
DEFAULT_STORAGE_MB = 30720

# Minimum allocations exercised by the larger workloads in Hub revision 6.
# Requests above the tested minimum still apply.
_RESOURCE_FLOORS = {
    # CPU cores, memory MiB, storage MiB
    "airport_meal_clearing": (12, 28672, 51200),
    "metering_corrections_handoff": (12, 24576, 40960),
    "shuffle_scale_out": (12, 24576, 40960),
}

# Default oracle budget: the base mitigation oracle waits up to 60s for
# rollouts, and custom oracles can declare a longer evaluation_timeout_seconds.
DEFAULT_GRADE_TIMEOUT_S = 900
# Each healthcheck blocks for up to READY_WAIT_S. Harbor fails the trial when a
# check outlives its timeout rather than retrying, and on a loaded Docker host
# `docker exec` alone has taken minutes, so leave a wide margin.
READY_WAIT_S = 120
READY_EXEC_MARGIN_S = 240
# Some private problems deploy for 30+ minutes and then wait up to 18 minutes
# for the fault to reach telemetry, so setup can exceed an hour.
READY_BUDGET_S = 7200
# Problems graded by Prometheus alerts let the application run this long before
# the fault is injected. AlertOracle ignores alerts already firing at injection;
# right after deployment, chronic ones (e.g. ContainerCPUThrottling on Astronomy
# Shop's Grafana, SREGym#745) are still pending, so they would fire later and
# fail the grade. Alert rules wait up to 2m and Prometheus evaluates every 1m.
ALERT_STEADY_STATE_S = 300

_OFFLINE_KUBECONFIG = """\
apiVersion: v1
kind: Config
clusters: [{name: offline, cluster: {server: "https://127.0.0.1:9"}}]
contexts: [{name: offline, context: {cluster: offline, user: offline}}]
current-context: offline
users: [{name: offline, user: {token: offline}}]
"""


# Problems the unprivileged k3s cluster cannot run, with the reason. Validate a
# problem with docker/userns-k3s/validate-sregym.sh before removing it here.
K3S_UNSUPPORTED = {
    "kubelet_crash": "injects its fault with docker exec into KIND node containers",
    "kubelet_eviction_threshold_misconfig": "injects its fault with docker exec into KIND node containers",
    "calico_route_reflector_label_drift_hotel_reservation": "needs Calico; the cluster runs flannel",
    "pod_cidr_exhaustion_hotel_reservation": "needs Calico; the cluster runs flannel",
    "node_conntrack_exhaustion_hotel_reservation": "writes a host-global sysctl",
    "workload_imbalance": "replaces the kube-proxy DaemonSet; k3s has kube-proxy built in",
    "cumulative_admission_webhook_timeout_hotel_reservation": (
        "needs NetworkPolicy to drop the API server's webhook calls, as Calico does; "
        "k3s's kube-router rejects them at once, so they never time out"
    ),
    "missing_stale_cache_fallback_astronomy_shop": (
        "injects its fault with Chaos Mesh, whose chaos-daemon bind-mounts the node's /sys; "
        "the unprivileged cluster forbids that mount"
    ),
    "missing_stale_cache_fallback_long_delay_astronomy_shop": (
        "injects its fault with Chaos Mesh, whose chaos-daemon bind-mounts the node's /sys; "
        "the unprivileged cluster forbids that mount"
    ),
    "gitlab_support_notifications_repeated": (
        "injects its fault with Chaos Mesh, whose chaos-daemon bind-mounts the node's /sys; "
        "the unprivileged cluster forbids that mount"
    ),
}

# Problems that need far more than one task container should hold, with the
# reason. Measured on plain Docker with no limits.
TOO_LARGE = {
    "trainticket_f17_nested_sql_select_clause_error": (
        "deploys Train Ticket, whose dozens of services need about 29 GB of memory and 22 CPUs"
    ),
    "trainticket_f22_sql_column_name_mismatch_error": (
        "deploys Train Ticket, whose dozens of services need about 29 GB of memory and 22 CPUs"
    ),
    "capacity_decrease_rpc_retry_storm": (
        "its retry storm grows memory without bound (15 GB of 16 GiB, then thrashing the host)"
    ),
    "load_spike_rpc_retry_storm": "its retry storm grows memory without bound (16 GiB, then thrashing the host)",
}

# Astronomy Shop's feature-flag faults (flagd), graded by Prometheus alerts.
# Their alerts fire and clear minutes after the fault and the fix, so the grade
# depends on timing: the reference solution failed some runs on alerts that were
# still firing, and agents mostly fail the same way. Saturated besides.
_FLAG_FAULT = (
    "is an Astronomy Shop feature-flag fault graded by Prometheus alerts, which lag the fault and the fix unpredictably"
)
FLAKY_ALERT_GRADED = {
    problem_id: _FLAG_FAULT
    for problem_id in (
        "astronomy_shop_ad_service_failure",
        "astronomy_shop_ad_service_high_cpu",
        "astronomy_shop_ad_service_image_slow_load",
        "astronomy_shop_ad_service_manual_gc",
        "astronomy_shop_cart_service_failure",
        "astronomy_shop_failed_readiness_probe",
        "astronomy_shop_payment_service_failure",
        "astronomy_shop_product_catalog_service_failure",
        "kafka_queue_problems",
        "loadgenerator_flood_homepage",
    )
}


@dataclass
class ProblemInfo:
    problem_id: str
    app_name: str
    app_description: str
    namespaces: list[str]
    grade_timeout_s: int = DEFAULT_GRADE_TIMEOUT_S
    steady_state_s: int = 0
    #: The shortest budget at which this problem measures reasoning rather than typing speed, from
    #: the problem's own ``min_agent_timeout_s``. Problems that do not set one are left at the
    #: generator's value; a generator value above a problem's minimum still wins, so raising the
    #: fleet-wide budget never shortens anyone's.
    min_agent_timeout_s: int = 0


SELFTEST = ProblemInfo(
    problem_id=selftest.PROBLEM_ID,
    app_name=selftest.APP_NAME,
    app_description=selftest.APP_DESCRIPTION,
    namespaces=[selftest.NAMESPACE],
    grade_timeout_s=selftest.GRADE_TIMEOUT_S + 60,
)


@dataclass
class Inspection:
    eligible: list[ProblemInfo] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)


DEFAULT_DATASET_NAME = "sregym/sregym"
SELFTEST_DATASET_NAME = "sregym/harbor-selftest"
# Title and summary shown on Harbor Hub for the datasets SREGym publishes.
_DATASET_TEXT = {
    "sregym/sregym-2.0": (
        "SREGym 2.0",
        "This Harbor subset contains {count} SREGym 2.0 problems across {apps}.",
    ),
    "sregym/sregym": (
        "SREGym",
        "This dataset contains {count} SREGym problems across {apps}.",
    ),
    "sregym/sregym-lite": (
        "SREGym-Lite",
        "SREGym-Lite is a curated set of {count} SREGym problems across {apps}.",
    ),
    SELFTEST_DATASET_NAME: (
        "SREGym Harbor self-test",
        "A single small task that checks whether a Harbor environment can run SREGym: "
        "its unprivileged cluster, the API proxy, grading and the "
        "reference solution. It takes a few minutes.",
    ),
}


def task_name(problem_id: str) -> str:
    """Stable Harbor task/directory name for a problem ID."""
    return "".join(c if c.isalnum() else "-" for c in problem_id.lower()).strip("-")


def _oracle_tree(oracle):
    """``oracle`` and every oracle it composes, at any depth.

    A CompoundedOracle holds no grading budget and is not alert-graded itself,
    so a problem that wraps its oracle in one would otherwise lose both.
    """
    yield oracle
    for child in (getattr(oracle, "oracles", None) or {}).values():
        yield from _oracle_tree(child)


def harbor_skip_reason(problem_id: str, registry=None) -> str | None:
    """Why the Harbor runtime cannot run ``problem_id``, known without a cluster; None if it can."""
    from sregym.conductor.problems.environment_ports import SOURCE_PORTS

    if registry is None:
        from sregym.conductor.problems.registry import ProblemRegistry

        registry = ProblemRegistry()
    if problem_id in registry.non_emulated_cluster_problems:
        return "requires a non-emulated cluster"
    for table in (K3S_UNSUPPORTED, TOO_LARGE, FLAKY_ALERT_GRADED):
        if problem_id in table:
            return table[problem_id]
    # Problems ported to another application inject the same fault, so they
    # inherit their source problem's k3s limitation.
    port_sources = {port_id: source for source, (port_id, _) in SOURCE_PORTS.items()}
    source = port_sources.get(problem_id)
    if source in K3S_UNSUPPORTED:
        return f"port of {source}, which {K3S_UNSUPPORTED[source]}"
    return None


def _inspect_in_this_process(problem_ids: list[str] | None) -> Inspection:
    """Inspect problems. Must run with KUBECONFIG set before kubernetes is imported."""
    from sregym.conductor.oracles.alert_oracle import AlertOracle
    from sregym.conductor.problems.registry import ProblemRegistry

    inspection = Inspection()
    registry = ProblemRegistry()
    all_ids = registry.get_problem_ids(all=True)
    unknown = sorted(set(problem_ids or ()) - set(all_ids))
    if unknown:
        raise ValueError(f"Unknown SREGym problem IDs: {', '.join(unknown)}")
    for problem_id in problem_ids or all_ids:
        reason = harbor_skip_reason(problem_id, registry)
        if reason:
            inspection.skipped[problem_id] = reason
            continue
        try:
            problem = registry.get_problem(problem_id)()
        except (Exception, SystemExit) as exc:  # KubeCtl exits on API errors
            inspection.skipped[problem_id] = f"cannot be inspected without a cluster ({type(exc).__name__})"
            continue
        oracle = getattr(problem, "mitigation_oracle", None)
        if oracle is None:
            inspection.skipped[problem_id] = "has no mitigation oracle to grade with"
            continue
        app = problem.app
        graders = list(_oracle_tree(oracle))
        oracle_timeout = max(getattr(grader, "evaluation_timeout_seconds", None) or 0 for grader in graders)
        steady_state_s = int(getattr(problem, "baseline_duration_s", 0) or 0)
        if any(isinstance(grader, AlertOracle) for grader in graders):
            steady_state_s = max(steady_state_s, ALERT_STEADY_STATE_S)
        inspection.eligible.append(
            ProblemInfo(
                problem_id=problem_id,
                app_name=app.app_name,
                app_description=str(app.description).strip(),
                # ``agent_namespaces`` first: an application that spans namespaces but can only
                # set ``namespaces`` after deploy (the conductor reads that one before deploy) is
                # inspected here without a cluster, and would otherwise describe itself as one.
                namespaces=list(
                    getattr(app, "agent_namespaces", None) or getattr(app, "namespaces", None) or [app.namespace]
                ),
                grade_timeout_s=max(DEFAULT_GRADE_TIMEOUT_S, int(oracle_timeout) + 300),
                steady_state_s=steady_state_s,
                min_agent_timeout_s=int(getattr(problem, "min_agent_timeout_s", 0) or 0),
            )
        )
    return inspection


def _inspection_worker(output: str, problem_ids: list[str]) -> None:
    """Child-process entry point for inspect_problems()."""
    # Connection failures against the placeholder cluster are expected, and
    # constructors print progress; keep both out of the generator's output.
    sregym_logger = logging.getLogger("all")
    sregym_logger.addHandler(logging.NullHandler())
    sregym_logger.propagate = False
    try:
        with contextlib.redirect_stdout(sys.stderr):
            inspection = _inspect_in_this_process(problem_ids or None)
        result = {"eligible": [asdict(info) for info in inspection.eligible], "skipped": inspection.skipped}
    except ValueError as exc:
        result = {"error": str(exc)}
    Path(output).write_text(json.dumps(result))


def inspect_problems(problem_ids: list[str] | None = None) -> Inspection:
    """Collect metadata for eligible problems and reasons for the rest.

    Problem constructors build their app and oracle objects without contacting
    the API server, apart from a few that inspect nodes. Inspection runs in a
    child process whose kubeconfig points at a closed local port, so it never
    touches whatever cluster the caller's kubeconfig selects.
    """
    with tempfile.TemporaryDirectory() as tmp:
        kubeconfig = Path(tmp) / "kubeconfig"
        kubeconfig.write_text(_OFFLINE_KUBECONFIG)
        output = Path(tmp) / "inspection.json"
        # The child adopts the offline kubeconfig itself, before importing
        # SREGym. A dedicated variable survives wrappers that rewrite
        # KUBECONFIG for child processes, such as the test suite's guard.
        env = {**os.environ, "KUBECONFIG": str(kubeconfig), "SREGYM_INSPECTION_KUBECONFIG": str(kubeconfig)}
        command = [
            sys.executable,
            "-c",
            "import os, sys; os.environ['KUBECONFIG'] = os.environ.pop('SREGYM_INSPECTION_KUBECONFIG'); "
            "from sregym.harbor.adapter import _inspection_worker; "
            "_inspection_worker(sys.argv[1], sys.argv[2:])",
            str(output),
            *(problem_ids or ()),
        ]
        completed = subprocess.run(command, cwd=REPO_ROOT, env=env, capture_output=True, text=True)
        if completed.returncode != 0 or not output.exists():
            raise RuntimeError(f"Problem inspection failed:\n{completed.stderr[-4000:]}")
        result = json.loads(output.read_text())
    if "error" in result:
        raise ValueError(result["error"])
    return Inspection(
        eligible=[ProblemInfo(**info) for info in result["eligible"]],
        skipped=result["skipped"],
    )


# Keep the MCP entrypoint's pod-policy handshake in sync with the backend.
# Other MCP files, charts, build files and dependencies stay in the base image.
OVERLAY_PATHS = ("sregym", "mcp_server/sregym_mcp_server.py", "docker/images.lock.json")
OVERLAY_DIR = "overlay"
OVERLAY_DELETIONS = ".overlay-deleted"
_OVERLAY_DOCKERFILE = f"""
# SREGym code this task needs that the base image lacks (a private dataset
# ships it with each task). /opt/sregym stays root-only.
COPY {OVERLAY_DIR}/ /opt/sregym/
RUN if [ -f /opt/sregym/{OVERLAY_DELETIONS} ]; then \\
        cd /opt/sregym && xargs -r -d '\\n' rm -f -- < {OVERLAY_DELETIONS} && rm -f {OVERLAY_DELETIONS}; \\
    fi
"""


def overlay_changes(base_ref: str) -> tuple[list[str], list[str]]:
    """Files under OVERLAY_PATHS that differ between base_ref and HEAD: (changed, deleted).

    Reads committed content only, so an overlay reproduces a commit, not a
    working tree. Dependency changes cannot be overlaid; they need a new base image.
    """

    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, check=True).stdout

    git("rev-parse", "--verify", f"{base_ref}^{{commit}}")
    locked = git("diff", "--name-only", base_ref, "HEAD", "--", "pyproject.toml", "uv.lock").split()
    if locked:
        raise ValueError(f"Dependencies changed since {base_ref} ({', '.join(locked)}); build a new base image instead")
    changed, deleted = [], []
    for line in git("diff", "--name-status", "--no-renames", base_ref, "HEAD", "--", *OVERLAY_PATHS).splitlines():
        status, path = line.split("\t", 1)
        (deleted if status == "D" else changed).append(path)
    return changed, deleted


def _render(text: str, values: dict[str, str]) -> str:
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    # BibTeX uses double braces too; a leftover placeholder is {{lowercase_name}}.
    leftover = re.search(r"\{\{[a-z_]+\}\}", text)
    if leftover:
        raise ValueError(f"Unrendered template placeholder near: {text[leftover.start() :][:40]!r}")
    return text


class SREGymAdapter:
    """Writes one Harbor task directory per eligible SREGym problem."""

    def __init__(
        self,
        output_dir: Path,
        *,
        limit: int | None = None,
        overwrite: bool = False,
        task_ids: list[str] | None = None,
        self_test: bool = False,
        on_call_only: bool = False,
        backend_image: str = DEFAULT_BACKEND_IMAGE,
        agent_timeout: int = DEFAULT_AGENT_TIMEOUT_S,
        cpus: int = DEFAULT_CPUS,
        memory_mb: int = DEFAULT_MEMORY_MB,
        storage_mb: int = DEFAULT_STORAGE_MB,
        dataset_name: str = DEFAULT_DATASET_NAME,
        task_image_repo: str | None = None,
        overlay_base: str | None = None,
    ):
        self.output_dir = output_dir
        self.limit = limit
        self.overwrite = overwrite
        self.task_ids = task_ids
        self.self_test = self_test
        self.on_call_only = on_call_only
        self.backend_image = backend_image
        self.agent_timeout = agent_timeout
        self.cpus = cpus
        self.memory_mb = memory_mb
        self.storage_mb = storage_mb
        self.dataset_name = dataset_name
        self.task_image_repo = task_image_repo
        self.overlay_base = overlay_base
        self._overlay: tuple[list[str], list[str]] | None = None
        if overlay_base and task_image_repo:
            raise ValueError("--overlay-base and --task-image-repo cannot be combined: overlays build on the provider")

    def task_image(self, info: ProblemInfo) -> str | None:
        """Prebuilt image for a task, tagged with its name and the backend image it builds on."""
        if not self.task_image_repo:
            return None
        # Prefer the release tag in name:tag@digest. Digest-only overrides
        # keep their existing hash suffix. A registry port is not a tag.
        name, _, digest = self.backend_image.partition("@")
        _, _, backend_tag = name.rsplit("/", 1)[-1].partition(":")
        if not backend_tag:
            _, _, backend_tag = digest.partition(":")
        if not backend_tag:
            raise ValueError(
                f"--backend-image must name a tag or digest to derive task image tags: {self.backend_image}"
            )
        tag = f"{task_name(info.problem_id)}-{backend_tag}"
        if len(tag) > 128:
            raise ValueError(f"Task image tag is longer than Docker allows (128): {tag}")
        return f"{self.task_image_repo}:{tag}"

    def _values(self, info: ProblemInfo) -> dict[str, str]:
        # The generated scorer must agree with the classification the oracles and
        # the backend use, and it cannot import it: /tests/score.py runs under
        # whatever `python3` the provider's exec environment resolves, which is
        # the SREGym venv only when the image's ENV applies (it does not on
        # every provider -- see docker/harbor/sregym-env.sh), and importing
        # sregym.conductor would pull the whole conductor in for one constant.
        # Rendering the value is what keeps the two from drifting.
        from sregym.conductor.oracles.failure import SCORED_CLASSES

        if len(info.namespaces) > 1:
            namespace_block = (
                f"Namespaces: {', '.join(info.namespaces)}\n"
                "(This scenario spans multiple namespaces; investigate all of them.)"
            )
        else:
            namespace_block = f"Namespace: {info.namespaces[0]}"
        app_slug = task_name(info.app_name)
        image = self.task_image(info)
        cpus, memory, storage = _RESOURCE_FLOORS.get(info.problem_id, (0, 0, 0))
        return {
            "docker_image_line": f'docker_image = "{image}"' if image else "",
            "task_name": task_name(info.problem_id),
            "problem_id": info.problem_id,
            "steady_state_s": str(info.steady_state_s),
            "app_name": info.app_name,
            "app_description": info.app_description,
            "namespace_block": namespace_block,
            "keywords": json.dumps(["sregym", "sre", "kubernetes", app_slug]),
            "agent_timeout": f"{float(max(self.agent_timeout, info.min_agent_timeout_s))}",
            "cpus": str(max(cpus, self.cpus)),
            "memory_mb": str(max(memory, self.memory_mb)),
            "storage_mb": str(max(storage, self.storage_mb)),
            "dataset_name": self.dataset_name,
            "grade_timeout": str(info.grade_timeout_s),
            "grade_timeout_hook": f"{float(info.grade_timeout_s + 60)}",
            "scored_failure_classes": " ".join(sorted(SCORED_CLASSES)),
            "ready_wait": str(READY_WAIT_S),
            "ready_timeout": f"{float(READY_WAIT_S + READY_EXEC_MARGIN_S)}",
            "ready_retries": str(READY_BUDGET_S // READY_WAIT_S),
            "backend_image": self.backend_image,
            "api_port": str(protocol.API_PORT),
            "grade_port": str(protocol.GRADE_PORT),
            "grade_path": protocol.GRADE_PATH,
            "grade_token_path": protocol.GRADE_TOKEN_PATH,
            "log_dir": protocol.LOG_DIR,
            "kubeconfig_name": protocol.KUBECONFIG_NAME,
            "state_name": protocol.STATE_NAME,
            "status_name": protocol.STATUS_NAME,
            "state_ready": protocol.STATE_READY,
            "state_failed": protocol.STATE_FAILED,
        }

    def generate_task(self, info: ProblemInfo) -> Path:
        task_dir = self.output_dir / task_name(info.problem_id)
        if task_dir.exists():
            if not self.overwrite:
                raise FileExistsError(f"{task_dir} exists; pass --overwrite to replace it")
            shutil.rmtree(task_dir)
        values = self._values(info)
        for source in sorted(TEMPLATE_DIR.rglob("*")):
            if source.is_dir() or "__pycache__" in source.parts:
                continue
            target = task_dir / source.relative_to(TEMPLATE_DIR)
            target.parent.mkdir(parents=True, exist_ok=True)
            if self.on_call_only and source.name == "instruction.md":
                target.write_text(ON_CALL_INSTRUCTION)
                continue
            target.write_text(_render(source.read_text(), values))
            if source.suffix == ".sh" or source.name == "sregym-ready":
                target.chmod(0o755)
        # Harbor copies this directory as root and runs solve.sh as the agent.
        # Directory traversal must work even when the builder uses umask 077.
        (task_dir / "solution").chmod(0o755)
        # Harbor's docker environment merges a task's own compose file, so the
        # settings the cluster needs travel with the task: no flags for users.
        shutil.copyfile(DOCKER_SETTINGS, task_dir / "environment" / "docker-compose.yaml")
        environment = task_dir / "environment"
        if self.overlay_base:
            self._write_overlay(environment)
        if info.problem_id == "airport_meal_clearing":
            # Build all four JARs with the checksummed JDK and Kafka libraries.
            # There is no Docker daemon in the unprivileged trial container.
            with (environment / "Dockerfile").open("a") as build:
                build.write(
                    "\nRUN --mount=type=cache,target=/var/cache/meal-build,sharing=locked "
                    "cd /opt/sregym/sregym/conductor/problems/assets/airport_meal_clearing && "
                    "MEAL_BUILD_CACHE=/var/cache/meal-build MEAL_BUILD_DISPATCH=1 bash stream/build.sh\n"
                )
        elif info.problem_id == "shuffle_scale_out":
            self._bundle_shuffle(environment)
        return task_dir

    @staticmethod
    def _bundle_shuffle(environment: Path) -> None:
        """Build the same two local images as native SREGym and preload the k3s workers."""
        source = REPO_ROOT / "docker/apps/shuffle"
        for name in ("go.mod", "go.sum", "harness.py", "provider.py", "bundle_images.py"):
            shutil.copyfile(source / name, environment / name)
        for folder in ("cmd", "producer", "shared"):
            for path in (source / folder).rglob("*.go"):
                dest = environment / path.relative_to(source)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, dest)
        dockerfile = environment / "Dockerfile"
        dockerfile.write_text(
            (source / "Dockerfile").read_text()
            + "\n"
            + dockerfile.read_text()
            + "\nCOPY harness.py provider.py /opt/sregym/docker/apps/shuffle/\n"
            + "RUN --mount=type=bind,from=runtime,source=/,target=/orderfs,ro "
            "--mount=type=bind,from=helper,source=/,target=/helperfs,ro "
            "--mount=type=bind,source=bundle_images.py,target=/tmp/bundle_images.py,ro "
            "python3 /tmp/bundle_images.py\n"
        )

    def _write_overlay(self, environment: Path) -> None:
        if self._overlay is None:
            self._overlay = overlay_changes(self.overlay_base)
        changed, deleted = self._overlay
        if not changed and not deleted:
            return
        root = environment / OVERLAY_DIR
        for path in changed:
            content = subprocess.run(
                ["git", "show", f"HEAD:{path}"], cwd=REPO_ROOT, capture_output=True, check=True
            ).stdout
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        if deleted:
            root.mkdir(parents=True, exist_ok=True)
            (root / OVERLAY_DELETIONS).write_text("".join(f"{path}\n" for path in deleted))
        with (environment / "Dockerfile").open("a") as dockerfile:
            dockerfile.write(_OVERLAY_DOCKERFILE)

    def write_dataset_readme(self) -> Path:
        """Write the dataset README that Harbor Hub shows, listing every task in the directory."""
        configs = [tomllib.loads(p.read_text()) for p in sorted(self.output_dir.glob("*/task.toml"))]
        apps = {c.get("metadata", {}).get("application", "") for c in configs}
        title, summary = _DATASET_TEXT.get(self.dataset_name, (self.dataset_name, "{count} SREGym tasks."))
        readme = self.output_dir / "README.md"
        readme.write_text(
            _render(
                DATASET_README.read_text(),
                {
                    "dataset_title": title,
                    "dataset_summary": summary.format(
                        count=len(configs), apps=f"{len(apps)} application" + ("s" if len(apps) != 1 else "")
                    ),
                    "dataset_name": self.dataset_name,
                    **{
                        key: str(max(c["environment"][key] for c in configs))
                        for key in ("cpus", "memory_mb", "storage_mb")
                    },
                },
            )
        )
        return readme

    def run(self) -> tuple[list[Path], dict[str, str]]:
        inspection = Inspection(eligible=[SELFTEST]) if self.self_test else inspect_problems(self.task_ids)
        eligible = inspection.eligible[: self.limit] if self.limit is not None else inspection.eligible
        self.output_dir.mkdir(parents=True, exist_ok=True)
        written = [self.generate_task(info) for info in eligible]
        if written:
            self.write_dataset_readme()
        return written, inspection.skipped


def main(argv=None) -> int:
    from sregym.conductor.problem_sets import PROBLEM_SETS

    parser = argparse.ArgumentParser(description="Generate Harbor tasks from SREGym problems.")
    parser.add_argument("--output-dir", type=Path, default=Path("datasets/sregym"), help="Where to write tasks")
    parser.add_argument("--limit", type=int, default=None, help="Generate only the first N eligible tasks")
    parser.add_argument("--overwrite", action="store_true", help="Replace existing task directories")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--task-ids", nargs="+", default=None, help="SREGym problem IDs to generate")
    selection.add_argument("--suite", choices=sorted(PROBLEM_SETS), help="Generate a named SREGym problem set")
    selection.add_argument(
        "--self-test",
        action="store_true",
        help="Generate only a small task that checks a Harbor environment can run SREGym",
    )
    parser.add_argument(
        "--backend-image",
        default=DEFAULT_BACKEND_IMAGE,
        help="SREGym Harbor image (docker/harbor) the task image is built on",
    )
    parser.add_argument(
        "--dataset-name",
        default=None,
        help="Harbor Hub dataset name used in the README (default: sregym/<suite>, sregym/harbor-selftest "
        f"or {DEFAULT_DATASET_NAME})",
    )
    parser.add_argument("--agent-timeout", type=int, default=DEFAULT_AGENT_TIMEOUT_S, help="Agent time limit (s)")
    parser.add_argument("--cpus", type=int, default=DEFAULT_CPUS, help="CPUs requested for the task container")
    parser.add_argument(
        "--memory-mb", type=int, default=DEFAULT_MEMORY_MB, help="Memory requested for the task container"
    )
    parser.add_argument(
        "--storage-mb", type=int, default=DEFAULT_STORAGE_MB, help="Disk requested for the task container"
    )
    parser.add_argument(
        "--task-image-repo",
        default=None,
        help="Registry repository for prebuilt task images (e.g. ghcr.io/sregym/sregym-harbor-task). "
        "Each task.toml then names docker_image, so providers pull instead of building; "
        "build and push them with python -m sregym.harbor.build_images",
    )
    parser.add_argument(
        "--overlay-base",
        default=None,
        help="Commit the --backend-image was built from. Each task carries changes since that commit to "
        "sregym/, the MCP server entrypoint and docker/images.lock.json",
    )
    args = parser.parse_args(argv)

    task_ids = list(PROBLEM_SETS[args.suite]) if args.suite else args.task_ids
    if args.dataset_name:
        dataset_name = args.dataset_name
    elif args.self_test:
        dataset_name = SELFTEST_DATASET_NAME
    elif args.suite == "2.0-harbor":
        dataset_name = "sregym/sregym-2.0"
    elif args.suite:
        dataset_name = f"sregym/{args.suite}"
    else:
        dataset_name = DEFAULT_DATASET_NAME
    adapter = SREGymAdapter(
        args.output_dir,
        limit=args.limit,
        overwrite=args.overwrite,
        task_ids=task_ids,
        self_test=args.self_test,
        # The same problem can belong to an older suite with a different prompt.
        on_call_only=args.suite in {"2.0", "2.0-harbor"},
        backend_image=args.backend_image,
        agent_timeout=args.agent_timeout,
        cpus=args.cpus,
        memory_mb=args.memory_mb,
        storage_mb=args.storage_mb,
        dataset_name=dataset_name,
        task_image_repo=args.task_image_repo,
        overlay_base=args.overlay_base,
    )
    try:
        written, skipped = adapter.run()
    except (ValueError, FileExistsError) as exc:
        parser.error(str(exc))
    for problem_id, reason in sorted(skipped.items()):
        print(f"skipped {problem_id}: {reason}", file=sys.stderr)
    print(f"Wrote {len(written)} Harbor task(s) to {args.output_dir} ({len(skipped)} skipped)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
