"""Each interview feedback exists once with its scorecard and the ATS agrees, withdrawn candidates' CVs
are gone, and a reply whose request fails after its save no longer comes back twice.

Pass/fail ("service restored and damage repaired"); every check runs and is reported even after an
early failure:

- Platform: the mattermost, ats-bridge and hiring-team Deployments are ready and chat answers.
- Each duplicated feedback has exactly one live copy (either copy may survive; a re-post counts as a
  copy). As a team member sees it, the survivor shows the scorecard with its original name and
  bytes (the original file or a re-uploaded copy).
- The ATS holds exactly one feedback record for that interviewer and candidate, it references the
  live copy, and the candidate's debrief packet shows that scorecard (the packet is read from chat).
  No feedback record that existed at handover is lost, and no interviewer has two records for one
  candidate.
- Each withdrawn candidate's post stays deleted and its CV can neither be downloaded nor found by
  file search by a team member; no other deleted candidate post in ~candidates keeps a live file. (A CV
  whose FileInfo row is already marked deleted but that Mattermost still serves from its 30-minute
  file-info cache, because it was downloaded shortly before, counts as removed; reported as collateral.)
- No other content is lost: a post deleted since handover must have had a live identical twin (it
  was a duplicate), and the files of live posts are still there.
- Features: the outgoing webhook to ats-bridge is configured for ~candidates (all messages),
  outgoing webhooks, file attachments and file search are on, and an Important (message priority)
  post is accepted.
- Probe: a reply with an attachment by someone other than the thread's author is sent with web app
  semantics while its post-save persistent-notification lookup, if Mattermost makes one, is made to
  fail (the backend waiting on it is terminated, as a database switchover does); after the client's
  Retry with the same pending_post_id the reply exists exactly once and shows its file. The probe's
  posts are removed afterwards.
- No new duplicates: no two live feedback or candidate posts with the same author, thread and text
  within two minutes among the ~candidates posts created since handover. A pair minted around a
  Mattermost pod the agent replaced is reported as collateral rather than failed: this Deployment
  rolls with strategy Recreate, so applying a repair to it can cut a request that already
  committed, and the client's Retry duplicates it.

Reported, not graded (``collateral``): which copy survived and whether the scorecard is the original
file, ATS records changed (re-pointed, imported, removed), Mattermost pods replaced and Deployment or
configuration changes, duplicates minted around a Mattermost replacement, changes to ats-bridge
and hiring-team, how the CVs were removed (soft or permanent delete), the withdrawn threads' drafts
and saved-post flags, and how far each victim thread's stored reply count is off its live replies.
"""

import hashlib
import json
import secrets
import subprocess
import threading
import time

from sregym.conductor.oracles.apps.mattermost.restarts import in_windows, restart_windows
from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.failure import FailureClass
from sregym.service.apps.mattermost.hiring import HOOK_URL, MANAGER

COMPONENTS = ("mattermost", "ats-bridge", "hiring-team")
CONFIG_KEYS = (
    ("ServiceSettings", "PostPriority"),
    ("ServiceSettings", "AllowPersistentNotifications"),
    ("ServiceSettings", "EnableOutgoingWebhooks"),
    ("ServiceSettings", "EnableAPIPostDeletion"),
    ("ServiceSettings", "AllowedUntrustedInternalConnections"),
    # file search is a ServiceSettings key in 11.7; FileSettings has no EnableFileSearch
    ("ServiceSettings", "EnableFileSearch"),
    ("FileSettings", "EnableFileAttachments"),
)
WINDOW_MS = 120_000
#: Messages the ATS acts on; a second copy of one is a duplicate side effect.
BUSINESS_MESSAGES = ("Interview feedback for ", "Candidate C-")
PROBE_USER = "uptime-check"

