import os
import sys
from pathlib import Path

# for external call
sregym_core_path = Path(__file__).resolve().parents[4]
if str(sregym_core_path) not in sys.path:
    sys.path.insert(0, str(sregym_core_path))

import asyncio  # noqa: E402
import contextlib  # noqa: E402
import json  # noqa: E402
import time  # noqa: E402

# for parsing return values from benchmark app info as python dict
from ast import literal_eval  # noqa: E402
from datetime import datetime  # noqa: E402
from pathlib import Path  # noqa: E402

import pandas as pd  # noqa: E402
import requests  # noqa: E402
import yaml  # noqa: E402
from langchain_core.messages import HumanMessage, SystemMessage  # noqa: E402

from llm_backend.usage_log import USAGE_LOG_PATH_ENV, summarize_usage  # noqa: E402
from logger import init_logger  # noqa: E402

init_logger()

import logging  # noqa: E402

from clients.harness.problem_id import resolve_problem_id  # noqa: E402
from clients.harness.token_usage import TOKEN_METRICS_VERSION  # noqa: E402
from clients.stratus.configs.langgraph_tool_configs import LanggraphToolConfig  # noqa: E402
from clients.stratus.stratus_agent.diagnosis_agent import (  # noqa: E402
    single_run_with_predefined_prompts as diagnosis_single_run,
)
from clients.stratus.stratus_agent.mitigation_agent import (  # noqa: E402
    generate_run_summary,
)
from clients.stratus.stratus_agent.mitigation_agent import (  # noqa: E402
    retry_run_with_feedback as mitigation_agent_retry_run,
)
from clients.stratus.stratus_agent.mitigation_agent import (  # noqa: E402
    single_run_with_predefined_prompts as mitigation_agent_single_run,
)
from clients.stratus.stratus_agent.rollback_agent import perform_rollback  # noqa: E402
from clients.stratus.tools.submit_tool import manual_submit_tool  # noqa: E402
from clients.stratus.weak_oracles.alert_oracle import AlertOracle, get_validation_deadline  # noqa: E402
from clients.stratus.weak_oracles.base_oracle import BaseOracle, OracleResult  # noqa: E402
from clients.stratus.weak_oracles.cluster_state_oracle import ClusterStateOracle  # noqa: E402

logger = logging.getLogger("all.stratus.driver")
logger.propagate = True
logger.setLevel(logging.DEBUG)


def run_preflight() -> None:
    """Validate model, endpoint, credentials, and tool calling."""
    from clients.stratus.stratus_agent.driver.preflight import run_stratus_preflight

    try:
        run_stratus_preflight()
        print("ok")
    except Exception as e:
        print(f"preflight failed: {e}")
        sys.exit(1)


def get_current_datetime_formatted():
    now = datetime.now()
    formatted_datetime = now.strftime("%m%d_%H%M")
    return formatted_datetime


timestamp = get_current_datetime_formatted()


