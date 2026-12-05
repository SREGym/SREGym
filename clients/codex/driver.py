"""
Codex agent driver for SREGym.
Entry point for running Codex agent on SREGym tasks.
"""

import argparse
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

import requests

# Add SREGym root to path
sregym_root = Path(__file__).resolve().parents[2]
if str(sregym_root) not in sys.path:
    sys.path.insert(0, str(sregym_root))

from logger import init_logger  # noqa: E402

init_logger()

from clients.codex.codex_agent import (  # noqa: E402
    CodexAgent,
    bedrock_runtime_args,
    custom_provider_args,
    filtered_runtime_args,
    use_bedrock_provider,
)
from clients.harness.followup import follow_up_loop  # noqa: E402
from clients.harness.problem_id import resolve_problem_id  # noqa: E402
from clients.harness.stages import GRADING_CONTRACT, ROOT_CAUSE_RULE, mitigation_workflow  # noqa: E402
from clients.jev.config import MODEL_ENV as JEV_MODEL_ENV
from clients.jev.config import get_instructions as jev_instructions  # noqa: E402

logger = logging.getLogger("all.codex.driver")


def run_preflight() -> None:
    """Validate model + credentials by making a minimal Codex CLI call."""
    import subprocess

    home = Path(os.environ.get("CODEX_HOME", "/root/.codex"))
    auth = home / "auth.json"
    key = os.environ.get("OPENAI_API_KEY", "")
    use_bedrock_provider(os.environ["AGENT_MODEL_ID"])
    provider_args = custom_provider_args()

    if not provider_args and not auth.exists() and not key:
        print(f"missing {auth} and OPENAI_API_KEY")
        sys.exit(1)

    home.mkdir(parents=True, exist_ok=True)
    if not provider_args and not auth.exists():
        auth.write_text(json.dumps({"OPENAI_API_KEY": key}))

    m = os.environ["AGENT_MODEL_ID"].split("/")[-1]
    env = dict(os.environ)
    env["CODEX_HOME"] = str(home)

    command = [
        "codex",
        "exec",
        "--model",
        m,
        "--dangerously-bypass-approvals-and-sandbox",
        "--skip-git-repo-check",
    ]
    command.extend(provider_args)
    command.extend(bedrock_runtime_args(os.environ["AGENT_MODEL_ID"]))
    command.extend(filtered_runtime_args(env))
    if os.environ.get(JEV_MODEL_ENV):
        from clients.jev.config import codex_args
        from clients.jev.server import run_preflight as jev_preflight

        logs = Path(os.environ.get("AGENT_LOGS_DIR", "/logs"))
        jev_preflight(logs / "jev_preflight.jsonl")
        command.extend(codex_args(logs))
    reasoning_effort = os.environ.get("AGENT_REASONING_EFFORT")
    if reasoning_effort:
        command.extend(["-c", f"model_reasoning_effort={reasoning_effort}"])
    command.extend(["--", "say ok"])

    r = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    if r.returncode:
        print(r.stdout or r.stderr)
    sys.exit(r.returncode)


def get_api_base_url() -> str:
    """Get the conductor API base URL."""
    host = os.getenv("API_HOSTNAME", "localhost")
    port = os.getenv("API_PORT", "8000")
    return f"http://{host}:{port}"


def get_app_info() -> dict:
    """Get application info from conductor API."""
    api_url = f"{get_api_base_url()}/get_app"
    logger.info(f"Fetching app info from {api_url}")

    try:
        response = requests.get(api_url)
        response.raise_for_status()
        app_info = response.json()
        logger.info(f"App info: {app_info}")
        return app_info
    except Exception as e:
        logger.error(f"Failed to get app info: {e}")
        raise


