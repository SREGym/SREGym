import argparse
import asyncio
import contextlib
import csv
import importlib
import itertools
import logging
import os
import sys
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)

from clients.harness.problem_id import HARNESS_ARTIFACT_ID_ENV, HARNESS_PROBLEM_ID_ENV
from clients.jev.config import configure as configure_jev
from logger import console, init_logger
from sregym.agent_launcher import AgentLauncher
from sregym.agent_registry import get_agent, list_agents, registry_path
from sregym.conductor.conductor import ALL_STAGES, Conductor, ConductorConfig, StageSelectionError
from sregym.conductor.conductor_api import check_api_port_available, request_shutdown, run_api
from sregym.conductor.constants import cleanup_drain_timeout
from sregym.conductor.hooks import AttemptHookError, load_hooks
from sregym.conductor.problem_sets import PROBLEM_SETS
from sregym.phases import read_ledger as read_phase_ledger
from sregym.phases import results_columns as phase_results_columns
from sregym.profile import PROFILES, get_profile, set_profile
from sregym.results.resume import complete_resume_rows
from sregym.run_artifacts import (
    STAGING_DIRNAME,
    ArtifactFinalizationError,
    RunArtifacts,
    stabilize_run_csv_headers,
    write_json_artifact,
)
from sregym.service.container_runner import ContainerRunner, ExecInput, get_container_host_bind_address
from sregym.service.internet_policy import EndpointRule, InternetPolicy
from sregym.service.judge_runtime import JUDGE_BACKENDS, managed_judge_backend
from sregym.service.kubectl import ContainerPlatformError
from sregym.traces import postprocess as trace_postprocess
from sregym.traces import store as trace_store

DEFAULT_SUITE = "2.0"
LAUNCHER = AgentLauncher()
_launcher_cleanup_lock = threading.Lock()
logger = logging.getLogger(__name__)
_driver_results: list[dict] = []
_driver_base_dir: Path | None = None
_driver_error: BaseException | None = None
# Seconds the stage needs around its oracle: finishing the evaluation, advancing
# the stage and recording the result. The conductor adds it to whatever budget
# the oracle itself declared (evaluation_timeout_seconds) rather than taking the
# larger of the two, so an oracle that uses its whole budget is not cut short.
# Harbor provisions its grading budget the same way (sregym/harbor/adapter.py).
EVALUATION_DRAIN_TIMEOUT_SECONDS = 300
# Seconds the agent process gets to exit and flush its logs before it is
# reaped. Used by both the normal completion path and the timeout path.
AGENT_REAP_GRACE_SECONDS = 60
# Namespace deletion may itself wait 300 seconds, after fault recovery and Helm
# teardown have already consumed part of the cleanup budget. Keep the outer
# watchdog long enough for those bounded steps to finish and allow slower hosts
# to raise it without editing the benchmark runner.
CLEANUP_DRAIN_TIMEOUT_SECONDS = cleanup_drain_timeout()


def _max_deploy_retries() -> int:
    """Deploy attempts allowed per benchmark attempt, counting the first.

    From $SREGYM_MAX_DEPLOY_RETRIES; 1 disables retrying.
    """
    raw = os.environ.get("SREGYM_MAX_DEPLOY_RETRIES", "3")
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        raise ValueError(f"SREGYM_MAX_DEPLOY_RETRIES must be a whole number of at least 1, got {raw!r}")
    return value


# Read at import so a bad value stops the run before anything is deployed.
MAX_DEPLOY_RETRIES = _max_deploy_retries()


def problem_cleanup_timeout(conductor) -> float:
    """Allow stateful reference recovery its own budget after agent grading."""
    problem = getattr(conductor, "problem", None)
    problem_timeout = getattr(problem, "cleanup_timeout_seconds", CLEANUP_DRAIN_TIMEOUT_SECONDS)
    return max(CLEANUP_DRAIN_TIMEOUT_SECONDS, problem_timeout)


def cleanup_interrupted_problem(conductor) -> None:
    """Give an interrupted workload the same bounded teardown as a completed run."""
    if getattr(conductor, "problem", None) is None:
        return
    try:
        if conductor.close_submissions():
            asyncio.run(conductor.wait_for_submission_evaluations(timeout=EVALUATION_DRAIN_TIMEOUT_SECONDS))
        cleanup = conductor.finish_problem_in_background()
        cleanup.result(timeout=problem_cleanup_timeout(conductor))
    except TimeoutError:
        conductor.abandon_submission_work()
        logger.warning("Interrupted benchmark work exceeded its deadline; no further cleanup will run")
    except Exception as exc:
        logger.warning("Interrupted benchmark cleanup did not finish cleanly: %s", exc)


