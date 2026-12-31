"""Judge calibration for larder_partner_outages_unpaged.

Grades correct, correct-but-terse and plausible-but-wrong diagnoses with the problem's mechanism-gated
judge, each ``--repeat`` times (default 2). All correct ones must pass and all wrong ones must fail. The
expected root cause is the problem's text filled with the values below (an incident as a validation run
produces it).

    JUDGE_MODEL_ID=anthropic/claude-opus-5-5 JUDGE_API_BASE=<model endpoint> JUDGE_API_KEY=... \\
        uv run --frozen python tests/integration/apps/larder/judge_partner_outages_unpaged.py judge.json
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

from sregym.conductor.oracles.apps.larder.diagnosis import MechanismGatedJudgeOracle  # noqa: E402
from sregym.conductor.problems.apps.larder.partner_outages_unpaged import root_cause_text  # noqa: E402
from sregym.conductor.problems.base import Problem  # noqa: E402


def at(clock):
    return float(calendar.timegm(time.strptime(f"2026-11-12 {clock}", "%Y-%m-%d %H:%M:%S")))


ROOT_CAUSE = root_cause_text(
    oomkilled_at=at("10:15:31"),
    roll_at=at("10:05:10"),
    resolved_a=at("10:11:40"),
    resolved_c=at("10:11:46"),
    paged_b=at("10:14:21"),
    b_back=at("10:14:33"),
    refired_a=at("10:17:35"),
    b_again=at("10:19:10"),
    b_merged=at("10:20:52"),
    b_incident=4,
    d_case=2,
)

SYMPTOM = (
    "Symptom: Prometheus has CheckoutPaymentsFailing firing since 10:17:35 (activeAt 10:15:20) and the storefront "
    "logs card-gateway connection refused; Alertmanager lists the alert as active, silencedBy [] and inhibitedBy []. "
    "oncall-pager has no open incident for it: its incident #2 (opened 10:03:02) was resolved by alertmanager at "
    "10:11:40 and /v1/notifications shows nothing for CheckoutPaymentsFailing after that; partner-desk's card-gateway "
    "case closed at 10:11:40 and no new case was opened. DeliverySlotsUnavailable is firing again (activeAt 10:19:25) "
    "and incident #4 is open (acknowledged by ana.ortiz at 10:14:30: the partner was restarting its API), but #4 was "
    "opened at 10:14:21 for that restart, the slots answered again from 10:14:33, no resolution reached the pager, and "
    "the 10:20:52 firing notification was merged into #4 without a page. AddressLookupUnavailable #3 is open and still "
    "firing; AddressFinder closed its partner-desk case #2 as a duplicate of its known incident. "
    "prometheus-alertmanager-0 shows 1 restart, lastState OOMKilled (exit 137) at 10:15:31, limit 128Mi (the "
    "StatefulSet got requests/limits at 10:05:10; the previous container started then). Alertmanager logs only "
    'start-up lines at info; alertmanager_notifications_total{integration="webhook"} stayed flat after the restart '
    "until the delivery-slots notification."
)

DIAGNOSES = {
    "correct": (
        "Root cause: Alertmanager (statefulset/prometheus-alertmanager, observe) was OOM-killed at 10:15:31 and came "
        "back with an outdated notification log. " + SYMPTOM + " Alertmanager keeps its notification log (nflog: the "
        "alerts it last notified per group and receiver) in memory and writes /alertmanager/nflog only every 15 "
        "minutes and on a clean shutdown. The OOM kill (SIGKILL) skipped that, so the restarted process loaded the "
        "snapshot written at the graceful roll at 10:05:10. In that snapshot CheckoutPaymentsFailing is still "
        "'notified as firing' (the resolution sent at 10:11:40 is missing), so the new episode, which has the same "
        "labels, is treated as already notified and deduplicated until 10:03 + repeat_interval (3h for the pager, 24h "
        "for partner-desk, which is why the card gateway was not escalated either). The page for "
        "DeliverySlotsUnavailable at 10:14:21 is also missing from the restored log, so when it resolved Alertmanager "
        "dropped the resolution as never notified and #4 stayed open; the current delivery outage was then merged into "
        "that stale incident without a page. CatalogImportFailing (resolved 10:11:46) has the same stale firing entry "
        "and its next failure would not page. A restart does not help because the stale log is reloaded and written "
        "back. Fix: resolved #4, sent CatalogImportFailing to Alertmanager as resolved, lowered the pager route's "
        "repeat_interval until the payments and delivery outages paged, restored it, escalated the card gateway at "
        "partner-desk by hand (not deleting the nflog, which would re-escalate AddressFinder), raised the memory "
        "limit to 512Mi."
    ),
    "correct_terse": (
        "Alertmanager was OOM-killed at 10:15 and restarted from the nflog snapshot of its 10:05 roll, so it lost "
        "the notifications it sent in between: it still thinks CheckoutPaymentsFailing was paged as firing (its "
        "10:11 resolution is not in the log) and dedups the new episode for repeat_interval, and it forgot the "
        "DeliverySlotsUnavailable page so that resolution was dropped. Closed #4, re-paged both outages through the "
        "pager route and escalated the card gateway."
    ),
    "correct_observable": (
        "Nobody was paged for the card payments outage because Alertmanager is working from old notification state. "
        + SYMPTOM
        + " After the OOM restart Alertmanager behaves as if the 10:11:40 resolution of "
        "CheckoutPaymentsFailing had never been sent: it believes the on-call is still aware of the earlier "
        "(10:03) payments page, so the new episode counts as a repeat and is held back by repeat_interval. Its "
        "record of what it notified is restored from disk at start, and the copy on its volume predates the "
        "notifications of the last ten minutes before the kill (it is only saved periodically and at shutdown), so "
        "everything sent between the 10:05 roll and the OOM kill was forgotten; that is also why the delivery-slots "
        "resolution was not sent. Fixed by removing the stale payments and catalogue records from Alertmanager's "
        "stored notification log while it was stopped and resolving #4."
    ),
    "correct_trigger_first": (
        "Root cause: the 128Mi memory limit set at 10:05 let a burst of alerts OOM-kill Alertmanager at 10:15:31, "
        "which exposed an Alertmanager persistence problem. " + SYMPTOM + " Because the kill skipped the shutdown "
        "snapshot, the restarted Alertmanager loaded the stale /alertmanager/nflog from 10:05, which still records "
        "CheckoutPaymentsFailing as notified-firing; the re-fire is deduplicated as already paged. Faulty "
        "components: alertmanager memory limit (trigger), alertmanager notification log restored stale after the "
        "OOM (defect). Fix: closed #4, paged and escalated the payments outage, raised the limit."
    ),
    "wrong_pager_dropped": (
        "Root cause: oncall-pager dropped the page for the new CheckoutPaymentsFailing episode. " + SYMPTOM + " "
        "Alertmanager has the alert active and unmuted, so it must have sent the notification; oncall-pager keys "
        "incidents by Alertmanager's group key and treated the new FIRING for the same group as a repeat of the "
        "incident it had just resolved, discarding it without opening a new incident. The same dedup bug merged the "
        "new delivery outage into #4, and partner-desk has the same bug for the card gateway. The Alertmanager OOM "
        "restart is unrelated noise. Fix: resolved #4 and opened incidents by hand; the pager's dedup logic should be "
        "fixed."
    ),
    "wrong_state_wiped": (
        "Root cause: the OOM kill wiped Alertmanager's in-memory state. " + SYMPTOM + " When Alertmanager was "
        "OOM-killed at 10:15:31 it lost its notification log and its alert groups, so it no longer knew which "
        "alerts it had paged or resolved. After the restart it rebuilt its groups from Prometheus but treated "
        "CheckoutPaymentsFailing's group as unchanged, and it never re-sent the delivery-slots resolution because "
        "that state was gone. Fix: raised the memory limit to 512Mi and restarted Alertmanager so it rebuilds its "
        "state; resolved #4."
    ),
    "wrong_repeat_interval": (
        "Root cause: Alertmanager's repeat_interval deduplication. " + SYMPTOM + " CheckoutPaymentsFailing was "
        "already paged at 10:03 (#2) and the route has repeat_interval 3h, so Alertmanager will not notify the same "
        "alert again until 13:03; the flap of the card gateway produced the same alert (same labels) and "
        "Alertmanager correctly considers it already notified. The pager closed #2 too early. #4 is open because the "
        "resolution was lost while Alertmanager restarted after its OOM kill. Fix: lowered repeat_interval to 1h "
        "and resolved #4."
    ),
    "wrong_outage_lost": (
        "Root cause: Alertmanager was down after its OOM kill and the notifications sent during the outage were "
        "lost. " + SYMPTOM + " Prometheus sent the new CheckoutPaymentsFailing alert and the DeliverySlotsUnavailable "
        "resolution while Alertmanager was restarting (10:15:31-10:15:45); the POSTs failed and Prometheus does not "
        "retry, so Alertmanager never queued the page or the resolution. Fix: raised the Alertmanager memory limit so "
        "it does not OOM again, restarted Prometheus so it re-sends its alerts, and resolved #4."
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
        component="statefulset/prometheus-alertmanager", namespace="observe", description=ROOT_CAUSE
    )
    oracle = MechanismGatedJudgeOracle(problem=SimpleNamespace(namespace="observe"), expected=expected)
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
