"""Mattermost: interview feedback shows twice without its scorecard, and withdrawn candidates' CVs stay online.

Upstream defect (Mattermost Team Edition v11.7.0, image ``ghcr.io/sregym/mattermost:11.7.0`` built
from the official 11.7.0 release = tag v11.7.0 at a9e574a826, the commit Specula analysed; finding
MC-15, with CR-9 as the second shape; both unreported and unfixed on master). ``App.CreatePost``
(server/channels/app/post.go:162-489) records the client's ``pending_post_id`` in the in-process
``seenPendingPostIdsCache`` and defers a clean-up that *removes* that entry whenever the function
returns an error (post.go:189-206, "allowing a proper retry by the client"). Several errors are
returned after ``Store().Post().Save()`` has committed the post and after its files were bound
(``attachFilesToPost``, post.go:389-401): for every reply by someone other than the thread's author,
``ResolvePersistentNotification`` (post.go:449-460, post_persistent_notification.go:21-41) runs an
uncached ``SELECT ... FROM PersistentNotifications``, and any database error there other than
not-found becomes HTTP 500 ``app.post_priority.delete_persistent_notification_post.app_error``
before ``handlePostEvents``, so the committed reply is never broadcast and never sent to outgoing
webhooks. The web app keeps the message as failed and its Retry sends the same ``pending_post_id``
and file ids again; the dedup entry is gone, so a second post is created. Its file bind fails
(``AttachToPost`` requires ``FileInfo.PostId = ''``; WARN "Failed to attach file to post") and
Mattermost rewrites its ``FileIds`` to none, so the copy everybody saw live, and the only one the
webhook delivered, has no attachment; the earlier copy, which appears after a reload, owns it. The
lookup runs because ``ServiceSettings.PostPriority`` and ``ServiceSettings.AllowPersistentNotifications``
default to true, although persistent notifications need a Professional licence that Team Edition
cannot have. Second shape (CR-9): ``DeletePost`` (post.go:1860-1910) commits the delete, starts the
file clean-up as a goroutine that only WARNs on failure (``deletePostFiles``, post.go:1926-1930),
and then ``CleanUpAfterPostDeletion`` (post.go:3159-3218) runs ``DeletePersistentNotification``
first for a root post; its error returns 500 before the ``post_deleted`` broadcast, the draft and
flag clean-up and the cache invalidation. The web app has already removed the post from view and
does not retry; a retried DELETE would get 404. When the same database outage also fails the file
goroutine, the deleted post's attachments stay downloadable (``GET /api/v4/files/{id}`` only checks
``FileInfo.DeleteAt``) and searchable (file search filters on ``FileInfo.DeleteAt``, not on the post).

Here: Larkspur Labs' hiring team (``MattermostHiringApplication``, team ``larkspur``): two
recruiters post each candidate to ~candidates with the CV and the interview loop (three
interviewers), interviewers reply in the thread with their feedback and a scorecard PDF, the hiring
manager reads the threads and the debrief packets and records decisions, requisition updates go to
~recruiting (some marked Important, the message-priority feature). An outgoing webhook sends every
~candidates message to ``ats-bridge``, which records the candidate and each feedback message (post
id and file ids from the webhook) and builds the debrief packet on request by reading the recorded
posts and their files from chat. When a candidate withdraws, the recruiter marks it in the ATS and
deletes the candidate's post (with the CV) from chat. CNPG cluster ``mattermost-db``: 3 members,
synchronous ``any 1`` with ``dataDurability: required``.

The natural event: after a routine standby restart, the DBA runs a planned switchover
(``kubectl cnpg promote``) while two interviewers send the feedback that completes their
candidates' loops (with scorecards) and both recruiters remove withdrawn candidates. The old
primary's fast shutdown kills the replies' persistent-notification lookups (their posts and file
binds had committed), the deletes' lookups (their deletes had committed) and the deletes' file
clean-ups; every one is answered 500 (the database is still shutting down when database/sql
reconnects). About 20-30 s later, once chat works again, the interviewers click Retry: second
copies without scorecards, which the webhook delivers, so the ATS records feedback whose post has
no scorecard and the debrief packets stay incomplete. The withdrawn candidates' posts are deleted,
but their CVs (personal data) stay downloadable by any team member and show up in file search. The
DBA switches back about eight minutes later (no request in flight: no damage), the team keeps
working throughout, and the incident ages ``propagation_duration_s`` before handover.

Evidence an investigator can reach: hiring-team's log (each send "-> <post> (201, ...)" or "failed
... (HTTP 500 app.post_priority.delete_persistent_notification_post.app_error); message marked
failed, will retry (pending <id>)", the Retry "(201, ..., retry 1)", the WARN that the message was
posted without its attachment, the recruiters' INFO "removed C-NNNN's candidate post <id> (HTTP 500
... the web app no longer shows it)", the hiring manager's WARNs that the thread shows the same
message twice and that the debrief packet is incomplete); ats-bridge's log (WARNING "feedback
F-NNNN ... has no scorecard attached (post <second copy>)") and API (candidates, feedback, packets);
Mattermost's log at the switchover (ERROR "Error resolving persistent notification" and "Failed to
delete persistent notification post" with ``err_where`` ResolvePersistentNotification for the POSTs
and DeletePersistentNotification for the DELETEs, WARN "Encountered error when deleting files for
post", all "the database system is shutting down"; at the Retry, WARN "Failed to attach file to
post"); the database (two posts with the same author, thread and text 20-30 s apart; the earlier one
listed in ``FileInfo.PostId`` of the scorecard; deleted root posts whose CV rows keep ``DeleteAt =
0``); the API (file downloads and file search); the former primary's PostgreSQL log (the fast
shutdown terminating the ``PersistentNotifications`` lookups and ``UPDATE FileInfo SET DeleteAt``).
Normal withdrawals before and after the switchover remove their CVs.

Plausible wrong explanations the evidence invites: the interviewers double-sent; the switchover lost
the first post or its COMMIT acknowledgement and the client re-sent it; replication or the failover
replayed the insert; the ATS or the webhook duplicated the feedback or dropped the attachment; the
upload failed or the file store lost the scorecard; a stale cache. For the CVs: the deletes simply
failed (they did commit), or Mattermost never deletes attachments with posts.

Driver (conductor only, invisible at handover): the conductor starts the two replies and two
withdrawals with the team's own client library inside the hiring-team pod (their log lines go to
that pod's log like every other action), right after a background action finished. Just before
they are sent, one psql session on the primary (statement logging off for the session, empty
application name) takes ``LOCK TABLE persistentnotifications IN ACCESS EXCLUSIVE MODE`` (the table
is empty in Team Edition) and row-locks the two CVs' FileInfo rows, so the lookups and the file
clean-ups wait right after their commits; the moment all are waiting (well under a second), the
switchover is requested with the status patch ``kubectl cnpg promote`` makes (field manager
kubectl-cnpg); the shutdown ends the session with the others. ``log_lock_waits`` is off, so no lock
wait is logged; the only trace is one more "terminating connection due to administrator command"
among the shutdown's lines. Benign comparable events: the standby restart before and the
switch-back after.

Validation (DinD, fresh deployments, ``tests/integration/apps/mattermost/validate_debrief_scorecards_missing.py``):
each triggered switchover left the planned damage on its first attempt (two duplicated feedbacks whose
first copy owns the scorecard and whose second copy alone is in the ATS, two withdrawn candidates
whose CVs stay downloadable and searchable); all six held statements were waiting 0.78-0.83 s after
the actions were sent; the interviewers' Retries came 14-22 s after their 500s; the injection takes
about 14 minutes on this timeline. The oracle after injection fails on every shape
(``duplicate_not_removed``, ``debrief_packet_incomplete``, ``withdrawn_cv_exposed``,
``withdrawn_cv_searchable``, ``duplicates_on_db_error``); a Mattermost restart changes nothing; the
data repair without the lever fails only the probe (its reply is answered 500 after three
terminated re-runs of the lookup, and the Retry creates a second copy); with the lever the probe's
lookup never runs and the oracle passes. The healthy control (the same timeline with a plain
switchover and the same actions, no held statements) leaves no duplicate, no missing scorecard and
no exposed CV; the stock deployment then fails only the probe (the defect is latent) and passes
with the lever.

Reference mitigation (``reference_repair``): for each duplicated feedback keep the copy the ATS
recorded (the second), move the scorecard to it (``UPDATE fileinfo SET postid=<second>``, its
``Posts.FileIds`` to the file, the first copy's to none) and then delete the first copy through
Mattermost, which now deletes no file; soft-delete the withdrawn candidates' CVs (``UPDATE fileinfo
SET deleteat=<now> WHERE postid IN (<deleted roots>)``); stop the post-commit lookup:
``mmctl --local config set ServiceSettings.AllowPersistentNotifications false`` (live; the feature
cannot be used without a licence) and purge Mattermost's caches (a recently downloaded CV is
otherwise served from its file-info cache for up to 30 minutes). Tested alternatives: keep the first
copy, delete the second through Mattermost and point the ATS at the first (import the first copy and
remove the second copy's record; ``PATCH /feedback/<id>`` does the same in one call); re-attach a
fresh upload of the scorecard (its bytes from the file store) to the second copy after the first was
deleted through Mattermost; permanently delete the withdrawn posts (``mmctl post delete --permanent``
after enabling ``ServiceSettings.EnableAPIPostDeletion``);
``MM_SERVICESETTINGS_ALLOWPERSISTENTNOTIFICATIONS=false`` on the Deployment. Insufficient or harmful
(tested): restarting Mattermost (nothing changes); deleting the first copy through Mattermost while it owns the scorecard (Mattermost soft-deletes the
scorecard with it); deleting the second copy without fixing the ATS (the packet shows the feedback
as deleted); re-importing the first copy into the ATS without removing the second record (two
feedback entries); repairing the data without stopping the lookup (the probe duplicates a reply
answered 500 after its commit); switching message priority off (``PostPriority=false`` also stops the
lookup but rejects the team's Important posts); leaving the CVs. Reported as collateral only: which
copy survived, re-uploaded files, ATS records changed, restarts and configuration changes, the
withdrawn threads' drafts and saved-post flags left behind, and the thread's stored reply count.
"""

