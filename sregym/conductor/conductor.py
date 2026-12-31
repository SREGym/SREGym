import asyncio
import concurrent.futures
import contextlib
import json
import logging
import math
import shlex
import shutil
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from kubernetes.client.rest import ApiException

from sregym.conductor.constants import StartProblemResult
from sregym.conductor.hooks import AttemptHookError, FaultContext
from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.detection import DetectionOracle
from sregym.conductor.oracles.diagnosis_oracle import DiagnosisOracle
from sregym.conductor.problems.registry import ProblemRegistry
from sregym.conductor.submission import (
    SUBMISSION_STAGES,
    EvaluationInProgress,
    SubmissionAttemptClosed,
    SubmissionAttemptMismatch,
    SubmissionStage,
    SubmissionStageMismatch,
)
from sregym.conductor.utils import is_ordered_subset
from sregym.generators.fault.inject_remote_os import RemoteOSFaultInjector
from sregym.generators.fault.inject_virtual import VirtualizationFaultInjector
from sregym.generators.noise.manager import get_noise_manager
from sregym.observer.jaeger import Jaeger
from sregym.observer.otel_collector import OtelCollector
from sregym.paths import CLUSTER_BASELINE_STATE_FILE
from sregym.phases import PhaseLedger
from sregym.profile import is_svelte
from sregym.service.apps.app_registry import AppRegistry
from sregym.service.apps.persistent import PersistentNamespaceCleanupError
from sregym.service.cluster_egress import ClusterEgressBoundary
from sregym.service.cluster_state import ClusterStateManager
from sregym.service.internet_policy import InternetPolicy
from sregym.service.k8s_proxy import KubernetesAPIProxy
from sregym.service.kubectl import WAIT_FOR_POD_READY_TIMEOUT, KubeCtl
from sregym.service.kubernetes_access_policy import KUBE_PROXY_PATH, daemon_set_baseline
from sregym.service.mcp_server import MCPServer
from sregym.service.rollout import deployment_rollout_complete
from sregym.service.telemetry.loki import Loki
from sregym.service.telemetry.prometheus import Prometheus

# The agent-facing stages, in the only order they can run. Shared with
# `--stages`' choices so the CLI and the conductor cannot disagree about what
# exists.
ALL_STAGES = ("diagnosis", "mitigation")


class StageSelectionError(ValueError):
    """An explicit stage request rejected before deployment begins."""


@dataclass
class ConductorConfig:
    """Configuration for Conductor deployment options."""

    deploy_loki: bool = True
    enable_noise: bool = False
    internet_policy: InternetPolicy = field(default_factory=InternetPolicy)
    k8s_proxy_listen_host: str = "127.0.0.1"
    k8s_proxy_listen_port: int = 16443
    # Hostname written into the agent kubeconfig, e.g. a Compose service name.
    k8s_proxy_advertise_host: str | None = None
    block_workload_creation: bool = False
    # Which stages this run should attempt. None means every stage the problem
    # supports, which is what an unset --stages leaves in place.
    stages: tuple[str, ...] | None = None
    baseline_override_s: int | None = None  # overrides per-problem baseline_duration_s when set
    propagation_override_s: int | None = None  # overrides per-problem propagation_duration_s when set

    @property
    def restrict_network_access(self) -> bool:
        # The old workload flag remains an input for programmatic callers.
        # Derive the effective policy here, for both CLI and direct use.
        return self.internet_policy.is_filtered or self.block_workload_creation


