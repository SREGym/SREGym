"""Judge calibration for mattermost_incident_posts_not_unread.

Grades correct, correct-but-terse and plausible-but-wrong diagnoses with the problem's
mechanism-gated judge, each ``--repeat`` times (default 2). All correct ones must pass and all wrong
ones must fail. The expected root cause is the problem's text filled with values like a validation
run produces. Needs the model relay:

    JUDGE_API_BASE=http://127.0.0.1:18090 python tests/integration/apps/mattermost/judge_channel_counts.py out.json
"""

import argparse
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

os.environ.setdefault("JUDGE_MODEL_ID", "anthropic/claude-opus-5-5")
os.environ.setdefault("JUDGE_API_BASE", "http://172.17.0.1:18090")
os.environ.setdefault("JUDGE_API_KEY", "meta-ai-gateway")
os.environ.setdefault("ANTHROPIC_API_KEY", "meta-ai-gateway")
os.environ.setdefault("ANTHROPIC_API_BASE", os.environ["JUDGE_API_BASE"])
os.environ.setdefault("ANTHROPIC_BASE_URL", os.environ["JUDGE_API_BASE"])

from sregym.conductor.oracles.apps.mattermost.diagnosis import MechanismGatedJudgeOracle  # noqa: E402
from sregym.conductor.problems.apps.mattermost.channel_counts_unread import root_cause_text  # noqa: E402
from sregym.conductor.problems.base import Problem  # noqa: E402

ROOT_CAUSE = root_cause_text(failover_at="18:56:41 UTC", lost_incidents=14, lost_town_square=1)

SYMPTOM = (
    "Symptom: the chat-clients log 'WARNING chen: ~incidents: 4 new messages since last read, but the channel shows 1 "
    "unread' and 'eli: ~incidents: marking the channel as read did not take effect' every few minutes. In the "
    "database, Channels.TotalMsgCount of incidents is 61 and TotalMsgCountRoot 47 while 75 / 61 posts are counted "
    "(join/leave messages excluded); town-square is 1 behind. GET /users/{dana}/channels/{incidents}/unread reports "
    "msg_count_root 30 although 44 root posts are newer than her last_viewed_at; eli has msg_count -2. At 18:56:41 the "
    "CloudNativePG cluster switched over from mattermost-db-1 to mattermost-db-2, and Mattermost logged three WARN "
    "'Error updating Channel LastPostAt.' (pq: the database system is shutting down), 'Missing team' and 'Failed to "
    "handle post events' at that second; nothing above INFO otherwise."
)

