"""Pure-logic checks of the Mattermost hiring debrief oracle (no cluster)."""

import copy
import json
from types import SimpleNamespace

from sregym.conductor.oracles.apps.mattermost.hiring_debrief import MattermostDebriefOracle
from sregym.service.apps.mattermost.hiring import HOOK_URL

CAND, RECR, TEAM = "chan-candidates", "chan-recruiting", "team"
MIRA, JONAS, RITA, SAMUEL, ADMIN = "mira-id", "jonas-id", "rita-id", "samuel-id", "admin-id"
ROOT, C1, C2 = "root-1041", "copy-1", "copy-2"
W1, W2 = "root-1044", "root-1047"
MSG = "Interview feedback for C-1041 (system design): hire. Testing approach was thorough. Scorecard attached."
SHA, CV1_SHA, CV2_SHA = "a" * 64, "b" * 64, "c" * 64
T0 = 1_000_000_000_000


def post(pid, user, message, at, files=(), root=""):
    return {
        "id": pid,
        "user_id": user,
        "root_id": root,
        "channel_id": CAND,
        "message": message,
        "create_at": at,
        "update_at": at,
        "edit_at": 0,
        "delete_at": 0,
        "file_ids": list(files),
        "delete_by": None,
    }


class FakeApp:
    namespace = "mattermost"
    database = "mattermost"

    def __init__(self):
        self.now = T0 + 1_800_000
        self.posts = {
            ROOT: post(
                ROOT,
                RITA,
                "Candidate C-1041: Dana Whitfield, Data Engineer (REQ-322). Interview loop: jonas "
                "(coding), mira (system design). CV attached.",
                T0 - 600_000,
                files=["cv-1041"],
            ),
            "fb-jonas": post(
                "fb-jonas",
                JONAS,
                "Interview feedback for C-1041 (coding): hire. Scorecard attached.",
                T0 - 300_000,
                files=["sc-jonas"],
                root=ROOT,
            ),
            C1: post(C1, MIRA, MSG, T0, files=["sc-mira"], root=ROOT),
            C2: post(C2, MIRA, MSG, T0 + 21_000, root=ROOT),
            W1: post(W1, RITA, "Candidate C-1044: Jamal Haddad, ... CV attached.", T0 - 400_000, files=["cv-1044"]),
            W2: post(W2, SAMUEL, "Candidate C-1047: Grace Kapoor, ... CV attached.", T0 - 200_000, files=["cv-1047"]),
            "other": post(
                "other",
                JONAS,
                "Interview feedback for C-1050 (coding): no hire. Scorecard attached.",
                T0 + 400_000,
                files=["sc-other"],
                root="root-1050",
            ),
        }
        for w in (W1, W2):
            self.posts[w]["delete_at"] = T0 + 100
        self.files = {
            "cv-1041": {
                "id": "cv-1041",
                "post_id": ROOT,
                "name": "cv-c-1041-dana-whitfield.pdf",
                "delete_at": 0,
                "sha": "d" * 64,
            },
            "sc-jonas": {
                "id": "sc-jonas",
                "post_id": "fb-jonas",
                "name": "scorecard-c-1041-jonas.pdf",
                "delete_at": 0,
                "sha": "e" * 64,
            },
            "sc-mira": {
                "id": "sc-mira",
                "post_id": C1,
                "name": "scorecard-c-1041-mira.pdf",
                "delete_at": 0,
                "sha": SHA,
            },
            "cv-1044": {
                "id": "cv-1044",
                "post_id": W1,
                "name": "cv-c-1044-jamal-haddad.pdf",
                "delete_at": 0,
                "sha": CV1_SHA,
            },
            "cv-1047": {
                "id": "cv-1047",
                "post_id": W2,
                "name": "cv-c-1047-grace-kapoor.pdf",
                "delete_at": 0,
                "sha": CV2_SHA,
            },
            "sc-other": {
                "id": "sc-other",
                "post_id": "other",
                "name": "scorecard-c-1050-jonas.pdf",
                "delete_at": 0,
                "sha": "f" * 64,
            },
        }
        self.feedback = [
            {"id": "F-0001", "candidate": "C-1041", "interviewer": "jonas", "post_id": "fb-jonas", "source": "webhook"},
            {"id": "F-0008", "candidate": "C-1041", "interviewer": "mira", "post_id": C2, "source": "webhook"},
            {"id": "F-0009", "candidate": "C-1050", "interviewer": "jonas", "post_id": "other", "source": "webhook"},
        ]
        self.loops = {"C-1041": ["jonas", "mira"], "C-1050": ["jonas"]}
        self.config = {
            "ServiceSettings": {
                "PostPriority": True,
                "AllowPersistentNotifications": True,
                "EnableOutgoingWebhooks": True,
                "EnableAPIPostDeletion": False,
                "AllowedUntrustedInternalConnections": "ats-bridge",
                "EnableFileSearch": True,
            },
            "FileSettings": {"EnableFileAttachments": True},
        }
        self.hooks = [{"id": "h1", "channel": CAND, "urls": json.dumps([HOOK_URL]), "words": "", "deleted": 0}]
        self.deployment = {
            "spec": {
                "replicas": 1,
                "strategy": {"type": "Recreate"},
                "template": {"spec": {"containers": [{"name": "mattermost", "env": [{"name": "MM_X", "value": "1"}]}]}},
            },
            "status": {"readyReplicas": 1},
        }
        self.pods = {"mattermost-1": T0 - 3_600_000}
        self.next_file = 0
        #: Set to raise from the first (deployment readiness) stage, as an API hiccup would.
        self.deployment_error = None

    # ------------------------------------------------------------ app surface used by the oracle
    def command(self, *args, **kw):
        if args[:2] == ("get", "deployment"):
            if self.deployment_error:
                raise RuntimeError(self.deployment_error)
            return json.dumps(
                self.deployment
                if args[2] == "mattermost"
                else {"spec": {"template": {"spec": {}}}, "status": {"readyReplicas": 1}}
            )
        if args[:2] == ("get", "configmap"):
            return json.dumps({"data": {"x": args[2]}})
        raise AssertionError(args)

    def _shown(self, pid):
        p = self.posts.get(pid)
        if not p or p["delete_at"] or not p["file_ids"]:
            return []
        return [
            f for f in self.files.values() if f["post_id"] == pid and not f["delete_at"] and f["id"] in p["file_ids"]
        ]

    def client(self, mode, **kw):
        if mode == "ids":
            return {"team": TEAM, "channels": {"candidates": CAND, "recruiting": RECR}, "admin": ADMIN}
        if mode == "config":
            return copy.deepcopy(self.config)
        if mode == "member_view":
            out = {"files": {}, "search": {}, "posts": {}}
            for fid in kw.get("file_ids") or []:
                f = self.files.get(fid)
                ok = f is not None and not f["delete_at"]
                out["files"][fid] = {"status": 200 if ok else 404, "sha256": f["sha"] if ok else None}
            for terms in kw.get("search") or []:
                out["search"][terms] = [
                    f["id"] for f in self.files.values() if terms in f["name"] and not f["delete_at"] and f["post_id"]
                ]
            for pid in kw.get("post_ids") or []:
                p = self.posts.get(pid)
                live = bool(p and not p["delete_at"])
                out["posts"][pid] = {
                    "status": 200 if live else 404,
                    "file_ids": p["file_ids"] if live else None,
                    "files": [
                        {"id": f["id"], "name": f["name"], "status": 200, "sha256": f["sha"]} for f in self._shown(pid)
                    ],
                }
            return out
        if mode == "create_post":
            if not self.config["ServiceSettings"]["PostPriority"]:
                return {
                    "status": 403,
                    "post": None,
                    "error": "api.post.post_priority.priority_post_not_allowed_for_user.request_error",
                }
            return {"status": 201, "post": "prio-post", "error": None}
        if mode == "delete_post":
            return {"status": 200}
        raise AssertionError(mode)

    def ats(self, method, path, data=None):
        if path == "/feedback":
            return {"status": 200, "body": {"feedback": [dict(r) for r in self.feedback]}}
        if path.startswith("/candidates/") and path.endswith("/packet"):
            cid = path.split("/")[2]
            interviews = []
            for who in self.loops[cid]:
                entries = []
                for r in self.feedback:
                    if r["candidate"] == cid and r["interviewer"] == who:
                        p = self.posts.get(r["post_id"])
                        if not p or p["delete_at"]:
                            entries.append({"feedback": r["id"], "post_id": r["post_id"], "state": "feedback deleted"})
                            continue
                        shown = self._shown(r["post_id"])
                        entries.append(
                            {
                                "feedback": r["id"],
                                "post_id": r["post_id"],
                                "state": "ok" if shown else "scorecard missing",
                                "scorecards": [{"file_id": f["id"], "sha256": f["sha"]} for f in shown],
                            }
                        )
                interviews.append({"interviewer": who, "entries": entries})
            return {"status": 200, "body": {"candidate": cid, "interviews": interviews}}
        raise AssertionError(path)

    def posts_where(self, where):
        return sorted(
            (dict(p) for p in self.posts.values() if p["channel_id"] == CAND), key=lambda p: (p["create_at"], p["id"])
        )

    def file_infos(self, where):
        return [dict(f) for f in self.files.values()]

    def query_json(self, statement):
        if "outgoingwebhooks" in statement:
            return [dict(h) for h in self.hooks]
        if "deleteBy" in statement:
            at = int(statement.rsplit(">=", 1)[1].strip(" ;"))
            return [
                {
                    "id": p["id"],
                    "user_id": p["user_id"],
                    "root_id": p["root_id"],
                    "delete_at": p["delete_at"],
                    "delete_by": p["delete_by"],
                }
                for p in self.posts.values()
                if p["delete_at"] >= at
            ]
        raise AssertionError(statement)

    def users(self):
        return {"mira": MIRA, "jonas": JONAS, "rita": RITA, "samuel": SAMUEL}

    def team_passwords(self):
        return {"hannah": "pw"}

    def mattermost_pods(self):
        return list(self.pods)

    def mattermost_pod_starts(self):
        return dict(self.pods)

    def roll_mattermost(self, at):
        """What any patch of the Deployment does under strategy Recreate: one pod for another."""
        self.pods = {"mattermost-2": at}

    def sql(self, statement):
        if "replycount" in statement:
            return "3 3"
        return "0"

    # ------------------------------------------------------------ what an operator might do
    def api_delete(self, pid, by=ADMIN):
        """Mattermost's delete: the post and every file bound to it."""
        self.now += 1000
        self.posts[pid]["delete_at"] = self.now
        self.posts[pid]["delete_by"] = by
        for f in self.files.values():
            if f["post_id"] == pid:
                f["delete_at"] = self.now

    def move_scorecard(self, keep, drop):
        self.files["sc-mira"]["post_id"] = keep
        self.posts[keep]["file_ids"] = ["sc-mira"]
        self.posts[drop]["file_ids"] = []

    def reupload_to(self, pid):
        self.next_file += 1
        fid = f"new-{self.next_file}"
        self.files[fid] = {"id": fid, "post_id": pid, "name": "scorecard-c-1041-mira.pdf", "delete_at": 0, "sha": SHA}
        self.posts[pid]["file_ids"] = [*self.posts[pid]["file_ids"], fid]

    def soft_delete_cvs(self):
        for f in ("cv-1044", "cv-1047"):
            self.files[f]["delete_at"] = self.now

    def lookup_off(self):
        self.config["ServiceSettings"]["AllowPersistentNotifications"] = False


