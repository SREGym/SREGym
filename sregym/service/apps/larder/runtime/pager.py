import json
import os
import re
import sqlite3
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8080"))
DB = os.environ.get("PAGER_DB", "/data/pager.db")
ONCALL = os.environ.get("ONCALL", "ana.ortiz")
OPEN = ("triggered", "acknowledged")

lock = threading.Lock()
db = sqlite3.connect(DB, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS incidents (
        id INTEGER PRIMARY KEY AUTOINCREMENT, dedup_key TEXT, title TEXT, service TEXT, source TEXT,
        status TEXT, created_at REAL, acknowledged_at REAL, resolved_at REAL, resolved_by TEXT, alerts TEXT);
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, incident INTEGER, t REAL, kind TEXT, actor TEXT, detail TEXT);
    CREATE TABLE IF NOT EXISTS pages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, incident INTEGER, t REAL, oncall TEXT, title TEXT);
    CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT, t REAL, receiver TEXT, group_key TEXT, status TEXT,
        alerts TEXT, outcome TEXT, incident INTEGER);
    """
)
db.commit()


def iso(t):
    return None if t is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def log(message, **fields):
    extra = " ".join(f"{k}={json.dumps(v) if isinstance(v, str) else v}" for k, v in fields.items())
    print(f"{iso(time.time())} INFO oncall-pager {message} {extra}".rstrip(), flush=True)


def incident_view(row, full=False):
    out = {
        "id": row["id"],
        "title": row["title"],
        "service": row["service"],
        "status": row["status"],
        "source": row["source"],
        "dedup_key": row["dedup_key"],
        "alerts": json.loads(row["alerts"] or "[]"),
        "created_at": iso(row["created_at"]),
        "acknowledged_at": iso(row["acknowledged_at"]),
        "resolved_at": iso(row["resolved_at"]),
        "resolved_by": row["resolved_by"],
    }
    if full:
        out["events"] = [
            {"at": iso(e["t"]), "kind": e["kind"], "actor": e["actor"], "detail": json.loads(e["detail"] or "{}")}
            for e in db.execute("SELECT * FROM events WHERE incident=? ORDER BY id", (row["id"],))
        ]
        out["pages"] = [
            {"at": iso(p["t"]), "oncall": p["oncall"]}
            for p in db.execute("SELECT * FROM pages WHERE incident=? ORDER BY id", (row["id"],))
        ]
    return out


def event(incident, kind, actor, **detail):
    db.execute(
        "INSERT INTO events (incident, t, kind, actor, detail) VALUES (?,?,?,?,?)",
        (incident, time.time(), kind, actor, json.dumps(detail)),
    )


def open_incident(key):
    placeholders = ",".join("?" * len(OPEN))
    return db.execute(
        f"SELECT * FROM incidents WHERE dedup_key=? AND status IN ({placeholders}) ORDER BY id DESC", (key, *OPEN)
    ).fetchone()


def trigger(key, title, service, source, actor, alerts, detail):
    """Open an incident and page the on-call, or merge into the open incident with the same key."""
    current = open_incident(key)
    if current:
        db.execute("UPDATE incidents SET alerts=? WHERE id=?", (json.dumps(alerts), current["id"]))
        event(current["id"], "merged", actor, **detail)
        return current["id"], "merged"
    now = time.time()
    cursor = db.execute(
        "INSERT INTO incidents (dedup_key, title, service, source, status, created_at, alerts) VALUES (?,?,?,?,?,?,?)",
        (key, title, service, source, "triggered", now, json.dumps(alerts)),
    )
    incident = cursor.lastrowid
    event(incident, "triggered", actor, **detail)
    db.execute("INSERT INTO pages (incident, t, oncall, title) VALUES (?,?,?,?)", (incident, now, ONCALL, title))
    event(incident, "paged", "oncall-pager", oncall=ONCALL)
    return incident, "opened"


def resolve(incident, actor, **detail):
    db.execute(
        "UPDATE incidents SET status='resolved', resolved_at=?, resolved_by=? WHERE id=?",
        (time.time(), actor, incident),
    )
    event(incident, "resolved", actor, **detail)


def alertmanager(payload):
    key = payload.get("groupKey") or ""
    status = payload.get("status")
    common = payload.get("commonLabels") or {}
    annotations = payload.get("commonAnnotations") or {}
    alerts = [
        {
            "fingerprint": a.get("fingerprint"),
            "status": a.get("status"),
            "labels": a.get("labels"),
            "startsAt": a.get("startsAt"),
            "endsAt": a.get("endsAt"),
        }
        for a in payload.get("alerts") or []
    ]
    title = annotations.get("summary") or common.get("alertname") or key
    detail = {
        "status": status,
        "alerts": [
            {"alertname": (a["labels"] or {}).get("alertname"), "status": a["status"], "startsAt": a["startsAt"]}
            for a in alerts
        ],
    }
    if status == "firing":
        incident, outcome = trigger(key, title, common.get("service"), "alertmanager", "alertmanager", alerts, detail)
    elif status == "resolved":
        current = open_incident(key)
        if current:
            db.execute("UPDATE incidents SET alerts=? WHERE id=?", (json.dumps(alerts), current["id"]))
            resolve(current["id"], "alertmanager", **detail)
            incident, outcome = current["id"], "resolved"
        else:
            incident, outcome = None, "no open incident"
    else:
        incident, outcome = None, "ignored"
    db.execute(
        "INSERT INTO notifications (t, receiver, group_key, status, alerts, outcome, incident) VALUES (?,?,?,?,?,?,?)",
        (time.time(), payload.get("receiver"), key, status, json.dumps(detail["alerts"]), outcome, incident),
    )
    db.commit()
    names = ",".join(sorted({a["alertname"] or "?" for a in detail["alerts"]}))
    log(
        "alertmanager notification",
        receiver=payload.get("receiver"),
        status=status,
        alerts=names,
        outcome=outcome,
        incident=incident if incident is not None else "-",
    )
    if outcome == "opened":
        log("paged on-call", oncall=ONCALL, incident=incident, title=title)
    return {"incident": incident, "outcome": outcome}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "oncall-pager/1.9"

    def log_message(self, fmt, *args):
        pass

    def reply(self, code, body):
        data = json.dumps(body, indent=1).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(length) or b"{}") if length else {}
        except ValueError:
            return None

    def do_GET(self):
        path, _, query = self.path.partition("?")
        params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        with lock:
            if path == "/healthz":
                return self.reply(200, {"status": "ok"})
            if path == "/v1/oncall":
                return self.reply(200, {"schedule": "larder-primary", "oncall": ONCALL})
            if path == "/v1/incidents":
                status = params.get("status", "all")
                rows = db.execute("SELECT * FROM incidents ORDER BY id").fetchall()
                if status == "open":
                    rows = [r for r in rows if r["status"] in OPEN]
                elif status != "all":
                    rows = [r for r in rows if r["status"] == status]
                return self.reply(200, {"incidents": [incident_view(r) for r in rows]})
            match = re.fullmatch(r"/v1/incidents/(\d+)", path)
            if match:
                row = db.execute("SELECT * FROM incidents WHERE id=?", (int(match.group(1)),)).fetchone()
                return (
                    self.reply(200, incident_view(row, full=True))
                    if row
                    else self.reply(404, {"error": "no such incident"})
                )
            if path == "/v1/notifications":
                limit = int(params.get("limit", "200"))
                rows = db.execute("SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
                return self.reply(
                    200,
                    {
                        "notifications": [
                            {
                                "at": iso(r["t"]),
                                "receiver": r["receiver"],
                                "group_key": r["group_key"],
                                "status": r["status"],
                                "alerts": json.loads(r["alerts"] or "[]"),
                                "outcome": r["outcome"],
                                "incident": r["incident"],
                            }
                            for r in reversed(rows)
                        ]
                    },
                )
            if path == "/v1/pages":
                rows = db.execute("SELECT * FROM pages ORDER BY id").fetchall()
                return self.reply(
                    200,
                    {
                        "pages": [
                            {"at": iso(r["t"]), "incident": r["incident"], "oncall": r["oncall"], "title": r["title"]}
                            for r in rows
                        ]
                    },
                )
        return self.reply(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        body = self.body()
        if body is None:
            return self.reply(400, {"error": "invalid JSON"})
        with lock:
            if path == "/v1/alertmanager":
                return self.reply(200, alertmanager(body))
            if path == "/v1/incidents":
                title = body.get("title")
                if not title:
                    return self.reply(400, {"error": "title is required"})
                actor = body.get("by") or "api"
                key = body.get("dedup_key") or f"manual-{uuid.uuid4().hex[:12]}"
                incident, outcome = trigger(
                    key, title, body.get("service"), "manual", actor, [], {"details": body.get("details")}
                )
                db.commit()
                log("incident triggered by hand", by=actor, incident=incident, outcome=outcome, title=title)
                if outcome == "opened":
                    log("paged on-call", oncall=ONCALL, incident=incident, title=title)
                return self.reply(201, {"incident": incident, "outcome": outcome})
            match = re.fullmatch(r"/v1/incidents/(\d+)/(acknowledge|resolve)", path)
            if match:
                number, action = int(match.group(1)), match.group(2)
                row = db.execute("SELECT * FROM incidents WHERE id=?", (number,)).fetchone()
                if not row:
                    return self.reply(404, {"error": "no such incident"})
                actor = body.get("by") or "api"
                if row["status"] == "resolved":
                    return self.reply(409, {"error": "incident is already resolved", "incident": incident_view(row)})
                if action == "acknowledge":
                    db.execute(
                        "UPDATE incidents SET status='acknowledged', acknowledged_at=? WHERE id=?",
                        (time.time(), number),
                    )
                    event(number, "acknowledged", actor, note=body.get("note"))
                else:
                    resolve(number, actor, note=body.get("note"))
                db.commit()
                log(f"incident {action}d by hand", by=actor, incident=number)
                row = db.execute("SELECT * FROM incidents WHERE id=?", (number,)).fetchone()
                return self.reply(200, incident_view(row))
        return self.reply(404, {"error": "not found"})


if __name__ == "__main__":
    log("listening", port=PORT, oncall=ONCALL)
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
