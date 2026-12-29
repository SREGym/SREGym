"""HolmesGPT agent driver.

HolmesGPT investigates and fixes; this driver talks to the conductor. HolmesGPT's final answer in
the diagnosis stage is submitted as the diagnosis. The mitigation stage continues the same
conversation, and an empty submission then asks SREGym to check the cluster. See README.md for the
differences from the stock agents.
"""

import contextlib
import json
import logging
import os
import resource
import signal
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import requests
import yaml

from logger import init_logger

init_logger()

from clients.harness.problem_id import resolve_problem_id  # noqa: E402
from clients.harness.token_usage import aggregate_usage, read_jsonl  # noqa: E402

logger = logging.getLogger("all.holmesgpt.driver")

TRANSCRIPT_NAME = "holmesgpt_transcript.jsonl"
DEFAULT_PYTHON = "/opt/agent-tools/holmes-venv/bin/python"
DEFAULT_MAX_STEPS = 60  # model calls per stage
DEFAULT_DIAGNOSIS_SHARE = 0.6
DEFAULT_TIME_S = 1800.0
SPARE_S = 30.0  # left to submit before SREGym stops the container

SYSTEM = (
    "You are running unattended. Never ask for confirmation or offer next steps to a human: decide "
    "and act yourself. You may run any kubectl command, including ones that change the cluster, "
    "through the bash tool."
)
APPLICATION = """Application: {app_name}
Namespace(s): {namespaces}

{descriptions}
"""
DIAGNOSE = """Diagnose the problem in this Kubernetes application.

{application}
Investigate resources, events, logs, metrics and traces. Do NOT change anything in the cluster yet.
You have about {minutes} minutes. End with a final answer that states the faulty component(s), the
root cause and the evidence. That answer is your diagnosis, so be specific and leave out
alternatives you have ruled out."""
MITIGATE = """{intro}Now fix the problem in the live cluster. Address the root cause, not only the symptoms.

Apply the fix yourself with kubectl through the bash tool, using non-interactive commands such as
kubectl patch, set, apply, scale, delete or rollout. Then verify that the application is healthy
again. You have about {minutes} minutes. When it is healthy, finish with a one-paragraph summary of
what you changed."""
MITIGATE_ONLY_INTRO = """This Kubernetes application has a problem.

{application}
Find the root cause first. """


def api_url() -> str:
    """Return the base URL of the conductor's API."""
    return f"http://{os.getenv('API_HOSTNAME', 'localhost')}:{os.getenv('API_PORT', '8000')}"


def get_status() -> dict:
    """Return the conductor's status, or an empty dict if it cannot be read."""
    try:
        response = requests.get(f"{api_url()}/status", timeout=10)
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as exc:
        logger.debug("Could not read the conductor status: %s", exc)
        return {}


def wait_for_stage(stages: set[str], timeout: float) -> str:
    """Wait until the conductor reaches one of the stages and return it. Raises TimeoutError."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        stage = get_status().get("stage")
        if stage in stages:
            return stage
        time.sleep(2)
    raise TimeoutError(f"The conductor did not reach {sorted(stages)}")


def get_app() -> dict:
    """Return the application's name, namespaces and description, and the stages of this run."""
    response = requests.get(f"{api_url()}/get_app", timeout=30)
    response.raise_for_status()
    return response.json()


def application_text(app: dict) -> str:
    """Describe the application for the prompt."""
    return APPLICATION.format(
        app_name=app.get("app_name", "unknown"),
        namespaces=", ".join(app.get("namespaces") or [app.get("namespace", "default")]),
        descriptions=app.get("descriptions", ""),
    )


