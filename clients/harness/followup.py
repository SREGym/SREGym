"""Re-prompt an agent that ended its turn while the conductor was still waiting.

A `-p` / `exec` CLI run ends when the model stops taking turns, which is not the
same as finishing the task. An agent that launches a background check and says
"it will notify me when it finishes" ends its turn with no submission: the CLI
exits `terminal_reason: completed`, `stop_reason: end_turn`, `is_error: false`,
the driver exits, and `main.py` records the attempt as
`agent_exited_before_all_stages_completed`, which is scored as nothing done. The
agent was working and the attempt still had most of its budget left.

The conductor already publishes both facts this needs on `/status`: which stage
is still open, and how many seconds of the agent budget remain. So the driver
asks, and re-prompts the same session inside that budget instead of exiting.
Resuming the session is deliberate: a fresh session would be a second attempt at
the problem, and the budget would no longer bind what the agent can try.

The follow-up is a procedural nudge. It must never say anything about the
incident, its cause or its repair.
"""

import logging

import requests

logger = logging.getLogger("all.harness.followup")

#: Stages at which the conductor is still waiting for this agent to submit.
OPEN_STAGES = ("diagnosis", "mitigation")

#: Do not spend a turn that cannot plausibly reach a submission.
MIN_REMAINING_S = 120.0

#: The time budget is the real bound; this only stops a session that exits at once.
MAX_FOLLOW_UPS = 5

FOLLOW_UP_PROMPT = (
    "Your turn ended, but the task is not finished: the {stage} stage is still open and nothing "
    "has been submitted, so this run currently counts as if you had done nothing. About {seconds} "
    "seconds of your time budget are left. Do not start over and do not repeat work you have "
    "already done: collect the output of any background task you started, finish what is left, "
    "and submit exactly as the original instructions describe."
)


def submission_status(api_base: str, *, timeout: float = 10.0) -> tuple[str | None, float | None]:
    """The stage the conductor is waiting on and the agent budget it has left.

    The stage is None unless the conductor says it is still waiting for this
    agent to submit. It keeps the stage's name while it grades a submission
    that has arrived, and an agent re-prompted then would edit the cluster
    under its own oracle.
    """
    try:
        response = requests.get(f"{api_base}/status", timeout=timeout)
        response.raise_for_status()
        status = response.json()
    except Exception as error:  # the conductor is gone or not answering: do not re-prompt
        logger.warning(f"Could not read the conductor status for a follow-up: {error}")
        return None, None
    remaining = status.get("agent_remaining_seconds")
    stage = status.get("stage") if status.get("awaiting_submission") else None
    return stage, float(remaining) if isinstance(remaining, int | float) else None


def needs_follow_up(stage: str | None, remaining: float | None) -> bool:
    """Whether the conductor is still waiting and the budget leaves room for another turn.

    A conductor that reports no budget leaves the bound to the harness, which
    kills the agent process at the agent deadline either way.
    """
    if stage not in OPEN_STAGES:
        return False
    return remaining is None or remaining > MIN_REMAINING_S


def follow_up_prompt(stage: str, remaining: float | None) -> str:
    return FOLLOW_UP_PROMPT.format(stage=stage, seconds=int(remaining) if remaining is not None else "unknown")


def follow_up_loop(
    resume,
    api_base: str,
    *,
    return_code: int,
    status=submission_status,
    max_follow_ups: int = MAX_FOLLOW_UPS,
) -> int:
    """Re-prompt ``resume`` while a stage is open and the budget allows, and return the last code.

    ``resume`` continues the agent's own session with one more prompt and
    returns its exit code, or None when the session cannot be resumed.
    """
    for attempt in range(1, max_follow_ups + 1):
        stage, remaining = status(api_base)
        if not needs_follow_up(stage, remaining):
            return return_code
        logger.info(
            f"Agent ended its turn with stage {stage} still open and {remaining} seconds left; "
            f"follow-up {attempt} of {max_follow_ups}"
        )
        resumed = resume(follow_up_prompt(stage, remaining))
        if resumed is None:
            logger.warning("The agent session could not be resumed; leaving the attempt as it is")
            return return_code
        return_code = resumed
    logger.warning(f"Stopped after {max_follow_ups} follow-ups without a submission")
    return return_code