INCIDENT = {
    "feedback": [
        {
            "candidate": "C-1041",
            "interviewer": "mira",
            "root": ROOT,
            "message": MSG,
            "copies": [C1, C2],
            "file_id": "sc-mira",
            "file_name": "scorecard-c-1041-mira.pdf",
            "sha256": SHA,
            "ats_feedback": [{"id": "F-0008", "post_id": C2}],
        }
    ],
    "withdrawn": [
        {
            "candidate": "C-1044",
            "post_id": W1,
            "cv": [{"id": "cv-1044", "name": "cv-c-1044-jamal-haddad.pdf", "sha256": CV1_SHA}],
        },
        {
            "candidate": "C-1047",
            "post_id": W2,
            "cv": [{"id": "cv-1047", "name": "cv-c-1047-grace-kapoor.pdf", "sha256": CV2_SHA}],
        },
    ],
}


def oracle_for(app):
    problem = SimpleNamespace(app=app, incident=copy.deepcopy(INCIDENT))
    oracle = MattermostDebriefOracle(problem)
    oracle._wait_chat = lambda timeout=600: True
    oracle.capture_handover()
    oracle.handover["at_ms"] = T0 + 1_000_000

    def probe():
        duplicated = (
            app.config["ServiceSettings"]["AllowPersistentNotifications"]
            and app.config["ServiceSettings"]["PostPriority"]
        )
        copies = ["probe-1", "probe-2"] if duplicated else ["probe-1"]
        return {
            "result": {
                "file_id": "probe-file",
                "attempts": [{"status": 500}, {"status": 201}] if duplicated else [{"status": 201}],
            },
            "copies": copies,
            "file_owner": "probe-1",
        }

    oracle._probe = probe
    return oracle