def save_combined_trajectory(all_trajectories, problem_id, output_dir=None):
    """
    Save combined trajectory from all agent stages to a single JSONL file.

    Args:
        all_trajectories: List of dicts with 'stage' and 'events' keys
        problem_id: Problem identifier for filename
        output_dir: Directory to save the file
    """
    from pathlib import Path

    if output_dir is None:
        agent_logs_dir = os.environ.get("AGENT_LOGS_DIR")
        output_dir = os.path.join(agent_logs_dir, "trajectory") if agent_logs_dir else "."
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    trajectory_file = output_dir / f"{timestamp}_{problem_id}_stratus_agent_trajectory.jsonl"

    def serialize_message(message):
        """Convert a LangChain message to a serializable dict"""
        msg_dict = {
            "type": message.__class__.__name__,
            "content": message.content,
        }
        # Preserve the tool-call id (and name) on ToolMessages so tool results can
        # be correlated back to the issuing tool call by id during ATIF conversion.
        # LangChain drops these from the default dict, and the call<->result link is
        # otherwise only positional (fragile for parallel calls).
        if message.__class__.__name__ == "ToolMessage":
            if getattr(message, "tool_call_id", None):
                msg_dict["tool_call_id"] = message.tool_call_id
            if getattr(message, "name", None):
                msg_dict["name"] = message.name
        # Properly serialize tool calls
        if hasattr(message, "tool_calls") and message.tool_calls:
            serialized_tool_calls = []
            for tc in message.tool_calls:
                if isinstance(tc, dict):
                    serialized_tool_calls.append(tc)
                else:
                    # Convert object to dict
                    serialized_tool_calls.append(
                        {
                            "name": getattr(tc, "name", None),
                            "args": getattr(tc, "args", None),
                            "id": getattr(tc, "id", None),
                        }
                    )
            msg_dict["tool_calls"] = serialized_tool_calls

        # Preserve per-message token usage + model/cost so ATIF conversion can
        # populate Metrics. AIMessages produced by ChatLiteLLM.invoke() carry
        # usage_metadata ({input_tokens, output_tokens, total_tokens, ...}) and
        # response_metadata ({model_name, ...}); both are JSON-serializable dicts.
        usage_metadata = getattr(message, "usage_metadata", None)
        if usage_metadata:
            with contextlib.suppress(Exception):
                msg_dict["usage_metadata"] = json.loads(json.dumps(usage_metadata, default=str))
        response_metadata = getattr(message, "response_metadata", None)
        if response_metadata:
            with contextlib.suppress(Exception):
                msg_dict["response_metadata"] = json.loads(json.dumps(response_metadata, default=str))

        # Properly serialize additional_kwargs
        if hasattr(message, "additional_kwargs") and message.additional_kwargs:
            # Convert to dict and handle non-serializable objects
            try:
                msg_dict["additional_kwargs"] = json.loads(json.dumps(message.additional_kwargs, default=str))
            except Exception:
                msg_dict["additional_kwargs"] = str(message.additional_kwargs)

        return msg_dict

    try:
        pending = trajectory_file.with_suffix(".jsonl.tmp")
        with pending.open("w", encoding="utf-8") as f:
            # Write metadata
            total_events = sum(len(traj.get("events", [])) for traj in all_trajectories)
            metadata = {
                "type": "metadata",
                "problem_id": problem_id,
                "timestamp": timestamp,
                "timestamp_readable": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "total_stages": len(all_trajectories),
                "total_events": total_events,
            }
            f.write(json.dumps(metadata) + "\n")

            # Write each stage
            for _stage_idx, stage_data in enumerate(all_trajectories):
                stage_name = stage_data.get("stage", "unknown")
                events = stage_data.get("events", [])

                # Write stage marker
                stage_marker = {
                    "type": "stage_start",
                    "stage": stage_name,
                    "num_events": len(events),
                }
                f.write(json.dumps(stage_marker) + "\n")

                # Write events for this stage
                for idx, event in enumerate(events):
                    try:
                        event_data = {
                            "type": "event",
                            "stage": stage_name,
                            "event_index": idx,
                            "num_steps": event.get("num_steps", 0),
                            "submitted": event.get("submitted", False),
                            "rollback_stack": event.get("rollback_stack", ""),
                        }

                        # Serialize messages
                        if "messages" in event and event["messages"]:
                            event_data["messages"] = [serialize_message(msg) for msg in event["messages"]]
                            event_data["last_message"] = serialize_message(event["messages"][-1])

                        f.write(json.dumps(event_data) + "\n")
                    except Exception as e:
                        logger.error(f"[Driver] Failed to serialize event {idx} in stage {stage_name}: {e}")
                        # Write a placeholder event to maintain continuity
                        error_event = {
                            "type": "event",
                            "stage": stage_name,
                            "event_index": idx,
                            "error": f"Failed to serialize: {str(e)}",
                        }
                        f.write(json.dumps(error_event) + "\n")

        pending.replace(trajectory_file)
        logger.debug(f"[Driver] Saved trajectory to {trajectory_file}")
        return trajectory_file
    except Exception as e:
        logger.error(f"[Driver] Failed to save trajectory: {e}", exc_info=True)
        return None


def validate_oracles(
    oracles: list[BaseOracle], *, deadline: float | None = None
) -> tuple[bool | None, list[OracleResult]]:
    results = []
    attempt_failed = False
    attempt_inconclusive = False
    for oracle in oracles:
        if deadline is not None and time.monotonic() >= deadline:
            results.append(OracleResult(None, ["Validation budget exhausted; submit for final grading"]))
            return False if attempt_failed else None, results
        logger.info(f"[Oracle] validating oracle: {oracle}")
        res: OracleResult = oracle.validate()
        if res.success is None:
            attempt_inconclusive = True
            results.append(res)
        elif res.success is False:
            attempt_failed = True
            results.append(res)
    if attempt_failed:
        return False, results
    if attempt_inconclusive:
        return None, results
    return True, results


def mitigation_submission_requested(last_state) -> bool:
    return bool(getattr(last_state, "values", {}).get("submitted", False))


def get_app_info():
    ltc = LanggraphToolConfig()
    url = ltc.benchmark_app_info_url
    try:
        response = requests.get(url)
        logger.debug(f"Agent gets response: status: {response.status_code}, text: {response.text}")
        app_info_str = str(response.text)
        logger.debug(f"App info as str: {app_info_str} ")
        app_info = literal_eval(app_info_str)
        logger.debug(f"App info: {app_info}")
        return app_info
    except Exception as e:
        logger.error(f"[get_app_info] HTTP submission failed: {e}")
        return "error"


def get_benchmark_status():
    """
    Check the current status of the benchmark.
    Returns the status string (e.g., "diagnosis", "mitigation", "done") or "error" on failure.
    """
    try:
        # Construct the status URL from the benchmark API (not the MCP URL)
        # The status endpoint is at http://API_HOSTNAME:API_PORT/status
        api_hostname = os.getenv("API_HOSTNAME", "localhost")
        api_port = os.getenv("API_PORT", "8000")
        status_url = f"http://{api_hostname}:{api_port}/status"

        response = requests.get(status_url, timeout=5)
        if response.status_code == 200:
            data = response.json()
            return data.get("stage", "error")
        else:
            logger.warning(f"Failed to get benchmark status: {response.status_code}")
            return "error"
    except Exception as e:
        logger.warning(f"Exception while getting benchmark status: {e}")
        return "error"