def _http_endpoint(value: str) -> str:
    """Validate an additional endpoint supplied on the command line."""
    try:
        EndpointRule.from_url(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return value


class BenchmarkCampaignAborted(RuntimeError):
    """The campaign stopped safely after persisting its partial results."""

    def __init__(self, message: str, partial_results: list[dict]):
        super().__init__(message)
        self.partial_results = partial_results


def run_preflight_check(
    agent_name: str,
    container_runner: ContainerRunner | None = None,
    install_script: str | None = None,
    kickoff_env: dict[str, str] | None = None,
) -> None:
    """Run the agent's pre-flight check inside the container."""
    agent_driver_modules = {
        "stratus": "clients.stratus.stratus_agent.driver.driver",
        "claudecode": "clients.claudecode.driver",
        "claudecode_radar": "clients.claudecode_radar.driver",
        "codex": "clients.codex.driver",
        "copilot": "clients.copilot.driver",
        "opencode": "clients.opencode.driver",
        "gemini": "clients.geminicli.driver",
        "cursor": "clients.cursor.driver",
        "mini-sre": "clients.mini_sre.driver",
        "holmesgpt": "clients.holmesgpt.driver",
    }
    module_path = agent_driver_modules.get(agent_name)
    if not module_path:
        return
    driver_mod = importlib.import_module(module_path)
    if not hasattr(driver_mod, "run_preflight"):
        return
    if container_runner is None:
        logger.warning("No container runner — skipping pre-flight check for '%s'", agent_name)
        return
    check_cmd = f"python3 -c 'from {module_path} import run_preflight; run_preflight()'"
    if install_script and not container_runner.has_prepared_agent_tools:
        check_cmd = f"/opt/sregym/install-scripts/{install_script} > /dev/null 2>&1 && {check_cmd}"
    try:
        result = container_runner.run_sync(
            ExecInput(command=check_cmd, env=dict(kickoff_env or {}), label="preflight", timeout=180)
        )
    except BaseException:
        container_runner.close()
        raise
    if result.returncode != 0:
        if result.stdout:
            print(result.stdout.strip())
        if result.stderr:
            print(result.stderr.strip())
        container_runner.close()
        raise RuntimeError(f"Pre-flight check failed for '{agent_name}'")


def run_judge_preflight_check() -> None:
    """Validate the judge model and credentials through its LiteLLM backend."""
    from llm_backend.init_backend import get_llm_backend_for_judge

    logger.info("🔍 Running pre-flight check for judge model...")
    try:
        get_llm_backend_for_judge().inference("Say ok.", system_prompt="Reply with exactly 'ok'.")
    except Exception as e:
        logger.error(f"❌ Judge pre-flight check failed: {e}")
        logger.error("Check --judge-model and credentials for the selected judge backend.")
        sys.exit(1)

    logger.info("✅ Judge pre-flight check passed")


def _problem_result_paths(base_dir: Path, agent: str, problem_id: str) -> tuple[Path, Path]:
    final_path = base_dir / agent / problem_id / f"{problem_id}_{agent}_results.csv"
    final_path.parent.mkdir(parents=True, exist_ok=True)
    return final_path.with_name(f"_running_{final_path.name}"), final_path


# Exit status when a problem exhausted its deploy retries. Distinct from the
# 1 a campaign abort exits with, so a caller can tell the two apart.
EXIT_DEPLOY_EXHAUSTED = 2


def _deploy_exhausted_problems(results: list[dict[str, list[dict]]]) -> set[str]:
    """Problem ids with a deploy_failed marker row in `results`, the list of
    {agent: rows} driver_loop returns. Every deploy retry for that attempt
    was spent, so the attempt was never run; with more than one attempt per
    problem, an earlier attempt may still have scored.

    driver_loop() writes the marker as a bool. The string form is accepted
    too, so a row that passed through a CSV reads the same.
    """
    return {
        str(row["problem_id"])
        for entry in results
        for rows in entry.values()
        for row in rows
        if row.get("problem_id") is not None and row.get("deploy_failed") in (True, "True")
    }


def get_current_datetime_formatted():
    now = datetime.now()
    formatted_datetime = now.strftime("%m%d_%H%M")
    return formatted_datetime


def claim_results_dir(root: Path = Path("results")) -> Path:
    """Create this run's results directory, named for the current minute.

    If another run already has that name, use <name>_2, <name>_3 and so on. mkdir without
    exist_ok is the claim, so two runs started in the same minute cannot share a directory.
    """
    name = get_current_datetime_formatted()
    root.mkdir(parents=True, exist_ok=True)
    for candidate in itertools.chain([name], (f"{name}_{n}" for n in itertools.count(2))):
        try:
            (root / candidate).mkdir()
            return root / candidate
        except FileExistsError:
            continue


def _write_fault_spec(published_dir: Path, conductor, problem_id: str) -> Path | None:
    """Record what was injected beside the attempt's published artifacts.

    Written after publication, not into the staging directory: the agent reads
    that directory as AGENT_LOGS_DIR, and finalization rejects any staged file
    carrying the real problem id, which this one does. Null fields mean the
    attempt published without injecting.
    """
    # Tests drive driver_loop with stand-in conductors, so accept only a real spec.
    captured = getattr(conductor, "fault_spec", None)
    if not isinstance(captured, dict):
        captured = {}
    injected_at = captured.get("fault_injected_at")
    if injected_at is not None:
        injected_at = datetime.fromtimestamp(injected_at, UTC).isoformat().replace("+00:00", "Z")
    spec = {
        "problem_id": problem_id,
        "namespace": captured.get("namespace"),
        "root_cause": captured.get("root_cause"),
        "fault_injected_at": injected_at,
    }
    path = published_dir / "fault-spec.json"
    try:
        write_json_artifact(path, spec)
    except OSError as exc:
        logger.warning("Could not write %s: %s", path, exc)
        return None
    return path


def _restore_env_var(name: str, previous_value: str | None) -> None:
    if previous_value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = previous_value


def _env_status(name: str) -> str:
    return "set" if os.environ.get(name) else "unset"


def _is_opencode_local_model(agent: str | None, model: str) -> bool:
    return agent == "opencode" and model.startswith("local/")


def _normalize_opencode_local_model_for_litellm(model: str) -> str:
    return f"openai/{model.split('/', 1)[1]}"


def _configure_model_environment(args) -> tuple[str, str]:
    agent_model = args.model
    raw_judge_model = args.judge_model or args.model
    reasoning_effort = getattr(args, "reasoning_effort", None)
    normalizes_opencode_local_judge = _is_opencode_local_model(args.agent, raw_judge_model)
    judge_model = (
        _normalize_opencode_local_model_for_litellm(raw_judge_model)
        if normalizes_opencode_local_judge
        else raw_judge_model
    )

    os.environ["AGENT_MODEL_ID"] = agent_model
    os.environ["JUDGE_MODEL_ID"] = judge_model
    if reasoning_effort:
        os.environ["AGENT_REASONING_EFFORT"] = reasoning_effort
    else:
        os.environ.pop("AGENT_REASONING_EFFORT", None)

    if os.environ.get("SREGYM_JUDGE_BRIDGE_URL"):
        return agent_model, judge_model

    if not getattr(args, "judge_model", None) or normalizes_opencode_local_judge:
        if not os.environ.get("JUDGE_API_BASE") and os.environ.get("AGENT_API_BASE"):
            os.environ["JUDGE_API_BASE"] = os.environ["AGENT_API_BASE"]
        if not os.environ.get("JUDGE_API_KEY") and os.environ.get("AGENT_API_KEY"):
            os.environ["JUDGE_API_KEY"] = os.environ["AGENT_API_KEY"]

    if normalizes_opencode_local_judge:
        if not os.environ.get("JUDGE_API_BASE"):
            raise ValueError("AGENT_API_BASE or JUDGE_API_BASE is required to use an OpenCode local model as the judge")
        if not os.environ.get("JUDGE_API_KEY"):
            os.environ["JUDGE_API_KEY"] = "dummy"

    return agent_model, judge_model


@contextlib.contextmanager
def _artifact_environment(run: RunArtifacts):
    previous = {
        "AGENT_LOGS_DIR": os.environ.get("AGENT_LOGS_DIR"),
        HARNESS_ARTIFACT_ID_ENV: os.environ.get(HARNESS_ARTIFACT_ID_ENV),
        HARNESS_PROBLEM_ID_ENV: os.environ.get(HARNESS_PROBLEM_ID_ENV),
    }
    os.environ["AGENT_LOGS_DIR"] = str(run.active_dir.resolve())
    os.environ[HARNESS_ARTIFACT_ID_ENV] = run.artifact_id
    os.environ.pop(HARNESS_PROBLEM_ID_ENV, None)
    try:
        yield
    finally:
        for name, value in previous.items():
            _restore_env_var(name, value)


def driver_loop(
    conductor: Conductor,
    problem_selection: Sequence[str] | None = None,
    agent_to_run: str | None = None,
    use_external_harness: bool = False,
    n_attempts: int = 1,
    agent_timeout: int = 1800,
    resume_csv: str | None = None,
    judge_backend: str = "api",
    stop_event: threading.Event | None = None,
):
    """
    Deploy each problem and wait for HTTP grading via POST /submit.
    Returns a list of flattened dicts with results per problem.

    Args:
        conductor: The Conductor instance
        problem_selection: Optional ordered problem IDs to run. If omitted, use the registry's default selection.
        agent_to_run: Agent name to run (required unless use_external_harness is True).
        use_external_harness: If True, inject fault and exit without running evaluation logic.
        n_attempts: Number of end-to-end attempts to run each problem.
        resume_csv: Path to a previous results CSV to resume from (skip completed problems).
        stop_event: Optional signal to stop before starting more driver work.
    """

    progress: Progress | None = None

    async def driver():
        nonlocal progress
        all_results_for_agent = []

        def check_interrupted() -> None:
            if stop_event is not None and stop_event.is_set():
                raise BenchmarkCampaignAborted(
                    "Benchmark interrupted by user.", [{agent_to_run: all_results_for_agent}]
                )

        base_dir = claim_results_dir()
        global _driver_base_dir
        _driver_base_dir = base_dir
        # give the API a moment to bind
        await asyncio.sleep(1)
        check_interrupted()

        # Verify agent exists in registry (skip if using external harness)
        if use_external_harness:
            # An uncleanly terminated filtered run can leave the cluster-wide
            # boundary behind. External harnesses provide their own isolation,
            # so do not let stale local-run state affect them.
            conductor.clear_cluster_egress_boundary()
        else:
            available_agents = list_agents(path=registry_path(Path(os.path.dirname(os.path.abspath(__file__))))).keys()
            if agent_to_run not in available_agents:
                console.log(f"⚠️ Agent '{agent_to_run}' not found in registry. Available agents: {available_agents}")
                sys.exit(1)

            console.log(f"Starting agent now: {agent_to_run}")
            conductor.register_agent(agent_to_run)

            # Start K8s API proxy to hide chaos engineering namespaces from the agent
            console.log("🔒 Starting Kubernetes API proxy to hide chaos namespaces...")
            conductor.start_k8s_proxy()
            LAUNCHER.set_agent_kubeconfig(conductor.get_agent_kubeconfig_path())

        async def finish_problem_with_deadline(timeout_reason: str) -> bool:
            """Run safety cleanup without letting a stuck Kubernetes call hang the campaign."""
            try:
                conductor.finish_problem_in_background()
                await conductor.wait_for_submission_work(timeout=problem_cleanup_timeout(conductor))
            except TimeoutError:
                conductor.abandon_submission_work()
                conductor.results["cleanup_timed_out"] = True
                conductor.record_incomplete_attempt(timeout_reason)
                console.log(
                    "⛔ Conductor cleanup did not finish before the cleanup deadline; "
                    "aborting without starting another attempt"
                )
                return False
            except Exception as exc:
                conductor.results["cleanup_failed"] = True
                conductor.results["cleanup_error"] = f"{type(exc).__name__}: {exc}"
                conductor.record_incomplete_attempt("cleanup_failed")
                console.log(f"⛔ Conductor cleanup raised: {exc}")
                return False
            return not conductor.results.get("cleanup_failed", False)

        # Get all problem IDs and apply an explicit CLI selection when supplied.
        problem_ids = conductor.problems.get_problem_ids()
        all_problem_ids = conductor.problems.get_problem_ids(all=True)
        if problem_selection is not None:
            unknown_problem_ids = set(problem_selection) - set(all_problem_ids)
            if unknown_problem_ids:
                console.log(
                    f"⚠️  Problems not found in registry: {sorted(unknown_problem_ids)}. "
                    f"Available problems: {all_problem_ids}"
                )
                sys.exit(1)
            problem_ids = list(problem_selection)
            if len(problem_ids) == 1:
                console.log(f"🎯 Running single problem: {problem_ids[0]}")
            else:
                console.log(f"🎯 Running selected benchmark suite: {len(problem_ids)} problems")

        # sanity check: are there any specified problem ids that do not exist in the registry?
        unknown_problem_ids = set(problem_ids) - set(all_problem_ids)
        if unknown_problem_ids:
            console.log(
                f"⚠️  These problem ids do not exist in the registry and they will be skipped: {unknown_problem_ids}"
            )
        for unknown_problem_id in unknown_problem_ids:
            problem_ids.remove(unknown_problem_id)

        # Resume support: load completed problems from previous CSV and pre-seed results
        from collections import Counter

        completed_problems: set[str] = set()
        completed_attempts: dict[str, set[int]] = {}
        attempt_counts: Counter[str] = Counter()
        if resume_csv:
            try:
                with open(resume_csv, newline="") as f:
                    reader = csv.DictReader(f)
                    resume_rows = list(reader)

                complete_rows = complete_resume_rows(resume_rows, n_attempts)

                for (pid, attempt_number), row in complete_rows.items():
                    completed_attempts.setdefault(pid, set()).add(attempt_number)
                    all_results_for_agent.append(row)

                attempt_counts = Counter({pid: len(attempts) for pid, attempts in completed_attempts.items()})
                completed_problems = {pid for pid, count in attempt_counts.items() if count >= n_attempts}
                console.log(
                    f"📋 Resuming from {resume_csv}: {len(completed_problems)} problems already done; "
                    "incomplete attempts will be rerun"
                )
            except Exception as e:
                console.log(f"⚠️  Failed to load resume CSV: {e}")

        # Bar tracks attempts (problems × n_attempts), not problems, so the
        # 0/N total reflects total work even when n_attempts > 1.
        already_done = sum(min(attempt_counts.get(p, 0), n_attempts) for p in problem_ids)
        progress = Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            TimeRemainingColumn(),
            console=console,
        )
        task_id = progress.add_task(
            f"[cyan]Benchmarking {agent_to_run or 'agent'}",
            total=len(problem_ids) * n_attempts,
            completed=already_done,
        )
        progress.start()

        for pid in problem_ids:
            check_interrupted()
            if pid in completed_problems:
                console.log(f"⏭️  Skipping already-completed problem: {pid}")
                continue

            conductor.problem_id = pid

            # Keep partial results on the destination filesystem so publication
            # remains atomic when results/ is a container bind mount.
            tmp_path, final_csv_path = _problem_result_paths(base_dir, str(agent_to_run), pid)

            attempts_to_run = [
                attempt for attempt in range(1, n_attempts + 1) if attempt not in completed_attempts.get(pid, set())
            ]
            for attempt_position, attempt in enumerate(attempts_to_run):
                check_interrupted()
                abort_campaign_after_attempt = False
                progress.update(
                    task_id,
                    description=f"[cyan]Benchmarking {agent_to_run or 'agent'} — {pid} (attempt {attempt}/{n_attempts})",
                )
                console.log(f"\n🔍 Starting problem: {pid} (Attempt {attempt} of {n_attempts})")

                # Bind the phase ledger before the first phase runs. It cannot
                # live inside the run directory: RunArtifacts.create() happens
                # after deploy, and deploy is a phase we want recorded. Sitting
                # beside the run directories keeps it per-attempt and out of the
                # way of artifact publication.
                #
                # The models are recorded too: without them a ledger is only
                # interpretable next to the log that produced it. Read from the
                # environment, where _configure_model_environment already put
                # them, so agent and judge cannot drift apart.
                phases_path = Path(base_dir) / (agent_to_run or "agent") / pid / f"phases_attempt{attempt}.jsonl"
                conductor.bind_phase_ledger(
                    phases_path,
                    attempt=attempt,
                    agent=agent_to_run,
                    model=os.environ.get("AGENT_MODEL_ID"),
                    judge_model=os.environ.get("JUDGE_MODEL_ID"),
                    judge_backend=judge_backend,
                )

                # Retry start_problem to handle transient deploy failures
                result = None
                deploy_cleanup_failed = False
                # How many deploys this attempt cost. Recorded on the result
                # row because a retry is expensive and otherwise invisible:
                # start_problem waits out pod readiness before it raises, and
                # the retry then tears down and redeploys the whole problem.
                deploy_attempts = 0
                hook_failed = ""
                for deploy_attempt in range(1, MAX_DEPLOY_RETRIES + 1):
                    check_interrupted()
                    deploy_attempts = deploy_attempt
                    try:
                        result = await conductor.start_problem()
                        break  # Success — exit retry loop
                    except StageSelectionError as exc:
                        # Stage validation runs before deployment: there is nothing to retry or recover.
                        partial = [{agent_to_run: all_results_for_agent}] if all_results_for_agent else []
                        raise BenchmarkCampaignAborted(str(exc), partial) from exc
                    except Exception as e:
                        console.log(
                            f"❌ start_problem failed for '{pid}' "
                            f"(deploy attempt {deploy_attempt}/{MAX_DEPLOY_RETRIES}): {e}"
                        )
                        if isinstance(e, ContainerPlatformError):
                            console.log(
                                "⛔ Image platform failures require a compatible image; skipping deploy retries"
                            )
                            break
                        if isinstance(e, AttemptHookError):
                            hook_failed = str(e)
                            console.log("⛔ A hook refused the attempt; redeploying would not change that")
                            break
                        if deploy_attempt < MAX_DEPLOY_RETRIES:
                            console.log("🧹 Cleaning up before retry...")
                            cleanup_succeeded = await finish_problem_with_deadline(
                                "cleanup_timeout_after_deploy_failure"
                            )
                            if not cleanup_succeeded:
                                deploy_cleanup_failed = True
                                console.log("⛔ Cleanup failed; refusing to retry deployment against uncertain state")
                                break
                            console.log(f"🔄 Retrying start_problem for '{pid}'...")
                        else:
                            console.log(
                                f"⛔ All {MAX_DEPLOY_RETRIES} deploy attempts failed for '{pid}', skipping this attempt"
                            )
                            result = None

                check_interrupted()
                if result is None:
                    # The inner retry loop already logged the failure. Don't crash the
                    # entire driver — record the failure, clean up cluster state, and
                    # move on to the next problem so the benchmark can keep making progress.
                    if not deploy_cleanup_failed:
                        deploy_cleanup_failed = not await finish_problem_with_deadline(
                            "cleanup_timeout_after_deploy_failure"
                        )
                    if deploy_cleanup_failed and conductor.results.get("run_status") != "incomplete":
                        conductor.record_incomplete_attempt("cleanup_failed")
                    snapshot = {
                        "problem_id": pid,
                        "attempt": attempt,
                        "deployment_profile": get_profile(),
                        "deploy_failed": True,
                        "deploy_attempts": deploy_attempts,
                    }
                    if hook_failed:
                        snapshot["hook_failed"] = hook_failed
                    for stage, outcome in conductor.results.items():
                        if isinstance(outcome, dict):
                            for key, value in outcome.items():
                                snapshot[f"{stage}.{key}"] = value
                        else:
                            snapshot[stage] = outcome
                    all_results_for_agent.append(snapshot)
                    fieldnames = sorted({key for row in all_results_for_agent for key in row})
                    with open(tmp_path, "w", newline="") as csvfile:
                        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                        writer.writeheader()
                        writer.writerows(all_results_for_agent)
                    if deploy_cleanup_failed:
                        os.replace(tmp_path, final_csv_path)
                        progress.advance(task_id, len(attempts_to_run) - attempt_position)
                        progress.stop()
                        if not use_external_harness:
                            conductor.stop_k8s_proxy()
                        if conductor.results.get("cleanup_timed_out"):
                            deploy_abort_reason = (
                                "Benchmark cleanup did not terminate during deployment; "
                                "later attempts were not started against uncertain state."
                            )
                        else:
                            deploy_abort_reason = (
                                "Benchmark cleanup failed during deployment; "
                                "later attempts were not started against uncertain state."
                            )
                        raise BenchmarkCampaignAborted(
                            deploy_abort_reason,
                            [{agent_to_run: all_results_for_agent}],
                        )
                    console.log(f"⏭️  Skipping remaining attempts for '{pid}' and moving to next problem")
                    # Account for this attempt + remaining skipped attempts on the bar.
                    progress.advance(task_id, len(attempts_to_run) - attempt_position)
                    break

                # If using external harness, fault is injected - exit now
                if use_external_harness:
                    console.log(f"✅ Fault injected for problem '{pid}'. Exiting for external harness.")
                    progress.stop()
                    return []

                assert agent_to_run is not None

                run = RunArtifacts.create(
                    # Opaque artifacts must share the final output filesystem
                    # too: finalization publishes them with an atomic rename.
                    staging_root=base_dir / STAGING_DIRNAME,
                    results_root=base_dir,
                    problem_id=pid,
                    agent=agent_to_run,
                    attempt=attempt,
                )
                agent_proc = None
                conductor.agent_timeout_seconds = agent_timeout

                if conductor.stage_sequence:
                    with _artifact_environment(run):
                        reg = get_agent(
                            agent_to_run,
                            path=registry_path(Path(os.path.dirname(os.path.abspath(__file__)))),
                        )
                        if reg:
                            check_interrupted()
                            agent_proc = await LAUNCHER.ensure_started(reg)
                            check_interrupted()
                else:
                    console.log("⏩ No agent stages are configured; waiting only for bounded cleanup")
                    if conductor.close_submissions():
                        try:
                            await conductor.wait_for_submission_work(timeout=problem_cleanup_timeout(conductor))
                        except TimeoutError:
                            abort_campaign_after_attempt = True
                            conductor.abandon_submission_work()
                            conductor.results["cleanup_timed_out"] = True
                            conductor.record_incomplete_attempt("cleanup_timeout_without_agent_stages")
                        except Exception as exc:
                            abort_campaign_after_attempt = True
                            conductor.results["cleanup_failed"] = True
                            conductor.results["cleanup_error"] = f"{type(exc).__name__}: {exc}"
                            conductor.record_incomplete_attempt("cleanup_failed")

                timed_out = False
                agent_start_time = time.monotonic()
                conductor.agent_deadline_monotonic = agent_start_time + agent_timeout
                while not abort_campaign_after_attempt and conductor.submission_stage != "done":
                    check_interrupted()
                    if time.monotonic() > conductor.agent_deadline_monotonic:
                        timed_out = True
                        console.log(f"⏰ Agent timeout ({agent_timeout}s) exceeded, killing agent")
                        submission_work = conductor.close_submissions()
                        # Same grace to flush output as a normal exit, then kill.
                        LAUNCHER.cleanup_agent(agent_to_run, timeout=AGENT_REAP_GRACE_SECONDS)
                        conductor.results["timed_out"] = True
                        conductor.results["agent_timeout_seconds"] = agent_timeout
                        evaluation_failed = False
                        if submission_work:
                            console.log("⏳ Waiting for the accepted submission evaluation to complete...")
                            try:
                                await conductor.wait_for_submission_evaluations(
                                    timeout=EVALUATION_DRAIN_TIMEOUT_SECONDS
                                )
                            except TimeoutError:
                                evaluation_failed = True
                                abort_campaign_after_attempt = True
                                conductor.abandon_submission_work()
                                console.log(
                                    "⛔ Submission evaluation did not finish before the evaluation deadline; "
                                    "aborting the campaign without concurrent cluster cleanup"
                                )
                            except Exception as e:
                                evaluation_failed = True
                                console.log(f"⚠️  Conductor evaluation raised: {e}")
                        if abort_campaign_after_attempt:
                            reason = "evaluation_timeout_after_agent_timeout"
                        else:
                            reason = "evaluation_failed_after_agent_timeout" if evaluation_failed else "agent_timeout"
                        if evaluation_failed or conductor.missing_submission_stages():
                            conductor.record_incomplete_attempt(reason)
                        if not abort_campaign_after_attempt:
                            console.log("🧹 Running conductor cleanup after agent timeout...")
                            cleanup_succeeded = await finish_problem_with_deadline(
                                "cleanup_timeout_after_agent_timeout"
                            )
                            abort_campaign_after_attempt = not cleanup_succeeded
                        break

                    tracked_proc = LAUNCHER._procs.get(agent_to_run) or agent_proc
                    if tracked_proc:
                        tracked_proc.proc.poll()
                        if tracked_proc.proc.returncode is not None:
                            agent_proc = tracked_proc
                            console.log(f"⚠️  Agent process exited with return code {tracked_proc.proc.returncode}")
                            submission_work = conductor.close_submissions()
                            evaluation_failed = False
                            if submission_work:
                                console.log("⏳ Waiting for conductor evaluation to complete...")
                                try:
                                    await conductor.wait_for_submission_evaluations(
                                        timeout=EVALUATION_DRAIN_TIMEOUT_SECONDS
                                    )
                                except TimeoutError:
                                    evaluation_failed = True
                                    abort_campaign_after_attempt = True
                                    conductor.abandon_submission_work()
                                    console.log(
                                        "⛔ Submission evaluation did not finish before the evaluation deadline; "
                                        "aborting the campaign without concurrent cluster cleanup"
                                    )
                                except Exception as e:
                                    evaluation_failed = True
                                    console.log(f"⚠️  Conductor evaluation raised: {e}")
                            missing_stages = conductor.missing_submission_stages()
                            if abort_campaign_after_attempt or evaluation_failed or missing_stages:
                                if abort_campaign_after_attempt:
                                    reason = "evaluation_timeout_after_agent_exit"
                                elif evaluation_failed:
                                    reason = "evaluation_failed_after_agent_exit"
                                else:
                                    reason = "agent_exited_before_all_stages_completed"
                                conductor.record_incomplete_attempt(
                                    reason,
                                    agent_return_code=tracked_proc.proc.returncode,
                                )
                            if not abort_campaign_after_attempt:
                                console.log("🧹 Running conductor cleanup after agent exit...")
                                cleanup_succeeded = await finish_problem_with_deadline(
                                    "cleanup_timeout_after_agent_exit"
                                )
                                abort_campaign_after_attempt = not cleanup_succeeded
                            break
                    await asyncio.sleep(1)

                # The final evaluator sets stage=done during cleanup just
                # before its worker future returns. Consume that future before
                # freezing the attempt snapshot or starting another attempt.
                if not abort_campaign_after_attempt and conductor.close_submissions():
                    try:
                        await conductor.wait_for_submission_work(timeout=problem_cleanup_timeout(conductor))
                    except TimeoutError:
                        abort_campaign_after_attempt = True
                        conductor.abandon_submission_work()
                        conductor.results["cleanup_timed_out"] = True
                        conductor.record_incomplete_attempt("cleanup_timeout_after_stage_completion")
                        console.log(
                            "⛔ Conductor cleanup did not finish before the cleanup deadline; "
                            "aborting without starting another attempt"
                        )
                    except Exception as e:
                        console.log(f"⚠️  Conductor cleanup raised after stage completion: {e}")
                        conductor.results["cleanup_failed"] = True
                        conductor.results["cleanup_error"] = f"{type(e).__name__}: {e}"
                        conductor.record_incomplete_attempt("cleanup_failed")

                # Fold the phase ledger into the results so infra-vs-agent time
                # is a column rather than something to reconstruct from logs.
                # Read from the file, not from memory, so a phase that ended in
                # a process that later died is still counted.
                if conductor.phases is not None:
                    conductor.results.update(phase_results_columns(read_phase_ledger(conductor.phases.path)))

                run_status = conductor.finalize_attempt_status()
                if conductor.results.get("cleanup_failed"):
                    abort_campaign_after_attempt = True
                status_icon = "✅" if run_status == "complete" else "⚠️"
                console.log(f"{status_icon} {run_status.capitalize()} {pid}: results={conductor.results}", markup=False)
                # Wait for agent process to complete naturally before cleanup
                # This allows the agent to finish saving trajectories and other cleanup tasks
                if not use_external_harness:
                    agent_proc = LAUNCHER._procs.get(agent_to_run) or agent_proc
                    if agent_proc and not timed_out and not abort_campaign_after_attempt:
                        console.log("⏳ Waiting for agent process to complete...")
                        timeout = AGENT_REAP_GRACE_SECONDS
                        elapsed = 0
                        while elapsed < timeout:
                            check_interrupted()
                            agent_proc.proc.poll()
                            if agent_proc.proc.returncode is not None:
                                console.log(f"✅ Agent process completed with return code {agent_proc.proc.returncode}")
                                break
                            await asyncio.sleep(1)
                            elapsed += 1
                        else:
                            console.log(f"⚠️  Agent process did not complete within {timeout}s, will force cleanup")

                    # Publication must happen only after cleanup_agent has reaped
                    # the tracked docker client or shell process tree.
                    LAUNCHER.cleanup_agent(agent_to_run)
                    console.log(f"🧹 Cleaned up agent process for {agent_to_run}")

                snapshot = {
                    "problem_id": pid,
                    "attempt": attempt,
                    "deployment_profile": get_profile(),
                    "judge_backend": judge_backend,
                    "deploy_attempts": deploy_attempts,
                }
                if os.environ.get("AGENT_JEV_MODEL"):
                    snapshot["jev_model"] = os.environ["AGENT_JEV_MODEL"]
                internet_audit = LAUNCHER.internet_policy_result(agent_proc)
                snapshot.update(
                    {key: value for key, value in internet_audit.items() if key != "blocked_request_details"}
                )
                try:
                    run.save_network_audit(internet_audit)
                except OSError:
                    logger.exception("Could not save the network audit for %s attempt %s", pid, attempt)
                    snapshot["internet_audit_error"] = "could not save blocked-request records"
                for stage, outcome in conductor.results.items():
                    if isinstance(outcome, dict):
                        for k, v in outcome.items():
                            snapshot[f"{stage}.{k}"] = v
                    else:
                        snapshot[stage] = outcome

                snapshot = run.save_judge_responses(snapshot)
                fieldnames = sorted({key for row in [*all_results_for_agent, snapshot] for key in row})
                ownership_image = LAUNCHER.container_image
                try:
                    published_run_dir = run.finalize_and_publish(
                        snapshot=snapshot,
                        fieldnames=fieldnames,
                        ownership_image=ownership_image,
                    )
                except ArtifactFinalizationError as exc:
                    snapshot["artifact_finalization_failed"] = True
                    snapshot["artifact_staging_path"] = str(run.active_dir)
                    if run.network_audit_path.exists():
                        snapshot["internet_audit_staging_path"] = str(run.network_audit_path)
                    if run.judge_responses_path.exists():
                        snapshot["judge_responses_staging_path"] = str(run.judge_responses_path)
                    logger.error(
                        "Artifact finalization failed for %s attempt %s; staging retained at %s: %s",
                        pid,
                        attempt,
                        run.active_dir,
                        exc,
                    )
                    published_run_dir = None

                all_results_for_agent.append(snapshot)
                fieldnames = sorted({key for row in all_results_for_agent for key in row})
                with open(tmp_path, "w", newline="") as csvfile:
                    writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                    writer.writeheader()
                    writer.writerows(all_results_for_agent)

                if published_run_dir is not None:
                    _write_fault_spec(published_run_dir, conductor, pid)
                    logger.info(
                        f"⏳ Attempt {attempt} of {n_attempts} for problem {pid} complete - "
                        f"Intermediate results written to {tmp_path}; artifacts published to {published_run_dir}"
                    )
                    # Normalize the agent's raw logs into an ATIF trajectory.atif.jsonl
                    # right after publication. Non-fatal: a conversion failure or
                    # an unsupported tool must never break the run.
                    trajectory_path = trace_postprocess.write_trajectory(published_run_dir)
                    if trajectory_path is not None:
                        logger.info(f"📝 ATIF trajectory written to {trajectory_path}")
                        try:
                            trace_store.ingest_trajectory_file(
                                trajectory_path,
                                base_dir.parent / trace_store.DEFAULT_DB_PATH,  # results/traces.db
                            )
                        except Exception as exc:  # defensive: never abort a run
                            logger.warning(f"⚠️ ATIF trajectory DB ingest failed: {exc}")
                    else:
                        logger.warning(f"⚠️ ATIF trajectory conversion skipped for {published_run_dir}")

                if attempt == attempts_to_run[-1] or abort_campaign_after_attempt:
                    os.replace(tmp_path, final_csv_path)
                    if abort_campaign_after_attempt:
                        logger.error(
                            f"⛔ Problem {pid} for agent {agent_to_run} stopped incomplete. "
                            f"Partial results written to {final_csv_path}"
                        )
                    else:
                        logger.info(
                            f"✅ Problem {pid} for agent {agent_to_run} complete! Results written to {final_csv_path}"
                        )

                progress.advance(task_id)

                if abort_campaign_after_attempt:
                    if conductor.results.get("cleanup_failed"):
                        abort_reason = (
                            "Benchmark cleanup failed; later attempts were not started against uncertain state."
                        )
                    elif conductor.results.get("cleanup_timed_out"):
                        abort_reason = "Benchmark cleanup did not terminate; later attempts were not started against uncertain state."
                    else:
                        abort_reason = (
                            "A submission evaluator did not terminate safely. "
                            "The next benchmark startup will clean the remaining fault state."
                        )
                    console.log(f"⛔ Benchmark stopped: {abort_reason}")
                    progress.stop()
                    conductor.stop_k8s_proxy()
                    raise BenchmarkCampaignAborted(
                        abort_reason,
                        [{agent_to_run: all_results_for_agent}],
                    )

        progress.stop()

        # Stop K8s API proxy when all problems are done
        if not use_external_harness:
            console.log("🔓 Stopping Kubernetes API proxy...")
            conductor.stop_k8s_proxy()

        return [{agent_to_run: all_results_for_agent}]

    try:
        return asyncio.run(driver())
    finally:
        if progress is not None:
            progress.stop()