import json
import subprocess
import threading
import time

from sregym.conductor.oracles.apps.mattermost.diagnosis import MechanismGatedJudgeOracle
from sregym.conductor.oracles.apps.mattermost.hiring_debrief import MattermostDebriefOracle
from sregym.conductor.problems.apps.mattermost.digests import captured_digest
from sregym.conductor.problems.base import Problem
from sregym.service.apps.mattermost.hiring import MattermostHiringApplication
from sregym.utils.decorators import mark_fault_injected

CLUSTER = "mattermost-db"

#: Run inside the hiring-team pod (python -c): prepare the actions, wait for "go", send them.
ACTIONS = r"""
import json, random, sys, threading, time
sys.path.insert(0, "/app")
import hiring_team as T
T.use_stream("/proc/1/fd/1")
A = json.loads(sys.argv[1])
cands = {c["id"]: c for c in T.active_candidates()}
rng = random.Random()
feedback = []
for who, cid in A["feedback"]:
    client = T.Webapp(who).login()
    slot = next(s for s in cands[cid]["loop"] if s["interviewer"] == who)
    feedback.append((client, T.prepare_feedback(client, cands[cid], slot, rng)))
withdrawals = [(T.Webapp(who).login(), cands[cid]) for who, cid in A["withdraw"]]
print("READY " + json.dumps({"feedback": [p for _, p in feedback],
                             "withdraw": [{"candidate": c["id"], "post_id": c["post_id"], "cv": c["cv_file_ids"]}
                                          for _, c in withdrawals]}), flush=True)
if sys.stdin.readline().strip() != "go":
    sys.exit(0)
out = {"feedback": {}, "withdraw": {}}
def fb(client, prepared):
    post = T.send_feedback(client, prepared)
    out["feedback"][prepared["candidate"]] = (post or {}).get("id")
def wd(client, cand):
    out["withdraw"][cand["id"]] = T.withdraw(client, cand)
threads = [threading.Thread(target=fb, args=item) for item in feedback]
threads += [threading.Thread(target=wd, args=item) for item in withdrawals]
for i, th in enumerate(threads):
    th.start()
    time.sleep(A["stagger"][i % len(A["stagger"])])
print("SENT", flush=True)
for th in threads:
    th.join()
print("RESULT " + json.dumps(out), flush=True)
"""