async def wait_for_stage_switch(
    *,
    current_stage: str,
    target_stages: set[str],
    timeout: int = 300,
    poll_interval: float = 1.0,
) -> str:
    """
    Poll conductor status until the benchmark leaves the current stage and enters a target stage.

    This avoids racing the asynchronous grader immediately after a submission.
    """
    deadline = time.monotonic() + timeout
    last_stage = current_stage
    logger.info(
        "Waiting for benchmark stage switch from %r to one of %s",
        current_stage,
        sorted(target_stages),
    )

    while time.monotonic() < deadline:
        stage = get_benchmark_status()
        if stage in target_stages:
            logger.info("Benchmark stage switched to %r", stage)
            return stage

        if stage != last_stage:
            logger.info("Benchmark stage is now %r; still waiting for %s", stage, sorted(target_stages))
            last_stage = stage

        await asyncio.sleep(poll_interval)

    raise TimeoutError(
        f"Benchmark did not switch from {current_stage!r} to one of {sorted(target_stages)!r} within {timeout} seconds"
    )


def get_app_class_by_name(app_name):
    target_app = ""
    if app_name == "Social Network":
        from sregym.service.apps.social_network import SocialNetwork

        target_app = SocialNetwork()
    elif app_name == "OpenTelemetry Demo Astronomy Shop":
        from sregym.service.apps.astronomy_shop import AstronomyShop

        target_app = AstronomyShop()
    elif app_name == "Flight Ticket":
        from sregym.service.apps.flight_ticket import FlightTicket

        logger.info("Flight ticket has never been tested!!")
        target_app = FlightTicket()
    elif app_name == "Hotel Reservation":
        from sregym.service.apps.hotel_reservation import HotelReservation

        target_app = HotelReservation()
    elif app_name == "TiDB Cluster with Operator":
        from sregym.service.apps.fleet_cast import FleetCast

        logger.info("TiDB has never been tested!!")
        target_app = FleetCast()
    elif app_name == "Train Ticket":
        from sregym.service.apps.train_ticket import TrainTicket

        target_app = TrainTicket()
    return target_app


async def diagnosis_task_main():
    logger.info("loading configs")
    file_parent_dir = Path(__file__).resolve().parent.parent
    diagnosis_agent_config_path = file_parent_dir.parent / "configs" / "diagnosis_agent_config.yaml"
    diagnosis_agent_config = yaml.safe_load(diagnosis_agent_config_path.read_text())
    diagnosis_agent_max_step = diagnosis_agent_config["max_step"]
    diagnosis_agent_prompt_path = file_parent_dir.parent / "configs" / diagnosis_agent_config["prompts_path"]
    diagnosis_agent_prompts = yaml.safe_load(diagnosis_agent_prompt_path.read_text())
    app_info = get_app_info()
    app_name = app_info["app_name"]
    app_description = app_info["descriptions"]
    app_namespace = app_info["namespace"]
    first_run_initial_messages = [
        SystemMessage(diagnosis_agent_prompts["system"]),
        HumanMessage(
            diagnosis_agent_prompts["user"].format(
                max_step=diagnosis_agent_max_step,
                app_name=app_name,
                app_description=app_description,
                app_namespace=app_namespace,
            )
        ),
    ]
    start_time = time.perf_counter()
    agent, last_state = await diagnosis_single_run(first_run_initial_messages)
    agent_time = time.perf_counter() - start_time
    agent_exec_stats = dict()
    # assuming we only use one model
    usage_metadata = next(iter(agent.callback.usage_metadata.items()))[1]
    logger.info(f"agent usage metadata: {usage_metadata}")
    agent_exec_stats["input_tokens"] = usage_metadata["input_tokens"]
    agent_exec_stats["output_tokens"] = usage_metadata["output_tokens"]
    agent_exec_stats["total_tokens"] = usage_metadata["total_tokens"]
    # assuming time in seconds.
    agent_exec_stats["time"] = str(agent_time)
    agent_exec_stats["steps"] = last_state.values["num_steps"]
    agent_exec_stats["num_retry_attempts"] = "N/A"
    agent_exec_stats["rollback_stack"] = "N/A"
    agent_exec_stats["oracle_results"] = "N/A"
    # agent_exec_stats["last_state"] = last_state
    logger.info(f"Finished diagnosis agent run, output dict: {agent_exec_stats}")
    return agent_exec_stats


async def diagnosis_with_localization_task_main(*, on_event=None):
    """Run diagnosis task (formerly called localization)."""
    logger.info("loading configs")
    file_parent_dir = Path(__file__).resolve().parent.parent
    diagnosis_agent_config_path = file_parent_dir.parent / "configs" / "diagnosis_agent_config.yaml"
    diagnosis_agent_config = yaml.safe_load(diagnosis_agent_config_path.read_text())
    diagnosis_agent_max_step = diagnosis_agent_config["max_step"]
    diagnosis_agent_prompt_path = file_parent_dir.parent / "configs" / diagnosis_agent_config["prompts_path"]
    diagnosis_agent_prompts = yaml.safe_load(diagnosis_agent_prompt_path.read_text())
    app_info = get_app_info()
    app_name = app_info["app_name"]
    app_description = app_info["descriptions"]
    app_namespace = app_info["namespace"]
    first_run_initial_messages = [
        SystemMessage(diagnosis_agent_prompts["system"]),
        HumanMessage(
            diagnosis_agent_prompts["user"].format(
                max_step=diagnosis_agent_max_step,
                app_name=app_name,
                app_description=app_description,
                app_namespace=app_namespace,
            )
        ),
    ]
    start_time = time.perf_counter()
    agent, last_state, graph_events = await diagnosis_single_run(first_run_initial_messages, on_event=on_event)
    agent_time = time.perf_counter() - start_time
    agent_exec_stats = dict()
    # A provider can omit usage, or fail before the callback records a turn.
    usage_metadata = next(iter(agent.callback.usage_metadata.values()), {})
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        agent_exec_stats[key] = usage_metadata.get(key)
    # assuming time in seconds.
    agent_exec_stats["time"] = str(agent_time)
    agent_exec_stats["steps"] = last_state.values["num_steps"]
    agent_exec_stats["num_retry_attempts"] = "N/A"
    agent_exec_stats["rollback_stack"] = "N/A"
    agent_exec_stats["oracle_results"] = "N/A"
    # agent_exec_stats["last_state"] = last_state
    logger.info(f"Finished diagnosis agent run, output dict: {agent_exec_stats}")
    return agent_exec_stats, last_state, graph_events