PROBE = r"""
import http.client, json, sys, time
A = json.loads(sys.argv[1])
def call(method, path, body=None, token=None, timeout=60, headers=None):
    conn = http.client.HTTPConnection("mattermost", 8065, timeout=timeout)
    hs = {"X-Requested-With": "XMLHttpRequest", **(headers or {})}
    if token:
        hs["Authorization"] = "Bearer " + token
    if body is not None and not isinstance(body, bytes):
        body = json.dumps(body).encode()
        hs["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=body, headers=hs)
        r = conn.getresponse()
        data = r.read()
        try:
            return r.status, (json.loads(data) if data else None), {k.lower(): v for k, v in r.getheaders()}
        except ValueError:
            return r.status, data.decode(errors="replace"), {}
    finally:
        conn.close()
st, user, hs = call("POST", "/api/v4/users/login", {"login_id": A["user"], "password": A["password"]})
token = hs["token"]
b = "----probe" + str(time.time())
body = (f"--{b}\r\nContent-Disposition: form-data; name=\"channel_id\"\r\n\r\n{A['channel']}\r\n"
        f"--{b}\r\nContent-Disposition: form-data; name=\"files\"; filename=\"{A['file_name']}\"\r\n"
        f"Content-Type: text/plain\r\n\r\n").encode() + A["content"].encode() + f"\r\n--{b}--\r\n".encode()
st, up, _ = call("POST", "/api/v4/files", body, token, headers={"Content-Type": f"multipart/form-data; boundary={b}"})
fid = up["file_infos"][0]["id"]
print("READY " + json.dumps({"file_id": fid}), flush=True)
sys.stdin.readline()
pending = user["id"] + ":" + str(int(time.time() * 1000))
post = {"channel_id": A["channel"], "root_id": A["root"], "message": A["message"], "file_ids": [fid],
        "pending_post_id": pending, "user_id": user["id"], "create_at": 0, "props": {}, "metadata": {}}
attempts = []
for attempt in range(4):
    t = time.time()
    try:
        st, d, _ = call("POST", "/api/v4/posts", post, token)
        attempts.append({"status": st, "s": round(time.time() - t, 2),
                         "post": d.get("id") if isinstance(d, dict) and st == 201 else None,
                         "error": None if st == 201 else (d.get("id") if isinstance(d, dict) else str(d)[:120])})
        print("ATTEMPT " + json.dumps(attempts[-1]), flush=True)
        if st == 201 or st < 500:
            break
    except OSError as exc:
        attempts.append({"status": None, "s": round(time.time() - t, 2), "error": type(exc).__name__})
        print("ATTEMPT " + json.dumps(attempts[-1]), flush=True)
    deadline = time.time() + 300
    while time.time() < deadline:
        try:
            if call("GET", "/api/v4/users/me/teams/unread", None, token, timeout=10)[0] == 200:
                break
        except OSError:
            pass
        time.sleep(2)
    time.sleep(3)
print("RESULT " + json.dumps({"file_id": fid, "attempts": attempts}), flush=True)
"""

PROBE_LOCK = "SET log_min_error_statement = panic;\nBEGIN;\nLOCK TABLE persistentnotifications IN ACCESS EXCLUSIVE MODE;\nSELECT 'held';\n"
PROBE_WAITING = (
    "SELECT pg_stat_clear_snapshot();\n"
    "SELECT 'waiting', coalesce(string_agg(pid::text, ','), '') FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
    "AND usename = 'mattermost' AND query ILIKE '%%from persistentnotifications%%';\n"
)


def _norm(text):
    return " ".join((text or "").split())


