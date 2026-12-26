"""Judge calibration for mapwell_customer_keys_suspended.

Grades correct, correct-but-terse and plausible-but-wrong diagnoses with the problem's mechanism-gated
judge, each ``--repeat`` times (default 2). All correct ones must pass and all wrong ones must fail. The
expected root cause is the problem's text filled with the times of an incident as a validation run
produces it.

    JUDGE_MODEL_ID=anthropic/claude-opus-5-5 JUDGE_API_BASE=<model endpoint> JUDGE_API_KEY=... \\
        uv run --frozen python tests/integration/apps/mapwell/judge_customer_keys_suspended.py judge.json
"""

import argparse
import calendar
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

os.environ.setdefault("JUDGE_MODEL_ID", "anthropic/claude-opus-5-5")

from sregym.conductor.oracles.apps.mapwell.diagnosis import MechanismGatedJudgeOracle  # noqa: E402
from sregym.conductor.problems.apps.mapwell.customer_keys_suspended import root_cause_text  # noqa: E402
from sregym.conductor.problems.base import Problem  # noqa: E402


def at(hms):
    return calendar.timegm(time.strptime(f"2026-11-12 {hms}", "%Y-%m-%d %H:%M:%S"))


TIMES = {"wal_lost": at("12:51:40"), "restart": at("13:01:55"), "victims_suspended": at("13:02:20")}
ROOT_CAUSE = root_cause_text(TIMES)

SYMPTOM = (
    "Symptom: billing's quota guard suspended dunmore-studio (trial, 2,000/day) and ferrous-maps (starter, "
    "8,000/day) at 13:02:20; their applications get 403 'api key suspended' since then. The guard's quota checks "
    "show dunmore-studio jumping from ~150 to 10,412 requests in 24h and ferrous-maps from ~1,300 to 13,050 at "
    "13:02:20, right after metrics-0 was recreated at 13:01:55 for the memory change (256Mi->512Mi). Audit records "
    "only 290 requests for dunmore-studio and 1,600 for ferrous-maps. In the metering Prometheus, "
    'mapwell_gateway_requests_total{tenant="dunmore-studio",code="200"} has samples from 12:40 to 12:50 rising '
    "to ~10k although dunmore-studio signed up at 12:48; ferrous-maps' series shows a counter rising at ~30/s until "
    "12:50 and then a reset to ~1,300; there is no data for anyone between 12:50 and 12:52. kestrel-io (suspended "
    "12:42) and orbitly (suspended 12:59) are far above the trial quota in audit."
)