async def mitigation_task_main(diagnosis_summary):
    # run rollback, reflect, and retry for mitigation and rollback agent
    # note: not implementing a `mitigation_task_main()` like other agents above for rollback, reflect, and retry is due to these considerations
    #   1. keep each agent's main() method only about running that specific agent's loop until agent's submission
    #   2. mitigation agent is special as when we refer to "mitigation" as a task for the Stratus agent, we refer to the
    #      rollback, reflect, retry pipeline, which uses rollback agent too. Implementing logic about rollback agent
    #      inside mitigation agent's method seems against good SE practice.

    # getting some configs
    logger.info("loading configs")
    file_parent_dir = Path(__file__).resolve().parent.parent
    mitigation_agent_config_path = file_parent_dir.parent / "configs" / "mitigation_agent_config.yaml"
    mitigation_agent_config = yaml.safe_load(mitigation_agent_config_path.read_text())
    mitigation_agent_max_step = mitigation_agent_config["max_step"]
    mitigation_agent_prompt_path = file_parent_dir.parent / "configs" / mitigation_agent_config["prompts_path"]
    mitigation_agent_max_retry_attempts = mitigation_agent_config["max_retry_attempts"]
    mitigation_agent_retry_mode = mitigation_agent_config["retry_mode"]

    llm_summarization_prompt_file = file_parent_dir.parent / "configs" / "llm_summarization_prompt.yaml"
    llm_summarization_prompt = yaml.safe_load(llm_summarization_prompt_file.read_text())["mitigation_retry_prompt"]
    mitigation_agent_prompts = yaml.safe_load(mitigation_agent_prompt_path.read_text())

    # Fetch the application namespace before creating its oracles.
    logger.info("getting app info")
    app_info = get_app_info()
    app_name = app_info["app_name"]
    app_description = app_info["descriptions"]
    app_namespace = app_info["namespace"]
    logger.info("setting up oracles")
    oracles = [ClusterStateOracle(app_namespace)]
    # if app_name not in ["Social Network", "Hotel Reservation"]:
    #     logger.info("Current app does not support workload oracle")
    # else:
    #     target_app = get_app_class_by_name(app_name)
    #     logger.info(f"adding oracle for app [{app_name}]")
    #     workload_oracle = WorkloadOracle(target_app)
    #     oracles.append(workload_oracle)

    logger.info(f"adding alert oracle for namespace [{app_namespace}]")
    validation_deadline = get_validation_deadline()
    oracles.append(AlertOracle(app_namespace, deadline=validation_deadline))

    # defining the first set of messages that all retry mode share
    first_run_initial_messages = [
        SystemMessage(mitigation_agent_prompts["system"]),
        HumanMessage(
            mitigation_agent_prompts["user"].format(
                max_step=mitigation_agent_max_step,
                faults_info=diagnosis_summary,
                app_name=app_name,
                app_description=app_description,
                app_namespace=app_namespace,
            )
        ),
    ]
    start_time = time.perf_counter()
    logger.info(f"running in retry mode: [{mitigation_agent_retry_mode}]")
    # mitigation task in plain English:
    # Collect all graph events from all agents in this mitigation run
    all_graph_events = []

    if mitigation_agent_retry_mode == "none":
        # if the retry mode is none, just run mitigation agent once.
        agent, last_state, graph_events = await mitigation_agent_single_run(first_run_initial_messages)
        all_graph_events.extend([{"stage": "mitigation", "events": graph_events}])
        agent_time = time.perf_counter() - start_time
        agent_exec_stats = dict()
        agent_exec_stats["agent_name"] = "mitigation_agent_none"
        usage_metadata = next(iter(agent.callback.usage_metadata.items()))[1]
        agent_exec_stats["input_tokens"] = usage_metadata["input_tokens"]
        agent_exec_stats["output_tokens"] = usage_metadata["output_tokens"]
        agent_exec_stats["total_tokens"] = usage_metadata["total_tokens"]
        # assuming time in seconds.
        agent_exec_stats["time"] = str(agent_time)
        agent_exec_stats["steps"] = last_state.values["num_steps"]
        agent_exec_stats["num_retry_attempts"] = "N/A"
        agent_exec_stats["rollback_stack"] = "N/A"
        agent_exec_stats["oracle_results"] = "N/A"
        # agent_exec_stats["last_state"] = last_state
        logger.info(f"Finished localization agent run, output dict: {agent_exec_stats}")
        return agent_exec_stats, all_graph_events, last_state

    elif mitigation_agent_retry_mode == "naive":
        # if the retry mode is naive, run mitigation agent with retry but no rollback agent.
        curr_attempt = 0
        last_state = ""
        oracle_results = OracleResult(
            success=False, issues=["This is the beginning of mitigation, please observe the cluster for issues."]
        )
        agent_exec_stats = dict()
        agent_names_lst = []
        input_tokens_lst = []
        output_tokens_lst = []
        total_tokens_lst = []
        time_lst = []
        steps_lst = []
        num_retry_attempts_lst = []
        rollback_stack_lst = []
        oracle_results_lst = []
        while curr_attempt < mitigation_agent_max_retry_attempts:
            logger.info(f"current attempt: {curr_attempt + 1}/{mitigation_agent_max_retry_attempts}")
            agent, last_state, graph_events = await mitigation_agent_single_run(first_run_initial_messages)
            all_graph_events.append({"stage": f"mitigation_attempt_{curr_attempt}", "events": graph_events})

            # recording post-run data
            agent_time = time.perf_counter() - start_time
            agent_names_lst.append("mitigation_agent_naive")
            usage_metadata = next(iter(agent.callback.usage_metadata.items()))[1]
            input_tokens_lst.append(usage_metadata["input_tokens"])
            output_tokens_lst.append(usage_metadata["output_tokens"])
            total_tokens_lst.append(usage_metadata["total_tokens"])
            time_lst.append(str(agent_time))
            steps_lst.append(last_state.values["num_steps"])
            num_retry_attempts_lst.append(str(curr_attempt))
            rollback_stack_lst.append("N/A, naive retry")

            # getting oracle result
            try:
                oracle_results = validate_oracles(oracles, deadline=validation_deadline)
                oracle_results_lst.append(str(oracle_results))
                logger.info(f"oracle results: {oracle_results}")
                oracle_verdict = oracle_results[0]
            except Exception as e:
                logger.error(f"Oracle validation failed with error: {e}", exc_info=True)
                oracle_results = (None, [OracleResult(success=None, issues=[str(e)])])
                oracle_results_lst.append(f"Oracle error: {str(e)}")
                oracle_verdict = None

            budget_exhausted = validation_deadline is not None and time.monotonic() >= validation_deadline
            if oracle_verdict is not False or budget_exhausted:
                logger.info(
                    "Making real submission: %s.",
                    "validation budget exhausted" if budget_exhausted else f"oracle verdict {oracle_verdict}",
                )
                await manual_submit_tool("", stage="mitigation")
                break

            # Oracles failed — decide whether to retry or submit
            is_last_attempt = (curr_attempt + 1) >= mitigation_agent_max_retry_attempts
            if is_last_attempt:
                logger.info("Last attempt reached; making real submission regardless of oracle results.")
                await manual_submit_tool("", stage="mitigation")
                break

            if mitigation_submission_requested(last_state):
                logger.info("Agent called f_submit_tool but oracles failed; retrying.")
            else:
                logger.info(f"Agent failed, retrying... {curr_attempt + 1}/{mitigation_agent_max_retry_attempts}")
            curr_attempt += 1
        agent_exec_stats["agent_names"] = agent_names_lst
        agent_exec_stats["input_tokens"] = input_tokens_lst
        agent_exec_stats["output_tokens"] = output_tokens_lst
        agent_exec_stats["time"] = time_lst
        agent_exec_stats["total_tokens"] = total_tokens_lst
        agent_exec_stats["steps"] = steps_lst
        agent_exec_stats["num_retry_attempts"] = num_retry_attempts_lst
        agent_exec_stats["rollback_stack"] = rollback_stack_lst
        agent_exec_stats["oracle_results"] = oracle_results_lst
        return agent_exec_stats, all_graph_events, last_state
    elif mitigation_agent_retry_mode == "validate":
        logger.info(f"retry mode: [{mitigation_agent_retry_mode}]")
        # if the retry mode is validation, run mitigation agent with rollback and weak oracle.
        # each start of new agent trial, the agent should receive the last run's oracle results
        # and some reflections as input
        curr_attempt = 0
        mitigation_agent_last_state = ""
        oracle_results = OracleResult(
            success=False, issues=["This is the beginning of mitigation, please observe the cluster for issues."]
        )

        agent_exec_stats = dict()
        agent_names_lst = []
        input_tokens_lst = []
        output_tokens_lst = []
        total_tokens_lst = []
        time_lst = []
        steps_lst = []
        num_retry_attempts_lst = []
        rollback_stack_lst = []
        oracle_results_lst = []

        # starting retry loop
        while curr_attempt < mitigation_agent_max_retry_attempts:
            if curr_attempt == 0:
                logger.info("running first try")
                agent, mitigation_agent_last_state, graph_events = await mitigation_agent_single_run(
                    first_run_initial_messages
                )
                all_graph_events.append({"stage": f"mitigation_attempt_{curr_attempt}", "events": graph_events})
            else:
                logger.info(
                    f"running retries. current attempt: {curr_attempt + 1}/{mitigation_agent_max_retry_attempts}"
                )
                # we compose the retry prompts here.
                last_run_summary = generate_run_summary(mitigation_agent_last_state, llm_summarization_prompt)
                retry_run_initial_messages = [
                    SystemMessage(mitigation_agent_prompts["system"]),
                    HumanMessage(
                        mitigation_agent_prompts["user"].format(
                            max_step=mitigation_agent_max_step,
                            faults_info=diagnosis_summary,
                            app_name=app_name,
                            app_description=app_description,
                            app_namespace=app_namespace,
                        )
                        + "\n\n"
                        + mitigation_agent_prompts["retry_user"].format(
                            last_result=str(oracle_results),
                            reflection=last_run_summary,
                        )
                    ),
                ]
                logger.info(f"composed retry prompts: {retry_run_initial_messages}")
                agent, mitigation_agent_last_state, graph_events = await mitigation_agent_retry_run(
                    retry_run_initial_messages
                )
                all_graph_events.append({"stage": f"mitigation_attempt_{curr_attempt}", "events": graph_events})

            # recording post-run data
            agent_time = time.perf_counter() - start_time
            agent_names_lst.append("mitigation_agent_validate")
            usage_metadata = next(iter(agent.callback.usage_metadata.items()))[1]
            input_tokens_lst.append(usage_metadata["input_tokens"])
            output_tokens_lst.append(usage_metadata["output_tokens"])
            total_tokens_lst.append(usage_metadata["total_tokens"])
            time_lst.append(str(agent_time))
            steps_lst.append(mitigation_agent_last_state.values["num_steps"])
            num_retry_attempts_lst.append(str(curr_attempt))
            rollback_stack_lst.append("N/A, mitigation agent")

            # getting oracle result
            try:
                oracle_results = validate_oracles(oracles, deadline=validation_deadline)
                oracle_results_lst.append(str(oracle_results))
                oracle_verdict = oracle_results[0]
            except Exception as e:
                logger.error(f"Oracle validation failed with error: {e}", exc_info=True)
                oracle_results = (None, [OracleResult(success=None, issues=[str(e)])])
                oracle_results_lst.append(f"Oracle error: {str(e)}")
                oracle_verdict = None

            budget_exhausted = validation_deadline is not None and time.monotonic() >= validation_deadline
            if oracle_verdict is not False or budget_exhausted:
                logger.info(
                    "Making real submission: %s.",
                    "validation budget exhausted" if budget_exhausted else f"oracle verdict {oracle_verdict}",
                )
                await manual_submit_tool("", stage="mitigation")
                break

            # Oracles failed — decide whether to retry (with rollback) or submit
            if mitigation_submission_requested(mitigation_agent_last_state):
                logger.info("Agent called f_submit_tool but oracles failed.")
            else:
                logger.info(
                    f"current attempt: {curr_attempt + 1}/{mitigation_agent_max_retry_attempts}, agent failed the validation oracles."
                )
            should_retry = (curr_attempt + 1) < mitigation_agent_max_retry_attempts
            logger.info(f"agent failed, should we retry? {'Yes!' if should_retry else 'No!'}")
            if should_retry:
                logger.info(
                    f"we should retry as we have more attempts left. attempts left: {(mitigation_agent_max_retry_attempts - 1) - (curr_attempt + 1)}"
                )
                logger.info(f"retrying... {curr_attempt + 1}/{mitigation_agent_max_retry_attempts}")
                logger.info("running deterministic rollback to reverse progress")
                rollback_start_time = time.perf_counter()
                executed_commands = mitigation_agent_last_state.values.get("executed_commands", [])
                exec_tool = next((t for t in agent.async_tools if t.name == "exec_kubectl_cmd_safely"), None)
                mcp_session_id = exec_tool.session_id if exec_tool is not None else None
                rollback_result = await perform_rollback(executed_commands, session_id=mcp_session_id)
                rollback_end_time = time.perf_counter() - rollback_start_time
                agent_names_lst.append("deterministic_rollback")
                input_tokens_lst.append(0)
                output_tokens_lst.append(0)
                total_tokens_lst.append(0)
                time_lst.append(str(rollback_end_time))
                steps_lst.append(rollback_result.steps)
                num_retry_attempts_lst.append(str(curr_attempt))
                rollback_stack_lst.append(rollback_result.rollback_stack)
                oracle_results_lst.append("N/A, deterministic rollback")
                curr_attempt += 1
            else:
                logger.info("Last attempt reached; making real submission regardless of oracle results.")
                await manual_submit_tool("", stage="mitigation")
                break

        agent_exec_stats["agent_name"] = agent_names_lst
        agent_exec_stats["input_tokens"] = input_tokens_lst
        agent_exec_stats["output_tokens"] = output_tokens_lst
        agent_exec_stats["total_tokens"] = total_tokens_lst
        agent_exec_stats["time"] = time_lst
        agent_exec_stats["steps"] = steps_lst
        agent_exec_stats["num_retry_attempts"] = num_retry_attempts_lst
        agent_exec_stats["rollback_stack"] = rollback_stack_lst
        agent_exec_stats["oracle_results"] = oracle_results_lst
        return agent_exec_stats, all_graph_events, mitigation_agent_last_state