def wait_for_ready_stage(timeout: int = 300) -> str:
    """
    Wait for conductor to reach a submission-ready stage (diagnosis or mitigation).

    Args:
        timeout: Maximum seconds to wait

    Returns:
        Current stage name

    Raises:
        TimeoutError: If timeout is reached before ready
    """
    import time

    api_url = f"{get_api_base_url()}/status"
    allowed_stages = {"diagnosis", "mitigation"}
    start_time = time.time()

    logger.info("Waiting for conductor to reach submission-ready stage...")

    while time.time() - start_time < timeout:
        try:
            response = requests.get(api_url)
            response.raise_for_status()
            status_data = response.json()
            stage = status_data.get("stage")

            if stage in allowed_stages:
                logger.info(f"Conductor ready at stage: {stage}")
                return stage
            else:
                logger.debug(f"Current stage: {stage}, waiting for {allowed_stages}...")
                time.sleep(1)

        except Exception as e:
            logger.debug(f"Error checking status: {e}, retrying...")
            time.sleep(1)

    raise TimeoutError(f"Conductor did not reach ready stage within {timeout} seconds")


def build_instruction(app_info: dict) -> str:
    """
    Build the instruction string for Codex.

    Args:
        app_info: Application information from conductor

    Returns:
        Instruction string to pass to Codex
    """
    app_name = app_info.get("app_name", "unknown")
    namespace = app_info.get("namespace", "default")
    descriptions = app_info.get("descriptions", "")
    jev_instruction, jev_submission = jev_instructions(app_info.get("stages"))
    submission_instruction = (
        jev_submission
        if os.environ.get(JEV_MODEL_ENV)
        else f"""HOW TO SUBMIT:

The submission endpoint is: {get_api_base_url()}/submit

For DIAGNOSIS stage:
- Submit with a natural language description of the issue
- Example: POST {get_api_base_url()}/submit with JSON: {{"solution": "The frontend service is crashing due to missing environment variable"}}

For MITIGATION stage:
- After applying your fix, YOU MUST submit with an EMPTY STRING
- POST {get_api_base_url()}/submit with JSON: {{"solution": ""}}
- This submission is MANDATORY - the conductor needs it to validate your fix
"""
    ).rstrip("\n")

    workflow = f"""WORKFLOW: You will perform TWO tasks in sequence:

TASK 1: DIAGNOSIS
- Investigate the application to detect any anomalies or issues
- Analyze metrics, logs, and traces
- When ready, submit a natural language description of the issue you found
- Your diagnosis is evaluated on whether you correctly identify the faulty components and root cause

TASK 2: MITIGATION
- Identify the root cause of the issue
- Implement a fix to resolve the problem autonomously (do not ask for confirmation)
- After applying the fix, YOU MUST submit with an empty string to trigger validation
- The submission is REQUIRED - do not exit without submitting
- {ROOT_CAUSE_RULE}
- After you submit, your mitigation is graded. {GRADING_CONTRACT}

{submission_instruction}
""".rstrip("\n")
    if app_info.get("stages") == ["mitigation"]:
        workflow = mitigation_workflow(
            get_api_base_url(),
            submission_instruction=jev_submission if os.environ.get(JEV_MODEL_ENV) else None,
        )

    instruction = f"""You are an SRE agent tasked with diagnosing and fixing issues in a Kubernetes application.

Application: {app_name}
Namespace: {namespace}

{descriptions}

CRITICAL: You are running in an AUTOMATED environment. Work autonomously and make all decisions yourself. DO NOT ask for user confirmation or approval. Proceed with the best solution based on your analysis.

{workflow}

Important:
- You have access to kubectl commands to inspect and modify resources in namespace '{namespace}'
- You can query metrics and traces through the available observability tools
- The conductor API is available at {get_api_base_url()}
"""

    if os.environ.get(JEV_MODEL_ENV):
        instruction += jev_instruction
    logger.info(f"Built instruction:\n{instruction}")
    return instruction