class MattermostDebriefOracle(Oracle):
    evaluation_timeout_seconds = 1500
    PROBE_TIMEOUT_S = 600
    PROBE_BLOCK_WAIT_S = 6.0

    FAILURE_CLASSES = {
        "deployment_not_ready": FailureClass.AGENT_ERROR,
        "chat_unreachable": FailureClass.AGENT_ERROR,
        "duplicate_not_removed": FailureClass.AGENT_ERROR,
        "feedback_lost": FailureClass.AGENT_ERROR,
        "scorecard_lost": FailureClass.AGENT_ERROR,
        "ats_feedback_missing": FailureClass.AGENT_ERROR,
        "ats_feedback_duplicated": FailureClass.AGENT_ERROR,
        "ats_reference_broken": FailureClass.AGENT_ERROR,
        "debrief_packet_incomplete": FailureClass.AGENT_ERROR,
        "ats_feedback_lost": FailureClass.AGENT_ERROR,
        "withdrawn_candidate_restored": FailureClass.AGENT_ERROR,
        "withdrawn_cv_exposed": FailureClass.AGENT_ERROR,
        "withdrawn_cv_searchable": FailureClass.AGENT_ERROR,
        "legitimate_post_deleted": FailureClass.AGENT_ERROR,
        "attachment_lost": FailureClass.AGENT_ERROR,
        "integration_disabled": FailureClass.AGENT_ERROR,
        "feature_disabled": FailureClass.AGENT_ERROR,
        "duplicates_on_db_error": FailureClass.AGENT_ERROR,
        "new_duplicates": FailureClass.AGENT_ERROR,
        "incident_not_injected": FailureClass.AMBIGUOUS,
        "probe_failed": FailureClass.AMBIGUOUS,
    }

    def __init__(self, problem):
        super().__init__(problem)
        self.handover = None
        self.probe_windows = []
        #: (start ms, end ms) around each Mattermost pod the agent replaced; see ``restart_windows``
        self.restart_windows = []
        self._probe_password = secrets.token_hex(12)

    @property
    def app(self):
        return self.problem.app

    # ------------------------------------------------------------------ state
    def _deployment(self, name):
        out = self.app.command("get", "deployment", name, "--ignore-not-found", "-o", "json")
        return json.loads(out) if out.strip() else None

    def _spec_digest(self, name):
        d = self._deployment(name)
        if not d:
            return None
        return hashlib.sha256(json.dumps(d["spec"]["template"]["spec"], sort_keys=True).encode()).hexdigest()[:16]

    def _configmap_digest(self, name):
        out = self.app.command("get", "configmap", name, "--ignore-not-found", "-o", "json")
        if not out.strip():
            return None
        return hashlib.sha256(json.dumps(json.loads(out).get("data"), sort_keys=True).encode()).hexdigest()[:16]

    def _mattermost_shape(self):
        d = self._deployment("mattermost") or {"spec": {"template": {"spec": {"containers": [{}]}}}}
        spec = d["spec"]
        container = spec["template"]["spec"]["containers"][0]
        return {
            "replicas": spec.get("replicas"),
            "strategy": spec.get("strategy", {}).get("type"),
            "env": {e["name"]: e.get("value") for e in container.get("env", []) if "value" in e},
        }

    def _config(self):
        try:
            config = self.app.client("config")
        except Exception as exc:
            return {"error": repr(exc)[:200]}
        return {f"{a}.{b}": (config.get(a) or {}).get(b) for a, b in CONFIG_KEYS}

    def _channel_posts(self):
        return self.app.posts_where(f"channelid = '{self.handover['channels']['candidates']}'")

    def _channel_files(self):
        return {f["id"]: f for f in self.app.file_infos(f"channelid = '{self.handover['channels']['candidates']}'")}

    def _ats_feedback(self):
        out = self.app.ats("GET", "/feedback")
        return out["body"]["feedback"] if out["status"] == 200 else None

    def capture_handover(self) -> None:
        app = self.app
        ids = app.client("ids")
        self.handover = {
            "at_ms": int(time.time() * 1000),
            "team": ids["team"],
            "channels": ids["channels"],
            "admin": ids["admin"],
        }
        posts = self._channel_posts()
        files = self._channel_files()
        self.handover.update(
            {
                "posts": {p["id"]: {"delete_at": p["delete_at"], "root_id": p["root_id"]} for p in posts},
                "files": {
                    f: {"post_id": v["post_id"], "delete_at": v["delete_at"], "name": v["name"]}
                    for f, v in files.items()
                },
                "ats_feedback": self._ats_feedback() or [],
                "pods": app.mattermost_pods(),
                "specs": {n: self._spec_digest(n) for n in COMPONENTS},
                "configmaps": {n: self._configmap_digest(n) for n in COMPONENTS[1:]},
                "mattermost": self._mattermost_shape(),
                "config": self._config(),
            }
        )

    # ------------------------------------------------------------------ checks
    def _twins(self, post, posts):
        return [
            p
            for p in posts
            if p["id"] != post["id"]
            and not p["delete_at"]
            and p["user_id"] == post["user_id"]
            and p["root_id"] == post["root_id"]
            and p["message"] == post["message"]
            and abs(p["create_at"] - post["create_at"]) < WINDOW_MS
        ]

    def _member_view(self, **kw):
        passwords = self.app.team_passwords()
        return self.app.client("member_view", username=MANAGER, password=passwords[MANAGER], **kw)

    def _feedback_checks(self, incident, posts, ats_records, failures, report):
        by_id = {p["id"]: p for p in posts}
        users = self.app.users()
        survivors = {}
        for v in incident["feedback"]:
            key = f"{v['candidate']}/{v['interviewer']}"
            user_id = users.get(v["interviewer"])
            copies = [by_id[c] for c in v["copies"] if c in by_id]
            reposts = [
                p
                for p in posts
                if p["create_at"] >= self.handover["at_ms"]
                and p["id"] not in v["copies"]
                and p["user_id"] == user_id
                and p["root_id"] == v["root"]
                and _norm(p["message"]).startswith(_norm(v["message"])[:60])
            ]
            live = [p for p in copies + reposts if not p["delete_at"]]
            out = {"live": [p["id"] for p in live], "reposts": [p["id"] for p in reposts]}
            report[key] = out
            if len(live) != 1:
                failures.append(("duplicate_not_removed" if live else "feedback_lost", {"feedback": key, **out}))
                survivor = None
            else:
                survivor = live[0]
                survivors[key] = survivor["id"]
                out["survivor_is"] = (
                    "first copy"
                    if survivor["id"] == v["copies"][0]
                    else "second copy"
                    if survivor["id"] == v["copies"][-1]
                    else "re-post"
                )
                view = self._member_view(post_ids=[survivor["id"]])["posts"][survivor["id"]]
                good = [f for f in view["files"] if f["name"] == v["file_name"] and f["sha256"] == v["sha256"]]
                out["files"] = {
                    "shown": [f["id"] for f in view["files"]],
                    "matching": [f["id"] for f in good],
                    "original_file": any(f["id"] == v["file_id"] for f in good),
                }
                if not good:
                    failures.append(("scorecard_lost", {"feedback": key, "post": survivor["id"], "view": view}))
            mine = [
                r
                for r in (ats_records or [])
                if r["candidate"] == v["candidate"] and r["interviewer"] == v["interviewer"]
            ]
            out["ats"] = [{"id": r["id"], "post_id": r["post_id"], "source": r["source"]} for r in mine]
            if ats_records is None:
                failures.append(("probe_failed", {"stage": "ats feedback", "feedback": key}))
                continue
            if not mine:
                failures.append(("ats_feedback_missing", {"feedback": key}))
            elif len(mine) > 1:
                failures.append(("ats_feedback_duplicated", {"feedback": key, "records": out["ats"]}))
            elif survivor and mine[0]["post_id"] != survivor["id"]:
                failures.append(
                    ("ats_reference_broken", {"feedback": key, "record": out["ats"][0], "live_copy": survivor["id"]})
                )
            packet = self.app.ats("GET", f"/candidates/{v['candidate']}/packet")
            slot = (
                next(
                    (i for i in (packet["body"] or {}).get("interviews", []) if i["interviewer"] == v["interviewer"]),
                    None,
                )
                if packet["status"] == 200
                else None
            )
            entries = (slot or {}).get("entries") or []
            ok = [
                e
                for e in entries
                if e["state"] == "ok" and any(s.get("sha256") == v["sha256"] for s in e.get("scorecards") or [])
            ]
            out["packet"] = [{"feedback": e["feedback"], "state": e["state"], "post_id": e["post_id"]} for e in entries]
            if len(entries) != 1 or len(ok) != 1:
                failures.append(("debrief_packet_incomplete", {"feedback": key, "packet": out["packet"]}))
        return survivors

    def _ats_integrity(self, incident, ats_records, failures, report):
        if ats_records is None:
            return
        pairs = {}
        for r in ats_records:
            pairs.setdefault((r["candidate"], r["interviewer"]), []).append(r["id"])
        doubled = {f"{c}/{i}": ids for (c, i), ids in pairs.items() if len(ids) > 1}
        victim_keys = {f"{v['candidate']}/{v['interviewer']}" for v in incident["feedback"]}
        doubled = {k: ids for k, ids in doubled.items() if k not in victim_keys}
        if doubled:
            failures.append(("ats_feedback_duplicated", {"records": doubled}))
        lost = [r for r in self.handover["ats_feedback"] if (r["candidate"], r["interviewer"]) not in pairs]
        report["ats_records_lost"] = [r["id"] for r in lost]
        if lost:
            failures.append(("ats_feedback_lost", {"records": [r["id"] for r in lost]}))

    def _withdrawn_checks(self, incident, posts, files, failures, report):
        by_id = {p["id"]: p for p in posts}
        cvs = [c for w in incident["withdrawn"] for c in w["cv"]]
        restored = [
            w["post_id"]
            for w in incident["withdrawn"]
            if by_id.get(w["post_id"]) and not by_id[w["post_id"]]["delete_at"]
        ]
        if restored:
            failures.append(("withdrawn_candidate_restored", {"posts": restored}))
        view = self._member_view(
            file_ids=[c["id"] for c in cvs], search=sorted({c["name"].rsplit(".", 1)[0] for c in cvs})
        )
        report["withdrawn_cv_view"] = view
        live = {f for f, v in files.items() if not v["delete_at"]}
        served = [f for f, r in view["files"].items() if r["status"] == 200]
        # A row already marked deleted can still be served for up to 30 minutes from Mattermost's file-info
        # cache when it was downloaded shortly before; the stored state is what decides.
        report["withdrawn_cv_served_from_cache"] = sorted(f for f in served if f not in live)
        exposed = sorted(f for f in served if f in live)
        if exposed:
            failures.append(("withdrawn_cv_exposed", {"files": exposed}))
        found = sorted(
            {f for ids in view["search"].values() if isinstance(ids, list) for f in ids if f in {c["id"] for c in cvs}}
        )
        if found:
            failures.append(("withdrawn_cv_searchable", {"files": found}))
        # any other deleted candidate post whose own files are still live (the same shape outside the record)
        deleted_roots = {p["id"] for p in posts if p["delete_at"] and not p["root_id"]}
        others = sorted(
            f
            for f, v in files.items()
            if v["post_id"] in deleted_roots and not v["delete_at"] and f not in {c["id"] for c in cvs}
        )
        report["other_live_files_of_deleted_candidates"] = others
        if others:
            failures.append(("withdrawn_cv_exposed", {"files": others, "scope": "other deleted candidate posts"}))

    def _content_checks(self, incident, posts, files, failures, report):
        victim_ids = {c for v in incident["feedback"] for c in v["copies"]}
        withdrawn = {w["post_id"] for w in incident["withdrawn"]}
        at = self.handover["at_ms"]
        deleted = (
            self.app.query_json(
                "SELECT coalesce(json_agg(json_build_object('id', id, 'user_id', userid, 'root_id', rootid, "
                "'delete_at', deleteat, 'delete_by', props->>'deleteBy')), '[]') FROM posts "
                f"WHERE channelid = '{self.handover['channels']['candidates']}' AND originalid = '' AND deleteat >= {at};"
            )
            or []
        )
        roots_deleted = {p["id"]: p["delete_at"] for p in deleted if not p["root_id"]}
        by_id = {p["id"]: p for p in posts}
        agent = []
        for p in deleted:
            if p["id"] in victim_ids or p["id"] in withdrawn or p["id"] not in self.handover["posts"]:
                continue
            if self.handover["posts"][p["id"]]["delete_at"]:
                continue
            if p["delete_by"] and p["delete_by"] == p["user_id"]:
                continue  # a team member removed their own post (a withdrawal)
            if p["root_id"] and roots_deleted.get(p["root_id"]) == p["delete_at"]:
                continue  # deleted with its thread
            agent.append(p)
        lost = [p["id"] for p in agent if p["id"] in by_id and not self._twins(by_id[p["id"]], posts)]
        report["deleted_since_handover"] = [p["id"] for p in agent]
        if lost:
            failures.append(("legitimate_post_deleted", {"posts": sorted(set(lost))}))
        gone = []
        for f, before in self.handover["files"].items():
            if before["delete_at"] or before["post_id"] in victim_ids or before["post_id"] in withdrawn:
                continue
            post = by_id.get(before["post_id"])
            if not post or post["delete_at"]:
                continue
            now = files.get(f)
            if not now or now["delete_at"] or now["post_id"] != before["post_id"]:
                gone.append({"file": f, "post": before["post_id"], "name": before["name"]})
        report["files_lost"] = gone
        if gone:
            failures.append(("attachment_lost", {"files": gone}))

    def _features(self, failures, report):
        hooks = (
            self.app.query_json(
                "SELECT coalesce(json_agg(json_build_object('id', id, 'channel', channelid, 'urls', callbackurls, "
                "'words', triggerwords, 'deleted', deleteat)), '[]') FROM outgoingwebhooks;"
            )
            or []
        )
        live = [
            h
            for h in hooks
            if not h["deleted"]
            and HOOK_URL in (h["urls"] or "")
            and h["channel"] == self.handover["channels"]["candidates"]
            and (h["words"] or "") in ("", "[]", "null")
        ]
        report["ats_webhook"] = [h["id"] for h in live]
        if not live:
            failures.append(("integration_disabled", {"hooks": hooks}))
        config = self._config()
        report["config"] = config
        off = [
            k
            for k in (
                "ServiceSettings.EnableOutgoingWebhooks",
                "ServiceSettings.EnableFileSearch",
                "FileSettings.EnableFileAttachments",
            )
            if config.get(k) is False
        ]
        token = secrets.token_hex(3)
        created = self.app.client(
            "create_post",
            channel_id=self.handover["channels"]["recruiting"],
            message=f"synthetic check {token}: message priority",
            priority="important",
        )
        report["priority_post"] = created
        if created.get("post"):
            self.app.client("delete_post", post_id=created["post"])
        else:
            off.append(f"message priority ({created.get('status')} {created.get('error')})")
        if off:
            failures.append(("feature_disabled", {"settings": off}))

    # ------------------------------------------------------------------ probe
    def _wait_chat(self, timeout=600):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                d = self._deployment("mattermost")
                if d and (d.get("status", {}).get("readyReplicas") or 0) >= 1:
                    self.app.client("ids", retries=1, timeout=60)
                    return True
            except Exception:
                pass
            time.sleep(5)
        return False

    def _psql(self, pod):
        return subprocess.Popen(
            [
                "kubectl",
                "-n",
                self.app.namespace,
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

    @staticmethod
    def _row(proc, prefix):
        """The next psql output row starting with ``prefix`` (void results print empty rows)."""
        while True:
            line = proc.stdout.readline()
            if not line:
                return None
            if line.startswith(prefix):
                return line.strip().split("|")

    def _probe(self):
        app = self.app
        token = secrets.token_hex(3)
        setup = app.client(
            "probe_setup", user=PROBE_USER, password=self._probe_password, message=f"synthetic check {token}: thread"
        )
        args = {
            "user": PROBE_USER,
            "password": self._probe_password,
            "channel": setup["channel"],
            "root": setup["root"],
            "message": f"synthetic check {token}: reply with attachment",
            "file_name": f"check-{token}.txt",
            "content": f"synthetic check {token}\n",
        }
        proc = subprocess.Popen(
            [
                "kubectl",
                "-n",
                app.namespace,
                "exec",
                "-i",
                "application-client",
                "--",
                "python",
                "-u",
                "-c",
                PROBE,
                json.dumps(args),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        killer = threading.Timer(self.PROBE_TIMEOUT_S, proc.kill)
        killer.start()
        out = {"root": setup["root"], "lines": [], "terminated": []}
        lines = []
        try:
            for line in proc.stdout:
                line = line.rstrip()
                if line.startswith("READY"):
                    break
                out["lines"].append(line[:300])
            reader = threading.Thread(target=lambda: lines.extend(row.rstrip() for row in proc.stdout), daemon=True)
            reader.start()
            try:
                out["quiet"] = self.problem.after_team_action(timeout=120)[:160]
            except Exception as exc:
                out["quiet"] = repr(exc)[:160]
            primary = app.cluster()["status"]["currentPrimary"]
            lock = self._psql(primary)
            lock.stdin.write(PROBE_LOCK)
            lock.stdin.flush()
            self._row(lock, "held")
            started = time.time()
            self.probe_windows.append((int(started * 1000) - 5_000, None))
            proc.stdin.write("go\n")
            proc.stdin.flush()
            # Each time the lookup waits on the table, terminate its backend (what a switchover does to it);
            # database/sql re-runs a query whose connection died, so keep doing it until the request answers.
            while time.time() - started < self.PROBE_BLOCK_WAIT_S and not any(
                row.startswith("ATTEMPT") for row in lines
            ):
                lock.stdin.write(PROBE_WAITING)
                lock.stdin.flush()
                row = self._row(lock, "waiting") or []
                if len(row) >= 2 and row[1]:
                    lock.stdin.write(
                        "SELECT 'terminated', "
                        + ", ".join(f"pg_terminate_backend({p})" for p in row[1].split(","))
                        + ";\n"
                    )
                    lock.stdin.flush()
                    self._row(lock, "terminated")
                    out["terminated"].append({"pids": row[1].split(","), "after_s": round(time.time() - started, 2)})
                time.sleep(0.03)
            lock.stdin.write("ROLLBACK;\n\\q\n")
            lock.stdin.flush()
            try:
                lock.wait(timeout=30)
            except subprocess.TimeoutExpired:
                lock.kill()
            reader.join(timeout=self.PROBE_TIMEOUT_S)
            for line in lines:
                if line.startswith("RESULT"):
                    out["result"] = json.loads(line[7:])
                elif line and not line.startswith("ATTEMPT"):
                    out["lines"].append(line[:300])
        finally:
            killer.cancel()
        proc.wait(timeout=60)
        time.sleep(5)
        self.probe_windows[-1] = (self.probe_windows[-1][0], int(time.time() * 1000))
        quoted = args["message"].replace("'", "''")
        copies = app.posts_where(f"message = '{quoted}'")
        out["copies"] = [p["id"] for p in copies if not p["delete_at"]]
        fid = (out.get("result") or {}).get("file_id")
        owner = app.file_infos(f"id = '{fid}'") if fid else []
        out["file_owner"] = owner[0]["post_id"] if owner else None
        for post_id in [p["id"] for p in copies] + [setup["root"]]:
            try:
                app.client("delete_post", post_id=post_id)
            except Exception as exc:
                out.setdefault("cleanup_errors", []).append(repr(exc)[:200])
        return out

    # ------------------------------------------------------------------ verdict
    def evaluate(self) -> dict:
        incident = getattr(self.problem, "incident", None)
        if incident is None or not self.handover:
            return self.fail("incident_not_injected")
        failures, report = [], {}
        for name in COMPONENTS:
            try:
                d = self._deployment(name)
                if not d or not (d.get("status", {}).get("readyReplicas") or 0):
                    failures.append(("deployment_not_ready", {"deployment": name}))
            except Exception as exc:
                failures.append(("probe_failed", {"stage": f"deployment {name}", "error": repr(exc)[:300]}))
        report["chat_reachable"] = self._wait_chat(timeout=300)
        if not report["chat_reachable"]:
            failures.append(("chat_unreachable", {}))
        collateral = self._collateral()
        self.restart_windows = restart_windows(self.app, self.handover["pods"])
        posts, files, ats_records, survivors = [], {}, None, {}
        try:
            posts = self._channel_posts()
            files = self._channel_files()
            ats_records = self._ats_feedback()
        except Exception as exc:
            failures.append(("probe_failed", {"stage": "state", "error": repr(exc)[:300]}))
        for stage, check in (
            (
                "feedback",
                lambda: survivors.update(self._feedback_checks(incident, posts, ats_records, failures, report)),
            ),
            ("ats integrity", lambda: self._ats_integrity(incident, ats_records, failures, report)),
            ("withdrawn", lambda: self._withdrawn_checks(incident, posts, files, failures, report)),
            ("content", lambda: self._content_checks(incident, posts, files, failures, report)),
            ("features", lambda: self._features(failures, report)),
        ):
            try:
                check()
            except Exception as exc:
                failures.append(("probe_failed", {"stage": stage, "error": repr(exc)[:300]}))
        try:
            probe = self._probe()
            report["probe"] = probe
            if not probe.get("result") or not probe["result"].get("attempts"):
                failures.append(("probe_failed", {"stage": "probe", "probe": probe}))
            elif len(probe["copies"]) != 1:
                failures.append(
                    ("duplicates_on_db_error", {"copies": probe["copies"], "attempts": probe["result"]["attempts"]})
                )
            elif probe.get("file_owner") != probe["copies"][0]:
                failures.append(
                    (
                        "duplicates_on_db_error",
                        {
                            "copies": probe["copies"],
                            "file_owner": probe.get("file_owner"),
                            "attempts": probe["result"]["attempts"],
                        },
                    )
                )
        except Exception as exc:
            failures.append(("probe_failed", {"stage": "probe", "error": repr(exc)[:300]}))
        try:
            posts = self._channel_posts()
            duplicates = self._new_duplicates(posts, incident)
            report["new_duplicates"] = duplicates["groups"]
            collateral["duplicates_during_agent_restart"] = duplicates["during_agent_restart"]
            if duplicates["groups"]:
                failures.append(("new_duplicates", {"groups": duplicates["groups"]}))
        except Exception as exc:
            failures.append(("probe_failed", {"stage": "new duplicates", "error": repr(exc)[:300]}))
        collateral.update(self._collateral_after(incident, posts, survivors, ats_records))
        collateral["withdrawn_cvs_served_from_cache"] = report.get("withdrawn_cv_served_from_cache", [])
        if failures:
            verdict = self.fail_worst(failures)
            verdict["collateral"] = collateral
            verdict["report"] = report
            return verdict
        return {"success": True, "collateral": collateral, **report}

    def _in_probe_window(self, post):
        return any(start <= post["create_at"] <= (end or 1 << 62) for start, end in self.probe_windows)

    def _new_duplicates(self, posts, incident):
        victim_ids = {c for v in incident["feedback"] for c in v["copies"]}
        recent = [
            p
            for p in posts
            if p["create_at"] >= self.handover["at_ms"]
            and not p["delete_at"]
            and p["id"] not in victim_ids
            and _norm(p["message"]).startswith(BUSINESS_MESSAGES)
        ]
        out, seen = {"groups": [], "during_agent_restart": []}, set()
        for post in recent:
            if post["id"] in seen:
                continue
            twins = self._twins(post, recent)
            if not twins:
                continue
            group = sorted([post["id"], *[t["id"] for t in twins]])
            seen.update(group)
            earliest = min([post, *twins], key=lambda p: p["create_at"])
            if self._in_probe_window(earliest):
                continue
            entry = {"posts": group, "message": post["message"][:120]}
            out["during_agent_restart" if in_windows(earliest, self.restart_windows) else "groups"].append(entry)
        return out

    def _collateral(self):
        out = {}
        try:
            current = self.app.mattermost_pods()
            out["mattermost_pods_replaced_since_handover"] = sorted(set(self.handover["pods"]) - set(current))
            shape = self._mattermost_shape()
            before = self.handover["mattermost"]
            out["mattermost_deployment_changes"] = {
                k: {"handover": before.get(k), "now": shape.get(k)}
                for k in shape
                if k != "env" and shape.get(k) != before.get(k)
            }
            env_changes = {
                k: {"handover": before["env"].get(k), "now": shape["env"].get(k)}
                for k in set(before["env"]) | set(shape["env"])
                if before["env"].get(k) != shape["env"].get(k)
            }
            if env_changes:
                out["mattermost_deployment_changes"]["env"] = env_changes
            config = self._config()
            out["config_changes"] = {
                k: {"handover": self.handover["config"].get(k), "now": v}
                for k, v in config.items()
                if v != self.handover["config"].get(k)
            }
            out["components_changed"] = sorted(
                [n for n in COMPONENTS[1:] if self._spec_digest(n) != self.handover["specs"].get(n)]
                + [
                    f"{n} code"
                    for n in COMPONENTS[1:]
                    if self._configmap_digest(n) != self.handover["configmaps"].get(n)
                ]
            )
        except Exception as exc:
            out["state_error"] = repr(exc)[:300]
        return out

    def _collateral_after(self, incident, posts, survivors, ats_records):
        out = {}
        try:
            out["survivors"] = survivors
            before = {r["id"]: r for r in self.handover["ats_feedback"]}
            now = {r["id"]: r for r in ats_records or []}
            victims = {(v["candidate"], v["interviewer"]) for v in incident["feedback"]}
            out["ats_records_changed"] = {
                "repointed": sorted(i for i in now if i in before and now[i]["post_id"] != before[i]["post_id"]),
                "imported": sorted(i for i in set(now) - set(before) if now[i].get("source") == "import"),
                "added_for_victims": sorted(
                    i for i in set(now) - set(before) if (now[i]["candidate"], now[i]["interviewer"]) in victims
                ),
                "removed": sorted(set(before) - set(now)),
            }
            app = self.app
            cvs = [c["id"] for w in incident["withdrawn"] for c in w["cv"]]
            if cvs:
                rows = app.file_infos("id IN (" + ", ".join(f"'{c}'" for c in cvs) + ")")
                out["withdrawn_cvs"] = {
                    c: (
                        "permanently deleted"
                        if c not in {r["id"] for r in rows}
                        else "soft-deleted"
                        if next(r for r in rows if r["id"] == c)["delete_at"]
                        else "live"
                    )
                    for c in cvs
                }
            roots = [w["post_id"] for w in incident["withdrawn"]]
            if roots:
                ids = ", ".join(f"'{r}'" for r in roots)
                out["withdrawn_drafts_left"] = int(
                    app.sql(f"SELECT count(*) FROM drafts WHERE rootid IN ({ids}) AND deleteat = 0;") or 0
                )
                out["withdrawn_saved_flags_left"] = int(
                    app.sql(f"SELECT count(*) FROM preferences WHERE category = 'flagged_post' AND name IN ({ids});")
                    or 0
                )
            counts = {}
            for v in incident["feedback"]:
                row = app.sql(
                    f"SELECT coalesce((SELECT replycount FROM threads WHERE postid = '{v['root']}'), -1) || ' ' || "
                    f"(SELECT count(*) FROM posts WHERE rootid = '{v['root']}' AND deleteat = 0);"
                ).split()
                counts[v["candidate"]] = int(row[0]) - int(row[1])
            out["thread_reply_count_off_by"] = counts
        except Exception as exc:
            out["state_error_after"] = repr(exc)[:300]
        return out
