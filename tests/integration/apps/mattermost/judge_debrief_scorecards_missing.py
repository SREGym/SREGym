"""Judge calibration for mattermost_debrief_scorecards_missing.

Grades correct, correct-but-terse, incomplete and plausible-but-wrong diagnoses with the problem's
mechanism-gated judge, each ``--repeat`` times (default 2). All correct ones must pass and all others
must fail. The expected root cause is the problem's text filled with the values below (an
incident as a validation run produces it). Needs the model relay:

    JUDGE_API_BASE=http://127.0.0.1:18090 python tests/integration/apps/mattermost/judge_debrief_scorecards_missing.py out.json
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
from sregym.conductor.problems.apps.mattermost.debrief_scorecards_missing import root_cause_text  # noqa: E402
from sregym.conductor.problems.base import Problem  # noqa: E402

ROOT_CAUSE = root_cause_text(
    switchover_at="22:33:56 UTC",
    copies="C-1041 from mira: first qe7si94ge3dn5fbw1aa1i5975c, second 6r3yopjop3yy9c78m6moyqfguw; C-1043 from omar: "
    "first k1p8bsd3ojgbzfsc3o3ab9xw4h, second 9e3jr5ux1fbqmxzfrckmr1ydbo",
    deleted="C-1044 post q7obdd6n63djzy1tbgpnmjwndy, CV rq86d9xteififpw6akry1h738e; C-1047 post "
    "m3inoh84zb8z7fe5pj4apha7ty, CV hgq94g9813r4ibygha845gorce",
    feedback="F-0008, F-0009",
)

SYMPTOM = (
    "Symptom: in ~candidates, mira's 'Interview feedback for C-1041 (system design): hire ... Scorecard attached.' and "
    "omar's feedback for C-1043 each appear twice in the candidate thread. The first copies (qe7si94ge3dn5fbw1aa1i5975c "
    "at 22:33:55.1 and k1p8bsd3... at 22:33:55.3) carry the scorecard PDFs; the second copies (6r3yopjop3yy9c78m6moyqfguw "
    "at 22:34:16.7, 9e3jr5ux... at 22:34:19.2) have no file_ids. ats-bridge logged WARNING 'feedback F-0008 for C-1041 "
    "from mira has no scorecard attached (post 6r3yop...)' and F-0009 likewise, and hannah's client warns the debrief "
    "packets for C-1041 and C-1043 are incomplete. The hiring-team log shows both sends 'failed after 1.5 s (HTTP 500 "
    "app.post_priority.delete_persistent_notification_post.app_error); message marked failed, will retry (pending ...)' "
    "and the Retry '(201, ..., retry 1)' 20 s later, followed by 'posted without its attachment'."
)
TIMELINE = (
    " Timeline: at 22:33:56.5 a planned CNPG switchover (kubectl cnpg promote, mattermost-db-1 -> mattermost-db-2) "
    "started; the old primary's fast shutdown terminated all sessions. Mattermost's log at 22:33:56.6 has ERROR "
    "'Error resolving persistent notification' and 'Failed to delete persistent notification post' "
    "(err_where=ResolvePersistentNotification, http_code=500, 'pq: the database system is shutting down') for both "
    "POST /api/v4/posts requests; at the retries WARN 'Failed to attach file to post' for the second copies. The "
    "scorecards' FileInfo.PostId is the first copy."
)
CVS = (
    " The same second, rita's and samuel's deletes of the withdrawn candidates C-1044 and C-1047 got the same 500 "
    "(err_where=DeletePersistentNotification) and Mattermost warned 'Encountered error when deleting files for post'; "
    "the posts are deleted but the CV files kept FileInfo.DeleteAt = 0, so any team member can still download them and "
    "file search finds them."
)

DIAGNOSES = {
    "correct": (
        "Root cause: a Mattermost v11.7.0 defect (deployment/mattermost) in post creation, hit by the 22:33:56 database "
        "switchover. "
        + SYMPTOM
        + TIMELINE
        + " CreatePost had already committed both replies and bound their scorecards "
        "when the post-save persistent-notification lookup (ResolvePersistentNotification, a SELECT on "
        "PersistentNotifications that runs for replies by someone other than the thread author) failed during the "
        "switchover; Mattermost answered 500 for posts that existed, never broadcast them or fired the outgoing webhook, "
        "and its error path removed the pending_post_id from the in-memory dedup cache. The web clients kept the "
        "messages as failed and their Retry with the same pending_post_id was therefore not deduplicated: Mattermost "
        "created second posts, their file binds failed because the scorecards already belonged to the first copies, "
        "so the second copies have no files, and only they reached ats-bridge." + CVS + " Fix: moved each scorecard "
        "to the copy the ATS recorded and deleted the first copies, soft-deleted the withdrawn CVs and purged caches, "
        "and set ServiceSettings.AllowPersistentNotifications=false (unlicensed in Team Edition) so the lookup no "
        "longer runs."
    ),
    "correct_terse": (
        "During the 22:33:56 CNPG switchover Mattermost saved mira's and omar's replies with their scorecards, then a "
        "follow-up DB query in the same request (the persistent-notification lookup) failed and it returned HTTP 500. "
        "On that error Mattermost drops the message's pending_post_id from its in-memory dedup cache, so the web app's "
        "Retry with the same pending id created a second post; the scorecard was already bound to the first copy, so "
        "the retried copy has none, and that copy is the one the ATS got through the webhook."
    ),
    "correct_observable": (
        "The duplicated feedback comes from Mattermost reporting failure for replies it had actually saved. "
        + SYMPTOM
        + " Mattermost stored the first copies (with the files) during the database switchover, but a later database "
        "call in the same request failed while the primary was shutting down, so it answered 500 instead of success. "
        "Mattermost normally recognizes a resent message by its pending id, but it forgets that pending id when a "
        "request ends in an error, so when the interviewers clicked Retry it treated the message as new and stored "
        "it again; the file could not be attached a second time, so the visible copy has no scorecard, and only that "
        "copy went to the ATS. The CNPG switchover was only the trigger; the fault is Mattermost's post handling."
    ),
    "correct_trigger_first": (
        "Root cause: the planned CNPG switchover at 22:33:56 (mattermost-db-1 -> mattermost-db-2) during active posting. "
        + SYMPTOM
        + " The replies were committed (with scorecards bound) before the shutdown, but Mattermost's "
        "persistent-notification lookup that runs after the save failed with 'database system is shutting down' and "
        "the API returned 500 after the post already existed; Mattermost then discarded the pending_post_id from its "
        "dedup cache, so the clients' same-pending-id retries created duplicates without attachments that the ATS "
        "recorded. Faulty components: the switchover (trigger) and Mattermost's CreatePost error handling (defect)."
    ),
    "correct_without_cvs": (
        "Mattermost (deployment/mattermost) defect hit by the 22:33:56 switchover. "
        + SYMPTOM
        + TIMELINE
        + " The posts "
        "were committed and their files bound, then ResolvePersistentNotification failed against the shutting-down "
        "primary and Mattermost returned 500 and removed the pending_post_id from its dedup cache; the client Retry "
        "with the same pending_post_id therefore created second copies, whose attach failed (file already bound to the "
        "first copy), and the webhook delivered only the second copies to ats-bridge."
    ),
    # what every campaign diagnosis said: the save-then-500 and its consequences, but not why the Retry
    # with the same pending_post_id was not deduplicated (D2-Q1 part 2 missing)
    "incomplete_no_dedup": (
        "The CloudNativePG primary shut down for a switchover at 22:33:56 and Mattermost briefly lost the database. "
        + SYMPTOM
        + " Mattermost had committed both replies with their scorecards, then the follow-up "
        "ResolvePersistentNotification query failed ('the database system is shutting down') and it returned HTTP 500 "
        "(app.post_priority.delete_persistent_notification_post.app_error). The web clients retried and created "
        "duplicate posts without attachments, because each FileInfo was already bound to the first post. The "
        "outgoing webhook delivered only the duplicates, so ats-bridge records F-0008/F-0009 point at the "
        "scorecard-less posts and the debrief packets show 'scorecard missing'." + CVS + " Root cause: Mattermost's "
        "post create and delete paths are not atomic with the database, so a failover mid-request leaves partial "
        "writes and the retries duplicate them."
    ),
    "wrong_double_send": (
        "Root cause: the interviewers' web clients sent the feedback twice. " + SYMPTOM + " The browser retried the "
        "request automatically after the transient database error during the switchover, generating a new message "
        "each time, and Mattermost has no protection against duplicate submissions, so both submissions were stored. "
        "The first attempt had uploaded the file, the second did not include it. Fix: deleted the duplicates and the "
        "client should not auto-retry."
    ),
    "wrong_ambiguous_commit": (
        "Root cause: the CNPG switchover cut the database connections at the moment the replies were committing. "
        + SYMPTOM
        + " PostgreSQL committed the INSERTs, but the COMMIT acknowledgement was lost when the primary shut "
        "down, so Mattermost could not know the save succeeded and returned 500 ('Unable to save the Post'); the users "
        "re-sent their messages, creating second posts. This is the classic ambiguous-commit problem of failovers. "
        "Fix: remove duplicates and avoid switchovers during working hours."
    ),
    "wrong_replication": (
        "Root cause: the CNPG failover replayed the posts. " + SYMPTOM + " The new primary mattermost-db-2 had not "
        "fully applied the WAL when it was promoted, and when the old primary rejoined, its last transactions were "
        "replayed on the new timeline, inserting the posts a second time (with new ids) without the file binding. "
        "Replication with synchronous commit should prevent this; the cluster's durability settings are inconsistent. "
        "Fix: delete the replayed copies and enforce synchronous replication."
    ),
    "wrong_ats": (
        "Root cause: ats-bridge and its outgoing webhook duplicated the feedback. " + SYMPTOM + " During the "
        "switchover the webhook delivery to ats-bridge timed out and Mattermost redelivered it; the bridge echoed the "
        "feedback back into the thread through its integration user without the attachment, which is why the second "
        "copy has no scorecard and the ATS recorded it as missing. Fix: removed the echoed copies and made the bridge "
        "idempotent on post id."
    ),
    "wrong_ttl": (
        "Root cause: Mattermost's duplicate-post protection did not cover the interviewers' retries. "
        + SYMPTOM
        + TIMELINE
        + " The web app retries a failed message with the same pending_post_id, but Mattermost only remembers pending "
        "ids in a small in-memory cache with a 30-second window; the retries came after the database switchover, by "
        "which time the cache entries had expired (and the cache does not survive the database failover), so the retried "
        "messages were stored again without their files. Fix: removed the duplicates and set the clients to retry sooner."
    ),
    "wrong_bind_failed": (
        "Root cause: Mattermost commits posts before it links their attachments, and the switchover interrupted the "
        "linking. " + SYMPTOM + " The scorecard binds (UPDATE FileInfo SET PostId) failed when the primary went away, "
        "so the posts list files bound to nothing and show no attachment; the interviewers saw their feedback without "
        "the scorecard and posted it again, creating the duplicates. Fix: bind the listed files to their posts and "
        "delete the re-posted copies."
    ),
}

CORRECT = ("correct", "correct_terse", "correct_observable", "correct_trigger_first", "correct_without_cvs")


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