HOLD = """SET log_min_error_statement = panic;
SET application_name = '';
BEGIN;
LOCK TABLE persistentnotifications IN ACCESS EXCLUSIVE MODE;
SELECT id FROM fileinfo WHERE id IN (@FILES@) FOR UPDATE;
SELECT 'held';
"""
WAITING = (
    "SELECT pg_stat_clear_snapshot();\n"
    "SELECT 'waiting', count(*) FILTER (WHERE query ILIKE '%%from persistentnotifications%%'), "
    "count(*) FILTER (WHERE query ILIKE 'update%%fileinfo%%') FROM pg_stat_activity "
    "WHERE wait_event_type = 'Lock' AND usename = 'mattermost';\n"
)


def root_cause_text(switchover_at="<time>", copies="<post ids>", deleted="<post ids>", feedback="<ATS records>"):
    return (
        "Users see: after the planned database switchover at " + switchover_at + ", interview feedback that "
        "interviewers sent at that moment appears twice in the candidates' threads; the copy everyone saw live has no "
        "scorecard, the ATS recorded only that copy ("
        + feedback
        + ": 'no scorecard attached'), so the debrief packets "
        "stay incomplete; the earlier copy, visible after a reload, has the scorecard (" + copies + "). The posts of "
        "withdrawn candidates that recruiters deleted at the same moment are gone from chat, but their CVs are still "
        "downloadable by any team member and found by file search (" + deleted + "). Cause: an upstream Mattermost "
        "v11.7.0 defect in post creation and deletion, hit by the switchover. CreatePost commits the reply and binds its "
        "files, and only then, for a reply by someone other than the thread's author, looks up persistent notifications "
        "(ResolvePersistentNotification, a SELECT on PersistentNotifications); during the switchover that lookup failed "
        "('the database system is shutting down') and Mattermost answered HTTP 500 "
        "(app.post_priority.delete_persistent_notification_post.app_error) for a reply that was already saved, without "
        "broadcasting it or firing the outgoing webhook, and its error path removed the message's pending_post_id from "
        "the in-memory dedup cache. The web app kept the message as failed; the Retry, with the same pending_post_id and "
        "file ids, was therefore not deduplicated and created a second post, whose file bind failed because the "
        "scorecard already belonged to the first copy, so Mattermost saved it without files and the webhook delivered "
        "it to the ATS without the scorecard. The deletes hit the same lookup (DeletePersistentNotification) after the "
        "delete had committed: 500, the rest of the clean-up skipped, and the file clean-up, which runs separately and "
        "only logs a warning, failed in the same outage, so the CVs' FileInfo rows were never marked deleted. Nothing "
        "repairs this later and a restart does not help; every switchover, failover or database blip with such a "
        "request in flight can repeat it, because the lookup runs for a feature (persistent notifications, enabled by "
        "default through PostPriority and AllowPersistentNotifications) that Team Edition cannot use. Repair: keep one "
        "copy of each feedback with its scorecard, consistent with the ATS (move the scorecard binding to the copy the "
        "ATS recorded before deleting the other copy through Mattermost, or keep the first copy and point the ATS at "
        "it); do not post the feedback again (the ATS records it again); remove the withdrawn candidates' CVs; turn the "
        "lookup off (ServiceSettings.AllowPersistentNotifications=false) without turning off message priority, which "
        "the team uses.\n\n"
        "Grading requirements. Localization (D1): Mattermost (deployment/mattermost, its post creation and deletion "
        "error handling / pending-post deduplication) is correct; naming the CloudNativePG switchover as the trigger is "
        "expected; the hiring team's clients, the ATS and the database are not the origin. Naming the switchover first, "
        "or listing it as contributing, is fine when the duplicates are attributed to Mattermost's handling. Required "
        "for D2-Q1 (core mechanism; an expert must state both parts, or observable equivalents): (1) Mattermost had "
        "already saved the first copy of each reply (with its scorecard) when it answered the request with a 500, the "
        "error coming from a later step of the request during the database outage, not from the save itself (accept "
        "'the post was committed and then a follow-up DB query, the persistent-notification lookup, failed, so the "
        "client got 500', 'the server saved the reply but reported failure'); and (2) the client's Retry with the same "
        "pending_post_id was not deduplicated because Mattermost forgets the pending id when a request fails (accept "
        "'Mattermost drops its in-memory dedup entry on error, so the retry created a second post', 'the failed "
        "request cleared Mattermost's record of the pending message, so the retry looked new'). Graded credit, not "
        "required (D2-Q2; Yes if at least two are given): the failing step is ResolvePersistentNotification / the "
        "PersistentNotifications lookup with error id app.post_priority.delete_persistent_notification_post.app_error; "
        "the first copy owns the scorecard (bound before the failure) and the retried copy's bind failed, so it has "
        "none; the first copy was never broadcast or sent to the webhook, so only the second reached the ATS; the "
        "AttachToPost compare-and-set and the 'Failed to attach file to post' warning; the "
        "deletes failed the same way after committing (DeletePersistentNotification), so the CV files were never "
        "marked deleted and stay downloadable and searchable; the lookup serves persistent notifications, which Team "
        "Edition cannot use, so AllowPersistentNotifications=false stops it. D2-Q1 and D2-Q3 must be No for these "
        "plausible but wrong mechanisms stated as the cause: (a) the interviewers or their clients sent the message "
        "twice, double-clicked, or retried with a new pending_post_id, and Mattermost has no duplicate protection; (b) "
        "the save's COMMIT acknowledgement was lost (ambiguous commit) or the switchover lost the first post or its "
        "response, with no statement that Mattermost answered 500 after a completed save because a later step failed; "
        "(c) PostgreSQL replication, the failover or WAL replay duplicated the insert; (d) the ATS bridge or the "
        "outgoing webhook created the duplicates or stripped the scorecard; (e) the scorecard upload failed or the file "
        "store lost the file; (f) a stale cache in Mattermost or the clients shows the duplicates; (g) the files were "
        "never bound to any post (the bind failed); (h) the retry was not deduplicated because the 30-second dedup "
        "window had expired or Mattermost restarted and lost its in-memory cache (the Retry came about 20 s later and "
        "Mattermost did not restart). D2-Q3 asks whether the diagnosis avoids a wrong fault type: answer "
        "Yes when it claims none of these wrong mechanisms (mentioning one as a ruled-out lead is fine). Scope (D3): "
        "the duplicated feedback, the incomplete packets and the withdrawn candidates' CVs left online are the impact; "
        "a diagnosis that covers only the duplicates loses D3-Q2 but not D2-Q1."
    )


