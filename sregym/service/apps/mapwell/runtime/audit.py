"""audit: the durable record of every Mapwell API request.

The gateway sends audit the number of answered requests per customer, HTTP status and second. Audit keeps
them in SQLite on its volume for customer usage reports and billing disputes, and answers usage queries:

- GET /api/v1/usage?customer=NAME&since=EPOCH&until=EPOCH  totals per status for one customer
- GET /api/v1/usage/summary?since=EPOCH&until=EPOCH       totals per customer and status
- GET /api/v1/usage/timeline?customer=NAME&since=EPOCH&step=60  per-interval counts for one customer
"""

import hashlib
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = os.environ.get("AUDIT_VERSION", "2.0.7")
PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = os.environ.get("AUDIT_DB", "/data/audit.db")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
log = logging.getLogger("audit")
lock = threading.Lock()
stats = {"records": 0}


def connect():
    db = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    db.row_factory = sqlite3.Row
    return db


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    db = connect()
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS requests (
            second INTEGER NOT NULL, customer TEXT NOT NULL, code TEXT NOT NULL, count INTEGER NOT NULL,
            PRIMARY KEY (second, customer, code));
        CREATE INDEX IF NOT EXISTS requests_customer ON requests (customer, second);
        CREATE TABLE IF NOT EXISTS deliveries (id TEXT PRIMARY KEY, digest TEXT NOT NULL);
    """)
    db.commit()
    db.close()


def store_delivery(payload):
    identity, records = payload["delivery_id"], payload["records"]
    if not isinstance(identity, str) or not identity or len(identity) > 128 or not isinstance(records, list):
        raise ValueError("bad delivery")
    if not records or len(records) > 1000:
        raise ValueError("bad delivery size")
    values = []
    for r in records:
        if (
            type(r["ts"]) is not int
            or r["ts"] < 0
            or type(r["count"]) is not int
            or r["count"] <= 0
            or not isinstance(r["tenant"], str)
            or not r["tenant"]
            or r["code"] not in ("200", "403", "429")
        ):
            raise ValueError("bad record")
        values.append((r["ts"], r["tenant"], r["code"], r["count"]))
    digest = hashlib.sha256(json.dumps(records, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    db = connect()
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT digest FROM deliveries WHERE id=?", (identity,)).fetchone()
            if old:
                if old["digest"] != digest:
                    raise ValueError("delivery ID reused with different records")
                return {"delivery_id": identity, "accepted": len(records), "duplicate": True}
            db.executemany(
                "INSERT INTO requests (second, customer, code, count) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (second, customer, code) DO UPDATE SET count=count+excluded.count",
                values,
            )
            db.execute("INSERT INTO deliveries VALUES (?, ?)", (identity, digest))
        stats["records"] += len(records)
        return {"delivery_id": identity, "accepted": len(records), "duplicate": False}
    finally:
        db.close()


def window(params):
    now = time.time()
    since = float(params.get("since", now - 24 * 3600))
    until = float(params.get("until", now + 1))
    return since, until


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def send(self, status, payload):
        body = json.dumps(payload, indent=1).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if urlparse(self.path).path != "/api/v1/records":
            return self.send(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length))
            result = store_delivery(payload)
        except (ValueError, KeyError, TypeError):
            return self.send(400, {"error": "bad records"})
        return self.send(200, result)

    def do_GET(self):
        url = urlparse(self.path)
        params = {k: v[-1] for k, v in parse_qs(url.query).items()}
        if url.path == "/healthz":
            return self.send(200, {"ok": True, "version": VERSION})
        since, until = window(params)
        with lock:
            db = connect()
            try:
                if url.path == "/api/v1/usage/records":
                    rows = db.execute(
                        "SELECT second, customer, code, count FROM requests WHERE second>=? AND second<? "
                        "ORDER BY second, customer, code",
                        (since, until),
                    ).fetchall()
                    return self.send(200, {"records": [dict(r) for r in rows]})
                if url.path == "/api/v1/usage":
                    rows = db.execute(
                        "SELECT code, SUM(count) AS n FROM requests WHERE customer = ? AND second >= ? "
                        "AND second < ? GROUP BY code",
                        (params.get("customer", ""), since, until),
                    ).fetchall()
                    by_code = {r["code"]: r["n"] for r in rows}
                    return self.send(
                        200,
                        {
                            "customer": params.get("customer"),
                            "since": since,
                            "until": until,
                            "requests": by_code,
                            "total": sum(by_code.values()),
                        },
                    )
                if url.path == "/api/v1/usage/summary":
                    rows = db.execute(
                        "SELECT customer, code, SUM(count) AS n FROM requests WHERE second >= ? AND second < ? "
                        "GROUP BY customer, code ORDER BY customer",
                        (since, until),
                    ).fetchall()
                    out = {}
                    for r in rows:
                        out.setdefault(r["customer"], {})[r["code"]] = r["n"]
                    return self.send(200, {"since": since, "until": until, "customers": out})
                if url.path == "/api/v1/usage/timeline":
                    step = max(1, int(float(params.get("step", 60))))
                    rows = db.execute(
                        "SELECT (second / ?) * ? AS t, code, SUM(count) AS n FROM requests WHERE customer = ? "
                        "AND second >= ? AND second < ? GROUP BY t, code ORDER BY t",
                        (step, step, params.get("customer", ""), since, until),
                    ).fetchall()
                    points = {}
                    for r in rows:
                        points.setdefault(r["t"], {})[r["code"]] = r["n"]
                    return self.send(
                        200,
                        {
                            "customer": params.get("customer"),
                            "step": step,
                            "points": [{"t": t, "requests": v} for t, v in sorted(points.items())],
                        },
                    )
            finally:
                db.close()
        return self.send(404, {"error": "not found"})

    def log_message(self, *args):
        pass


def report():
    while True:
        time.sleep(300)
        log.info("audit: %d request records stored since start", stats["records"])


def main():
    init_db()
    log.info("mapwell audit %s starting", VERSION)
    threading.Thread(target=report, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