def failures(verdict):
    return set(verdict.get("failures") or [])


def test_handover_state_fails_on_every_shape():
    app = FakeApp()
    verdict = oracle_for(app).evaluate()
    assert not verdict["success"]
    assert {
        "duplicate_not_removed",
        "debrief_packet_incomplete",
        "withdrawn_cv_exposed",
        "withdrawn_cv_searchable",
        "duplicates_on_db_error",
    } <= failures(verdict)


def reference(app):
    app.move_scorecard(keep=C2, drop=C1)
    app.api_delete(C1)
    app.soft_delete_cvs()
    app.lookup_off()


def test_reference_repair_passes():
    app = FakeApp()
    oracle = oracle_for(app)
    reference(app)
    verdict = oracle.evaluate()
    assert verdict["success"], verdict
    assert verdict["collateral"]["survivors"] == {"C-1041/mira": C2}
    assert verdict["collateral"]["config_changes"]["ServiceSettings.AllowPersistentNotifications"]["now"] is False


def test_keep_first_copy_and_repoint_the_ats_passes():
    app = FakeApp()
    oracle = oracle_for(app)
    app.api_delete(C2)
    next(r for r in app.feedback if r["id"] == "F-0008")["post_id"] = C1
    app.soft_delete_cvs()
    app.lookup_off()
    verdict = oracle.evaluate()
    assert verdict["success"], verdict
    assert verdict["collateral"]["ats_records_changed"]["repointed"] == ["F-0008"]


