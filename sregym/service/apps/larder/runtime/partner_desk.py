import json
import os
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8080"))
DB = os.environ.get("DESK_DB", "/data/desk.db")
OPEN = ("open",)
#: Larder's support contracts with its API partners. A P1 case is opened with the partner's integration desk
#: and billed per case under the premium support plans.
CONTRACTS = {
    "card-gateway": {
        "vendor": "Paylane",
        "plan": "Premium Merchant Support",
        "p1_fee_eur": 180,
        "desk": "Paylane merchant integration desk",
    },
    "delivery-slots": {
        "vendor": "RouteRunner",
        "plan": "Enterprise Support",
        "p1_fee_eur": 120,
        "desk": "RouteRunner partner operations",
    },
    "address-lookup": {
        "vendor": "AddressFinder",
        "plan": "Premium Support",
        "p1_fee_eur": 150,
        "desk": "AddressFinder support",
    },
}

lock = threading.Lock()
db = sqlite3.connect(DB, check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS cases (
        id INTEGER PRIMARY KEY AUTOINCREMENT, partner TEXT, vendor TEXT, title TEXT, group_key TEXT, source TEXT,
        priority TEXT, status TEXT, opened_at REAL, opened_by TEXT, closed_at REAL, closed_by TEXT, fee_eur INTEGER);
    CREATE TABLE IF NOT EXISTS updates (
        id INTEGER PRIMARY KEY AUTOINCREMENT, case_id INTEGER, t REAL, kind TEXT, actor TEXT, detail TEXT);
    CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT, t REAL, receiver TEXT, group_key TEXT, status TEXT,
        alerts TEXT, outcome TEXT, case_id INTEGER);
    """
)
db.commit()


def iso(t):
    return None if t is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def log(message, **fields):
    extra = " ".join(f"{k}={json.dumps(v) if isinstance(v, str) else v}" for k, v in fields.items())
    print(f"{iso(time.time())} INFO partner-desk {message} {extra}".rstrip(), flush=True)


def case_view(row, full=False):
    out = {
        "id": row["id"],
        "partner": row["partner"],
        "vendor": row["vendor"],
        "title": row["title"],
        "priority": row["priority"],
        "status": row["status"],
        "source": row["source"],
        "group_key": row["group_key"],
        "opened_at": iso(row["opened_at"]),
        "opened_by": row["opened_by"],
        "closed_at": iso(row["closed_at"]),
        "closed_by": row["closed_by"],
        "fee_eur": row["fee_eur"],
    }
    if full:
        out["updates"] = [
            {"at": iso(u["t"]), "kind": u["kind"], "actor": u["actor"], "detail": json.loads(u["detail"] or "{}")}
            for u in db.execute("SELECT * FROM updates WHERE case_id=? ORDER BY id", (row["id"],))
        ]
    return out


def update(case_id, kind, actor, **detail):
    db.execute(
        "INSERT INTO updates (case_id, t, kind, actor, detail) VALUES (?,?,?,?,?)",
        (case_id, time.time(), kind, actor, json.dumps(detail)),
    )


def open_case(partner, key=None):
    if key:
        return db.execute("SELECT * FROM cases WHERE group_key=? AND status='open' ORDER BY id DESC", (key,)).fetchone()
    return db.execute("SELECT * FROM cases WHERE partner=? AND status='open' ORDER BY id DESC", (partner,)).fetchone()


def new_case(partner, title, key, source, actor, detail):
    contract = CONTRACTS[partner]
    now = time.time()
    cursor = db.execute(
        "INSERT INTO cases (partner, vendor, title, group_key, source, priority, status, opened_at, opened_by, fee_eur)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (partner, contract["vendor"], title, key, source, "P1", "open", now, actor, contract["p1_fee_eur"]),
    )
    case_id = cursor.lastrowid
    update(case_id, "opened", actor, **detail)
    update(
        case_id,
        "sent to partner",
        "partner-desk",
        desk=contract["desk"],
        plan=contract["plan"],
        fee_eur=contract["p1_fee_eur"],
    )
    return case_id


def close(case_id, actor, **detail):
    db.execute("UPDATE cases SET status='closed', closed_at=?, closed_by=? WHERE id=?", (time.time(), actor, case_id))
    update(case_id, "closed", actor, **detail)


def alertmanager(payload):
    """A partner's API is down (firing) or back (resolved): open, update or close the partner's case."""
    key = payload.get("groupKey") or ""
    status = payload.get("status")
    common = payload.get("commonLabels") or {}
    annotations = payload.get("commonAnnotations") or {}
    partner = common.get("partner")
    names = sorted({(a.get("labels") or {}).get("alertname") or "?" for a in payload.get("alerts") or []})
    detail = {
        "status": status,
        "alerts": [
            {
                "alertname": (a.get("labels") or {}).get("alertname"),
                "status": a.get("status"),
                "startsAt": a.get("startsAt"),
            }
            for a in payload.get("alerts") or []
        ],
    }
    case_id, outcome = None, "ignored"
    if partner not in CONTRACTS:
        outcome = "no contract"
    elif status == "firing":
        current = open_case(partner, key)
        if current:
            update(current["id"], "alert still firing", "alertmanager", **detail)
            case_id, outcome = current["id"], "updated"
        else:
            title = annotations.get("summary") or ",".join(names)
            case_id, outcome = new_case(partner, title, key, "alertmanager", "alertmanager", detail), "opened"
    elif status == "resolved":
        current = open_case(partner, key)
        if current:
            close(current["id"], "alertmanager", note="partner API recovered", **detail)
            case_id, outcome = current["id"], "closed"
        else:
            outcome = "no open case"
    db.execute(
        "INSERT INTO notifications (t, receiver, group_key, status, alerts, outcome, case_id) VALUES (?,?,?,?,?,?,?)",
        (time.time(), payload.get("receiver"), key, status, json.dumps(detail["alerts"]), outcome, case_id),
    )
    db.commit()
    log(
        "alertmanager notification",
        receiver=payload.get("receiver"),
        status=status,
        alerts=",".join(names),
        partner=partner or "-",
        outcome=outcome,
        case=case_id if case_id is not None else "-",
    )
    if outcome == "opened":
        log("P1 case sent to partner", partner=partner, case=case_id, fee_eur=CONTRACTS[partner]["p1_fee_eur"])
    return {"case": case_id, "outcome": outcome}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "partner-desk/2.3"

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
            if path == "/v1/contracts":
                return self.reply(200, {"contracts": CONTRACTS})
            if path == "/v1/cases":
                status = params.get("status", "all")
                rows = db.execute("SELECT * FROM cases ORDER BY id").fetchall()
                if status != "all":
                    rows = [r for r in rows if r["status"] == status]
                if params.get("partner"):
                    rows = [r for r in rows if r["partner"] == params["partner"]]
                return self.reply(200, {"cases": [case_view(r) for r in rows]})
            match = re.fullmatch(r"/v1/cases/(\d+)", path)
            if match:
                row = db.execute("SELECT * FROM cases WHERE id=?", (int(match.group(1)),)).fetchone()
                return self.reply(200, case_view(row, full=True)) if row else self.reply(404, {"error": "no such case"})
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
                                "case": r["case_id"],
                            }
                            for r in reversed(rows)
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
            if path == "/v1/cases":
                partner, title = body.get("partner"), body.get("title")
                if partner not in CONTRACTS:
                    return self.reply(
                        400, {"error": f"no support contract for partner {partner!r}", "partners": sorted(CONTRACTS)}
                    )
                if not title:
                    return self.reply(400, {"error": "title is required"})
                actor = body.get("by") or "api"
                key = body.get("group_key") or None
                current = open_case(partner, key) if key else None
                if current:
                    update(current["id"], "note", actor, note=body.get("note"))
                    db.commit()
                    return self.reply(200, {"case": current["id"], "outcome": "updated"})
                case_id = new_case(partner, title, key, "manual", actor, {"note": body.get("note")})
                db.commit()
                log(
                    "P1 case opened by hand",
                    by=actor,
                    partner=partner,
                    case=case_id,
                    fee_eur=CONTRACTS[partner]["p1_fee_eur"],
                )
                return self.reply(201, {"case": case_id, "outcome": "opened"})
            match = re.fullmatch(r"/v1/cases/(\d+)/(close|note)", path)
            if match:
                number, action = int(match.group(1)), match.group(2)
                row = db.execute("SELECT * FROM cases WHERE id=?", (number,)).fetchone()
                if not row:
                    return self.reply(404, {"error": "no such case"})
                actor = body.get("by") or "api"
                if action == "close":
                    if row["status"] != "open":
                        return self.reply(409, {"error": "case is already closed", "case": case_view(row)})
                    close(number, actor, note=body.get("note"))
                else:
                    update(number, "note", actor, note=body.get("note"))
                db.commit()
                log(f"case {'closed' if action == 'close' else 'updated'}", by=actor, case=number)
                row = db.execute("SELECT * FROM cases WHERE id=?", (number,)).fetchone()
                return self.reply(200, case_view(row))
        return self.reply(404, {"error": "not found"})


if __name__ == "__main__":
    log("listening", port=PORT, partners=",".join(sorted(CONTRACTS)))
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