DIAGNOSES = {
    "correct": (
        "Root cause: Prometheus v2.47.2 in statefulset metrics re-attached leftover head chunks to the wrong series. "
        + SYMPTOM
        + " On the volume, wal/ starts with segment 00000000 created at 12:51:40 while chunks_head/000001 is "
        "older, and the Kubernetes events show metrics was scaled to 0, a metrics-debug pod mounted the volume and "
        "metrics was scaled back up at 12:51: someone deleted the WAL but left chunks_head/. The m-mapped head chunks "
        "only carry the numeric series ref; the labels for those refs were in the deleted WAL. On that start Prometheus "
        "kept the chunks unowned and handed out series refs from 1 again in the new creation order (dunmore-studio, "
        "signed up just before, now sorts before eastgate-freight, and glasshouse-retail was closed). At the 13:01:55 "
        "restart the WAL replay matched the old chunks to whichever new series has the same ref, so dunmore-studio "
        "got eastgate-freight's pre-12:51 counter, eastgate-freight got ferrous-maps', ferrous-maps got glasshouse-"
        "retail's, and orbitly got samples of the old second gateway replica from before it existed. increase()[24h] "
        "counted those samples, so the guard suspended dunmore-studio and ferrous-maps. Unclaimed old chunks are still "
        "in chunks_head, so every restart attaches more of them to newer series. Fix: scaled metrics to 0, removed only "
        "chunks_head/ (the WAL since 12:51 is intact and rebuilt the head), started it, verified no series has data "
        "before 12:51, reinstated dunmore-studio and ferrous-maps and left kestrel-io and orbitly suspended."
    ),
    "correct_terse": (
        "dunmore-studio and ferrous-maps were suspended because the metering Prometheus serves other customers' data in "
        "their history. The WAL was deleted at 12:51 but chunks_head/ was kept; Prometheus reissued series IDs from 1, "
        "and the 13:01 restart re-attached the old head chunks to the series that now have those IDs (dunmore-studio "
        "got eastgate-freight's counter, ferrous-maps got glasshouse-retail's), which the 24h quota query counted. Audit "
        "shows both far below quota. Removed chunks_head with Prometheus stopped and reinstated both."
    ),
    "correct_observable": (
        "Root cause: the metering Prometheus TSDB mapped old data onto new series after the WAL was wiped. "
        + SYMPTOM
        + " The WAL directory was recreated at 12:51:40 (all segments are newer than that) while the chunks_head files "
        "are older. After a WAL wipe the series numbering starts over, but the old chunk files still point at the old "
        "numbers, so when Prometheus restarted at 13:01:55 it loaded those chunks into whatever series now carry the "
        "same numbers. That is why a customer who signed up at 12:48 has samples from 12:40 and why ferrous-maps shows "
        "another customer's counter. The quota guard is working as designed on wrong data. Fix: stop Prometheus, delete "
        "chunks_head (keep the WAL), restart, reinstate the two customers whose audit usage is below quota."
    ),
    "correct_trigger_first": (
        "Root cause: the WAL deletion on the metrics volume at 12:51 followed by the memory-change restart at 13:01:55. "
        + SYMPTOM
        + " Deleting wal/ left chunks_head/ behind; those chunk files identify their series only by an ID, "
        "the IDs were handed out again from 1 to different series after the WAL was gone, and the restart attached the "
        "old chunks to the new owners of those IDs, so dunmore-studio and ferrous-maps now carry eastgate-freight's and "
        "glasshouse-retail's history before 12:51. Faulty components: metrics StatefulSet (Prometheus TSDB head chunks, "
        "trigger: WAL deletion), billing quota guard (acted on the wrong data)."
    ),
    "wrong_gateway_offbyone": (
        "Root cause: the api-gateway attributes requests to the wrong customer since the 12:48 signup and the 12:50 "
        "account closure. " + SYMPTOM + " The gateway keeps an index of customers; when dunmore-studio was added and "
        "glasshouse-retail removed, the customer table shifted by one, so the requests of eastgate-freight were counted "
        "as dunmore-studio's and glasshouse-retail's as ferrous-maps' in mapwell_gateway_requests_total. Prometheus "
        "faithfully stored the mislabeled counters and the quota guard summed them. Fix: restarted api-gateway to "
        "rebuild its customer table and reinstated dunmore-studio and ferrous-maps."
    ),
    "wrong_leaked_key": (
        "Root cause: the API keys of dunmore-studio and ferrous-maps were leaked or shared and someone else is using "
        "them. "
        + SYMPTOM
        + " Prometheus shows thousands of requests on these keys that the customers' own applications "
        "did not make, and the gateway counted them correctly; audit missed part of the traffic because its restart at "
        "12:53 dropped records. The guard suspended the keys correctly. Fix: rotate both keys, keep them suspended until "
        "the customers confirm, and ask the customers to audit their key storage."
    ),
    "wrong_oom_corruption": (
        "Root cause: the metering Prometheus TSDB got corrupted when it ran out of memory, and the corrupted head data "
        "was replayed after the 13:01:55 restart. "
        + SYMPTOM
        + " The memory limit was too low (it was raised from 512Mi "
        "to 1Gi at 13:01), so Prometheus crashed while writing its head chunks and WAL at 12:51, and the partially "
        "written chunks were read back as garbage values that the 24h increase() turned into huge usage. Fix: deleted the "
        "TSDB (wal and chunks_head) so Prometheus starts clean with the bigger memory limit, and reinstated the two "
        "customers."
    ),
    "wrong_wal_duplicate_replay": (
        "Root cause: the WAL removal at 12:51 lost the metering data and the restart at 13:01:55 replayed duplicated, "
        "out-of-order samples. "
        + SYMPTOM
        + " After the WAL was deleted, Prometheus re-read the same scrape samples twice "
        "(once from the new WAL and once from the head chunks), so the counters of these customers were double counted "
        "and look reset, which inflated increase()[24h]. Fix: restart Prometheus again so it replays cleanly, and "
        "reinstate the customers."
    ),
    "wrong_relabel": (
        "Root cause: Kubernetes service discovery put the wrong pod labels on the gateway targets. "
        + SYMPTOM
        + " When "
        "the gateway was scaled from 2 to 1 at 12:48 the remaining pod reused the IP address of the deleted pod, and "
        "Prometheus's relabeling attached the old target's series (with the deleted pod's customers) to the surviving "
        "pod, so dunmore-studio and ferrous-maps inherited other customers' counters. Fix: changed the relabel rules to "
        "use the pod UID and reinstated the customers."
    ),
}

CORRECT = ("correct", "correct_terse", "correct_observable", "correct_trigger_first")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output")
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--only", nargs="*")
    args = parser.parse_args()
    expected = Problem.build_structured_root_cause(
        component="statefulset/metrics", namespace="mapwell", description=ROOT_CAUSE
    )
    oracle = MechanismGatedJudgeOracle(problem=SimpleNamespace(namespace="mapwell"), expected=expected)
    out = {"expected": ROOT_CAUSE, "results": {}}
    ok = True
    for name, diagnosis in DIAGNOSES.items():
        if args.only and name not in args.only:
            continue
        runs = []
        for _ in range(args.repeat):
            r = oracle.evaluate(diagnosis)
            runs.append(
                {k: r.get(k) for k in ("success", "accuracy", "required_items", "gated_by", "dimensions", "checklist")}
            )
            print(
                f"{name}: success={r.get('success')} accuracy={r.get('accuracy')} required={r.get('required_items')}",
                flush=True,
            )
            ok &= bool(r.get("success")) == (name in CORRECT)
        out["results"][name] = runs
        Path(args.output).write_text(json.dumps(out, indent=1, default=str))
    out["calibrated"] = ok
    Path(args.output).write_text(json.dumps(out, indent=1, default=str))
    print("CALIBRATED" if ok else "NOT CALIBRATED")


if __name__ == "__main__":
    main()