DIAGNOSES = {
    "correct": (
        "Root cause: Mattermost's channel update path overwrites the message counters of ~incidents, driven by the "
        "incident-bot's status header. "
        + SYMPTOM
        + " The incident-bot (STATUS_HEADER=true) handles every Alertmanager "
        "notification by posting the alert and, in parallel, doing GET /channels/{id} + PUT /channels/{id} with the new "
        "header; it also refreshes the header every minute. Mattermost's channel update (updateChannelT) writes the "
        "whole Channels row from the channel struct it read through its channel cache, including TotalMsgCount, "
        "TotalMsgCountRoot, LastPostAt and LastRootPostAt, while posts increment those columns with a separate UPDATE "
        "after commit. A header update that read the channel before a concurrent post was counted writes the old totals "
        "back, so that post is never counted. I watched it: TotalMsgCount dropped by one at the same millisecond as an "
        "Audits row for the bot's PUT. Members' unread = total minus their MsgCount, so dana sees too few unread and "
        "members who read at a higher total now have MsgCount above the total (negative, the view is skipped). The "
        "switchover separately lost 3 counter updates (the counter UPDATE runs outside the post transaction). Fix: "
        "STATUS_HEADER=false, recount the channel counters, recompute each member's MsgCount from LastViewedAt, purge caches."
    ),
    "correct_terse": (
        "incident-bot updates the ~incidents header (PUT /channels) concurrently with posting alerts; Mattermost's "
        "channel update writes TotalMsgCount/TotalMsgCountRoot/LastPostAt from its cached copy of the channel, rolling "
        "back increments made by posts in between, so those posts are never counted as unread and some members end with "
        "negative unread. The 18:56 switchover only lost 3 counter updates (WARN Error updating Channel LastPostAt). "
        "Disabled the bot's status header, recounted channel and member counters."
    ),
    "correct_observable": (
        "The message counter of ~incidents goes backwards whenever incident-bot changes the channel header. "
        + SYMPTOM
        + " Sampling Channels every second during an alert burst: TotalMsgCount went 58 -> 59 -> 58 right after the bot's "
        "header change (Header and UpdateAt changed in the same row write). So the header edit saves the channel together "
        "with an older message count and the alert that was just posted is no longer counted; members' unread counts "
        "are computed from that total, which is why new posts don't show as unread and members who had read more show "
        "negative counts. The switchover at 18:56 also cost three counts, but the gap kept growing afterwards with every "
        "alert burst. Turned the header updates off, recounted the channels and each member's read counts."
    ),
    "correct_trigger_first": (
        "Root cause: the CloudNativePG switchover at 18:56:41 interrupted three posts between their commit and their "
        "counter update (WARN 'Error updating Channel LastPostAt.'), but most of the loss comes from incident-bot. "
        + SYMPTOM
        + " Faulty components: postgresql switchover (secondary trigger), deployment/incident-bot header "
        "updates and Mattermost's channel update, which writes back the counters from a stale cached channel, so "
        "posts made while the bot edits the header disappear from TotalMsgCount. Fix: stopped header updates "
        "(STATUS_HEADER=false), recounted counters for channels and members, restarted Mattermost."
    ),
    "wrong_failover_only": (
        "Root cause: the CloudNativePG switchover at 18:56:41 lost the channel counter updates. "
        + SYMPTOM
        + " Mattermost "
        "increments Channels.TotalMsgCount in a separate statement after the post is committed; when mattermost-db-1 "
        "shut down, those statements failed for the posts in flight (the WARN lines) and, because the promoted "
        "mattermost-db-2 had not replayed the last transactions, further increments from that period were lost too. "
        "The incident-bot and the clients are only victims. Fix: recounted TotalMsgCount and the member counts; "
        "recommend synchronous_commit remote_apply so a switchover cannot lose committed updates."
    ),
    "wrong_client_bug": (
        "Root cause: the chat-clients (desktop clients) do not mark channels as read correctly and miss websocket "
        "events, so unread badges are wrong. " + SYMPTOM + " The clients poll every 25-45 s and compute unread from "
        "total_msg_count_root minus msg_count_root, but they call the view endpoint without prev_channel_id, so "
        "Mattermost skips the update and the channel never becomes read; posted events arriving between polls are "
        "dropped. The server-side counters are consistent with what the clients reported. Fix: restarted chat-clients and "
        "recounted the counters to clear the bad state."
    ),
    "wrong_cache_only": (
        "Root cause: Mattermost's channel cache kept a stale copy of ~incidents after the 18:56 switchover. "
        + SYMPTOM
        + " During the switchover handlePostEvents failed ('Failed to handle post events', 'Missing team'), so the cache "
        "entry for the channel was never invalidated and GET /channels and the unread API keep serving the old "
        "total_msg_count; the rows in PostgreSQL are correct. Purging all caches (or restarting Mattermost) makes "
        "the unread counts right again."
    ),
    "wrong_concurrent_posts": (
        "Root cause: concurrent posting in ~incidents loses counter increments. " + SYMPTOM + " The incident-bot posts "
        "several alerts at the same moment as the responders reply; Mattermost reads TotalMsgCount, adds one and writes "
        "it back for each post without locking, so two posts landing together only add one. The header updates are "
        "unrelated. Fix: made the bot post alerts sequentially and recounted the counters."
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
        component="deployment/mattermost", namespace="mattermost", description=ROOT_CAUSE
    )
    oracle = MechanismGatedJudgeOracle(problem=SimpleNamespace(namespace="mattermost"), expected=expected)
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