def save_results(
    logs_dir: Path,
    problem_id: str,
    return_code: int,
    usage_metrics: dict,
) -> None:
    """
    Save run results to JSON file.

    Args:
        logs_dir: Directory containing logs
        problem_id: Problem identifier
        return_code: Codex return code
        usage_metrics: Token usage metrics
    """
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    results_file = logs_dir / f"codex_results_{problem_id}_{timestamp}.json"

    results = {
        "problem_id": problem_id,
        "timestamp": timestamp,
        "return_code": return_code,
        "success": return_code == 0,
        "usage_metrics": usage_metrics,
    }

    with open(results_file, "w") as f:
        json.dump(results, f, indent=2)

    logger.info(f"Saved results to {results_file}")


def main():
    """Main entry point for Codex agent driver."""
    parser = argparse.ArgumentParser(description="Run Codex agent on SREGym tasks")
    parser.add_argument(
        "--model",
        type=str,
        default=os.getenv("AGENT_MODEL_ID", "gpt-5"),
        help="Model to use for Codex (default: from AGENT_MODEL_ID env var or gpt-5)",
    )
    parser.add_argument(
        "--logs-dir",
        type=str,
        default=os.environ.get("AGENT_LOGS_DIR", "./logs/codex"),
        help="Directory to store logs (default: ./logs/codex)",
    )
    parser.add_argument(
        "--problem-id",
        type=str,
        default=None,
        help="Problem ID for artifact naming (default: SREGYM_ARTIFACT_ID in benchmark runs)",
    )
    parser.add_argument(
        "--codex-home",
        type=str,
        default=None,
        help="Codex home directory (default: same as logs-dir)",
    )
    parser.add_argument(
        "--no-auto-install",
        action="store_true",
        help="Disable auto-installation of Codex CLI if not found",
    )

    args = parser.parse_args()

    logger.info("=" * 80)
    logger.info("Starting Codex agent for SREGym")
    logger.info(f"Model: {args.model}")
    logger.info(f"Logs directory: {args.logs_dir}")
    logger.info("=" * 80)

    # Check if Codex CLI is installed
    try:
        CodexAgent.ensure_installed(auto_install=not args.no_auto_install)
    except RuntimeError as e:
        logger.error(f"Codex CLI installation check failed: {e}")
        sys.exit(1)

    # Wait for conductor to be ready
    try:
        stage = wait_for_ready_stage(timeout=300)
        logger.info(f"Conductor is ready at stage: {stage}")
    except TimeoutError as e:
        logger.error(f"Timeout waiting for conductor: {e}")
        sys.exit(1)

    try:
        app_info = get_app_info()
    except Exception as e:
        logger.error(f"Failed to get app info: {e}")
        sys.exit(1)

    problem_id = resolve_problem_id(cli_problem_id=args.problem_id)
    logger.info(f"Problem ID (harness): {problem_id}")

    # Build instruction
    instruction = build_instruction(app_info)

    # Initialize Codex agent
    logs_dir = Path(args.logs_dir)
    codex_home = Path(args.codex_home) if args.codex_home else None

    agent = CodexAgent(
        logs_dir=logs_dir,
        model_name=args.model,
        codex_home=codex_home,
    )

    # Run Codex, and re-prompt it if it ends its turn while the conductor is
    # still waiting for a submission and the attempt still has budget.
    logger.info("Starting Codex execution...")
    return_code = agent.run(instruction)
    return_code = follow_up_loop(agent.resume, get_api_base_url(), return_code=return_code)

    # Get usage metrics
    usage_metrics = agent.get_usage_metrics()

    # Save results
    save_results(logs_dir, problem_id, return_code, usage_metrics)

    # Log summary
    logger.info("=" * 80)
    logger.info("Codex execution completed")
    logger.info(f"Return code: {return_code}")
    logger.info(f"Usage metrics: {usage_metrics}")
    logger.info("=" * 80)

    sys.exit(return_code)


if __name__ == "__main__":
    main()
