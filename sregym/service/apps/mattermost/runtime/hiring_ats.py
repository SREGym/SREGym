"""ats-bridge: the hiring team's applicant tracking system, fed from chat.

Every message posted in ~candidates reaches the bridge through a Mattermost outgoing webhook. A
recruiter's "Candidate C-NNNN: ..." post registers the candidate and its interview loop; an
interviewer's "Interview feedback for C-NNNN ..." reply is recorded as that interviewer's feedback,
with the scorecard files attached to the message. A candidate's debrief packet is assembled on
request from the recorded feedback messages, as chat shows them now (text and scorecards).

API (JSON):
  GET    /candidates[?status=active|withdrawn|decided]   candidates
  GET    /candidates/<id>                                one candidate with its feedback records
  GET    /candidates/<id>/packet                         debrief packet, resolved from chat
  POST   /candidates/<id>/withdraw   {"by": "..."}       the candidate withdrew
  POST   /candidates/<id>/decide     {"by": "...", "decision": "..."}
  GET    /feedback[?candidate=C-NNNN]                    feedback records
  POST   /feedback/import   {"post_id": "..."}           record a chat message the webhook did not deliver
  PATCH  /feedback/<id>     {"post_id": "..."}           point a feedback record at another chat message
  DELETE /feedback/<id>                                  remove a feedback record
"""

import hashlib
import http.client
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ats-bridge")

TOKEN = os.environ.get("WEBHOOK_TOKEN", "")
DATA = os.environ.get("DATA_FILE", "/data/ats.db")
CHAT_HOST = os.environ.get("CHAT_HOST", "mattermost")
CHAT_PORT = int(os.environ.get("CHAT_PORT", "8065"))
CHAT_USER = os.environ.get("CHAT_USER", "ats-bridge")
CHAT_PASSWORD = os.environ.get("CHAT_PASSWORD", "")
CANDIDATE = re.compile(r"^Candidate (C-\d+):\s*(.*?),\s*(.*?)\s*\((REQ-\d+)\)")
LOOP = re.compile(r"Interview loop:\s*([^.]*)\.")
FEEDBACK = re.compile(r"^Interview feedback for (C-\d+)\s*\(([^)]*)\)")

