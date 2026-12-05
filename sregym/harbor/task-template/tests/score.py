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
"""

import json
import sys
from pathlib import Path

GRADE = Path("{{grade_path}}")
REWARD = Path("/logs/verifier/reward.json")
# Rendered from SCORED_CLASSES in sregym/conductor/oracles/failure.py by
# sregym/harbor/adapter.py. This file is a template copied into the task image,
# where SREGym is root-only and not importable from /tests, so the generator
# carries the value across rather than this file restating it.
SCORED_FAILURE_CLASSES = frozenset("{{scored_failure_classes}}".split())


def main() -> int:
    try:
        grade = json.loads(GRADE.read_text())
    except FileNotFoundError:
        print(f"The SREGym backend wrote no grade ({GRADE}).", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(f"Unreadable SREGym grade: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(grade, indent=2))
    if "mitigation" not in grade:
        print(f"SREGym backend could not grade this trial: {grade.get('error')}", file=sys.stderr)
        return 1

    failure_class = grade["mitigation"].get("failure_class")
    if grade.get("success") is not True and failure_class not in SCORED_FAILURE_CLASSES:
        reason = grade["mitigation"].get("reason")
        print(f"SREGym reached no verdict it can attribute to the agent ({failure_class}: {reason})", file=sys.stderr)
        return 1

    reward = 1.0 if grade.get("success") is True else 0.0
    REWARD.parent.mkdir(parents=True, exist_ok=True)
    REWARD.write_text(json.dumps({"reward": reward}) + "\n")
    print(f"Mitigation {'succeeded' if reward else 'failed'}: reward={reward}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