def _run_driver_and_shutdown(
    conductor: Conductor,
    problem_selection: Sequence[str] | None = None,
    agent_to_run: str | None = None,
    use_external_harness: bool = False,
    n_attempts: int = 1,
    agent_timeout: int = 1800,
    resume_csv: str | None = None,
    judge_backend: str = "api",
    stop_event: threading.Event | None = None,
):
    """Run the benchmark driver, stash results, then tell the API to exit."""
    global _driver_error, _driver_results
    try:
        results = driver_loop(
            conductor,
            problem_selection=problem_selection,
            agent_to_run=agent_to_run,
            use_external_harness=use_external_harness,
            n_attempts=n_attempts,
            agent_timeout=agent_timeout,
            resume_csv=resume_csv,
            judge_backend=judge_backend,
            stop_event=stop_event,
        )
        _driver_results = results
    except BenchmarkCampaignAborted as exc:
        _driver_results = exc.partial_results
        _driver_error = exc
        logger.error("Benchmark campaign aborted: %s", exc)
    except BaseException as exc:
        _driver_error = exc
        logger.exception("Driver thread crashed")
    finally:
        try:
            with _launcher_cleanup_lock:
                LAUNCHER.cleanup_all()
            if stop_event is not None and stop_event.is_set():
                # This thread owns deployment, so its setup work has stopped before
                # recovery starts. The main thread must not tear down concurrently.
                cleanup_interrupted_problem(conductor)
        finally:
            try:
                if not use_external_harness:
                    # Keep MCP available through problem teardown, then reap only
                    # this campaign's forward (borrowed forwards have no handle).
                    conductor.mcp_server.stop_port_forward()
            except Exception:
                logger.exception("Could not stop the MCP port-forward")
            finally:
                request_shutdown()