def holmes_env() -> dict[str, str]:
    """HolmesGPT reads its model settings and provider keys from the environment."""
    env = os.environ.copy()
    if env.get("AGENT_INTERNET_ACCESS") == "filtered":
        # The provider allowlist excludes LiteLLM's GitHub pricing feed.
        env["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    if effort := os.environ.get("AGENT_REASONING_EFFORT"):
        env["REASONING_EFFORT"] = effort
    if os.environ.get("AGENT_API_BASE"):
        # HolmesGPT assumes small limits for models that LiteLLM does not know.
        env.setdefault("OVERRIDE_MAX_CONTENT_SIZE", os.environ.get("HOLMES_CONTEXT_WINDOW", "128000"))
    return env


def holmes_config() -> dict:
    """Build HolmesGPT's config: no internet toolset, plus SREGym's metrics, logs and traces servers."""
    config: dict = {"toolsets": {"internet": {"enabled": False}}}
    server = os.environ.get("MCP_SERVER_URL")
    if server and os.environ.get("HOLMES_USE_SREGYM_MCP", "1") != "0":
        config["mcp_servers"] = {
            f"app_{name}": {
                "description": what,
                "config": {"url": f"{server.rstrip('/')}/{name}/sse", "mode": "sse"},
                "llm_instructions": f"Use this for the application's {what}.",
            }
            for name, what in (("prometheus", "metrics (PromQL)"), ("loki", "logs"), ("jaeger", "traces"))
        }
    return config


def run_process(command: list[str], *, timeout: float) -> None:
    """Keep shell tools in the stage's process group so they cannot outlive its deadline."""
    with subprocess.Popen(command, env=holmes_env(), stdin=subprocess.DEVNULL, start_new_session=True) as process:
        try:
            return_code = process.wait(timeout=timeout)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        if return_code:
            raise subprocess.CalledProcessError(return_code, command)


class HolmesRun:
    """One problem: the two stages, their files and their clock."""

    def __init__(self, logs_dir: Path, model: str):
        """Read the run's settings from the environment and start its clock."""
        self.logs_dir = logs_dir
        self.model = model
        self.python = os.environ.get("HOLMES_PYTHON", DEFAULT_PYTHON)
        self.max_steps = int(os.environ.get("HOLMES_MAX_STEPS", DEFAULT_MAX_STEPS))
        self.diagnosis_share = float(os.environ.get("HOLMES_DIAGNOSIS_SHARE", DEFAULT_DIAGNOSIS_SHARE))
        if not 0 <= self.diagnosis_share <= 1:
            raise ValueError("HOLMES_DIAGNOSIS_SHARE must be between 0 and 1")
        self.transcript = logs_dir / TRANSCRIPT_NAME
        self.history: Path | None = None
        self.outcome: dict[str, str] = {}
        self.deadline = time.monotonic() + DEFAULT_TIME_S

    def version(self) -> str | None:
        """Return the installed HolmesGPT version, or None if it cannot be read."""
        code = "from importlib.metadata import version; print(version('holmesgpt'))"
        result = subprocess.run([self.python, "-c", code], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return result.stdout.strip() or None

    def log(self, kind: str, **fields) -> None:
        """Append one record to the transcript."""
        record = {"type": kind, "ts": datetime.now(UTC).isoformat(), **fields}
        with self.transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    def seconds_left(self) -> float:
        """Return the time left for the agent, less what the driver needs to submit."""
        left = get_status().get("agent_remaining_seconds")
        if isinstance(left, (int, float)):
            self.deadline = time.monotonic() + left
        else:
            left = self.deadline - time.monotonic()
        return max(float(left) - SPARE_S, 0.0)

    def submit(self, stage: str, solution: str) -> None:
        """Submit a stage's answer to the conductor and record it."""
        response = requests.post(f"{api_url()}/submit", json={"stage": stage, "solution": solution}, timeout=600)
        response.raise_for_status()
        self.log("submit", stage=stage, by="driver", outcome=self.outcome.get(stage))
        logger.info("Submitted the %s", stage)

    def run_stage(self, stage: str, prompt: str, timeout: float, workspace: Path) -> str | None:
        """Return HolmesGPT's answer, or None if it ran out of time. A HolmesGPT failure raises."""
        if timeout <= 0:
            self.outcome[stage] = "timeout"
            return None
        config = workspace / "holmes_config.yaml"
        config.write_text(yaml.safe_dump(holmes_config(), sort_keys=False))
        output = self.logs_dir / f"holmes_{stage}.json"
        request = workspace / f"holmes_{stage}_request.json"
        tool_results = workspace / stage
        tool_results.mkdir()
        request.write_text(
            json.dumps(
                {
                    "stage": stage,
                    "prompt": prompt,
                    "system": SYSTEM,
                    "config": str(config),
                    "tool_results_dir": str(tool_results),
                    "model": self.model,
                    "max_steps": self.max_steps,
                    "history": str(self.history) if self.history else None,
                    "transcript": str(self.transcript),
                    "output": str(output),
                },
                indent=2,
            )
        )
        logger.info("Starting HolmesGPT for the %s (limit %.0f s)", stage, timeout)
        try:
            run_process(
                [self.python, str(Path(__file__).with_name("runner.py")), str(request)],
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            logger.warning("HolmesGPT ran out of time in the %s", stage)
            self.outcome[stage] = "timeout"
            return None
        self.history = output
        result = json.loads(output.read_text())
        output.write_text(json.dumps(result["messages"]))
        answer = result.get("result") or ""
        self.outcome[stage] = "answered" if answer.strip() else "empty"
        return answer if answer.strip() else ""

    def run(self) -> None:
        """Run the stages that the conductor asks for, and submit each one."""
        # The resumed conversation may refer to files saved by diagnosis tools.
        with tempfile.TemporaryDirectory(prefix="holmes-") as workspace:
            self._run_stages(Path(workspace))

    def _run_stages(self, workspace: Path) -> None:
        stage = wait_for_stage({"diagnosis", "mitigation"}, 300)
        app = get_app()
        self.log(
            "meta",
            agent="holmesgpt",
            version=self.version(),
            model=self.model,
            reasoning_effort=os.environ.get("AGENT_REASONING_EFFORT") or None,
            max_steps=self.max_steps,
            diagnosis_share=self.diagnosis_share,
            artifact_id=resolve_problem_id(),
        )
        application = application_text(app)
        if stage == "diagnosis":
            diagnosis_only = app.get("stages") == ["diagnosis"]
            limit = self.seconds_left()
            if not diagnosis_only:
                limit *= self.diagnosis_share
            prompt = DIAGNOSE.format(application=application, minutes=int(limit // 60))
            answer = self.run_stage(stage, prompt, limit, workspace)
            # An explicit empty diagnosis scores zero without calling the judge.
            self.submit(stage, answer or "")
            if diagnosis_only:
                return  # The conductor drains accepted submissions after the driver exits.
            stage = wait_for_stage({"mitigation", "tearing_down", "done"}, 600)
        if stage == "mitigation":
            limit = self.seconds_left()
            intro = "" if self.history else MITIGATE_ONLY_INTRO.format(application=application)
            self.run_stage(stage, MITIGATE.format(intro=intro, minutes=int(limit // 60)), limit, workspace)
            self.submit(stage, "")  # the cluster is graded as HolmesGPT left it, also after a timeout

    def write_results(self, return_code: int) -> None:
        """Write the stage outcomes, token counts and estimated cost."""
        calls = [record for record in read_jsonl(self.transcript) if record.get("type") == "model_call"]
        costs = [call["cost_usd"] for call in calls if call.get("cost_usd")]
        artifact_id = resolve_problem_id()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        results = {
            "problem_id": artifact_id,
            "timestamp": stamp,
            "return_code": return_code,
            "success": return_code == 0,
            "stages": self.outcome,
            "model_calls": len(calls),
            "usage_metrics": aggregate_usage(call.get("usage") or {} for call in calls),
            "estimated_cost_usd": round(sum(costs), 4) if costs else None,
        }
        (self.logs_dir / f"holmesgpt_results_{artifact_id}_{stamp}.json").write_text(json.dumps(results, indent=2))
        logger.info("%d model calls, estimated cost: %s USD", len(calls), results["estimated_cost_usd"])


def run_preflight() -> None:
    """Make one small call through HolmesGPT's LiteLLM, so a bad key or model fails before deployment."""
    result = subprocess.run(
        [os.environ.get("HOLMES_PYTHON", DEFAULT_PYTHON), str(Path(__file__).with_name("runner.py")), "--preflight"],
        env=holmes_env(),
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode:
        print("HolmesGPT preflight failed. Check the model, endpoint and credentials.")
    sys.exit(result.returncode)


def disable_core_dumps() -> None:
    """A crashing child (kubectl, for example) would write its environment, with the API key, into the run's logs."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def main() -> None:
    """Run both stages for one problem, and write the results even if HolmesGPT fails."""
    disable_core_dumps()
    logs_dir = Path(os.environ.get("AGENT_LOGS_DIR", "./logs/holmesgpt"))
    logs_dir.mkdir(parents=True, exist_ok=True)
    run = HolmesRun(logs_dir, os.environ["AGENT_MODEL_ID"])
    return_code = 0
    try:
        run.run()
    except Exception:
        logger.exception("The HolmesGPT run failed")
        return_code = 1
    run.write_results(return_code)
    sys.exit(return_code)


if __name__ == "__main__":
    main()