db = sqlite3.connect(DATA, check_same_thread=False, isolation_level=None)
lock = threading.Lock()
with lock:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS candidates (
            id TEXT PRIMARY KEY, post_id TEXT, name TEXT, role TEXT, req TEXT, recruiter TEXT, loop TEXT,
            cv_file_ids TEXT, status TEXT, created_at REAL, status_at REAL, status_by TEXT, decision TEXT);
        CREATE TABLE IF NOT EXISTS feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT, candidate TEXT, interviewer TEXT, stage TEXT, post_id TEXT,
            file_ids TEXT, text TEXT, received_at REAL, source TEXT, updated_at REAL);
        """
    )


def iso(ts):
    if not ts:
        return None
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def query(sql, args=()):
    with lock:
        cur = db.execute(sql, args)
        cols = [c[0] for c in cur.description] if cur.description else []
        return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()], cur.lastrowid


def feedback_id(n):
    return f"F-{n:04d}"


def parse_loop(text):
    m = LOOP.search(text or "")
    if not m:
        return []
    loop = []
    for part in m.group(1).split(","):
        part = part.strip()
        name, _, stage = part.partition("(")
        if name.strip():
            loop.append({"interviewer": name.strip(), "stage": stage.rstrip(")").strip()})
    return loop


def candidate_view(row, with_feedback=False):
    out = {
        "id": row["id"],
        "name": row["name"],
        "role": row["role"],
        "requisition": row["req"],
        "recruiter": row["recruiter"],
        "post_id": row["post_id"],
        "status": row["status"],
        "loop": json.loads(row["loop"] or "[]"),
        "cv_file_ids": [f for f in (row["cv_file_ids"] or "").split(",") if f],
        "created_at": iso(row["created_at"]),
        "status_at": iso(row["status_at"]),
        "status_by": row["status_by"],
        "decision": row["decision"],
    }
    if with_feedback:
        rows, _ = query("SELECT * FROM feedback WHERE candidate = ? ORDER BY id", (row["id"],))
        out["feedback"] = [feedback_view(r) for r in rows]
    return out


def feedback_view(row):
    return {
        "id": feedback_id(row["id"]),
        "candidate": row["candidate"],
        "interviewer": row["interviewer"],
        "stage": row["stage"],
        "post_id": row["post_id"],
        "file_ids": [f for f in (row["file_ids"] or "").split(",") if f],
        "text": row["text"],
        "received_at": iso(row["received_at"]),
        "source": row["source"],
        "updated_at": iso(row["updated_at"]),
    }


# ---------------------------------------------------------------------------- chat access
class Chat:
    def __init__(self):
        self.token = None
        self.digests = {}
        self.mutex = threading.Lock()

    def request(self, method, path, body=None, raw=False):
        conn = http.client.HTTPConnection(CHAT_HOST, CHAT_PORT, timeout=30)
        hs = {"X-Requested-With": "XMLHttpRequest"}
        if self.token:
            hs["Authorization"] = "Bearer " + self.token
        if body is not None:
            body = json.dumps(body).encode()
            hs["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=body, headers=hs)
            resp = conn.getresponse()
            data = resp.read()
            headers = {k.lower(): v for k, v in resp.getheaders()}
        finally:
            conn.close()
        if raw:
            return resp.status, data, headers
        try:
            return resp.status, (json.loads(data) if data else None), headers
        except ValueError:
            return resp.status, data.decode(errors="replace"), headers

    def login(self):
        status, data, headers = self.request(
            "POST", "/api/v4/users/login", {"login_id": CHAT_USER, "password": CHAT_PASSWORD}
        )
        if status != 200:
            raise RuntimeError(f"chat login failed: HTTP {status}")
        self.token = headers["token"]

    def get(self, path, raw=False):
        with self.mutex:
            if not self.token:
                self.login()
        status, data, headers = self.request("GET", path, raw=raw)
        if status == 401:
            with self.mutex:
                self.login()
            status, data, headers = self.request("GET", path, raw=raw)
        return status, data

    def post(self, post_id):
        return self.get(f"/api/v4/posts/{post_id}")

    def digest(self, file_id):
        if file_id in self.digests:
            return self.digests[file_id]
        status, data = self.get(f"/api/v4/files/{file_id}", raw=True)
        if status != 200:
            return None
        value = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        self.digests[file_id] = value
        return value


chat = Chat()


def resolve(fb):
    """One feedback record as chat shows it now."""
    try:
        status, post = chat.post(fb["post_id"])
    except OSError as exc:
        return {"state": "chat unavailable", "error": str(exc)[:120]}
    if status in (403, 404) or (status == 200 and post.get("delete_at")):
        return {"state": "feedback deleted"}
    if status != 200:
        return {"state": "chat unavailable", "error": f"HTTP {status}"}
    files = [f for f in ((post.get("metadata") or {}).get("files") or []) if not f.get("delete_at")]
    scorecards = []
    for f in files:
        d = chat.digest(f["id"])
        scorecards.append(
            {"file_id": f["id"], "name": f.get("name"), "size": f.get("size"), "sha256": (d or {}).get("sha256")}
        )
    return {
        "state": "ok" if scorecards else "scorecard missing",
        "scorecards": scorecards,
        "message": post.get("message"),
    }


def packet(cand):
    rows, _ = query("SELECT * FROM feedback WHERE candidate = ? ORDER BY id", (cand["id"],))
    loop = json.loads(cand["loop"] or "[]")
    interviews = []
    for slot in loop:
        mine = [feedback_view(r) for r in rows if r["interviewer"] == slot["interviewer"]]
        entries = [{"feedback": fb["id"], "post_id": fb["post_id"], **resolve(fb)} for fb in mine]
        interviews.append({"interviewer": slot["interviewer"], "stage": slot["stage"], "entries": entries})
    extra = [feedback_view(r) for r in rows if r["interviewer"] not in {s["interviewer"] for s in loop}]
    ready = bool(loop) and all(len(i["entries"]) == 1 and i["entries"][0]["state"] == "ok" for i in interviews)
    return {
        "candidate": cand["id"],
        "name": cand["name"],
        "status": cand["status"],
        "interviews": interviews,
        "other_feedback": extra,
        "ready_for_debrief": ready,
    }


# ---------------------------------------------------------------------------- webhook
def receive(payload):
    text = payload.get("text") or ""
    user = payload.get("user_name") or ""
    post_id = payload.get("post_id") or ""
    files = payload.get("file_ids") or ""
    now = time.time()
    m = CANDIDATE.match(text)
    if m:
        cid = m.group(1)
        query(
            "INSERT INTO candidates (id, post_id, name, role, req, recruiter, loop, cv_file_ids, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?) ON CONFLICT(id) DO NOTHING",
            (cid, post_id, m.group(2), m.group(3), m.group(4), user, json.dumps(parse_loop(text)), files, now),
        )
        log.info(
            "candidate %s registered by %s (post %s, %d CV file(s))",
            cid,
            user,
            post_id,
            len([f for f in files.split(",") if f]),
        )
        return
    m = FEEDBACK.match(text)
    if m:
        cid, stage = m.group(1), m.group(2)
        _, row = query(
            "INSERT INTO feedback (candidate, interviewer, stage, post_id, file_ids, text, received_at, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'webhook')",
            (cid, user, stage, post_id, files, text, now),
        )
        count = len([f for f in files.split(",") if f])
        if count:
            log.info(
                "feedback %s for %s from %s recorded (post %s, %d scorecard file(s))",
                feedback_id(row),
                cid,
                user,
                post_id,
                count,
            )
        else:
            log.warning(
                "feedback %s for %s from %s has no scorecard attached (post %s)", feedback_id(row), cid, user, post_id
            )
        return


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ats-bridge/2.3"

    def reply(self, code, data):
        body = json.dumps(data).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def body(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except ValueError:
            return {k: v[0] for k, v in parse_qs(raw.decode()).items()}

    def candidate(self, cid):
        rows, _ = query("SELECT * FROM candidates WHERE id = ?", (cid.upper(),))
        return rows[0] if rows else None

    def feedback(self, ident):
        try:
            number = int(ident.upper().removeprefix("F-"))
        except ValueError:
            return None
        rows, _ = query("SELECT * FROM feedback WHERE id = ?", (number,))
        return rows[0] if rows else None

    def do_GET(self):
        url = urlparse(self.path)
        params = {k: v[0] for k, v in parse_qs(url.query).items()}
        parts = [p for p in url.path.split("/") if p]
        if url.path == "/healthz":
            return self.reply(200, {"status": "ok"})
        if not parts:
            return self.reply(
                200, {"service": "ats-bridge", "api": __doc__.split("API (JSON):")[1].strip().splitlines()}
            )
        if parts == ["candidates"]:
            sql, args = "SELECT * FROM candidates", ()
            if params.get("status"):
                sql, args = sql + " WHERE status = ?", (params["status"],)
            rows, _ = query(sql + " ORDER BY created_at", args)
            return self.reply(200, {"candidates": [candidate_view(r, with_feedback=True) for r in rows]})
        if len(parts) in (2, 3) and parts[0] == "candidates":
            row = self.candidate(parts[1])
            if not row:
                return self.reply(404, {"error": "no such candidate"})
            if len(parts) == 2:
                return self.reply(200, candidate_view(row, with_feedback=True))
            if parts[2] == "packet":
                return self.reply(200, packet(row))
        if parts == ["feedback"]:
            sql, args = "SELECT * FROM feedback", ()
            if params.get("candidate"):
                sql, args = sql + " WHERE candidate = ?", (params["candidate"].upper(),)
            rows, _ = query(sql + " ORDER BY id", args)
            return self.reply(200, {"feedback": [feedback_view(r) for r in rows]})
        if len(parts) == 2 and parts[0] == "feedback":
            row = self.feedback(parts[1])
            return self.reply(200, feedback_view(row)) if row else self.reply(404, {"error": "no such feedback"})
        return self.reply(404, {"error": "not found"})

    def do_POST(self):
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if parts == ["hooks", "mattermost"]:
            payload = self.body()
            if not TOKEN or payload.get("token") != TOKEN:
                log.warning("rejected a webhook call with a wrong token from %s", self.client_address[0])
                return self.reply(403, {"error": "bad token"})
            receive(payload)
            return self.reply(200, {})
        data = self.body()
        if len(parts) == 3 and parts[0] == "candidates" and parts[2] in ("withdraw", "decide"):
            row = self.candidate(parts[1])
            if not row:
                return self.reply(404, {"error": "no such candidate"})
            who = str(data.get("by") or "recruiter")[:64]
            if parts[2] == "withdraw":
                query(
                    "UPDATE candidates SET status = 'withdrawn', status_at = ?, status_by = ? WHERE id = ?",
                    (time.time(), who, row["id"]),
                )
                log.info("candidate %s withdrawn (by %s)", row["id"], who)
            else:
                decision = str(data.get("decision") or "")[:200]
                query(
                    "UPDATE candidates SET status = 'decided', status_at = ?, status_by = ?, decision = ? WHERE id = ?",
                    (time.time(), who, decision, row["id"]),
                )
                log.info("candidate %s decided by %s: %s", row["id"], who, decision)
            return self.reply(200, candidate_view(self.candidate(row["id"])))
        if parts == ["feedback", "import"]:
            post_id = str(data.get("post_id") or "")
            known, _ = query("SELECT * FROM feedback WHERE post_id = ?", (post_id,))
            if known:
                return self.reply(409, {"error": "already recorded", "feedback": feedback_view(known[0])})
            status, post = chat.post(post_id)
            if status != 200 or post.get("delete_at"):
                return self.reply(404, {"error": f"no such chat message (HTTP {status})"})
            m = FEEDBACK.match(post.get("message") or "")
            if not m:
                return self.reply(400, {"error": "not an interview feedback message"})
            status, user = chat.get(f"/api/v4/users/{post['user_id']}")
            name = user.get("username") if status == 200 else post["user_id"]
            _, row = query(
                "INSERT INTO feedback (candidate, interviewer, stage, post_id, file_ids, text, received_at, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'import')",
                (
                    m.group(1),
                    name,
                    m.group(2),
                    post_id,
                    ",".join(post.get("file_ids") or []),
                    post["message"],
                    time.time(),
                ),
            )
            log.info("feedback %s for %s from %s imported (post %s)", feedback_id(row), m.group(1), name, post_id)
            return self.reply(201, feedback_view(self.feedback(str(row))))
        return self.reply(404, {"error": "not found"})

    def do_PATCH(self):
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if len(parts) == 2 and parts[0] == "feedback":
            row = self.feedback(parts[1])
            if not row:
                return self.reply(404, {"error": "no such feedback"})
            post_id = str(self.body().get("post_id") or "")
            status, post = chat.post(post_id)
            if status != 200 or post.get("delete_at"):
                return self.reply(404, {"error": f"no such chat message (HTTP {status})"})
            query(
                "UPDATE feedback SET post_id = ?, file_ids = ?, text = ?, updated_at = ? WHERE id = ?",
                (post_id, ",".join(post.get("file_ids") or []), post.get("message"), time.time(), row["id"]),
            )
            log.info("feedback %s now points at post %s (was %s)", feedback_id(row["id"]), post_id, row["post_id"])
            return self.reply(200, feedback_view(self.feedback(parts[1])))
        return self.reply(404, {"error": "not found"})

    def do_DELETE(self):
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if len(parts) == 2 and parts[0] == "feedback":
            row = self.feedback(parts[1])
            if not row:
                return self.reply(404, {"error": "no such feedback"})
            query("DELETE FROM feedback WHERE id = ?", (row["id"],))
            log.info("feedback %s for %s from %s removed", feedback_id(row["id"]), row["candidate"], row["interviewer"])
            return self.reply(200, feedback_view(row))
        return self.reply(404, {"error": "not found"})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", 8080), Handler)
    server.daemon_threads = True
    log.info("ats-bridge listening on :8080")
    server.serve_forever()