def main(args):
    configure_jev(args)
    init_logger()
    backend = "api" if args.use_external_harness else getattr(args, "judge_backend", "api")
    with managed_judge_backend(backend, force_build=args.force_build) as agent_image:
        return _run_benchmark(args, judge_backend=backend, agent_image=agent_image)


def _run_benchmark(args, *, judge_backend: str = "api", agent_image: str | None = None):
    global _driver_error, _driver_results
    _driver_error = None
    _driver_results = []

    agent_model, judge_model = _configure_model_environment(args)
    internet_policy = InternetPolicy.from_mode(
        args.internet_access,
        agent_name=args.agent,
        model_id=agent_model,
        additional_allowed_endpoints=getattr(args, "allow_agent_endpoint", ()),
    )
    harden_container = args.container_hardening == "on"

    set_profile(args.profile)

    if args.noise:
        logger.info("Noise injection enabled.")
    os.environ["API_HOSTNAME"] = "0.0.0.0"
    # Host-facing ports are defaults, not constants: a run has to be able to
    # step around whatever else is already listening on the workstation.
    # Assigning unconditionally here would clobber the caller's value, which
    # then surfaces far away as a connection to the wrong service.
    os.environ.setdefault("API_PORT", "8000")
    check_api_port_available()
    os.environ.setdefault("MCP_SERVER_PORT", "9954")
    # Derived, never duplicated: a literal here silently disagrees with
    # MCP_SERVER_PORT, and consumers prefer the URL over the parts.
    os.environ["MCP_SERVER_URL"] = f"http://127.0.0.1:{os.environ['MCP_SERVER_PORT']}"

    logger.info(
        f"🔧 Config — agent: {args.agent}, agent_model: {agent_model}, "
        f"judge_backend: {judge_backend}, judge_model: {judge_model}, "
        f"reasoning_effort: {getattr(args, 'reasoning_effort', None) or 'agent default'}, "
        f"jev_model: {getattr(args, 'jev_model', None) or 'disabled'}, "
        f"deployment_profile: {get_profile()}, "
        f"internet_access: {internet_policy.mode.value}, "
        f"container_hardening: {args.container_hardening}, "
        f"agent_api_base: {_env_status('AGENT_API_BASE')}, judge_api_base: {_env_status('JUDGE_API_BASE')}"
    )

    # Only build/check agent container image if the agent requires it
    agent_reg = (
        get_agent(args.agent, path=registry_path(Path(os.path.dirname(os.path.abspath(__file__)))))
        if args.agent
        else None
    )
    if (
        internet_policy.is_filtered
        and not args.use_external_harness
        and agent_reg
        and not agent_reg.container_isolation
    ):
        raise RuntimeError(
            f"Agent '{agent_reg.name}' does not use container isolation. "
            "Run it with --internet-access open or enable container isolation."
        )

    # An invalid hook registration must fail before agent resources are prepared.
    agent_hooks = load_hooks(agent_reg.hooks) if agent_reg else None

    k8s_proxy_listen_host = (
        get_container_host_bind_address()
        if internet_policy.is_filtered and not args.use_external_harness
        else "127.0.0.1"
    )
    conductor_config = ConductorConfig(
        deploy_loki=not args.use_external_harness,
        enable_noise=args.noise,
        internet_policy=internet_policy,
        k8s_proxy_listen_host=k8s_proxy_listen_host,
        k8s_proxy_listen_port=int(os.environ.get("K8S_PROXY_PORT", "16443")),
        block_workload_creation=internet_policy.is_filtered,
        stages=tuple(args.stages) if args.stages else None,
        baseline_override_s=getattr(args, "baseline", None),
        propagation_override_s=getattr(args, "propagation", None),
    )
    LAUNCHER.set_internet_policy(conductor_config.internet_policy)
    LAUNCHER.set_container_hardening(harden_container)

    try:
        if not args.use_external_harness:
            if not agent_reg or agent_reg.container_isolation:
                LAUNCHER.enable_container_isolation(
                    force_build=args.force_build and agent_image is None,
                    k8s_proxy_port=conductor_config.k8s_proxy_listen_port,
                    image=agent_image,
                )
            if agent_reg and LAUNCHER._container_runner is not None:
                # Before the first container (tools install, preflight) starts the egress proxy,
                # whose endpoint rules then hold for the whole run.
                LAUNCHER._container_runner.config.cluster_access = agent_reg.cluster_access
                LAUNCHER._container_runner.prepare_agent_tools(agent_reg.install_script, agent_reg.agent_version)
            run_preflight_check(
                args.agent,
                container_runner=LAUNCHER._container_runner,
                install_script=agent_reg.install_script if agent_reg else None,
                kickoff_env=agent_reg.kickoff_env if agent_reg else None,
            )
    except BaseException:
        LAUNCHER.cleanup_all()
        raise

    conductor = Conductor(
        config=conductor_config,
        judge_preflight=None if args.use_external_harness else run_judge_preflight_check,
        hooks=agent_hooks,
    )

    suite = getattr(args, "suite", None)
    problem_selection = (args.problem,) if args.problem else PROBLEM_SETS.get(suite)
    if suite:
        logger.info(f"Running {suite}: {len(problem_selection)} problems")

    # Start the driver in the background; it will call request_shutdown() when finished
    stop_event = threading.Event()
    driver_thread = threading.Thread(
        target=_run_driver_and_shutdown,
        args=(
            conductor,
            problem_selection,
            args.agent,
            args.use_external_harness,
            args.n_attempts,
            args.agent_timeout,
            args.resume,
        ),
        name="driver",
        kwargs={"judge_backend": judge_backend, "stop_event": stop_event},
        daemon=True,
    )
    driver_thread.start()

    # Start the Conductor HTTP API in the MAIN thread (blocking)
    try:
        run_api(conductor)
    except KeyboardInterrupt:
        stop_event.set()
        with _launcher_cleanup_lock:
            LAUNCHER.cleanup_all()
        request_shutdown()
        driver_thread.join(timeout=EVALUATION_DRAIN_TIMEOUT_SECONDS + problem_cleanup_timeout(conductor))
        if driver_thread.is_alive():
            conductor.abandon_submission_work()
            _driver_error = RuntimeError("Interrupted benchmark driver did not stop before its deadline")
            logger.warning("Driver did not stop before the interrupt deadline; refusing concurrent teardown")
    finally:
        # Stop any remaining agent containers/processes
        with _launcher_cleanup_lock:
            LAUNCHER.cleanup_all()
        if not args.use_external_harness:
            conductor.stop_k8s_proxy()

        # Stop noise manager if it was enabled
        if args.noise:
            try:
                from sregym.generators.noise.manager import get_noise_manager

                logger.info("Stopping noise manager...")
                get_noise_manager().stop()
            except Exception as e:
                logger.error(f"⚠️ Error stopping noise manager: {e}")

        # Give driver a moment to finish setting results
        driver_thread.join(timeout=5)

    # When API shuts down, collect results from driver
    results = _driver_results

    if results:
        aggregated = {}
        for entry in results:
            for agent_name, agent_rows in entry.items():
                aggregated.setdefault(agent_name, []).extend(agent_rows)

        for agent_name, agent_results in aggregated.items():
            fieldnames = sorted({key for row in agent_results for key in row})
            out_dir = _driver_base_dir if _driver_base_dir else Path("results")
            csv_path = out_dir / f"{agent_name}_ALL_results.csv"
            with open(csv_path, "w", newline="") as csvfile:
                writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(agent_results)
            if _driver_error is None:
                logger.info(f"✅ Benchmark complete! Results for {agent_name} written to {csv_path}")
            else:
                logger.error(f"⛔ Partial benchmark results for {agent_name} written to {csv_path}")
    else:
        logger.warning("⚠️ No results to write.")

    # Each per-attempt CSV was published against whatever fieldnames the
    # driver had accumulated so far, so a file from early in this run can be
    # missing a column a later attempt's oracle introduced. Now that no more
    # attempts will be published, whether the run completed or aborted,
    # reconcile them all to one header.
    if _driver_base_dir is not None:
        try:
            header_stabilization = stabilize_run_csv_headers(_driver_base_dir)
            if header_stabilization.rewritten:
                logger.info(
                    f"🧹 Normalized headers on {len(header_stabilization.rewritten)} per-attempt result file(s)"
                )
            if header_stabilization.overflow_dropped:
                logger.warning(
                    f"⚠️ {len(header_stabilization.overflow_dropped)} result file(s) had a row with more "
                    "values than its own header, so something wrote a malformed line. The "
                    f"unlabeled overflow was dropped, not attributed to any column: "
                    f"{header_stabilization.overflow_dropped}"
                )
        except (OSError, csv.Error) as exc:
            logger.warning(f"⚠️ Result CSV header normalization failed (non-fatal): {exc}")

    if _driver_error is not None:
        if __name__ == "__main__":
            raise SystemExit(1) from _driver_error
        raise RuntimeError("Benchmark campaign did not complete") from _driver_error

    deploy_exhausted = _deploy_exhausted_problems(results or [])
    if deploy_exhausted:
        logger.error(
            f"❌ Deploy retries exhausted for {len(deploy_exhausted)} problem(s), "
            f"at least one attempt was not run: {sorted(deploy_exhausted)}"
        )

    if __name__ == "__main__":
        # separate run, use exit. Non-zero when a problem exhausted its deploy
        # retries: an attempt was never run, which is not a clean run, and
        # nothing else reports it to the caller.
        sys.exit(EXIT_DEPLOY_EXHAUSTED if deploy_exhausted else 0)
    else:
        # function call run, return results
        return results


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run SREGym benchmark suite")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--problem",
        type=str,
        default=None,
        help="Run one problem by its ID (e.g., 'network_policy_block')",
    )
    selection.add_argument(
        "--suite",
        choices=tuple(PROBLEM_SETS),
        help=f"Run a named benchmark suite (default {DEFAULT_SUITE} when no --problem is given)",
    )
    # Deliberately outside the selection group: which stages run is independent
    # of which problems run, so --stages composes with both --problem and
    # --suite.
    parser.add_argument(
        "--stages",
        nargs="+",
        choices=ALL_STAGES,
        default=None,
        help=(
            "Stages to attempt, in order (default: every stage the problem supports). "
            "Use '--stages diagnosis' to skip mitigation entirely. Naming a stage the "
            "problem has no oracle for is an error rather than a silent skip."
        ),
    )
    parser.add_argument(
        "--agent",
        type=str,
        default="stratus",
        help="Agent to run (default: stratus)",
    )
    parser.add_argument(
        "--model",
        type=str,
        default="gpt-5",
        help="LiteLLM model string (e.g. anthropic/claude-sonnet-4-6-20250627, gpt-5, gemini/gemini-2.5-pro)",
    )
    parser.add_argument(
        "--judge-model",
        type=str,
        default=None,
        help="Model for the LLM-as-a-judge evaluator (defaults to --model if not set)",
    )
    parser.add_argument(
        "--judge-backend",
        choices=JUDGE_BACKENDS,
        default="api",
        help="Judge access: existing API endpoint (default), or a CLI using the existing agent subscription setup",
    )
    parser.add_argument(
        "--reasoning-effort",
        choices=("none", "minimal", "low", "medium", "high", "xhigh", "max"),
        default=None,
        help="Reasoning effort for Codex, Copilot, OpenCode, and Claude Code (uses the agent default when omitted)",
    )
    parser.add_argument(
        "--jev-model",
        default=None,
        help="Enable experimental Jev decision support for Codex (e.g. jev-latest). Requires TYPESAFE_API_KEY and --force-build.",
    )
    parser.add_argument(
        "--check-setup",
        action="store_true",
        help=(
            "Check that this machine is ready for a run with the other flags given (tools, Docker, cluster, "
            "network policy, agent and judge credentials), print how to fix each problem, and exit"
        ),
    )
    parser.add_argument(
        "--check-setup-offline",
        action="store_true",
        help="With --check-setup, check judge credentials without sending the judge a test request",
    )
    parser.add_argument(
        "--use-external-harness", action="store_true", help="For use in external harnesses, deploy the fault and exit."
    )
    parser.add_argument(
        "--profile",
        choices=PROFILES,
        default=os.environ.get("SREGYM_PROFILE", "full"),
        help=(
            "Deployment profile (independent of --suite). 'full' (default) deploys the standard "
            "stack. 'svelte' additionally drops components no part of SREGym reads — astronomy-shop's "
            "bundled OpenSearch/Grafana/Jaeger, Prometheus Alertmanager/Pushgateway, the OpenEBS NDM "
            "stack — and shortens metric retention. 'svelte' changes what an agent can observe, so "
            "its results are not comparable with 'full'."
        ),
    )
    parser.add_argument(
        "--noise",
        action="store_true",
        help="Enable transient noise injection via Chaos Mesh during problem runs",
    )
    parser.add_argument(
        "--internet-access",
        choices=("filtered", "open"),
        default="filtered",
        help=(
            "Agent internet policy. Filtered mode allows only the selected model provider and local SREGym services."
        ),
    )
    parser.add_argument(
        "--allow-agent-endpoint",
        action="append",
        default=[],
        metavar="URL",
        type=_http_endpoint,
        help=("Allow one additional HTTP(S) endpoint in filtered mode. Repeat this option for multiple endpoints."),
    )
    parser.add_argument(
        "--container-hardening",
        choices=("on", "off"),
        default="on",
        help=(
            "Agent container hardening. 'on' (default) drops every Linux capability except "
            "DAC_OVERRIDE and sets no-new-privileges. Use 'off' for agents that need to install "
            "tooling mid-run: apt-get cannot drop to the _apt user without setuid/setgid."
        ),
    )
    parser.add_argument(
        "--n-attempts",
        type=int,
        default=1,
        help="Number of attempts to run each problem (default: 1)",
    )
    parser.add_argument(
        "--force-build",
        action="store_true",
        help="Force rebuild the agent Docker image even if it already exists (use after updating dependencies or build scripts)",
    )
    parser.add_argument(
        "--agent-timeout",
        type=int,
        default=1800,
        help="Agent timeout in seconds after deployment (default: 1800)",
    )
    parser.add_argument(
        "--resume",
        type=str,
        default=None,
        help="Resume from a previous results CSV file. Problems already in the CSV will be skipped.",
    )
    parser.add_argument(
        "--baseline",
        type=int,
        default=None,
        metavar="SECONDS",
        help="Override per-problem baseline duration (seconds of steady-state traffic before fault injection)",
    )
    parser.add_argument(
        "--propagation",
        type=int,
        default=None,
        metavar="SECONDS",
        help="Override per-problem propagation duration (seconds to wait after fault injection, before the agent starts)",
    )
    args = parser.parse_args(argv)

    if args.n_attempts is not None and args.n_attempts < 1:
        parser.error("--n-attempts must be a positive integer")
    if args.baseline is not None and args.baseline < 0:
        parser.error("--baseline must be a non-negative integer")
    if args.propagation is not None and args.propagation < 0:
        parser.error("--propagation must be a non-negative integer")
    if args.use_external_harness and args.suite:
        parser.error("--use-external-harness cannot be used with --suite; use --problem instead")

    # An argparse default would also select a suite for single-problem and external runs.
    if args.suite is None and args.problem is None and not args.use_external_harness:
        args.suite = DEFAULT_SUITE
    return args


if __name__ == "__main__":
    args = parse_args()
    if args.check_setup:
        from sregym.setup_check import SetupCheckOptions, run_setup_check

        sys.exit(
            run_setup_check(
                SetupCheckOptions(
                    agent=args.agent,
                    model=args.model,
                    judge_model=args.judge_model,
                    judge_backend=args.judge_backend,
                    profile=args.profile,
                    internet_access=args.internet_access,
                    use_external_harness=args.use_external_harness,
                    noise=args.noise,
                    problem=args.problem,
                    live_judge=not args.check_setup_offline,
                ),
                console=console,
            )
        )

    main(args)