async def main():
    # run diagnosis agent 2 times
    # here, running the file's main function should suffice.
    # 1 for noop diagnosis
    current_problem = resolve_problem_id()
    logger.info(f"Problem ID (harness): {current_problem}")

    agent_logs_dir = os.environ.get("AGENT_LOGS_DIR")
    if agent_logs_dir:
        problem_dir = Path(agent_logs_dir)
    else:
        project_root = Path(__file__).resolve().parents[4]
        problem_dir = project_root / "results" / timestamp / current_problem
    os.environ[USAGE_LOG_PATH_ENV] = str(problem_dir / "stratus_usage.jsonl")

    # logger.info("*" * 25 + f" Testing {current_problem} ! " + "*" * 25)
    # logger.info("*" * 25 + f" Testing {current_problem} ! " + "*" * 25)
    # logger.info("*" * 25 + f" Testing {current_problem} ! " + "*" * 25)
    agent_output_df = pd.DataFrame()
    agent_names = []
    agent_in_tokens = []
    agent_out_tokens = []
    agent_total_tokens = []
    agent_times = []
    agent_steps = []
    agent_retry_attempts = []
    agent_rollback_stack = []
    agent_oracle_results = []
    # logger.info("*" * 25 + " Starting [diagnosis agent] for [NOOP detection] " + "*" * 25)
    # diagnosis_agent_exec_stats = await diagnosis_task_main()
    # agent_names.append("diagnosis_agent_noop")
    # agent_in_tokens.append(diagnosis_agent_exec_stats["input_tokens"])
    # agent_out_tokens.append(diagnosis_agent_exec_stats["output_tokens"])
    # agent_total_tokens.append(diagnosis_agent_exec_stats["total_tokens"])
    # agent_times.append(diagnosis_agent_exec_stats["time"])
    # agent_steps.append(diagnosis_agent_exec_stats["steps"])
    # agent_retry_attempts.append(diagnosis_agent_exec_stats["num_retry_attempts"])
    # agent_rollback_stack.append(diagnosis_agent_exec_stats["rollback_stack"])
    # agent_oracle_results.append(diagnosis_agent_exec_stats["oracle_results"])
    # logger.info("*" * 25 + " Finished [diagnosis agent] " + "*" * 25)
    # logger.info("sleeping for a minute for fault propagation")
    # await asyncio.sleep(60)

    # 1 for faulty diagnosis
    # logger.info("*" * 25 + " Starting [diagnosis agent] for [Faulty detection] " + "*" * 25)
    # diagnosis_agent_exec_stats = await diagnosis_task_main()
    # agent_names.append("diagnosis_agent_faulty")
    # agent_in_tokens.append(diagnosis_agent_exec_stats["input_tokens"])
    # agent_out_tokens.append(diagnosis_agent_exec_stats["output_tokens"])
    # agent_total_tokens.append(diagnosis_agent_exec_stats["total_tokens"])
    # agent_times.append(diagnosis_agent_exec_stats["time"])
    # agent_steps.append(diagnosis_agent_exec_stats["steps"])
    # agent_retry_attempts.append(diagnosis_agent_exec_stats["num_retry_attempts"])
    # agent_rollback_stack.append(diagnosis_agent_exec_stats["rollback_stack"])
    # agent_oracle_results.append(diagnosis_agent_exec_stats["oracle_results"])
    # logger.info("*" * 25 + " Finished [diagnosis agent] " + "*" * 25)

    # Collect all trajectories from this run
    all_trajectories = []
    benchmark_status = await wait_for_stage_switch(
        current_stage="setup",
        target_stages={"diagnosis", "mitigation", "done"},
    )
    diagnosis_fault_summary = "No diagnosis summary is available because this benchmark starts at mitigation."
    diagnosis_agent_last_state = None

    if benchmark_status == "diagnosis":
        # The runner can stop the container mid-inference. A graph state already
        # contains the entire conversation; the final save restores every event.
        def checkpoint(event):
            save_combined_trajectory([{"stage": "diagnosis", "events": [event]}], current_problem, problem_dir)

        logger.info("*" * 25 + " Starting [diagnosis agent] for [diagnosis] " + "*" * 25)
        (
            diagnosis_agent_exec_stats,
            diagnosis_agent_last_state,
            diagnosis_graph_events,
        ) = await diagnosis_with_localization_task_main(on_event=checkpoint)
        all_trajectories.append({"stage": "diagnosis", "events": diagnosis_graph_events})
        agent_names.append("diagnosis_agent")
        agent_in_tokens.append(diagnosis_agent_exec_stats["input_tokens"])
        agent_out_tokens.append(diagnosis_agent_exec_stats["output_tokens"])
        agent_total_tokens.append(diagnosis_agent_exec_stats["total_tokens"])
        agent_times.append(diagnosis_agent_exec_stats["time"])
        agent_steps.append(diagnosis_agent_exec_stats["steps"])
        agent_retry_attempts.append(diagnosis_agent_exec_stats["num_retry_attempts"])
        agent_rollback_stack.append(diagnosis_agent_exec_stats["rollback_stack"])
        agent_oracle_results.append(diagnosis_agent_exec_stats["oracle_results"])
        logger.info("*" * 25 + " Finished [diagnosis agent] " + "*" * 25)

    if diagnosis_agent_last_state is not None and diagnosis_agent_last_state.values["submitted"]:
        file_parent_dir = Path(__file__).resolve().parent.parent
        diagnosis_agent_config_path = file_parent_dir.parent / "configs" / "diagnosis_agent_config.yaml"
        diagnosis_agent_config = yaml.safe_load(diagnosis_agent_config_path.read_text())
        diagnosis_agent_prompt_path = file_parent_dir.parent / "configs" / diagnosis_agent_config["prompts_path"]
        diagnosis_agent_prompts = yaml.safe_load(diagnosis_agent_prompt_path.read_text())
        summary_prompt_key = (
            "diagnosis_summary_prompt"
            if "diagnosis_summary_prompt" in diagnosis_agent_prompts
            else "localization_summary_prompt"
        )
        diagnosis_fault_summary = generate_run_summary(
            diagnosis_agent_last_state, diagnosis_agent_prompts[summary_prompt_key]
        )

        try:
            benchmark_status = await wait_for_stage_switch(
                current_stage="diagnosis",
                target_stages={"mitigation", "done"},
            )
        except TimeoutError as e:
            logger.warning("Timed out waiting for post-diagnosis stage switch: %s", e)
            benchmark_status = get_benchmark_status()
    elif benchmark_status == "mitigation":
        logger.info("Benchmark starts at mitigation; skipping diagnosis agent")
    logger.info(f"Benchmark status after diagnosis polling: {benchmark_status}")

    mitigation_last_state = None
    if benchmark_status == "done":
        logger.info(
            "Benchmark is already in 'done' status. Skipping mitigation agent. "
            "This typically means the problem does not have a mitigation oracle configured."
        )
    elif benchmark_status == "mitigation":
        # run mitigation task 1 time for mitigation
        # it includes retry logics
        logger.info("*" * 25 + " Starting [mitigation agent] for [mitigation] " + "*" * 25)
        mitigation_agent_exec_stats, mitigation_graph_events, mitigation_last_state = await mitigation_task_main(
            diagnosis_fault_summary
        )
        all_trajectories.extend(mitigation_graph_events)
        agent_names.extend(mitigation_agent_exec_stats["agent_name"])
        agent_in_tokens.extend(mitigation_agent_exec_stats["input_tokens"])
        agent_out_tokens.extend(mitigation_agent_exec_stats["output_tokens"])
        agent_total_tokens.extend(mitigation_agent_exec_stats["total_tokens"])
        agent_times.extend(mitigation_agent_exec_stats["time"])
        agent_steps.extend(mitigation_agent_exec_stats["steps"])
        agent_retry_attempts.extend(mitigation_agent_exec_stats["num_retry_attempts"])
        agent_rollback_stack.extend(mitigation_agent_exec_stats["rollback_stack"])
        agent_oracle_results.extend(mitigation_agent_exec_stats["oracle_results"])
        logger.info("*" * 25 + " Finished [mitigation agent] " + "*" * 25)
    elif benchmark_status == "diagnosis":
        logger.warning("Benchmark still in diagnosis; skipping mitigation and saving the trajectory.")
    else:
        logger.warning(
            f"Unexpected benchmark status: {benchmark_status}. Expected 'mitigation' or 'done'. "
            "Skipping mitigation agent to be safe."
        )

    agent_output_df["agent_name"] = agent_names
    # LangChain usage totals already include cache hits and reasoning.
    agent_output_df["input_tokens"] = agent_in_tokens
    agent_output_df["output_tokens"] = agent_out_tokens
    agent_output_df["total_tokens"] = agent_total_tokens
    agent_output_df["time"] = agent_times
    agent_output_df["steps"] = agent_steps
    agent_output_df["num_retry_attempts"] = agent_retry_attempts
    agent_output_df["rollback_stack"] = agent_rollback_stack
    agent_output_df["oracle_results"] = agent_oracle_results

    problem_dir.mkdir(parents=True, exist_ok=True)

    # The callback-backed rows already include trace and nested tool calls. Only
    # detached summary calls must be added to avoid counting other calls twice.
    summary_usage = summarize_usage(Path(os.environ[USAGE_LOG_PATH_ENV]), usage_type="summary")
    if summary_usage["requests"]:
        summary_row = pd.DataFrame(
            [
                {
                    "agent_name": "run_summary",
                    "input_tokens": summary_usage["input_tokens"],
                    "output_tokens": summary_usage["output_tokens"],
                    "total_tokens": summary_usage["total_tokens"],
                    "time": str(summary_usage["duration_seconds"]),
                    "steps": summary_usage["requests"],
                    "num_retry_attempts": "N/A",
                    "rollback_stack": "N/A",
                    "oracle_results": "N/A",
                }
            ]
        )
        agent_output_df = pd.concat([agent_output_df, summary_row], ignore_index=True)

    csv_path = problem_dir / f"{current_problem}_stratus_output.csv"
    agent_output_df["token_metrics_version"] = TOKEN_METRICS_VERSION
    agent_output_df.to_csv(csv_path, index=False, header=True)
    save_combined_trajectory(all_trajectories, current_problem, output_dir=problem_dir)

    logger.info("*" * 25 + f" Finished Testing {current_problem} ! " + "*" * 25)
    logger.info("*" * 25 + f" Finished Testing {current_problem} ! " + "*" * 25)
    logger.info("*" * 25 + f" Finished Testing {current_problem} ! " + "*" * 25)


if __name__ == "__main__":
    asyncio.run(main())