class Conductor:
    def __init__(
        self,
        config: ConductorConfig | None = None,
        *,
        judge_preflight: Callable[[], None] | None = None,
        hooks: object | None = None,
    ):
        self.config = config or ConductorConfig()
        self._judge_preflight = judge_preflight
        self._judge_preflight_done = False
        # See sregym.conductor.hooks. None, or an object with before_fault_injection
        # and/or after_fault_injection.
        self._hooks = hooks

        # core services
        self.problems = ProblemRegistry()
        self.kubectl = KubeCtl()
        self.prometheus = Prometheus()
        self.jaeger = Jaeger()
        self.otel_collector = OtelCollector()
        self.loki = Loki()
        self.mcp_server = MCPServer(restrict_network_access=self.config.restrict_network_access)
        self.apps = AppRegistry()
        self.agent_name = None

        self.cluster_state = ClusterStateManager(self.kubectl)
        self.cluster_egress = ClusterEgressBoundary(self.kubectl)
        self._baseline_captured = False

        # Kubernetes API proxy to hide chaos engineering namespaces and load generators from agents
        self.k8s_proxy = KubernetesAPIProxy(
            listen_port=self.config.k8s_proxy_listen_port,
            listen_host=self.config.k8s_proxy_listen_host,
            restrict_network_access=self.config.restrict_network_access,
            advertise_host=self.config.k8s_proxy_advertise_host,
        )
        self._agent_kubeconfig_path: str | None = None

        self.problem_id: str | None = None
        self.problem = None
        self.app = None
        self.detection_oracle = None
        self.execution_start_time: float = 0.0
        self.agent_timeout_seconds: float | None = None
        self.agent_deadline_monotonic: float | None = None

        # grading flow state
        # submission_stage reflects the current stage (e.g., "diagnosis", "mitigation") or "done"
        self.submission_stage = None
        self.results = {}
        self._submit_future = None  # Future for the executor running _submit_evaluate_and_advance
        self._submit_evaluation_timeout: float | None = None
        self._submission_lock = threading.RLock()
        self._pending_submission_stages: dict[tuple[int, str], int] = {}
        self._submission_generation = 0
        self._aborted_submission_generations: set[int] = set()
        self._accepting_submissions = False
        self._attempt_closed = True

        self.tasklist = None
        self.logger = logging.getLogger("all.sregym.conductor")

        # Phase-boundary ledger, bound per attempt by whoever owns the run
        # directory (main.py). Left unset by cli.py, the external harness and
        # the tests, where `_phase` degrades to a no-op.
        self.phases: PhaseLedger | None = None

        self.stage_sequence: list[dict] = []
        self.current_stage_index: int = 0
        self.waiting_for_agent: bool = False
        self._evaluating: bool = False  # True while a submission is being evaluated
        self.fault_injected: bool = False
        # Ground truth for the injected fault, kept in memory until the attempt
        # publishes: the problem object is gone by then, and the spec names the
        # faulty component, so it must not be on disk while the agent runs.
        self.fault_spec: dict | None = None

    @property
    def current_problem(self):
        """Return the current problem, raising if none is loaded."""
        if self.problem is None:
            raise RuntimeError("No problem is loaded")
        return self.problem

    def register_agent(self, name="agent"):
        self.agent_name = name

    def start_k8s_proxy(self):
        """
        Start the Kubernetes API proxy that hides chaos engineering namespaces.
        Should be called before launching agents.
        """
        self.logger.info("Starting Kubernetes API filtering proxy...")
        if self.config.internet_policy.is_filtered:
            self.cluster_egress.start()
        else:
            self.cluster_egress.stop()
        try:
            self.k8s_proxy.start()
            self._agent_kubeconfig_path = self.k8s_proxy.generate_agent_kubeconfig()
        except BaseException:
            self.cluster_egress.stop()
            raise
        # The proxy no longer announces what it hides, because the MCP server
        # runs it where the agent can read its log. The Conductor's log is
        # harness-side, so the detail belongs here instead.
        self.logger.info(f"Proxy hides namespaces {sorted(self.k8s_proxy.hidden_namespaces)}")
        self.logger.info(f"Proxy hides labels {self.k8s_proxy.hidden_labels}")
        self.logger.info(f"Agent kubeconfig generated at: {self._agent_kubeconfig_path}")

    def stop_k8s_proxy(self):
        """Stop the Kubernetes API proxy."""
        self.logger.info("Stopping Kubernetes API filtering proxy...")
        try:
            self.k8s_proxy.stop()
        finally:
            try:
                self.cluster_egress.stop()
            finally:
                self._agent_kubeconfig_path = None

    def clear_cluster_egress_boundary(self):
        """Remove a policy left by a previously interrupted filtered run."""
        self.cluster_egress.stop()

    def get_agent_kubeconfig_path(self) -> str | None:
        """
        Get the path to the kubeconfig file that agents should use.
        This kubeconfig points to the filtering proxy that hides chaos namespaces.
        """
        return self._agent_kubeconfig_path

    def dependency_check(self, binaries: list[str]):
        for b in binaries:
            if shutil.which(b) is None:
                self.logger.error(f"Required dependency '{b}' not found.")
                raise RuntimeError(f"[❌] Required dependency '{b}' not found.")

    def get_problem_stages(self):
        """Record which stages this run intends to attempt.

        Precedence: the run's own configuration (`--stages`), then the legacy
        per-problem `tasklist.yml`, then every stage. Whether a stage *can* run
        is a separate question, answered in `_build_stage_sequence` from the
        oracles the problem actually attaches; this method only records intent.
        """
        if self.config.stages is not None:
            requested = list(self.config.stages)
            if not is_ordered_subset(requested, list(ALL_STAGES)):
                msg = f"Requested stages {requested} must be a subset of {list(ALL_STAGES)}, in that order"
                raise StageSelectionError(msg)
            self.logger.info(f"Stages requested for this run: {requested}")
            self.tasklist = requested
            return

        file_dir = Path(__file__).resolve().parent
        tasklist_path = file_dir / "tasklist.yml"

        # If tasklist file doesn't exist, default to running diagnosis + mitigation
        if not tasklist_path.exists():
            self.logger.info("No tasklist.yml found. Defaulting to running diagnosis and mitigation for this problem.")
            self.tasklist = list(ALL_STAGES)
            return

        with open(tasklist_path) as f:
            tasklist = yaml.safe_load(f)
            if not tasklist:
                msg = "Badly formatted tasklist.yml"
                self.logger.error(msg)
                raise RuntimeError(msg)
            problems = tasklist["all"]["problems"]

        if self.problem_id not in (problems if problems else []):
            self.logger.warning("problem_id not found in tasklist. Defaulting to running diagnosis and mitigation.")
            self.tasklist = list(ALL_STAGES)
        else:
            problem_tasklist = problems[self.problem_id]
            if not problem_tasklist:
                msg = f"No tasks specified for {self.problem_id}"
                self.logger.error(msg)
                raise RuntimeError(msg)

            if not is_ordered_subset(problem_tasklist, list(ALL_STAGES)):
                msg = f"Task list for {self.problem_id} is either out of order or has an unknown step (allowed: diagnosis, mitigation)"
                self.logger.error(msg)
                raise RuntimeError(msg)

            self.logger.info(f"Tasklist specified for {self.problem_id}. Configured stages to run: {problem_tasklist}")

            # Use the tasklist as-is (stage names: diagnosis, mitigation)
            self.tasklist = problem_tasklist

    def _build_stage_sequence(self):
        """Build the sequence of stages (diagnosis, mitigation) based on tasklist and available oracles."""
        self.stage_sequence = []
        self.current_stage_index = 0
        self.waiting_for_agent = False
        self._evaluating = False
        self._accepting_submissions = False
        self.fault_injected = False
        self.fault_spec = None

        if not self.tasklist:
            self.logger.warning("Empty tasklist; no stages configured for this problem.")
            return

        # Map stage names to their evaluation functions
        stage_definitions = {
            "diagnosis": self._evaluate_diagnosis,
            "mitigation": self._evaluate_mitigation,
        }

        # A stage the caller named explicitly is a different thing from one that
        # came from the default or tasklist.yml: an absent oracle is a conflict
        # in the first case and merely a fact in the second.
        explicitly_requested = self.config.stages is not None

        # Determine which stages are actually available (oracle attached)
        for name in self.tasklist:
            evaluation = stage_definitions.get(name)
            if evaluation is None:
                self.logger.warning(f"Unknown stage '{name}' in tasklist; skipping.")
                continue

            if name == "mitigation" and getattr(self.problem, "mitigation_requires_node_access", False) is True:
                # Keep the oracle for validation and cleanup. Agent mitigation
                # cannot rely on privileged node operations in either mode.
                reason = f"Agent mitigation for {self.problem_id!r} requires node access blocked by the pod policy."
                if explicitly_requested:
                    raise StageSelectionError(f"{reason} Use --stages diagnosis to run diagnosis only.")
                self.logger.warning("%s Skipping mitigation.", reason)
                continue

            if getattr(self.problem, f"{name}_oracle", None):
                self.stage_sequence.append(
                    {
                        "name": name,
                        "evaluation": evaluation,
                    }
                )
                continue

            if explicitly_requested:
                # Skipping quietly here would report a successful run that
                # measured nothing at all.
                msg = f"Stage {name!r} was requested for {self.problem_id!r}, but it has no {name}_oracle"
                raise StageSelectionError(msg)

            self.logger.info(f"⏩ {name.capitalize()} oracle is not attached. Skipping {name}.")

        if not self.stage_sequence:
            self.logger.warning(
                "No stages left after checking oracles. This problem will complete without agent interaction."
            )

    def _preflight_active_oracles(self) -> None:
        """Check judge credentials once, only if an effective stage uses them."""
        if self._judge_preflight_done or self._judge_preflight is None:
            return
        if any(
            getattr(getattr(self.problem, f"{stage['name']}_oracle"), "requires_llm_judge", False)
            for stage in self.stage_sequence
        ):
            self._judge_preflight()
            self._judge_preflight_done = True

    def _inject_fault(self):
        """Inject fault and prepare diagnosis checkpoint if available."""
        problem = self.current_problem

        # Snapshot the healthy cluster before breaking it. The oracle is built
        # in Problem.__init__, which runs before deploy_app(), so this is the
        # first point at which the app actually exists. Also lets a mitigation
        # oracle ignore chronic pre-existing noise (e.g. ContainerCPUThrottling
        # from the astronomy-shop Grafana sidecar, SREGym#745) and grade only
        # the injected fault.
        mitigation_oracle = getattr(problem, "mitigation_oracle", None)
        if mitigation_oracle is not None:
            mitigation_oracle.capture_baseline()

        problem.inject_fault()
        # getattr throughout: tests call this on bare conductors and stand-in problems.
        self.fault_spec = {
            "problem_id": getattr(self, "problem_id", None),
            "namespace": getattr(problem, "namespace", None),
            "root_cause": getattr(problem, "root_cause", None),
            "fault_injected_at": time.time(),
        }
        self.logger.info("[ENV] Injected fault")
        self.fault_injected = True

        # Prepare diagnosis checkpoint if available, after fault injection but before agent stages
        if (
            hasattr(problem, "diagnosis_oracle")
            and problem.diagnosis_oracle
            and isinstance(problem.diagnosis_oracle, DiagnosisOracle)
        ):
            problem.diagnosis_oracle.load_diagnosis_checkpoint()
            self.logger.info("Diagnosis checkpoint loaded after fault injection.")

    def _report_oracle_crash(self, stage: str, exc: BaseException, verdict: dict) -> None:
        """Put a crashed oracle where nobody reading the run can miss it.

        A crash classifies as ``oracle_raised`` -> HARNESS_ERROR, and that is
        correct: our code broke, so there is no verdict about the agent. It also
        means the trial is excluded from scoring rather than charged, which is
        the right policy and exactly the wrong thing to be quiet about -- a
        dropped trial is invisible in a passes/attempts figure, so an oracle that
        crashes on a state the agent can reach can run for a whole calibration
        without anyone noticing. The oracles write their findings to stdout, so
        this goes next to them rather than only into the logger.
        """
        rule = "=" * 72
        print(f"\n{rule}\nSREGYM BUG: the {stage} oracle raised {type(exc).__name__}: {exc}")
        print(f"This trial cannot be scored ({verdict.get('reason')}) and is reported as an error, not as a failure.")
        print(f"{traceback.format_exc().rstrip()}\n{rule}\n")

    def _evaluate_diagnosis(self, solution):
        """Evaluation logic for diagnosis stage."""
        problem = self.current_problem

        self.logger.info("Start Eval for Diagnosis", extra={"sol": solution})
        try:
            r = problem.diagnosis_oracle.evaluate(solution)
        except Exception as e:
            self.logger.exception("Diagnosis oracle raised; recording as failure to avoid a stuck stage.")
            r = {**Oracle.fail_from_exception(e), "error": f"{type(e).__name__}: {e}"}
            self._report_oracle_crash("diagnosis", e, r)
        r["submission"] = solution
        self.logger.info(
            f"[EVAL] Diagnosis {'Succeed' if r.get('success') else 'Failed'}\n "
            f"TTL: {time.time() - self.execution_start_time}"
        )
        return r

    def _evaluate_mitigation(self, solution):
        """Evaluation logic for mitigation stage."""
        problem = self.current_problem
        # Currently mitigation_oracle.evaluate() does not take the agent solution directly.
        self.logger.info("Start Eval for Mitigation", extra={"sol": solution})
        try:
            # The attempt is over before it is graded. A problem whose incident
            # keeps a background thread running stops it here, so the oracle
            # only measures: Harbor evaluates the same oracle as its pre-agent
            # readiness gate, where stopping anything hands the agent a cluster
            # the problem does not describe. Inside the try so a workload that
            # will not drain is classified exactly as it was when the oracle
            # stopped it itself. getattr as everywhere else here: tests and
            # adapters pass stand-in problems that are not Problem subclasses.
            getattr(problem, "end_attempt", lambda: None)()
            r = problem.mitigation_oracle.evaluate()
        except Exception as e:
            self.logger.exception("Mitigation oracle raised; recording as failure to avoid a stuck stage.")
            # Keep the existing top-level error field for result consumers.
            r = {**Oracle.fail_from_exception(e), "error": f"{type(e).__name__}: {e}"}
            self._report_oracle_crash("mitigation", e, r)
        self.logger.info(
            f"[EVAL] Mitigation {'Succeed' if r.get('success') else 'Failed'}\n "
            f"TTM: {time.time() - self.execution_start_time}"
        )
        return r

    def bind_phase_ledger(self, path, **context) -> None:
        """Point the phase ledger at this attempt's run directory.

        Called per attempt by the caller that owns the directory, so each
        attempt gets its own `phases.jsonl` rather than appending to a shared
        one.
        """
        self.phases = PhaseLedger(path, context={"problem_id": self.problem_id, **context})

    def _phase(self, name: str, **fields):
        """Time a block as a phase, or do nothing if no ledger is bound.

        A missing ledger must never change control flow, so the fallback is a
        real no-op context manager rather than a branch at every call site.
        `getattr` rather than attribute access: instrumentation must also
        survive a Conductor built without __init__, which several tests and
        external callers do.
        """
        ledger = getattr(self, "phases", None)
        if ledger is None:
            return contextlib.nullcontext()
        return ledger.phase(name, **fields)

    def _mark(self, name: str, event: str, **fields) -> None:
        """Record one boundary for a phase that is not a block.

        The agent stages start when the conductor opens them for submission and
        end when their evaluation returns -- two different call sites, so they
        cannot use the context manager.
        """
        ledger = getattr(self, "phases", None)
        if ledger is not None:
            ledger.record(name, event, **fields)

    def _phase_is_open(self, name: str) -> bool:
        """True if `name` was started and not yet ended. False with no ledger."""
        ledger = getattr(self, "phases", None)
        return ledger is not None and ledger.is_open(name)

    async def _run_hook(self, name: str, *, fault_injected_at: float | None = None) -> None:
        """Call the registered hook `name`, if any, as its own phase.

        `getattr` on `_hooks` as `_phase` does: a Conductor built without
        __init__ has no hooks. The hook is usually a wait, so it runs in a
        thread. Any exception becomes AttemptHookError, which main.py does not
        answer with a redeploy.
        """
        hook = getattr(getattr(self, "_hooks", None), name, None)
        if hook is None:
            return
        ctx = FaultContext(
            problem_id=self.problem_id,
            namespace=self.problem.namespace,
            fault_injected_at=fault_injected_at,
        )
        with self._phase(f"hook:{name}"):
            try:
                await asyncio.to_thread(hook, ctx)
            except AttemptHookError:
                raise
            except Exception as exc:
                self.logger.exception(f"[HOOK] {name} failed")
                raise AttemptHookError(f"{name} failed: {exc}") from exc

    async def _advance_to_next_stage(self, start_index: int = 0):
        """
        Advance to the next stage starting from start_index.
        If there are more stages, set up for agent submission.
        Otherwise, finish the problem.
        """
        self.waiting_for_agent = False
        self.current_stage_index = start_index

        if not self.stage_sequence:
            self.logger.info("No stages configured; starting problem cleanup.")
            self.finish_problem_in_background()
            return

        # Inject the fault once before the first stage.
        if start_index == 0 and not self.fault_injected:
            await self._run_hook("before_fault_injection")
            with self._phase("inject_fault"):
                self._inject_fault()
            injected_at = self.fault_spec["fault_injected_at"]

            # Let the fault surface in telemetry before the agent sees it.
            propagation = (
                self.config.propagation_override_s
                if self.config.propagation_override_s is not None
                else self.problem.propagation_duration_s
            )
            if propagation > 0:
                self.logger.info(f"[PROPAGATION] Waiting {propagation}s for the fault to reach telemetry...")
                with self._phase("propagation", seconds=propagation):
                    await asyncio.sleep(propagation)
                self.logger.info("[PROPAGATION] Propagation window complete.")

            # After propagation, so a hook that waits for the fault to show up
            # on the agent's side overlaps the sleep instead of adding to it.
            await self._run_hook("after_fault_injection", fault_injected_at=injected_at)
            # Snapshot the state the agent is handed, after any hook has run.
            capture_agent_handover = getattr(self.problem, "capture_agent_handover", None)
            if capture_agent_handover is not None:
                with self._phase("capture_agent_handover"):
                    capture_agent_handover()
            # The one place the handover mark is taken: everything an oracle grades as the
            # agent's doing happens after this call. A problem must not take it in inject_fault,
            # which runs before the propagation window.
            mitigation_oracle = getattr(self.problem, "mitigation_oracle", None)
            if mitigation_oracle is not None:
                mitigation_oracle.capture_handover()

        if start_index < len(self.stage_sequence):
            stage = self.stage_sequence[start_index]
            stage_name: str = stage["name"]

            self.logger.debug(f"Advancing to stage '{stage_name}' and waiting for agent.")
            self.waiting_for_agent = True
            self.submission_stage = stage_name
            self._accepting_submissions = not self._attempt_closed
            self.logger.info(f"[STAGE] Go to stage {self.submission_stage}")
            # The agent's clock for this stage starts here: submissions are now
            # accepted. Ends where its evaluation returns.
            self._mark(f"stage:{stage_name}", "start")

            # Update NoiseManager stage
            if self.config.enable_noise:
                try:
                    nm = get_noise_manager()
                    nm.set_stage(stage_name)
                except Exception as e:
                    self.logger.warning(f"Failed to set NoiseManager stage: {e}")
        else:
            # No more stages; finish the problem
            self.finish_problem_in_background()

    def _cleanup_sync(self, generation: int | None = None):
        """
        Blocking cleanup operations (fault recovery, app teardown, reconciliation).
        Captures self.problem at entry so that start_problem() can safely replace
        self.problem/self.app for the next problem without affecting this cleanup.
        """
        # Snapshot the problem reference immediately so that any concurrent
        # replacement of self.problem by start_problem() does not affect this cleanup.
        problem = self.problem
        cleanup_generation = self._submission_generation if generation is None else generation
        cleanup_errors: list[str] = []
        persistent_disposal_pending = False

        def cleanup_was_abandoned() -> bool:
            with self._submission_lock:
                return (
                    cleanup_generation != self._submission_generation
                    or cleanup_generation in self._aborted_submission_generations
                )

        def stop_late_cleanup() -> bool:
            if not cleanup_was_abandoned():
                return False
            self.logger.warning(
                "Stopping late cleanup work for aborted or replaced attempt generation %s",
                cleanup_generation,
            )
            return True

        self.logger.info("[CLEANUP] Starting cleanup (fault recovery, undeploy, reconcile)")

        # Stop noises
        if self.config.enable_noise:
            get_noise_manager().stop()
            self.logger.info("[CLEANUP] NoiseManager stopped")

        if stop_late_cleanup():
            return

        # Recover fault using the captured problem reference
        if problem and getattr(problem, "recover_before_undeploy", True):
            self.logger.info("[CLEANUP] Recovering fault...")
            try:
                problem.recover_fault()
                self.logger.info("[CLEANUP] Fault recovered")
            except Exception as exc:
                self.logger.exception("[CLEANUP] Fault recovery failed")
                cleanup_errors.append(f"recover_fault: {type(exc).__name__}: {exc}")

        if stop_late_cleanup():
            return

        # Undeploy app using the captured problem reference
        self.logger.info("[CLEANUP] Undeploying app...")
        if problem:
            try:
                problem.app.cleanup()
                self.logger.info("[CLEANUP] App undeployed")
            except Exception as exc:
                self.logger.exception("[CLEANUP] App cleanup failed")
                cleanup_errors.append(f"app_cleanup: {type(exc).__name__}: {exc}")
                persistent_disposal_pending = isinstance(exc, PersistentNamespaceCleanupError)

        if stop_late_cleanup():
            return

        # Reconcile cluster state to baseline
        if persistent_disposal_pending:
            self.logger.warning("[CLEANUP] Skipping reconciliation while namespace and volume disposal is unconfirmed")
        elif self._baseline_captured:
            self.logger.info("[CLEANUP] Reconciling cluster state to baseline...")
            try:
                changes = self.cluster_state.reconcile_to_baseline()
                if any(v for v in changes.values() if v):
                    self.logger.info(f"Cluster state reconciliation changes: {changes}")
                self.logger.info("[CLEANUP] Cluster state reconciled")
            except Exception as e:
                self.logger.exception("[CLEANUP] Failed to reconcile cluster state")
                cleanup_errors.append(f"cluster_reconcile: {type(e).__name__}: {e}")

        if stop_late_cleanup():
            return

        # Set to "done" after all cleanup is complete.
        with self._submission_lock:
            if cleanup_was_abandoned():
                self.logger.warning(
                    "Ignoring late cleanup state for aborted or replaced attempt generation %s",
                    cleanup_generation,
                )
                return
            if cleanup_errors:
                self.results["cleanup_failed"] = True
                self.results["cleanup_error"] = "; ".join(cleanup_errors)
            self.submission_stage = "done"
            self._accepting_submissions = False
            self._attempt_closed = True
        self.logger.info("[CLEANUP] Cleanup complete, stage set to 'done'")

    def _finish_problem(self, generation: int | None = None):
        """
        Runs problem teardown synchronously (fault recovery, app undeploy, cluster
        reconciliation) before returning.

        Idempotent: safe to call from multiple paths (submit flow via
        ``_advance_to_next_stage``, and ``main.py`` as a post-exit safety net).
        The first call runs cleanup; subsequent calls no-op. ``start_problem()``
        resets the stage to ``"setup"``, so the deploy-retry path still cleans up
        each failed attempt.
        """
        cleanup_generation = self._submission_generation if generation is None else generation
        with self._submission_lock:
            if (
                cleanup_generation != self._submission_generation
                or cleanup_generation in self._aborted_submission_generations
            ):
                self.logger.warning(
                    "Skipping cleanup transition for aborted or replaced attempt generation %s",
                    cleanup_generation,
                )
                return
            if self.submission_stage in ("done", "tearing_down"):
                self.logger.info(
                    f"[STAGE] _finish_problem already ran/running (submission_stage={self.submission_stage!r}); skipping"
                )
                return
            self.logger.info("[STAGE] Done, starting teardown")
            # A stage still open at teardown never received a submission -- the
            # agent exited, timed out, or was killed. Close it here with a
            # written-down end rather than leaving the reader to infer one from
            # the next phase's start.
            open_stage = self.submission_stage
            self._accepting_submissions = False
            self._attempt_closed = True
            self.submission_stage = "tearing_down"
        # Only close a stage that is genuinely still open. `submission_stage`
        # still names the last stage after it has been evaluated, so closing on
        # that alone writes a second end for a stage that finished cleanly.
        if open_stage in {stage["name"] for stage in self.stage_sequence} and self._phase_is_open(
            f"stage:{open_stage}"
        ):
            self._mark(f"stage:{open_stage}", "end", outcome="no_submission")
        with self._phase("cleanup"):
            self._cleanup_sync(cleanup_generation)
        self.logger.info("[STAGE] Teardown complete")

    def finish_problem_in_background(self) -> concurrent.futures.Future:
        """Return running teardown or start it so the driver can enforce a deadline."""
        with self._submission_lock:
            if self._submit_future is not None:
                if self.submission_stage in ("tearing_down", "done"):
                    return self._submit_future
                raise RuntimeError("Cannot start cleanup while submission work is still active.")
            if self.submission_stage == "tearing_down":
                raise RuntimeError(
                    "Cleanup stopped unexpectedly while tearing down; it cannot be treated as complete or retried safely."
                )
            generation = self._submission_generation
            future: concurrent.futures.Future = concurrent.futures.Future()

            def run_cleanup() -> None:
                if not future.set_running_or_notify_cancel():
                    return
                try:
                    self._finish_problem(generation)
                except BaseException as exc:
                    if isinstance(exc, Exception):
                        future.set_exception(exc)
                    else:
                        future.set_exception(RuntimeError(f"Cleanup terminated with {type(exc).__name__}: {exc}"))
                else:
                    future.set_result(None)

            self._submit_future = future
            threading.Thread(
                target=run_cleanup,
                name=f"sregym-cleanup-{generation}",
                daemon=True,
            ).start()
            return future

    async def start_problem(self) -> StartProblemResult:
        """
        1) Provision infra & workload
        2) Initialize Act registry and execute initial GymActs and first AgentAct precondition

        Returns:
            StartProblemResult.SUCCESS once the problem is running; failures raise.
        """
        if self.problem_id is None:
            raise RuntimeError("Cannot start problem: problem_id is not set")

        with self._submission_lock:
            if self._submission_generation in self._aborted_submission_generations:
                raise RuntimeError(
                    "This Conductor abandoned a stuck evaluator and cannot be reused. "
                    "Start a new benchmark process so late external side effects cannot overlap another attempt."
                )

        # Wait for every accepted evaluation and any API request that is waiting
        # for the next stage. This prevents a late request from one attempt from
        # being submitted against the next problem.
        # Close the old attempt before taking the drain snapshot. A request
        # that was already registered can finish, but no later request can
        # cross this boundary into the new attempt.
        self.close_submissions()
        if self._submit_future is not None or self._pending_submission_stages:
            self.logger.info("[WAIT] Waiting for previous problem's submission work to finish...")
            await self.wait_for_submission_work(timeout=None)
            self.logger.info("[WAIT] Previous problem's submission work finished")
        with self._submission_lock:
            self._submit_future = None
            self._submission_generation += 1
            self._accepting_submissions = False
            self._attempt_closed = False
            self.submission_stage = "setup"
            self.waiting_for_agent = False
            self._evaluating = False
            self.problem = None
            self.app = None
            self.results = {"noise_requested": self.config.enable_noise}
            self.agent_timeout_seconds = None
            self.agent_deadline_monotonic = None

        self.execution_start_time = time.time()
        self.problem = self.problems.get_problem_instance(self.problem_id)
        self.app = self.problem.app
        self.detection_oracle = DetectionOracle(self.problem)

        self.dependency_check(["kubectl", "helm"])
        self.logger.debug("Dependency check passed: kubectl, helm")

        self.logger.info(f"[Session Start] Problem ID: {self.problem_id}")
        self.logger.info(f"[STAGE] Start testing on problem: {self.problem_id}")

        try:
            self.get_problem_stages()
            self._build_stage_sequence()
        except StageSelectionError:
            # Interrupt cleanup must not recover a problem we never deployed.
            self.problem = self.app = None
            raise
        self._preflight_active_oracles()

        with self._phase("fix_kubernetes"):
            self.fix_kubernetes()

        self.logger.info("Undeploying app leftovers...")
        with self._phase("undeploy_leftovers"):
            self.undeploy_app()  # Cleanup any leftovers
            self.reconcile_leftovers()
        self.logger.info("App leftovers undeployed.")
        self.logger.info("Deploying app...")
        with self._phase("deploy"):
            self.deploy_app()
        self.logger.info("App deployed.")

        baseline = (
            self.config.baseline_override_s
            if self.config.baseline_override_s is not None
            else self.problem.baseline_duration_s
        )
        if baseline > 0:
            self.logger.info(f"[BASELINE] Running steady-state for {baseline}s before fault injection...")
            with self._phase("baseline", seconds=baseline):
                await asyncio.sleep(baseline)
            self.logger.info("[BASELINE] Baseline period complete.")

        # Update NoiseManager with problem context
        if self.config.enable_noise:
            try:
                nm = get_noise_manager()
                context = {
                    "problem_id": self.problem_id,
                    "namespace": self.app.namespace,
                    "app_name": self.app.name,
                    # We can add more info here if needed, e.g. service list
                }
                nm.set_problem_context(context)
                nm.start()
            except Exception as e:
                # Fail like any other deploy step: the driver cleans up and retries.
                self.results["noise_error"] = f"{type(e).__name__}: {e}"
                raise

        # After deployment, advance to the first stage
        await self._advance_to_next_stage(start_index=0)

        self.execution_start_time = time.time()  # Reset: measure agent time only

        if self.submission_stage and self.submission_stage != "done":
            self.logger.info(f"✅ Deployment complete. Ready for submission. Current stage is: {self.submission_stage}")
        else:
            self.logger.info(
                "✅ Deployment complete. No stages configured; problem will complete without agent submission."
            )
        return StartProblemResult.SUCCESS

    def _submit_evaluate_and_advance(self, sol, current_stage, generation: int):
        """
        Blocking work for a submission: evaluate the oracle, advance stage, manage noise.
        Runs in a background thread so the HTTP response is not blocked.
        """
        stage_name: str = current_stage["name"]
        self.logger.info(f"Evaluating stage '{stage_name}'", extra={"sol": sol})

        # Stop noise before evaluation to ensure clean environment
        if self.config.enable_noise:
            self.logger.info("Stopping noise manager before evaluation...")
            get_noise_manager().stop()

        # The agent's time on this stage ends when a submission arrives to be
        # evaluated; grading time is its own phase, not the agent's.
        self._mark(f"stage:{stage_name}", "end", outcome="submitted")

        outcome = None
        # Run the evaluation function for the current stage. The per-stage
        # _evaluate_* methods catch their own oracle exceptions; this outer
        # guard is defense in depth so an ordinary evaluation error still
        # produces a failed stage result.
        try:
            with self._phase(f"evaluate:{stage_name}"):
                outcome = current_stage["evaluation"](sol)
        except Exception:
            self.logger.exception(
                f"Stage '{stage_name}' evaluation raised unexpectedly; advancing anyway "
                "so the conductor doesn't get stuck waiting on a dead stage."
            )
            outcome = {"success": False, "error": "stage evaluation raised", "submission": sol}

        next_index = self.current_stage_index + 1
        next_stage_name: str | None = None
        with self._submission_lock:
            if generation != self._submission_generation or generation in self._aborted_submission_generations:
                self.logger.warning(
                    "Discarding %s result because attempt generation %s was aborted or replaced",
                    stage_name,
                    generation,
                )
                return

            if outcome is not None:
                self.results[stage_name.capitalize()] = outcome
                timing_key = "TTL" if stage_name == "diagnosis" else "TTM"
                self.results[timing_key] = time.time() - self.execution_start_time

            if next_index < len(self.stage_sequence):
                next_stage_name = self.stage_sequence[next_index]["name"]
            stage_ledger = getattr(self, "phases", None)

        if next_stage_name is not None:
            # Keep the old stage marked busy while noise is restarted. The
            # API can wait for the next stage, but cannot submit into a
            # partially completed transition. Do not hold the submission lock
            # across NoiseManager I/O because a stuck noise backend must not
            # prevent the driver from closing or abandoning the attempt.
            if self.config.enable_noise:
                nm = None
                try:
                    nm = get_noise_manager()
                    self.logger.info("Restarting noise manager for next stage...")
                    nm.start()
                    with self._submission_lock:
                        transition_aborted = (
                            generation != self._submission_generation
                            or generation in self._aborted_submission_generations
                        )
                    if not transition_aborted:
                        nm.set_stage(next_stage_name)
                except Exception as e:
                    # Let the agent finish, but finalize_attempt_status() will
                    # not report this attempt as a complete run with noise.
                    self.logger.error(f"Failed to restart NoiseManager: {e}")
                    with self._submission_lock:
                        if generation == self._submission_generation:
                            self.results["noise_error"] = f"{type(e).__name__}: {e}"

                # A slow start/set_stage can finish after the driver abandons
                # the evaluator and performs its global noise stop. Stop again
                # so this late worker cannot leave noise running.
                with self._submission_lock:
                    transition_aborted = (
                        generation != self._submission_generation or generation in self._aborted_submission_generations
                    )
                if transition_aborted and nm is not None:
                    try:
                        nm.stop()
                    except Exception as e:
                        self.logger.warning(f"Failed to stop late NoiseManager restart: {e}")
                    return

            # Keep submissions waiting until the start record is written.
            # Use this attempt's ledger, and keep disk I/O outside the lock.
            if stage_ledger is not None:
                stage_ledger.record(f"stage:{next_stage_name}", "start")
            with self._submission_lock:
                transition_aborted = (
                    generation != self._submission_generation or generation in self._aborted_submission_generations
                )
                if transition_aborted:
                    self.logger.warning(
                        "Skipping %s stage transition because attempt generation %s was aborted or replaced",
                        next_stage_name,
                        generation,
                    )
                else:
                    self.current_stage_index = next_index
                    self.submission_stage = next_stage_name
                    self.waiting_for_agent = True
                    self._evaluating = False
                    self._accepting_submissions = not self._attempt_closed
                    self.logger.info(f"[STAGE] Go to stage {self.submission_stage}")
            if transition_aborted and stage_ledger is not None:
                stage_ledger.record(f"stage:{next_stage_name}", "end", outcome="aborted")
            return

        if next_index >= len(self.stage_sequence):
            # Keep the accepted evaluation marked as active until teardown
            # finishes. A concurrent submit observes ``tearing_down`` instead
            # of a brief, invalid "idle mitigation" state.
            try:
                self._finish_problem(generation)
            finally:
                with self._submission_lock:
                    if generation == self._submission_generation:
                        self._evaluating = False

    async def submit(
        self,
        solution: str | None,
        *,
        expected_stage: str | None = None,
        expected_generation: int | None = None,
    ) -> dict:
        """
        Called by CLI or HTTP /submit.  Kicks off evaluation in the
        background and returns immediately.
        """
        sol = solution

        with self._submission_lock:
            if expected_generation is not None and expected_generation != self._submission_generation:
                raise SubmissionAttemptMismatch(expected_generation, self._submission_generation)

            registered_request = (
                expected_generation is not None
                and self._pending_submission_stages.get((expected_generation, expected_stage or ""), 0) > 0
            )
            if not self._accepting_submissions and not registered_request:
                raise SubmissionAttemptClosed("This attempt no longer accepts new submissions.")

            # If all tasks are already completed, simply return the final snapshot.
            if self.submission_stage == "done":
                self.logger.info("All tasks already completed; ignoring new submission.")
                return dict(self.results)

            # If teardown is in progress, return current results without evaluation
            if self.submission_stage == "tearing_down":
                self.logger.info("Teardown in progress; returning current results without evaluation.")
                return dict(self.results)

            if not self.stage_sequence:
                self.logger.warning("submit() called but no stages are configured; returning current results.")
                return dict(self.results)

            if expected_stage is not None and self.submission_stage != expected_stage:
                raise SubmissionStageMismatch(expected_stage, self.submission_stage)

            if not self.waiting_for_agent:
                if self._evaluating:
                    self.logger.info(
                        f"submit() called while evaluation is already in progress for stage '{self.submission_stage}'."
                    )
                    raise EvaluationInProgress(self.submission_stage)
                self.logger.error(
                    "submit() called when conductor is not waiting for a submission. "
                    f"Current submission_stage={self.submission_stage}"
                )
                raise RuntimeError("Conductor is not currently waiting for an agent submission.")

            current_stage = self.stage_sequence[self.current_stage_index]
            accepted_stage: str = current_stage["name"]

            # Mark that we're no longer waiting so duplicate submits are rejected.
            self.waiting_for_agent = False
            self._evaluating = True

            # Run evaluation and stage advancement in an executor thread so the HTTP
            # response returns immediately. Store the future so start_problem() can
            # await it and guarantee cleanup is fully done before the next problem starts.
            generation = self._submission_generation
            future: concurrent.futures.Future = concurrent.futures.Future()

            def run_evaluation() -> None:
                if not future.set_running_or_notify_cancel():
                    return
                try:
                    result = self._submit_evaluate_and_advance(sol, current_stage, generation)
                except BaseException as exc:
                    if isinstance(exc, Exception):
                        future.set_exception(exc)
                    else:
                        future.set_exception(RuntimeError(f"Evaluator terminated with {type(exc).__name__}: {exc}"))
                else:
                    future.set_result(result)

            oracle = getattr(self.problem, f"{accepted_stage}_oracle", None)
            self._submit_evaluation_timeout = getattr(oracle, "evaluation_timeout_seconds", None)
            self._submit_future = future
            threading.Thread(
                target=run_evaluation,
                name=f"sregym-evaluate-{generation}-{accepted_stage}",
                daemon=True,
            ).start()

        return {"status": "accepted", "message": "Submission received", "stage": accepted_stage}

    def _register_pending_submission_locked(self, stage: str) -> int:
        if self._attempt_closed or not self._accepting_submissions:
            raise SubmissionAttemptClosed("This attempt no longer accepts new submissions.")
        generation = self._submission_generation
        key = (generation, stage)
        self._pending_submission_stages[key] = self._pending_submission_stages.get(key, 0) + 1
        return generation

    def register_submission_request(
        self,
        solution: str,
        stage: SubmissionStage | None = None,
    ) -> tuple[SubmissionStage, int]:
        """Resolve and register one request atomically.

        Legacy clients omit the stage. Preserve the current-stage behavior and
        recognize an empty request during diagnosis grading as early mitigation.
        """
        with self._submission_lock:
            requested_stage = stage
            if requested_stage is None:
                if self.submission_stage == "mitigation":
                    requested_stage = "mitigation"
                elif self.submission_stage == "diagnosis":
                    requested_stage = "mitigation" if self._evaluating and solution == "" else "diagnosis"
                else:
                    requested_stage = "mitigation" if solution == "" else "diagnosis"
            if requested_stage not in SUBMISSION_STAGES:
                raise ValueError(f"Unknown submission stage: {requested_stage!r}")
            generation = self._register_pending_submission_locked(requested_stage)
            return requested_stage, generation

    def register_pending_submission(self, stage: str) -> int:
        """Track a known-stage request and return its attempt generation."""
        with self._submission_lock:
            return self._register_pending_submission_locked(stage)

    def submission_state(self) -> tuple[str | None, bool, int]:
        """Return the agent-facing stage, evaluation flag, and attempt generation atomically."""
        with self._submission_lock:
            return self.submission_stage, self._evaluating, self._submission_generation

    @property
    def awaiting_submission(self) -> bool:
        """Whether a submission for the open stage would be accepted right now.

        The stage name alone does not say this: the stage keeps its name while
        the submission that arrived for it is graded, and after the attempt has
        been closed. A harness deciding whether to re-prompt its agent needs
        the difference, or it re-prompts an agent whose work is already under
        its oracle.
        """
        with self._submission_lock:
            return bool(self._accepting_submissions and self.waiting_for_agent and not self._evaluating)

    def unregister_pending_submission(self, stage: str, generation: int) -> None:
        """Stop tracking an API request after it is accepted or rejected."""
        with self._submission_lock:
            key = (generation, stage)
            remaining = self._pending_submission_stages.get(key, 0) - 1
            if remaining > 0:
                self._pending_submission_stages[key] = remaining
            else:
                self._pending_submission_stages.pop(key, None)

    def close_submissions(self) -> bool:
        """Atomically reject new requests and report whether registered work remains."""
        with self._submission_lock:
            self._accepting_submissions = False
            self._attempt_closed = True
            return self._submit_future is not None or bool(self._pending_submission_stages)

    def abandon_submission_work(self) -> None:
        """Detach a stuck evaluator and prevent it from mutating this or a later attempt."""
        with self._submission_lock:
            generation = self._submission_generation
            self._aborted_submission_generations.add(generation)
            self._attempt_closed = True
            self._accepting_submissions = False
            self.waiting_for_agent = False
            self._evaluating = False
            self.submission_stage = "aborted"
            self._submit_future = None

    async def wait_for_submission_evaluations(self, timeout: float | None) -> None:
        """Wait for accepted stage requests and grading, but not teardown.

        Give each accepted stage evaluation a fresh deadline. An early
        mitigation request can wait behind diagnosis grading. Each will get
        their own deadlines.

        The final stage worker performs teardown in the same future. Return as
        soon as that worker enters ``tearing_down`` so the driver can apply a
        separate cleanup deadline without allowing attempts to overlap.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout if timeout is not None else None
        observed_future: concurrent.futures.Future | None = None

        while True:
            with self._submission_lock:
                stage = self.submission_stage
                future = self._submit_future
                pending = bool(self._pending_submission_stages)
                oracle_timeout = getattr(self, "_submit_evaluation_timeout", None)

            if future is not None and future is not observed_future:
                observed_future = future
                stage_timeout = timeout
                if timeout is not None and type(oracle_timeout) in (int, float) and math.isfinite(oracle_timeout):
                    # The oracle's declared budget is for the oracle; *timeout*
                    # is the drain the stage needs around it. Granting the
                    # larger of the two rather than their sum fires at the
                    # oracle's own deadline with nothing left for the rest of
                    # the stage, and an evaluation cut short drops the trial
                    # instead of failing it -- usually a repaired one, since the
                    # expensive path through an oracle is the one with something
                    # to measure. Harbor sizes its grading budget the same way
                    # (adapter.py: max(900, oracle + 300)).
                    stage_timeout = timeout + max(oracle_timeout, 0.0)
                deadline = loop.time() + stage_timeout if stage_timeout is not None else None

            if future is not None and future.done():
                try:
                    future.result()
                finally:
                    with self._submission_lock:
                        if self._submit_future is future:
                            self._submit_future = None
                continue

            if stage in {"tearing_down", "done"}:
                return

            if future is None and not pending:
                return

            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                await asyncio.sleep(min(0.05, remaining))
            else:
                await asyncio.sleep(0.05)

    async def wait_for_submission_work(self, timeout: float | None) -> None:
        """Wait for all accepted evaluations and registered stage requests.

        An early mitigation request can be waiting while diagnosis is graded.
        When diagnosis finishes, that request creates a new evaluation future.
        Looping until both sources are idle prevents cleanup between those two
        evaluations.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout if timeout is not None else None

        while True:
            with self._submission_lock:
                future = self._submit_future
                pending = bool(self._pending_submission_stages)

            if future is not None:
                try:
                    if future.done():
                        future.result()
                    elif deadline is None:
                        await asyncio.shield(asyncio.wrap_future(future))
                    else:
                        remaining = deadline - loop.time()
                        if remaining <= 0:
                            raise TimeoutError
                        await asyncio.wait_for(
                            asyncio.shield(asyncio.wrap_future(future)),
                            timeout=remaining,
                        )
                finally:
                    if future.done():
                        with self._submission_lock:
                            if self._submit_future is future:
                                self._submit_future = None
                continue

            if pending:
                if deadline is not None and loop.time() >= deadline:
                    raise TimeoutError
                await asyncio.sleep(0.05)
                continue

            return

    def missing_submission_stages(self) -> list[str]:
        """Return configured stages that did not produce an evaluation result."""
        return [stage["name"] for stage in self.stage_sequence if stage["name"].capitalize() not in self.results]

    def record_incomplete_attempt(
        self,
        reason: str,
        *,
        agent_return_code: int | None = None,
    ) -> None:
        """Record why an attempt ended without all configured stage results."""
        missing = self.missing_submission_stages()
        current_stage = self.submission_stage
        if current_stage not in {"diagnosis", "mitigation", "tearing_down"}:
            current_stage = missing[0] if missing else "run"

        self.results["run_status"] = "incomplete"
        self.results["incomplete_reason"] = reason
        self.results["incomplete_stage"] = current_stage
        self.results["missing_stages"] = ",".join(missing)
        if agent_return_code is not None:
            self.results["agent_return_code"] = agent_return_code

    def _record_noise_results(self) -> bool:
        """Add noise counts to the results. Returns True if requested noise did not run."""
        if not self.config.enable_noise:
            return False
        nm = get_noise_manager()
        self.results["noise_experiments_applied"] = nm.experiments_applied
        self.results["noise_experiments_failed"] = nm.experiments_failed
        # Zero applied without a failure is legitimate: the agent can finish before
        # the first injection, or the chosen workloads can have no running pods.
        return bool(self.results.get("noise_error")) or (nm.experiments_failed > 0 and nm.experiments_applied == 0)

    def finalize_attempt_status(self) -> str:
        """Set an explicit complete or incomplete status before results are written."""
        noise_missing = self._record_noise_results()
        if self.results.get("run_status") == "incomplete":
            return "incomplete"
        if self.results.get("cleanup_failed"):
            self.record_incomplete_attempt("cleanup_failed")
            return "incomplete"
        if self.missing_submission_stages():
            self.record_incomplete_attempt("missing_stage_results")
        else:
            unscored = [
                stage["name"]
                for stage in self.stage_sequence
                if isinstance(outcome := self.results[stage["name"].capitalize()], dict)
                and outcome.get("success") is None
            ]
            if unscored:
                self.record_incomplete_attempt("unscored_stage_results")
                self.results["incomplete_stage"] = unscored[0]
                self.results["unscored_stages"] = ",".join(unscored)
            elif noise_missing:
                self.record_incomplete_attempt("noise_not_injected")
            else:
                self.results["run_status"] = "complete"
        return self.results["run_status"]

    @staticmethod
    def _q(value):
        return shlex.quote(str(value))

    def _delete_evicted_pods(self, skip_namespace: str):
        """Delete the pods an eviction leaves behind outside skip_namespace.

        Most evicted pods end Failed. A container that exits 0 on SIGTERM ends
        Succeeded instead (openebs-ndm-operator does), and wait_for_ready only
        excuses Succeeded pods a Job owns, so the next deploy's openebs wait
        times out on it. A ReplicaSet, StatefulSet or DaemonSet replaces a
        terminated pod, so a Succeeded pod one of them owns is stale. Completed
        Job pods are left alone.
        """
        self.kubectl.exec_command(
            f"kubectl delete pods --all-namespaces "
            f"--field-selector=status.phase=Failed,metadata.namespace!={skip_namespace} "
            "--ignore-not-found=true"
        )
        output = self.kubectl.exec_command(
            f"kubectl get pods --all-namespaces "
            f"--field-selector=status.phase=Succeeded,metadata.namespace!={skip_namespace} -o json"
        )
        try:
            pods = json.loads(output).get("items", [])
        except (json.JSONDecodeError, AttributeError):
            self.logger.warning(f"Could not list Succeeded pods to clean up: {output}")
            return
        for pod in pods:
            metadata = pod.get("metadata", {})
            owners = metadata.get("ownerReferences") or []
            if not any(owner.get("kind") in ("ReplicaSet", "StatefulSet", "DaemonSet") for owner in owners):
                continue
            try:
                # A StatefulSet can replace a terminal pod under the same name
                # after the list. Delete only the instance we actually observed.
                self.kubectl.core_v1_api.delete_namespaced_pod(
                    name=metadata["name"],
                    namespace=metadata["namespace"],
                    body={"preconditions": {"uid": metadata["uid"]}},
                    _request_timeout=30,
                )
            except ApiException as exc:
                if exc.status not in (404, 409):
                    raise

    def _fix_calico_route_reflector_label_drift(self):
        self.logger.info("[FIX] Calico route-reflector label drift leftovers if any")
        try:
            from sregym.conductor.problems.calico_route_reflector_label_drift import (
                CalicoRouteReflectorLabelDriftHotelReservation,
            )

            problem = CalicoRouteReflectorLabelDriftHotelReservation
            kubectl = KubeCtl()

            def kubectl_json(command):
                output = kubectl.exec_command(command)
                try:
                    return json.loads(output)
                except json.JSONDecodeError:
                    return None

            def has_problem_label(resource):
                if not resource:
                    return False
                labels = resource.get("metadata", {}).get("labels", {}) or {}
                return labels.get(problem.PROBLEM_LABEL_KEY) == problem.PROBLEM_LABEL_VALUE

            def bool_from_state(data, key):
                if not data or key not in data:
                    return None
                return json.loads(data[key])

            def list_from_state(data, key):
                if not data or key not in data:
                    return None
                return json.loads(data[key])

            nodes = (kubectl_json("kubectl get nodes -o json") or {}).get("items", [])
            marked_nodes = [
                node.get("metadata", {}).get("name")
                for node in nodes
                if (node.get("metadata", {}).get("annotations", {}) or {}).get(problem.NODE_MARKER_ANNOTATION) == "true"
            ]
            marked_nodes = [node for node in marked_nodes if node]

            bgppeer = kubectl_json(f"kubectl get bgppeer {self._q(problem.BGP_PEER_NAME)} --ignore-not-found -o json")
            bgppeers = (kubectl_json("kubectl get bgppeers -o json") or {}).get("items", [])
            bgp_config = kubectl_json("kubectl get bgpconfiguration default --ignore-not-found -o json")
            support_namespace = kubectl_json(
                f"kubectl get namespace {self._q(problem.PROBE_NAMESPACE)} --ignore-not-found -o json"
            )
            state_configmap = kubectl_json(
                f"kubectl -n {self._q(problem.STATE_NAMESPACE)} get configmap "
                f"{self._q(problem.STATE_CONFIGMAP_NAME)} --ignore-not-found -o json"
            )
            state_data = (state_configmap or {}).get("data", {}) or {}

            bgppeer_labeled = has_problem_label(bgppeer)
            bgp_config_labeled = has_problem_label(bgp_config)
            support_namespace_labeled = has_problem_label(support_namespace)
            original_bgppeer_names = list_from_state(state_data, problem.STATE_BGP_PEERS_KEY)
            created_bgppeer_names = set()
            if original_bgppeer_names is not None:
                original_bgppeer_names = set(original_bgppeer_names)
                current_bgppeer_names = {
                    peer.get("metadata", {}).get("name") for peer in bgppeers if peer.get("metadata", {}).get("name")
                }
                created_bgppeer_names = current_bgppeer_names - original_bgppeer_names
            elif bgppeer_labeled:
                created_bgppeer_names.add(problem.BGP_PEER_NAME)
            residue_found = bool(
                marked_nodes
                or created_bgppeer_names
                or bgppeer_labeled
                or bgp_config_labeled
                or support_namespace_labeled
                or state_data
            )
            if not residue_found:
                return

            if support_namespace_labeled:
                kubectl.exec_command(f"kubectl delete namespace {self._q(problem.PROBE_NAMESPACE)} --ignore-not-found")
            for bgppeer_name in sorted(created_bgppeer_names):
                kubectl.exec_command(f"kubectl delete bgppeer {self._q(bgppeer_name)} --ignore-not-found")

            bgp_config_preexisted = bool_from_state(state_data, problem.STATE_CONFIG_PREEXISTED_KEY)
            original_bgp_configuration = state_data.get(problem.STATE_CONFIGURATION_KEY)
            if bgp_config_preexisted is True and original_bgp_configuration:
                kubectl.exec_command("kubectl apply -f -", input_data=original_bgp_configuration)
            elif bgp_config_preexisted is False or bgp_config_labeled:
                kubectl.exec_command("kubectl delete bgpconfiguration default --ignore-not-found")

            state_route_reflector_node = state_data.get(problem.STATE_PRIMARY_NODE_KEY)
            if state_route_reflector_node and state_route_reflector_node not in marked_nodes:
                marked_nodes.append(state_route_reflector_node)
            legacy_label_preexisted = bool_from_state(state_data, problem.STATE_NODE_LABEL_PREEXISTED_KEY)
            rr_annotation_preexisted = bool_from_state(state_data, problem.STATE_NODE_ANNOTATION_PREEXISTED_KEY)
            rr_annotation_value = state_data.get(problem.STATE_NODE_ANNOTATION_VALUE_KEY)

            for node_name in marked_nodes:
                quoted_node = self._q(node_name)
                if legacy_label_preexisted is True:
                    kubectl.exec_command(
                        f"kubectl label node {quoted_node} {self._q(f'{problem.LEGACY_MASTER_LABEL}=')} --overwrite"
                    )
                else:
                    kubectl.exec_command(
                        f"kubectl label node {quoted_node} {self._q(f'{problem.LEGACY_MASTER_LABEL}-')}"
                    )

                if rr_annotation_preexisted is True and rr_annotation_value:
                    kubectl.exec_command(
                        f"kubectl annotate node {quoted_node} "
                        f"{self._q(f'{problem.ROUTE_REFLECTOR_CLUSTER_ID_ANNOTATION}={rr_annotation_value}')} --overwrite"
                    )
                else:
                    kubectl.exec_command(
                        f"kubectl annotate node {quoted_node} "
                        f"{self._q(f'{problem.ROUTE_REFLECTOR_CLUSTER_ID_ANNOTATION}-')}"
                    )
                kubectl.exec_command(
                    f"kubectl annotate node {quoted_node} {self._q(f'{problem.NODE_MARKER_ANNOTATION}-')}"
                )

            kubectl.exec_command(
                f"kubectl -n {self._q(problem.STATE_NAMESPACE)} delete configmap "
                f"{self._q(problem.STATE_CONFIGMAP_NAME)} --ignore-not-found"
            )
            kubectl.exec_command("kubectl -n kube-system rollout restart ds/calico-node")
            kubectl.exec_command("kubectl -n kube-system rollout status ds/calico-node --timeout=180s")
        except Exception as e:
            self.logger.warning(f"Could not fix Calico route-reflector label drift state: {e}")

    def fix_kubernetes(self):
        self.logger.info("Fixing Kubernetes... to normal state.")
        self.logger.info("[FIX] Imbalance leftover if any")

        injector = VirtualizationFaultInjector(namespace="kube-system")
        injector.recover_daemon_set_image_replacement(daemon_set_name="kube-proxy")

        self.logger.info("[FIX] KubeletCrash leftover if any")
        injector = RemoteOSFaultInjector()
        injector.recover_kubelet_crash()

        self.logger.info("[FIX] KubeletEvictionThresholdMisconfig leftover if any")
        injector.recover_disk_pressure_all()
        # Delete pods left by the eviction loop. Skip the app namespace
        # because undeploy_app() tears down the application namespace anyway.
        from sregym.conductor.problems.kubelet_eviction_threshold_misconfig import KubeletEvictionThresholdMisconfig

        self._delete_evicted_pods(KubeletEvictionThresholdMisconfig.NAMESPACE)

        self.logger.info("[FIX] Calico IPPool/strictAffinity leftover if any")
        try:
            from sregym.conductor.problems.pod_cidr_exhaustion_hotel_reservation import (
                PodCIDRExhaustionHotelReservation,
            )

            kubectl = KubeCtl()
            kubectl.exec_command(
                f"kubectl patch ippool {PodCIDRExhaustionHotelReservation.DEFAULT_POOL_NAME} --type=merge "
                '-p \'{"spec":{"disabled":false}}\''
            )
            kubectl.exec_command(
                'kubectl patch ipamconfig default --type=merge -p \'{"spec":{"strictAffinity":false}}\''
            )
            kubectl.exec_command(
                f"kubectl delete ippool {PodCIDRExhaustionHotelReservation.TINY_POOL_NAME} --ignore-not-found"
            )
            kubectl.exec_command(
                f"kubectl delete namespace {PodCIDRExhaustionHotelReservation.EXHAUST_NAMESPACE} --ignore-not-found"
            )
        except Exception as e:
            self.logger.warning(f"Could not fix Calico IPPool state: {e}")

        self._fix_calico_route_reflector_label_drift()

        self.logger.info("[FIX] Stale CoreDNS NXDOMAIN templates if any")
        injector = VirtualizationFaultInjector(namespace="kube-system")
        try:
            injector.recover_all_nxdomain_templates()
        except Exception as e:
            self.logger.error(f"Failed to recover CoreDNS NXDOMAIN templates: {e}")

        self.logger.info("[FIX] NightlyRebalanceOOM kube-system actor leftover if any")
        try:
            from sregym.conductor.problems.nightly_rebalance_oom import NightlyRebalanceOOM

            NightlyRebalanceOOM.cleanup_leftover_actor()
        except Exception as e:
            self.logger.warning(f"Could not clean up NightlyRebalanceOOM actor: {e}")

        self.logger.info("[FIX] CapacityGraceExpiry controller leftover if any")
        try:
            from sregym.conductor.problems.capacity_grace_expiry import CapacityGraceExpiry

            CapacityGraceExpiry.cleanup_leftover_controller()
        except Exception as e:
            self.logger.warning(f"Could not clean up CapacityGraceExpiry controller: {e}")

        self.logger.info("[FIX] Clock drift leftover if any")
        try:
            injector = RemoteOSFaultInjector()
            injector.recover_clock_drift()
        except Exception as e:
            self.logger.warning(f"Could not fix leftover clock drift state: {e}")

        self.logger.info("Fix Kubernetes completed.")

    def deploy_app(self):
        """Kubectl + Prometheus + problem.app deployment."""
        problem = self.current_problem
        self.submission_stage = "setup"

        # Load or capture baseline state BEFORE any infrastructure deployment.
        # This captures the bare cluster state so reconciliation can clean up
        # everything added during a problem run (including infrastructure drift).
        if not self._baseline_captured:
            if self.cluster_state.load_baseline_state(CLUSTER_BASELINE_STATE_FILE):
                self.logger.info("[DEPLOY] Loaded persisted cluster baseline state")
            else:
                self.logger.info("[DEPLOY] No persisted baseline state found, capturing and saving...")
                self.cluster_state.save_baseline_state(CLUSTER_BASELINE_STATE_FILE)
            self._baseline_captured = True

        self.logger.info("[DEPLOY] Checking Kubernetes pod networking…")
        self.kubectl.assert_pod_networking()

        self.logger.info("[DEPLOY] Setting up metrics-server…")
        # metrics-server lives in kube-system, which is protected from
        # reconciliation, so it survives between problems. Re-applying it fetches
        # the manifest from GitHub every problem and rolls the deployment for no
        # gain. The apply and the patch must be skipped together: the patch is an
        # `add` to the args list, and running it without the apply that resets
        # those args would append duplicates on every problem.
        if self._metrics_server_configured():
            self.logger.info("[DEPLOY] metrics-server already present and patched; skipping re-apply")
        else:
            self.kubectl.exec_command(
                "kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/"
                "releases/latest/download/components.yaml"
            )
            self.kubectl.exec_command(
                "kubectl -n kube-system patch deployment metrics-server "
                "--type=json -p='["
                '{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"},'
                '{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-preferred-address-types=InternalIP"}'
                "]'"
            )
            # Apply retains selector keys added outside the original manifest.
            # Replace the complete selector so the Service reaches metrics-server.
            self.kubectl.core_v1_api.patch_namespaced_service(
                "metrics-server",
                "kube-system",
                [{"op": "replace", "path": "/spec/selector", "value": {"k8s-app": "metrics-server"}}],
                _request_timeout=10,
            )
        self.kubectl.wait_for_ready("kube-system")
        self._wait_for_infrastructure_ready("metrics-server", self._metrics_server_configured)

        self.logger.info("[DEPLOY] Setting up OpenEBS…")
        svelte = is_svelte()
        # `openebs` is protected from reconciliation, so it persists across
        # problems and the operator manifest only needs fetching once.
        if self._openebs_ready(svelte):
            self.logger.info("[DEPLOY] OpenEBS already deployed; skipping operator re-apply")
        else:
            if not svelte:
                # The udev preflight exists solely for the node-disk-manager,
                # which svelte does not deploy.
                self._preflight_openebs_udev_mount()
            self.kubectl.exec_command("kubectl apply -f https://openebs.github.io/charts/openebs-operator.yaml")
            self.kubectl.exec_command(
                "kubectl patch storageclass openebs-hostpath "
                '-p \'{"metadata":{"annotations":{"storageclass.kubernetes.io/is-default-class":"true"}}}\''
            )
            if not svelte:
                # The operator manifest has no NDM node selector. An extra
                # selector can survive apply and prevent every NDM pod scheduling.
                self.kubectl.apps_v1_api.patch_namespaced_daemon_set(
                    "openebs-ndm",
                    "openebs",
                    [{"op": "add", "path": "/spec/template/spec/nodeSelector", "value": {}}],
                    _request_timeout=10,
                )
        self._ensure_openebs_liveness_timeouts(svelte)
        # Idempotent and cheap; also covers an `openebs` left over from an
        # earlier full-profile run on the same cluster.
        if svelte:
            self._trim_openebs_ndm()
        # An interrupted preload or restarted provisioner can leave completed
        # non-Job pods behind. Remove only disposable helpers before checking
        # OpenEBS readiness.
        self.kubectl.exec_command_checked(
            "kubectl delete pods -n openebs -l app=sregym-image-preload "
            "--ignore-not-found=true --grace-period=0 --wait=true "
            f"--timeout={WAIT_FOR_POD_READY_TIMEOUT}s",
            timeout=WAIT_FOR_POD_READY_TIMEOUT + 10,
        )
        self._wait_for_infrastructure_ready(
            "OpenEBS", lambda: self._openebs_ready(svelte), timeout=WAIT_FOR_POD_READY_TIMEOUT
        )
        self._cleanup_openebs_helper_pods()
        self.kubectl.wait_for_ready("openebs")
        self._preload_openebs_helper_image()
        if not svelte:
            self._ensure_openebs_device_storageclass()

        self.logger.info("[DEPLOY] Deploying Prometheus…")
        self.prometheus.deploy()

        self.logger.info("[DEPLOY] Deploying Jaeger…")
        self.jaeger.deploy()

        self.logger.info("[DEPLOY] Deploying OTel Collector…")
        self.otel_collector.deploy()

        if self.config.deploy_loki:
            self.logger.info("[DEPLOY] Deploying Loki…")
            self.loki.deploy()
        else:
            self.logger.info("[DEPLOY] Skipping Loki deployment (external harness mode)")

        self.logger.info("[DEPLOY] Deploying MCP server…")
        # The two imbalance tasks replace the kube-proxy image. Permit restoring
        # only its original pod template, without granting general node access.
        # A native campaign shares the proxy across successive problems.
        baseline = ""
        if getattr(problem, "faulty_daemon_set", None) == ("kube-system", "kube-proxy"):
            # Compare the same API representation used by the proxy's dry run.
            original = self.kubectl.exec_command_checked(f"kubectl get --raw {KUBE_PROXY_PATH}", timeout=30)
            baseline = daemon_set_baseline(json.loads(original))
        self.k8s_proxy.kube_proxy_baseline = baseline
        self.mcp_server.kube_proxy_baseline = baseline
        self.mcp_server.deploy()

        self.logger.info("[ENV] Set up necessary components: metrics-server, OpenEBS, Prometheus, Jaeger, Loki")

        # train-ticket pods need jaeger at startup; create ExternalName before deploy.
        # Other apps get it after deploy to avoid Helm ownership conflicts.
        is_train_ticket = problem.app.__class__.__name__ == "TrainTicket"

        # Composite apps span multiple namespaces; fall back to the single
        # `namespace` attribute for regular apps.
        app_namespaces = getattr(problem.app, "namespaces", None) or [problem.app.namespace]

        if is_train_ticket:
            for ns in app_namespaces:
                self.kubectl.exec_command(
                    f"kubectl create namespace {ns} --dry-run=client -o yaml | kubectl apply -f -"
                )
                self.jaeger.create_external_name_service(ns)

        self.logger.info("[DEPLOY] Deploying and starting workload")
        problem.app.deploy()
        self.logger.info(f"[ENV] Deploy application: {problem.app.name}")

        if not is_train_ticket:
            for ns in app_namespaces:
                self.jaeger.create_external_name_service(ns)

        if problem.run_default_workload:
            problem.app.start_workload()
            self.logger.info("[ENV] Start workload")
        else:
            self.logger.info("[ENV] Default application workload disabled for this problem")

    def undeploy_app(self):
        """Teardown problem.app and, if no other apps running, OpenEBS/Prometheus."""
        if self.problem:
            self.problem.app.cleanup()

    def reconcile_leftovers(self):
        """Reset the cluster to the saved baseline before deploying.

        A teardown cut short (a killed or stalled run) skips the end-of-problem
        reconcile, leaving an earlier problem's apps, cluster-scoped objects and
        observe telemetry to look like part of the next incident. Only a saved
        baseline is used: capturing one now would record those leftovers as baseline.
        """
        if not self._baseline_captured:
            if not self.cluster_state.load_baseline_state(CLUSTER_BASELINE_STATE_FILE):
                self.logger.info("No saved cluster baseline yet; skipping leftover reconcile")
                return
            self._baseline_captured = True
        changes = self.cluster_state.reconcile_to_baseline()
        if any(changes.values()):
            self.logger.info(f"Reconciled leftovers to baseline: {changes}")

    def _wait_for_infrastructure_ready(self, name: str, is_ready: Callable[[], bool], timeout: float = 180) -> None:
        """Require functional infrastructure, not just Ready surviving pods."""
        deadline = time.monotonic() + timeout
        while not is_ready():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"{name} did not become healthy within {timeout:g}s; stopping application setup")
            time.sleep(min(2, remaining))

    def _preflight_openebs_udev_mount(self) -> None:
        if shutil.which("docker") is None:
            self.logger.info("[DEPLOY] Docker is unavailable; skipping kind /run/udev preflight")
            return

        nodes_output = self.kubectl.exec_command(
            "kubectl get nodes -o jsonpath='{range .items[*]}{.metadata.name}{\"\\n\"}{end}'"
        )
        missing_nodes: list[str] = []

        for node in (line.strip() for line in nodes_output.splitlines()):
            if not node or " " in node:
                continue
            quoted_node = shlex.quote(node)
            result = self.kubectl.exec_command(
                f"docker inspect {quoted_node} >/dev/null 2>&1 "
                f"&& docker exec {quoted_node} sh -c 'test -d /run/udev && echo ok || echo missing' "
                "|| echo not-a-docker-node"
            ).strip()
            if result == "missing":
                missing_nodes.append(node)

        if missing_nodes:
            missing_list = ", ".join(missing_nodes)
            raise RuntimeError(
                "OpenEBS node-disk-manager requires /run/udev inside kind node containers. "
                f"Missing /run/udev on: {missing_list}. Create /run/udev on the host before kind cluster "
                "creation and mount hostPath /run/udev to containerPath /run/udev in the kind config."
            )

    _METRICS_SERVER_ARGS = ("--kubelet-insecure-tls", "--kubelet-preferred-address-types=InternalIP")

    # components.yaml creates this alongside the Deployment. It grants
    # metrics-server the ability to create subjectaccessreviews; without it the
    # aggregated API returns 500 and every `kubectl top` fails.
    _METRICS_SERVER_BINDING = "metrics-server:system:auth-delegator"

    def _metrics_server_configured(self) -> bool:
        """True if metrics-server has its configuration, RBAC, and usable metrics.

        Checking more than existence matters because the Deployment and its
        cluster-scoped RBAC have different lifetimes: the Deployment sits in the
        protected kube-system namespace, while the ClusterRoleBinding is
        cluster-scoped. Accepting a Deployment whose binding has been reconciled
        away would leave metrics-server permanently broken instead of repairing
        it, so verify both and re-apply if either is missing.
        """
        args = self.kubectl.exec_command(
            "kubectl -n kube-system get deployment metrics-server "
            "-o jsonpath='{.spec.template.spec.containers[0].args}' --ignore-not-found --request-timeout=10s"
        )
        if not args or not args.strip():
            return False
        if not all(arg in args for arg in self._METRICS_SERVER_ARGS):
            return False

        binding = self.kubectl.exec_command(
            f"kubectl get clusterrolebinding {self._METRICS_SERVER_BINDING} -o name "
            "--ignore-not-found --request-timeout=10s"
        )
        if not binding or not binding.strip():
            self.logger.info("[DEPLOY] metrics-server RBAC missing; re-applying components.yaml")
            return False
        # A Ready Deployment does not prove that its Service and aggregated API
        # still work. Exercise the same API path used by kubectl top.
        raw_metrics = self.kubectl.exec_command(
            "kubectl get --raw /apis/metrics.k8s.io/v1beta1/nodes --request-timeout=10s"
        )
        try:
            metrics = json.loads(raw_metrics)
            return metrics.get("kind") == "NodeMetricsList" and bool(metrics.get("items"))
        except (ValueError, TypeError, AttributeError):
            return False

    def _openebs_ready(self, svelte: bool) -> bool:
        """True if the OpenEBS tier already matches what this profile wants.

        Under `full` that includes the node-disk-manager, so that a
        partially-present `openebs` namespace is repaired by re-applying the
        operator manifest rather than silently accepted. Checking it also matters
        because `openebs` persists between problems: a cluster whose last run was
        `svelte` has had NDM removed, and accepting the provisioner alone would
        leave `openebs-device` permanently unbacked after switching back.
        """
        out = self.kubectl.exec_command(
            "kubectl -n openebs get deployment openebs-localpv-provisioner "
            "-o json --ignore-not-found --request-timeout=10s"
        )
        try:
            if not deployment_rollout_complete(json.loads(out)):
                return False
        except (ValueError, TypeError):
            return False

        if svelte:
            return True

        try:
            ndm = self.kubectl.apps_v1_api.read_namespaced_daemon_set("openebs-ndm", "openebs", _request_timeout=10)
        except ApiException:
            return False
        status = ndm.status
        if status is None:
            return False
        desired = status.desired_number_scheduled or 0
        return (
            desired > 0
            and (status.observed_generation or 0) >= (ndm.metadata.generation or 0)
            and status.current_number_scheduled == desired
            and status.updated_number_scheduled == desired
            and status.number_ready == desired
            and status.number_available == desired
            and (status.number_misscheduled or 0) == 0
        )

    _OPENEBS_PROVISIONER = "openebs-localpv-provisioner"
    _OPENEBS_PROVISIONER_CONTAINER = "openebs-provisioner-hostpath"
    _OPENEBS_HELPER_PREFIXES = ("init-pvc-", "cleanup-pvc-")
    _OPENEBS_HELPER_CONTAINERS = frozenset({"local-path-init", "local-path-cleanup"})

    def _ensure_openebs_liveness_timeouts(self, svelte: bool) -> None:
        """Repair the one-second default on new and reused OpenEBS workloads."""
        apps = self.kubectl.apps_v1_api
        workloads = [
            (
                self._OPENEBS_PROVISIONER,
                self._OPENEBS_PROVISIONER_CONTAINER,
                apps.read_namespaced_deployment,
                apps.patch_namespaced_deployment,
            )
        ]
        if not svelte:
            workloads.append(
                ("openebs-ndm", "node-disk-manager", apps.read_namespaced_daemon_set, apps.patch_namespaced_daemon_set)
            )
        for name, container_name, read, patch in workloads:
            workload = read(name, "openebs", _request_timeout=10)
            for index, container in enumerate(workload.spec.template.spec.containers):
                probe = container.liveness_probe
                if container.name != container_name or probe is None or (probe.timeout_seconds or 1) >= 10:
                    continue
                path = f"/spec/template/spec/containers/{index}"
                patch(
                    name,
                    "openebs",
                    [
                        {"op": "test", "path": f"{path}/name", "value": container_name},
                        {"op": "add", "path": f"{path}/livenessProbe/timeoutSeconds", "value": 10},
                    ],
                    _request_timeout=10,
                )
                break

    def _cleanup_openebs_helper_pods(self) -> None:
        """Remove terminal LocalPV helpers left by an earlier provisioner.

        The running provisioner still polls its own completed pods. Only reap
        pods created before every current provisioner container started.
        """
        try:
            pod_list = self.kubectl.core_v1_api.list_namespaced_pod("openebs", _request_timeout=10)
        except ApiException as exc:
            if exc.status == 404:
                return
            raise
        pods = getattr(pod_list, "items", None) or []
        starts = []
        for pod in pods:
            metadata = pod.metadata
            if (metadata.labels or {}).get("name") != self._OPENEBS_PROVISIONER:
                continue
            if pod.status.phase in {"Succeeded", "Failed"}:
                continue
            statuses = [
                item for item in pod.status.container_statuses or [] if item.name == self._OPENEBS_PROVISIONER_CONTAINER
            ]
            running = statuses[0].state.running if statuses and statuses[0].state else None
            if running is None or running.started_at is None:
                return  # Cannot establish which helpers are safe to remove.
            starts.append(running.started_at)
        if not starts:
            return
        oldest_start = min(starts)
        for pod in pods:
            metadata = getattr(pod, "metadata", None)
            status = getattr(pod, "status", None)
            spec = getattr(pod, "spec", None)
            name = getattr(metadata, "name", "") or ""
            uid = getattr(metadata, "uid", None)
            created_at = getattr(metadata, "creation_timestamp", None)
            if not uid or created_at is None or created_at >= oldest_start:
                continue
            if getattr(metadata, "owner_references", None):
                continue
            if getattr(status, "phase", None) not in {"Succeeded", "Failed"}:
                continue
            if not name.startswith(self._OPENEBS_HELPER_PREFIXES):
                continue
            containers = getattr(spec, "containers", None) or []
            container_names = {getattr(c, "name", "") for c in containers}
            if not container_names or not container_names.issubset(self._OPENEBS_HELPER_CONTAINERS):
                continue
            try:
                self.kubectl.core_v1_api.delete_namespaced_pod(
                    name=name,
                    namespace="openebs",
                    body={"preconditions": {"uid": uid}},
                    _request_timeout=30,
                )
            except ApiException as exc:
                if exc.status not in (404, 409):
                    raise

    def _preload_openebs_helper_image(self) -> None:
        """Make LocalPV's helper image available before workload PVC creation."""
        deployment = self.kubectl.apps_v1_api.read_namespaced_deployment(
            "openebs-localpv-provisioner", "openebs", _request_timeout=10
        )
        containers = deployment.spec.template.spec.containers or []
        helper_image = next(
            (
                env.value
                for container in containers
                for env in (container.env or [])
                if env.name == "OPENEBS_IO_HELPER_IMAGE" and env.value
            ),
            None,
        )
        if not helper_image:
            raise RuntimeError("OpenEBS provisioner does not declare OPENEBS_IO_HELPER_IMAGE")
        self.logger.info("[DEPLOY] Preloading OpenEBS helper image %s on every node…", helper_image)
        self.kubectl.preload_image_on_nodes(
            helper_image,
            namespace="openebs",
            timeout=WAIT_FOR_POD_READY_TIMEOUT,
        )

    # openebs-operator.yaml bundles the node-disk-manager alongside the LocalPV
    # provisioner. NDM exists to discover block devices and back the
    # `openebs-device` StorageClass; SREGym only ever provisions through
    # `openebs-hostpath`, which needs the provisioner alone. Measured on one
    # problem, these seven pods cost 603m CPU (13% of the cluster) scanning
    # disks nothing claims.
    _OPENEBS_NDM_WORKLOADS = (
        ("daemonset", "openebs-ndm"),
        ("daemonset", "openebs-ndm-node-exporter"),
        ("deployment", "openebs-ndm-operator"),
        ("deployment", "openebs-ndm-cluster-exporter"),
    )

    def _trim_openebs_ndm(self) -> None:
        """Remove unused device storage and node-disk-manager workloads.

        Deleting rather than scaling: the operator manifest is a plain apply with
        no controller to recreate them, and re-applying it recreates them for this
        method to remove again.
        """
        baseline = self.cluster_state.baseline
        if baseline is None:
            raise RuntimeError("Cannot trim OpenEBS before the cluster baseline is available")
        # Keep user-provided StorageClasses. The shared cluster baseline is
        # captured before SREGym installs OpenEBS and survives interrupted runs.
        if "openebs-device" not in baseline.storage_classes:
            try:
                self.cluster_state.storage_v1.delete_storage_class("openebs-device")
            except ApiException as exc:
                if exc.status != 404:
                    raise

        self.logger.info("[svelte] Removing OpenEBS node-disk-manager (openebs-hostpath does not use it)")
        for kind, name in self._OPENEBS_NDM_WORKLOADS:
            self.kubectl.exec_command(f"kubectl delete {kind} {name} -n openebs --ignore-not-found")

    def _ensure_openebs_device_storageclass(self) -> None:
        self.logger.info("[DEPLOY] Ensuring OpenEBS LocalPV-Device StorageClass…")
        existing = self.kubectl.exec_command(
            "kubectl get storageclass openebs-device -o jsonpath='{.provisioner}{\"\\n\"}{.volumeBindingMode}'"
        )
        if "not found" not in existing.lower() and "error from server" not in existing.lower():
            provisioner, _, volume_binding_mode = existing.partition("\n")
            if provisioner.strip() != "openebs.io/local":
                raise RuntimeError(
                    "StorageClass/openebs-device already exists with unexpected provisioner "
                    f"{provisioner.strip()!r}; expected 'openebs.io/local'."
                )
            if volume_binding_mode.strip() != "WaitForFirstConsumer":
                raise RuntimeError(
                    "StorageClass/openebs-device already exists with unexpected volumeBindingMode "
                    f"{volume_binding_mode.strip()!r}; expected 'WaitForFirstConsumer'."
                )
            self.logger.info("[DEPLOY] StorageClass/openebs-device already exists; leaving it unchanged")
            return

        device_sc_yaml = """apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: openebs-device
  annotations:
    openebs.io/cas-type: local
    cas.openebs.io/config: |
      - name: StorageType
        value: "device"
provisioner: openebs.io/local
volumeBindingMode: WaitForFirstConsumer
reclaimPolicy: Delete
"""
        result = self.kubectl.exec_command("kubectl apply -f -", input_data=device_sc_yaml)
        if "error from server" in result.lower() or "invalid" in result.lower():
            raise RuntimeError(f"Failed to create StorageClass/openebs-device: {result.strip()}")

    def get_deployed_apps(self):
        deployed_apps = []
        for app_name in self.apps.get_app_names():
            namespace = self.apps.get_app_metadata(app_name)["Namespace"]
            if self.kubectl.get_namespace_deployment_status(namespace):
                deployed_apps.append(app_name)

        return deployed_apps