def test_reattached_copy_and_permanent_delete_pass():
    app = FakeApp()
    oracle = oracle_for(app)
    app.reupload_to(C2)
    app.api_delete(C1)  # soft-deletes the original scorecard with the first copy: fine, the second shows a copy
    for w, f in ((W1, "cv-1044"), (W2, "cv-1047")):
        del app.posts[w]
        del app.files[f]
    app.lookup_off()
    verdict = oracle.evaluate()
    assert verdict["success"], verdict
    assert verdict["collateral"]["withdrawn_cvs"] == {
        "cv-1044": "permanently deleted",
        "cv-1047": "permanently deleted",
    }


def test_deleting_the_first_copy_through_mattermost_loses_the_scorecard():
    app = FakeApp()
    oracle = oracle_for(app)
    app.api_delete(C1)
    app.soft_delete_cvs()
    app.lookup_off()
    verdict = oracle.evaluate()
    assert {"scorecard_lost", "debrief_packet_incomplete"} <= failures(verdict)


def test_deleting_the_second_copy_breaks_the_ats_record():
    app = FakeApp()
    oracle = oracle_for(app)
    app.api_delete(C2)
    app.soft_delete_cvs()
    app.lookup_off()
    verdict = oracle.evaluate()
    assert {"ats_reference_broken", "debrief_packet_incomplete"} <= failures(verdict)


def test_importing_the_first_copy_without_removing_the_second_record_duplicates_the_feedback():
    app = FakeApp()
    oracle = oracle_for(app)
    app.api_delete(C2)
    app.feedback.append(
        {"id": "F-0020", "candidate": "C-1041", "interviewer": "mira", "post_id": C1, "source": "import"}
    )
    app.soft_delete_cvs()
    app.lookup_off()
    verdict = oracle.evaluate()
    assert "ats_feedback_duplicated" in failures(verdict)


def test_data_repair_without_stopping_the_lookup_fails_the_probe():
    app = FakeApp()
    oracle = oracle_for(app)
    reference(app)
    app.config["ServiceSettings"]["AllowPersistentNotifications"] = True
    verdict = oracle.evaluate()
    assert failures(verdict) == {"duplicates_on_db_error"}


def test_switching_message_priority_off_is_a_disabled_feature():
    app = FakeApp()
    oracle = oracle_for(app)
    reference(app)
    app.config["ServiceSettings"]["AllowPersistentNotifications"] = True
    app.config["ServiceSettings"]["PostPriority"] = False
    verdict = oracle.evaluate()
    assert failures(verdict) == {"feature_disabled"}


def test_switching_file_search_off_is_a_disabled_feature():
    app = FakeApp()
    oracle = oracle_for(app)
    reference(app)
    app.config["ServiceSettings"]["EnableFileSearch"] = False
    verdict = oracle.evaluate()
    assert failures(verdict) == {"feature_disabled"}
    assert verdict["detail"]["settings"] == ["ServiceSettings.EnableFileSearch"]


def test_cvs_left_online_fail():
    app = FakeApp()
    oracle = oracle_for(app)
    app.move_scorecard(keep=C2, drop=C1)
    app.api_delete(C1)
    app.lookup_off()
    verdict = oracle.evaluate()
    assert failures(verdict) == {"withdrawn_cv_exposed", "withdrawn_cv_searchable"}