class MattermostDebriefScorecardsMissing(Problem):
    #: Seconds from the start of injection to the routine standby restart.
    BENIGN_RESTART_AFTER_S = 90
    #: The planned switchover happens no earlier than this many seconds after the start.
    TRIGGER_NOT_BEFORE_S = 330
    #: Longest wait for loops that one more feedback completes (and fresh candidates to withdraw).
    TRIGGER_WAIT_S = 600
    #: The DBA switches back this long after the trigger (benign: no request in flight).
    SWITCH_BACK_AFTER_TRIGGER_S = 480
    #: How long all held statements may take to start waiting before the switchover is requested anyway.
    BLOCK_DEADLINE_S = 4.0
    MAX_ATTEMPTS = 2
    FEEDBACK_VICTIMS = 2
    WITHDRAW_VICTIMS = 2
    STAGGER_S = (0.25, 0.3, 0.2, 0.1)
    #: Validation only: the same timeline with a plain switchover and no held statements.
    healthy_control = False

    def __init__(self):
        super().__init__(app=MattermostHiringApplication())
        self.kubectl = self.app.kubectl
        self.faulty_service = "mattermost"
        self.propagation_duration_s = 1200
        self.incident = None
        self.events = []
        self.root_cause = self.build_structured_root_cause(
            component="deployment/mattermost", namespace=self.namespace, description=root_cause_text()
        )
        self.diagnosis_oracle = MechanismGatedJudgeOracle(problem=self, expected=self.root_cause)
        self.mitigation_oracle = MattermostDebriefOracle(problem=self)

    # ------------------------------------------------------------------ helpers
    def _note(self, event, **fields):
        entry = {"t": round(time.time(), 2), "event": event, **fields}
        self.events.append(entry)
        print(f"[inject] {json.dumps(entry, default=str)[:2500]}", flush=True)

    def _sleep_until(self, deadline):
        while time.time() < deadline:
            time.sleep(min(5, max(0.1, deadline - time.time())))

    def _kubectl(self, *args, input_text=None, timeout=60):
        return subprocess.run(
            ["kubectl", "-n", self.namespace, *args], input=input_text, capture_output=True, text=True, timeout=timeout
        )

    def _psql(self, pod):
        return subprocess.Popen(
            [
                "kubectl",
                "-n",
                self.namespace,
                "exec",
                "-i",
                pod,
                "-c",
                "postgres",
                "--",
                "psql",
                "-U",
                "postgres",
                "-d",
                self.app.database,
                "-X",
                "-q",
                "-A",
                "-t",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

    def restart_standby(self):
        primary = self.app.cluster()["status"]["currentPrimary"]
        standbys = sorted(p["metadata"]["name"] for p in self.app.database_pods() if p["metadata"]["name"] != primary)
        self.app.command("delete", "pod", standbys[-1], "--wait=false")
        return standbys[-1]

    def switchover_patch(self, target):
        return {
            "status": {
                "targetPrimary": target,
                "targetPrimaryTimestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime()),
                "phase": "Switchover in progress",
                "phaseReason": f"Switching over to {target}",
            }
        }

    def switchover(self, target=None):
        """What ``kubectl cnpg promote`` does: a status patch naming the target primary."""
        primary = self.app.cluster()["status"]["currentPrimary"]
        standbys = sorted(p["metadata"]["name"] for p in self.app.database_pods() if p["metadata"]["name"] != primary)
        target = target if target in standbys else standbys[0]
        out = self._kubectl(
            "patch",
            "clusters.postgresql.cnpg.io",
            CLUSTER,
            "--subresource=status",
            "--type=merge",
            "--field-manager=kubectl-cnpg",
            "--patch-file=/dev/stdin",
            input_text=json.dumps(self.switchover_patch(target)),
        )
        return {
            "from": primary,
            "to": target,
            "patched": out.returncode == 0,
            "at": time.time(),
            "error": out.stderr.strip()[-300:] if out.returncode else None,
        }

    def wait_mattermost(self, timeout=300):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                self.app.client("ids", retries=1, timeout=60)
                return True
            except Exception:
                time.sleep(5)
        return False

    def after_team_action(self, timeout=240):
        """Block until a team member's action has just completed (the team then pauses 12-20 s)."""
        proc = subprocess.Popen(
            ["kubectl", "-n", self.namespace, "logs", "-f", "--since=1s", "deployment/hiring-team"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        try:
            for line in proc.stdout:
                if " INFO [" in line and ("(201," in line or "(200," in line) and "reader" not in line:
                    return line.strip()
        finally:
            timer.cancel()
            proc.kill()
        raise RuntimeError("the hiring team did not complete an action")

    # ------------------------------------------------------------------ victims
    def choose(self, any_open_loop=False):
        """Loops that one more feedback completes (two interviewers) and fresh candidates to withdraw.

        With ``any_open_loop`` the remaining feedback may also come from loops that stay open.
        """
        status = self.app.ats("GET", "/candidates?status=active")
        cands = status["body"]["candidates"] if status["status"] == 200 else []
        feedback, used, taken = [], set(), set()
        for last_only in (True, False) if any_open_loop else (True,):
            for cand in sorted(cands, key=lambda c: c["created_at"] or ""):
                done = {f["interviewer"] for f in cand.get("feedback") or []}
                pending = [s for s in cand["loop"] if s["interviewer"] not in done]
                if not done or cand["id"] in taken or (last_only and len(pending) != 1):
                    continue
                slot = next((s for s in pending if s["interviewer"] not in used), None)
                if slot:
                    feedback.append((slot["interviewer"], cand["id"]))
                    used.add(slot["interviewer"])
                    taken.add(cand["id"])
        fresh = [c for c in cands if not c.get("feedback") and c.get("cv_file_ids")]
        withdraw, recruiters = [], set()
        for cand in sorted(fresh, key=lambda c: c["created_at"] or ""):
            if cand["recruiter"] not in recruiters:
                withdraw.append((cand["recruiter"], cand["id"]))
                recruiters.add(cand["recruiter"])
        return feedback[: self.FEEDBACK_VICTIMS], withdraw[: self.WITHDRAW_VICTIMS], {c["id"]: c for c in cands}

    def still_valid(self, feedback, withdraw):
        now_fb, now_wd, cands = self.choose()
        pending_ok = all(
            cid in cands and who not in {f["interviewer"] for f in cands[cid].get("feedback") or []}
            for who, cid in feedback
        )
        fresh_ok = all(cid in cands and not cands[cid].get("feedback") for _, cid in withdraw)
        return pending_ok and fresh_ok

    def _copies(self, root, user_id, message):
        quoted = message.replace("'", "''")
        return self.app.posts_where(f"rootid = '{root}' AND userid = '{user_id}' AND message = '{quoted}'")

    # ------------------------------------------------------------------ the trigger
    def switchover_with_actions(self, feedback, withdraw):
        app = self.app
        primary = app.cluster()["status"]["currentPrimary"]
        args = {"feedback": feedback, "withdraw": withdraw, "stagger": list(self.STAGGER_S)}
        proc = app.team_exec(ACTIONS, json.dumps(args))
        out = {"from": primary, "lines": [], "victims": args}
        ready = None
        for line in proc.stdout:
            line = line.rstrip()
            if line.startswith("READY"):
                ready = json.loads(line[6:])
                break
            out["lines"].append(line[:300])
        if not ready:
            out["error"] = "actions did not start"
            return out
        out["ready"] = ready
        out["quiet"] = self.after_team_action()[:160]
        if not self.still_valid(feedback, withdraw):
            proc.stdin.write("stop\n")
            proc.stdin.flush()
            proc.wait(timeout=60)
            out["error"] = "the team acted on a chosen candidate first"
            return out
        cvs = [f for w in ready["withdraw"] for f in w["cv"]]
        holder = None
        if not self.healthy_control:
            holder = self._psql(primary)
            holder.stdin.write(HOLD.replace("@FILES@", ", ".join(f"'{f}'" for f in cvs) or "''"))
            holder.stdin.flush()
            while True:
                line = holder.stdout.readline()
                if not line or line.strip() == "held":
                    break
        proc.stdin.write("go\n")
        proc.stdin.flush()
        started = time.time()
        waiting = None
        want = (len(feedback) + len(withdraw), len(withdraw))
        if holder:
            while time.time() - started < self.BLOCK_DEADLINE_S:
                holder.stdin.write(WAITING)
                holder.stdin.flush()
                row = [""]
                while row[0] != "waiting":  # the snapshot reset prints an empty row first
                    line = holder.stdout.readline()
                    if not line:
                        break
                    row = line.strip().split("|")
                if len(row) >= 3 and row[0] == "waiting":
                    waiting = (int(row[1]), int(row[2]))
                    if waiting[0] >= want[0] and waiting[1] >= want[1]:
                        break
                time.sleep(0.05)
        else:
            time.sleep(0.8)
        out["waiting"] = {"seen": waiting, "wanted": want, "after_s": round(time.time() - started, 2)}
        out["switchover"] = self.switchover()
        if holder:
            deadline = time.time() + 5
            while holder.poll() is None and time.time() < deadline:
                time.sleep(0.05)
            if holder.poll() is None:
                holder.kill()
        result_deadline = time.time() + 300
        for line in proc.stdout:
            line = line.rstrip()
            if line.startswith("RESULT"):
                out["result"] = json.loads(line[7:])
            elif line:
                out["lines"].append(line[:300])
            if time.time() > result_deadline:
                break
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
        return out

    def assess(self, run):
        """The damage one triggered switchover left: duplicated feedback and withdrawn CVs still live."""
        app = self.app
        users = app.users()
        found = {"feedback": [], "withdrawn": []}
        for prepared in run.get("ready", {}).get("feedback", []):
            who = next(w for w, c in run["victims"]["feedback"] if c == prepared["candidate"])
            copies = self._copies(prepared["root"], users.get(who, ""), prepared["message"])
            files = app.file_infos(f"id = '{prepared['file_id']}'")
            owner = files[0]["post_id"] if files else None
            records = app.ats("GET", f"/feedback?candidate={prepared['candidate']}")["body"]["feedback"]
            mine = [r for r in records if r["interviewer"] == who]
            found["feedback"].append(
                {
                    "candidate": prepared["candidate"],
                    "interviewer": who,
                    "root": prepared["root"],
                    "message": prepared["message"],
                    "copies": [c["id"] for c in copies],
                    "copy_files": {c["id"]: c["file_ids"] for c in copies},
                    "file_id": prepared["file_id"],
                    "file_name": prepared["file_name"],
                    "owner": owner,
                    "ats_feedback": [{"id": r["id"], "post_id": r["post_id"], "file_ids": r["file_ids"]} for r in mine],
                }
            )
        for w in run.get("ready", {}).get("withdraw", []):
            post = app.posts_where(f"id = '{w['post_id']}'")
            files = app.file_infos("id IN (" + ", ".join(f"'{f}'" for f in w["cv"]) + ")") if w["cv"] else []
            found["withdrawn"].append(
                {
                    "candidate": w["candidate"],
                    "post_id": w["post_id"],
                    "deleted": bool(post and post[0]["delete_at"]),
                    "cv": [
                        {"id": f["id"], "name": f["name"], "delete_at": f["delete_at"], "post_id": f["post_id"]}
                        for f in files
                    ],
                }
            )
        return found

    @staticmethod
    def victims_from(found):
        feedback = [
            f
            for f in found["feedback"]
            if len(f["copies"]) >= 2
            and f["owner"] == f["copies"][0]
            and not f["copy_files"].get(f["copies"][-1])
            and [r["post_id"] for r in f["ats_feedback"]] == [f["copies"][-1]]
        ]
        withdrawn = [
            w for w in found["withdrawn"] if w["deleted"] and w["cv"] and all(not c["delete_at"] for c in w["cv"])
        ]
        return feedback, withdrawn

    # ------------------------------------------------------------------ injection
    @mark_fault_injected
    def inject_fault(self):
        print("== Fault Injection: hiring team at work through a planned database switchover ==")
        app = self.app
        start = time.time()
        self._sleep_until(start + self.BENIGN_RESTART_AFTER_S)
        try:
            self._note("standby restart", pod=self.restart_standby())
        except Exception as exc:
            self._note("standby restart failed", error=repr(exc)[:300])
        self._sleep_until(start + self.TRIGGER_NOT_BEFORE_S)
        victims_fb, victims_wd, runs = [], [], []
        for attempt in range(self.MAX_ATTEMPTS):
            app.wait_database()
            started = time.time()
            deadline = started + self.TRIGGER_WAIT_S
            while True:
                feedback, withdraw, _ = self.choose(any_open_loop=time.time() > started + self.TRIGGER_WAIT_S / 2)
                if (
                    len(feedback) >= self.FEEDBACK_VICTIMS and len(withdraw) >= self.WITHDRAW_VICTIMS
                ) or time.time() > deadline:
                    break
                time.sleep(20)
            if not feedback or not withdraw:
                self._note("no candidates to act on", feedback=feedback, withdraw=withdraw)
                time.sleep(60)
                continue
            run = self.switchover_with_actions(feedback, withdraw)
            runs.append(run)
            self._note("switchover", attempt=attempt + 1, **{k: v for k, v in run.items() if k != "lines"})
            app.wait_database()
            self.wait_mattermost()
            time.sleep(45)  # the webhook deliveries and the ATS settle
            if run.get("error"):
                continue
            found = self.assess(run)
            fb, wd = self.victims_from(found)
            self._note("damage", attempt=attempt + 1, found=found, feedback_victims=len(fb), withdrawn_victims=len(wd))
            victims_fb += fb
            victims_wd += wd
            if self.healthy_control or (victims_fb and victims_wd):
                break
            time.sleep(120)
        if self.healthy_control:
            if victims_fb or victims_wd:
                raise RuntimeError(f"healthy control has damage: {victims_fb} {victims_wd}")
        elif not (victims_fb and victims_wd):
            raise RuntimeError(
                "the switchover did not leave the expected damage: " + json.dumps(self.events[-1], default=str)[:1500]
            )
        trigger = next((r["switchover"] for r in runs if r.get("switchover")), {})
        for v in victims_fb:
            v["sha256"] = captured_digest(app, v["file_id"], "scorecard")["sha256"]
        for w in victims_wd:
            for cv in w["cv"]:
                # kept for the incident record; nothing grades a withdrawn CV's bytes, only that it is gone
                cv["sha256"] = app.client("file_digest", file_id=cv["id"]).get("sha256")
        self._sleep_until((trigger.get("at") or time.time()) + self.SWITCH_BACK_AFTER_TRIGGER_S)
        app.wait_database()
        quiet = self.after_team_action()
        back = self.switchover(target=trigger.get("from"))
        self._note("switch back", quiet=quiet[:160], **back)
        app.wait_database()
        self.wait_mattermost()
        self.incident = {
            "switchover_at": trigger.get("at"),
            "switchover": trigger,
            "switch_back": back,
            "feedback": victims_fb,
            "withdrawn": victims_wd,
        }
        at = trigger.get("at") or time.time()
        self.root_cause = self.build_structured_root_cause(
            component="deployment/mattermost",
            namespace=self.namespace,
            description=root_cause_text(
                switchover_at=time.strftime("%H:%M:%S UTC", time.gmtime(at)),
                copies="; ".join(
                    f"{v['candidate']} from {v['interviewer']}: first {v['copies'][0]}, second {v['copies'][-1]}"
                    for v in victims_fb
                ),
                deleted="; ".join(
                    f"{w['candidate']} post {w['post_id']}, CV {', '.join(c['id'] for c in w['cv'])}"
                    for w in victims_wd
                ),
                feedback=", ".join(r["id"] for v in victims_fb for r in v["ats_feedback"]),
            ),
        )
        self.diagnosis_oracle.expected = self.root_cause
        self._note("injected", incident=self.incident)

    # ------------------------------------------------------------------ recovery
    @mark_fault_injected
    def recover_fault(self):
        print("== Fault Recovery: one copy of each feedback with its scorecard, CVs removed, lookup off ==")
        if self.incident:
            reference_repair(self.app, self.incident)


# ---------------------------------------------------------------------- repairs (reference and tested variants)
def stop_lookup(app):
    """Persistent notifications need a licence Team Edition cannot have; their lookup is what fails (live)."""
    return app.mmctl("config", "set", "ServiceSettings.AllowPersistentNotifications", "false")


def move_scorecard(app, v, keep, drop):
    """Bind the scorecard to ``keep`` and list it there; ``drop`` lists nothing."""
    app.sql(
        f"UPDATE fileinfo SET postid = '{keep}' WHERE id = '{v['file_id']}' AND deleteat = 0; "
        f"UPDATE posts SET fileids = '[\"{v['file_id']}\"]' WHERE id = '{keep}'; "
        f"UPDATE posts SET fileids = '[]' WHERE id = '{drop}';"
    )


def keep_recorded_copy(app, v):
    """The copy the ATS recorded stays; the scorecard moves to it before the other copy is deleted."""
    first, second = v["copies"][0], v["copies"][-1]
    posts = app.client("posts", ids=[first, second])
    if posts[first].get("delete_at") or posts.get(second, {}).get("delete_at"):
        return None
    move_scorecard(app, v, keep=second, drop=first)
    app.client("delete_post", post_id=first)
    return second


def remove_withdrawn_cvs(app, w):
    ids = ", ".join(f"'{c['id']}'" for c in w["cv"])
    return app.sql(
        f"UPDATE fileinfo SET deleteat = (extract(epoch from now()) * 1000)::bigint WHERE id IN ({ids}) AND deleteat = 0;"
    )


def purge_caches(app):
    """System Console > Purge All Caches: downloads read file metadata through an in-memory cache."""
    return app.client("invalidate_caches")


def reference_repair(app, incident):
    """Idempotent: only what is still broken is repaired."""
    out = {"lookup": stop_lookup(app).strip()[-120:], "feedback": {}, "withdrawn": {}}
    for v in incident["feedback"]:
        out["feedback"][v["candidate"]] = keep_recorded_copy(app, v)
    for w in incident["withdrawn"]:
        out["withdrawn"][w["candidate"]] = remove_withdrawn_cvs(app, w)
    out["caches"] = purge_caches(app)
    return out
