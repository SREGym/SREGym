"""Check both recurrence-probe directions of saleor_card_orders_held against a running deployment.

Runs the stalled probe with each write landing last, first on the payment app as shipped (both must
fail: ``receipt_last`` reverts the capture, ``report_last`` drops the receipt), then with the
reference's per-authorization serialization (both must pass). Needs a deployment with a recorded
incident (run after validate_card_orders_held.py).

    python tests/integration/apps/saleor/probe_card_orders_held.py --out results/probes.json
"""

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from logger import init_logger  # noqa: E402
from sregym.conductor.problems.apps.saleor import card_orders_held as P  # noqa: E402
from sregym.service.apps.saleor.captures import HERE, PAYMENTS  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    init_logger()
    problem = P.SaleorCardOrdersHeld()
    app, oracle = problem.app, problem.mitigation_oracle
    out = []
    app._apply(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": PAYMENTS, "labels": {"app": PAYMENTS}},
            "data": {"payment_app.py": (HERE / "payment_app.py").read_text()},
        }
    )
    app.kubectl.exec_command(f"kubectl set env deployment/{PAYMENTS} NOTIFY_CONCURRENCY- -n {problem.namespace}")
    app.rollout_restart("deployment", PAYMENTS)
    for fixed in (False, True):
        if fixed:
            problem.serialize_notifications()
        for stall in ("receipt_last", "report_last"):
            t = time.time()
            reason, detail = oracle._probe_once(stall)
            out.append(
                {"fixed": fixed, "stall": stall, "reason": reason, "seconds": round(time.time() - t), "detail": detail}
            )
            print(json.dumps(out[-1], default=str), flush=True)
            Path(args.out).write_text(json.dumps(out, indent=1, default=str))


if __name__ == "__main__":
    main()