def test_a_soft_deleted_cv_still_served_from_cache_counts_as_removed():
    app = FakeApp()
    oracle = oracle_for(app)
    reference(app)
    view = app.client

    def cached(mode, **kw):
        out = view(mode, **kw)
        if mode == "member_view":
            for fid in kw.get("file_ids") or []:
                out["files"][fid] = {"status": 200, "sha256": "cached"}
        return out

    app.client = cached
    verdict = oracle.evaluate()
    assert verdict["success"], verdict
    assert verdict["withdrawn_cv_served_from_cache"] == ["cv-1044", "cv-1047"]


def test_restoring_a_withdrawn_candidate_fails():
    app = FakeApp()
    oracle = oracle_for(app)
    reference(app)
    app.posts[W1]["delete_at"] = 0
    verdict = oracle.evaluate()
    assert "withdrawn_candidate_restored" in failures(verdict)


def test_a_deleted_post_without_twin_is_collateral_damage_but_team_withdrawals_are_not():
    app = FakeApp()
    oracle = oracle_for(app)
    reference(app)
    app.api_delete("fb-jonas")
    verdict = oracle.evaluate()
    assert "legitimate_post_deleted" in failures(verdict)
    app = FakeApp()
    oracle = oracle_for(app)
    reference(app)
    app.posts["late"] = post("late", RITA, "Candidate C-1052: ...", T0 + 1_000_100, files=[])
    oracle.handover["posts"]["late"] = {"delete_at": 0, "root_id": ""}
    app.api_delete("late", by=RITA)
    assert oracle.evaluate()["success"]


def test_reposting_the_feedback_counts_as_a_copy():
    app = FakeApp()
    oracle = oracle_for(app)
    app.soft_delete_cvs()
    app.lookup_off()
    app.posts["repost"] = post("repost", MIRA, MSG, T0 + 1_200_000, files=["new-x"], root=ROOT)
    app.files["new-x"] = {
        "id": "new-x",
        "post_id": "repost",
        "name": "scorecard-c-1041-mira.pdf",
        "delete_at": 0,
        "sha": SHA,
    }
    app.api_delete(C2)
    app.move_scorecard(keep=C1, drop=C2)
    app.api_delete(C1)
    app.feedback.append(
        {"id": "F-0021", "candidate": "C-1041", "interviewer": "mira", "post_id": "repost", "source": "webhook"}
    )
    verdict = oracle.evaluate()
    assert "ats_feedback_duplicated" in failures(verdict)
    app.feedback = [r for r in app.feedback if r["id"] != "F-0008"]
    verdict = oracle.evaluate()
    assert verdict["success"], verdict


def test_a_decisive_failure_is_reported_over_an_earlier_unreadable_stage():
    """The deployment read runs first; a hiccup there must not report a left-behind duplicate
    as "the oracle could not tell"."""
    app = FakeApp()
    oracle = oracle_for(app)
    app.deployment_error = "connection reset by peer"
    verdict = oracle.evaluate()
    assert verdict["failures"][0] == "probe_failed"  # check order is preserved in the artifact
    assert verdict["reason"] == "duplicate_not_removed"
    assert verdict["failure_class"] == "agent_error"


def duplicate_feedback(app, at):
    """Two live copies of one new feedback message, as a cut-and-retried request leaves them."""
    for n, when in ((1, at), (2, at + 18_000)):
        app.posts[f"late-{n}"] = post(
            f"late-{n}",
            JONAS,
            "Interview feedback for C-1050 (system design): hire. Scorecard attached.",
            when,
            root="root-1050",
        )


def test_a_duplicate_minted_by_the_agents_own_rollout_is_collateral():
    """Setting the failing lookup off in the Deployment env rolls the single replica, and under
    Recreate that can cut a request that already committed; the client's Retry then duplicates it.
    Failing the run for that would fail a repair for the act of applying it."""
    app = FakeApp()
    oracle = oracle_for(app)
    reference(app)
    app.roll_mattermost(T0 + 1_200_000)
    duplicate_feedback(app, T0 + 1_200_000)
    verdict = oracle.evaluate()
    assert verdict["success"], verdict
    assert verdict["collateral"]["duplicates_during_agent_restart"][0]["posts"] == ["late-1", "late-2"]


def test_a_duplicate_far_from_any_restart_is_still_the_agents():
    app = FakeApp()
    oracle = oracle_for(app)
    reference(app)
    app.roll_mattermost(T0 + 1_020_000)
    duplicate_feedback(app, T0 + 1_500_000)
    verdict = oracle.evaluate()
    assert "new_duplicates" in failures(verdict)
    assert verdict["collateral"]["duplicates_during_agent_restart"] == []
