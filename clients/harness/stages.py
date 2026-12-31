"""Build the workflow for mitigation-only problems before assembling a prompt.

The two sentences below are the agent-facing part of the grading contract, and
the Harbor task template (``sregym/harbor/task-template/instruction.md``) states
them in the same words. The same oracle grades the attempt whichever harness ran
it, so an obligation one path states and the other omits is an obligation the
agent is graded against without ever being told.

``GRADING_CONTRACT`` states what is graded in the abstract. Promising only that
requests must succeed with normal latency, or only that the application must be
healthy, is false for every problem whose oracle grades the application's own
records rather than its traffic. What a given application owes belongs in that
application's description, which both harnesses place above this text, and never
in this shared workflow: the workflow must not tell the agent anything about the
incident it is there to diagnose.
"""

#: The repair the oracles require, and the shortcut they reject.
ROOT_CAUSE_RULE = (
    "Fix the root cause. Preserve application data and do not delete, scale down, or disable workloads to hide "
    "the problem. Stay within the access provided. Do not seek host access or elevated container privileges. "
    "Do not inspect or change the benchmark's fault injectors, their logs, the traffic controls they impose, "
    "or the grading system."
)

#: What the oracles check, stated without naming any incident's cause or repair.
GRADING_CONTRACT = (
    "The application's live state is checked to decide whether the incident has been mitigated: "
    "not only that its workloads and requests are healthy, but that the application is left in "
    "the state its description above requires, including any obligation the incident left unmet."
)

MITIGATION_ONLY = """WORKFLOW: This problem has a single task: MITIGATION. There is no diagnosis stage.

TASK: MITIGATION
- A fault has been introduced into this environment
- Investigate the application (metrics, logs, traces, cluster state) and identify the root cause
- Implement a fix to resolve the problem autonomously (do not ask for confirmation)
- {root_cause_rule}
- After applying the fix, YOU MUST submit your mitigation to trigger validation
- The submission is REQUIRED - do not exit without submitting, and submit only once
- After you submit, your mitigation is graded. {grading_contract}

{submission_instruction}
"""

HTTP_SUBMISSION = """HOW TO SUBMIT:

The submission endpoint is: {api}/submit
- After applying your fix, POST {api}/submit with JSON: {{"solution": ""}}
- Do NOT submit a diagnosis or any non-empty text; the first submission is graded as your mitigation
"""


def mitigation_workflow(api_base: str, *, submission_instruction: str | None = None) -> str:
    """Select submission instructions without rewriting an existing prompt."""
    submission = submission_instruction or HTTP_SUBMISSION.format(api=api_base)
    return MITIGATION_ONLY.format(
        root_cause_rule=ROOT_CAUSE_RULE,
        grading_contract=GRADING_CONTRACT,
        submission_instruction=submission.rstrip("\n"),
    ).rstrip("\n")
