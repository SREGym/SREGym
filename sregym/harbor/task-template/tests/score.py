"""Turn the SREGym mitigation verdict into a Harbor reward.

The grade is produced by the SREGym backend in this container, with the
problem's mitigation oracle. A missing or unusable grade is an infrastructure
failure, so no reward is written and Harbor records an error instead of scoring
the agent zero.

A trial is scored only when the oracle reached a verdict it can attribute to the
agent: the mitigation succeeded, or it failed with a class in
``SCORED_FAILURE_CLASSES``. Every other verdict -- the cluster broke, SREGym
broke, or the oracle could not tell -- is unscored, because reward 0.0 is a
statement about the model and those verdicts do not support one. SREGym's own
backend already refuses to read these classes as evidence an hour earlier in the
same trial, while it waits for the oracle to see the injected fault; the same
code must not mean "establishes nothing" before the agent runs and "the model
failed" after.

An unscored trial leaves the denominator rather than scoring zero, so it must
never look like a measured verdict in the trial's output. Every path here prints
one line that starts with SREGYM_SCORED or SREGYM_UNSCORED, and the unscored
lines name which kind it was -- in particular whether grading ran out of budget,
which tests/test.sh reports through curl's exit status rather than leaving it to
look like a grade file nobody wrote.
"""

import json
import sys
from pathlib import Path

GRADE = Path("{{grade_path}}")
REWARD = Path("/logs/verifier/reward.json")
# Rendered from SCORED_CLASSES in sregym/conductor/oracles/failure.py by
# sregym/harbor/adapter.py. This file is a template copied into the task image
# and run under whatever `python3` the provider resolves, so it cannot import
# SREGym; the generator carries the value across rather than this file
# restating it, and the generator's tests fail if the two disagree.
SCORED_FAILURE_CLASSES = frozenset("{{scored_failure_classes}}".split())
# curl's exit status for a request that outlived --max-time, passed in by
# tests/test.sh. The budget is the task's grading budget, so overrunning it is
# SREGym taking too long to judge, never the agent failing.
CURL_OPERATION_TIMEDOUT = 28


def unscored(kind: str, detail: str) -> int:
    """Report a trial no reward may be written for, and say what kind it is."""
    print(f"SREGYM_UNSCORED {kind}: {detail}", file=sys.stderr)
    return 1


def no_grade(request_status: int) -> int:
    """Why the backend left no grade behind, as far as the verifier can tell."""
    if request_status == CURL_OPERATION_TIMEDOUT:
        return unscored(
            "grading_timeout",
            "the mitigation oracle did not finish within this task's grading budget "
            f"(curl exit {request_status}). SREGym ran out of time to judge the trial.",
        )
    if request_status != 0:
        return unscored(
            "grade_request_failed",
            f"the SREGym backend did not answer the grade request (curl exit {request_status}).",
        )
    return unscored("no_grade", f"the grade request returned, but the backend wrote no grade ({GRADE}).")


def main(argv=()) -> int:
    request_status = int(argv[0]) if argv else 0
    try:
        grade = json.loads(GRADE.read_text())
    except FileNotFoundError:
        return no_grade(request_status)
    except json.JSONDecodeError as exc:
        return unscored("unreadable_grade", f"the SREGym grade is not readable JSON: {exc}")

    print(json.dumps(grade, indent=2))
    if "mitigation" not in grade:
        return unscored("backend_error", f"the SREGym backend could not grade this trial: {grade.get('error')}")

    failure_class = grade["mitigation"].get("failure_class")
    if grade.get("success") is not True and failure_class not in SCORED_FAILURE_CLASSES:
        reason = grade["mitigation"].get("reason")
        return unscored(
            "unattributable_verdict",
            f"the mitigation oracle reached no verdict it can attribute to the agent "
            f"({failure_class}: {reason}).",
        )

    reward = 1.0 if grade.get("success") is True else 0.0
    REWARD.parent.mkdir(parents=True, exist_ok=True)
    REWARD.write_text(json.dumps({"reward": reward}) + "\n")
    print(f"SREGYM_SCORED mitigation {'succeeded' if reward else 'failed'}: reward={reward}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
