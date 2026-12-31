"""billing: Mapwell customer accounts, plans, API keys and daily quotas.

Every customer has one API key and a plan. Plans with a daily quota are enforced by the quota guard:
every 30 seconds it reads each customer's successful requests over the last 24 hours from the metering
Prometheus (``sum by (tenant) (increase(mapwell_gateway_requests_total{code="200"}[24h]))``) and
suspends the key of a customer at or above its quota, with an e-mail to the customer. Support reinstates a
key through the API; a reinstated key is exempt from automatic suspension for 24 hours. Customers sign up
for a trial through the signup API; support closes the accounts of customers who leave.
"""

import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = os.environ.get("BILLING_VERSION", "3.4.1")
PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = os.environ.get("BILLING_DB", "/data/billing.db")
SEED_PATH = os.environ.get("BILLING_SEED", "/opt/mapwell/seed.json")
PROMETHEUS_URL = os.environ.get("PROMETHEUS_URL", "http://metrics:9090")
GUARD_INTERVAL = float(os.environ.get("QUOTA_GUARD_INTERVAL", "30"))
USAGE_QUERY = 'sum by (tenant) (increase(mapwell_gateway_requests_total{code="200"}[24h]))'
OVERRIDE_S = 24 * 3600

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
log = logging.getLogger("billing")
lock = threading.Lock()
guard_state = {"last_run": None, "last_ok": None, "last_error": None, "runs": 0}


def iso(ts):
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if ts else None


def connect():
    db = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    db.row_factory = sqlite3.Row
    return db


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    db = connect()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS plans (name TEXT PRIMARY KEY, daily_quota INTEGER, description TEXT);
        CREATE TABLE IF NOT EXISTS customers (
            name TEXT PRIMARY KEY, plan TEXT NOT NULL, status TEXT NOT NULL, api_key TEXT UNIQUE NOT NULL,
            contact TEXT, created_at REAL NOT NULL, suspended_at REAL, closed_at REAL, override_until REAL);
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, customer TEXT, kind TEXT NOT NULL,
            actor TEXT NOT NULL, detail TEXT);
        CREATE TABLE IF NOT EXISTS usage_checks (ts REAL NOT NULL, customer TEXT NOT NULL, usage REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS usage_checks_customer ON usage_checks (customer, ts);
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, customer TEXT NOT NULL, kind TEXT NOT NULL,
            recipient TEXT, subject TEXT, body TEXT);
    """)
    if db.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 0 and os.path.exists(SEED_PATH):
        with open(SEED_PATH) as fh:
            seed = json.load(fh)
        now = time.time()
        for plan in seed["plans"]:
            db.execute(
                "INSERT INTO plans VALUES (?, ?, ?)", (plan["name"], plan.get("daily_quota"), plan["description"])
            )
        for customer in seed["customers"]:
            db.execute(
                "INSERT INTO customers (name, plan, status, api_key, contact, created_at) VALUES (?, ?, 'active', ?, ?, ?)",
                (customer["name"], customer["plan"], new_key(), customer.get("contact"), now),
            )
            db.execute(
                "INSERT INTO events (ts, customer, kind, actor, detail) VALUES (?, ?, 'created', 'migration', ?)",
                (now, customer["name"], json.dumps({"plan": customer["plan"]})),
            )
        log.info("seeded %d plans and %d customers", len(seed["plans"]), len(seed["customers"]))
    db.commit()
    db.close()


def new_key():
    return "mw_live_" + secrets.token_hex(12)


def event(db, customer, kind, actor, **detail):
    db.execute(
        "INSERT INTO events (ts, customer, kind, actor, detail) VALUES (?, ?, ?, ?, ?)",
        (time.time(), customer, kind, actor, json.dumps(detail) if detail else None),
    )


def customer_row(db, name):
    return db.execute("SELECT * FROM customers WHERE name = ?", (name,)).fetchone()


def describe(row, quotas):
    return {
        "name": row["name"],
        "plan": row["plan"],
        "daily_quota": quotas.get(row["plan"]),
        "status": row["status"],
        "contact": row["contact"],
        "created_at": iso(row["created_at"]),
        "suspended_at": iso(row["suspended_at"]),
        "closed_at": iso(row["closed_at"]),
        "quota_exempt_until": iso(row["override_until"]),
    }


def prometheus_usage():
    url = f"{PROMETHEUS_URL}/api/v1/query?" + urllib.parse.urlencode({"query": USAGE_QUERY})
    with urllib.request.urlopen(url, timeout=20) as response:
        data = json.loads(response.read())
    if data.get("status") != "success":
        raise RuntimeError(data.get("error", "query failed"))
    return {r["metric"].get("tenant"): float(r["value"][1]) for r in data["data"]["result"]}


def quota_guard():
    while True:
        time.sleep(GUARD_INTERVAL)
        now = time.time()
        guard_state["last_run"] = now
        guard_state["runs"] += 1
        try:
            usage = prometheus_usage()
        except Exception as exc:  # noqa: BLE001
            guard_state["last_error"] = f"{iso(now)} {exc}"
            log.warning("quota check skipped: metering query failed: %s", exc)
            continue
        guard_state["last_ok"] = now
        suspended = []
        with lock:
            db = connect()
            quotas = {r["name"]: r["daily_quota"] for r in db.execute("SELECT * FROM plans")}
            rows = db.execute("SELECT * FROM customers WHERE status = 'active'").fetchall()
            for row in rows:
                quota = quotas.get(row["plan"])
                if quota is None:
                    continue
                used = usage.get(row["name"], 0.0)
                db.execute("INSERT INTO usage_checks VALUES (?, ?, ?)", (now, row["name"], round(used, 1)))
                if row["override_until"] and row["override_until"] > now:
                    continue
                if used >= quota:
                    db.execute(
                        "UPDATE customers SET status = 'suspended', suspended_at = ? WHERE name = ?", (now, row["name"])
                    )
                    event(
                        db,
                        row["name"],
                        "suspended",
                        "quota-guard",
                        plan=row["plan"],
                        daily_quota=quota,
                        requests_24h=round(used),
                    )
                    db.execute(
                        "INSERT INTO notifications (ts, customer, kind, recipient, subject, body) VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            now,
                            row["name"],
                            "suspension",
                            row["contact"],
                            "Your Mapwell API key has been suspended",
                            f"Your account used {round(used):,} requests in the last 24 hours, above the "
                            f"{quota:,} included in the {row['plan']} plan. Contact support to reinstate it.",
                        ),
                    )
                    suspended.append((row["name"], row["plan"], used, quota))
            db.commit()
            db.close()
        for name, plan, used, quota in suspended:
            log.info(
                "suspended API key of %s (%s plan): %s requests in the last 24 hours, quota %s",
                name,
                plan,
                f"{round(used):,}",
                f"{quota:,}",
            )
        if guard_state["runs"] % 20 == 0:
            log.info("quota check: %d metered customers checked", len(usage))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def send(self, status, payload):
        body = json.dumps(payload, indent=1).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return {}

    def do_GET(self):
        url = urlparse(self.path)
        params = {k: v[-1] for k, v in parse_qs(url.query).items()}
        with lock:
            db = connect()
            try:
                return self.route_get(db, url.path, params)
            finally:
                db.close()

    def route_get(self, db, path, params):
        quotas = {r["name"]: r["daily_quota"] for r in db.execute("SELECT * FROM plans")}
        if path == "/healthz":
            return self.send(200, {"ok": True, "version": VERSION})
        if path == "/internal/v1/keys":
            rows = db.execute("SELECT name, api_key, status FROM customers").fetchall()
            return self.send(
                200, {"keys": [{"tenant": r["name"], "key": r["api_key"], "status": r["status"]} for r in rows]}
            )
        if path == "/api/v1/status":
            return self.send(
                200,
                {
                    "version": VERSION,
                    "usage_query": USAGE_QUERY,
                    "prometheus": PROMETHEUS_URL,
                    "check_interval_s": GUARD_INTERVAL,
                    "last_check": iso(guard_state["last_run"]),
                    "last_successful_check": iso(guard_state["last_ok"]),
                    "last_error": guard_state["last_error"],
                },
            )
        if path == "/api/v1/plans":
            return self.send(200, {"plans": [dict(r) for r in db.execute("SELECT * FROM plans")]})
        if path == "/api/v1/customers":
            rows = [
                r
                for r in db.execute("SELECT * FROM customers ORDER BY name")
                if not params.get("status") or r["status"] == params["status"]
            ]
            out = []
            for row in rows:
                item = describe(row, quotas)
                if params.get("keys") == "1":
                    item["api_key"] = row["api_key"]
                out.append(item)
            return self.send(200, {"customers": out})
        m = re.fullmatch(r"/api/v1/customers/([a-z0-9-]+)", path)
        if m:
            row = customer_row(db, m.group(1))
            if row is None:
                return self.send(404, {"error": "no such customer"})
            item = describe(row, quotas)
            item["events"] = [
                {
                    "at": iso(e["ts"]),
                    "kind": e["kind"],
                    "actor": e["actor"],
                    "detail": json.loads(e["detail"]) if e["detail"] else None,
                }
                for e in db.execute("SELECT * FROM events WHERE customer = ? ORDER BY id", (row["name"],))
            ]
            return self.send(200, item)
        m = re.fullmatch(r"/api/v1/customers/([a-z0-9-]+)/usage-checks", path)
        if m:
            since = float(params.get("since", time.time() - 3600))
            rows = db.execute(
                "SELECT ts, usage FROM usage_checks WHERE customer = ? AND ts >= ? ORDER BY ts", (m.group(1), since)
            ).fetchall()
            return self.send(
                200,
                {
                    "customer": m.group(1),
                    "query": USAGE_QUERY,
                    "checks": [{"at": iso(r["ts"]), "requests_24h": r["usage"]} for r in rows],
                },
            )
        if path == "/api/v1/events":
            since = float(params.get("since", 0))
            rows = db.execute("SELECT * FROM events WHERE ts >= ? ORDER BY id", (since,)).fetchall()
            return self.send(
                200,
                {
                    "events": [
                        {
                            "id": e["id"],
                            "at": iso(e["ts"]),
                            "ts": e["ts"],
                            "customer": e["customer"],
                            "kind": e["kind"],
                            "actor": e["actor"],
                            "detail": json.loads(e["detail"]) if e["detail"] else None,
                        }
                        for e in rows
                    ]
                },
            )
        if path == "/api/v1/notifications":
            rows = db.execute("SELECT * FROM notifications ORDER BY id").fetchall()
            return self.send(
                200,
                {
                    "notifications": [
                        {
                            "id": n["id"],
                            "at": iso(n["ts"]),
                            "customer": n["customer"],
                            "kind": n["kind"],
                            "to": n["recipient"],
                            "subject": n["subject"],
                            "body": n["body"],
                        }
                        for n in rows
                    ]
                },
            )
        return self.send(404, {"error": "not found"})

    def do_POST(self):
        url = urlparse(self.path)
        payload = self.body()
        actor = str(payload.get("by") or "support")
        note = payload.get("note")
        with lock:
            db = connect()
            try:
                result = self.route_post(db, url.path, payload, actor, note)
                db.commit()
            finally:
                db.close()
        status, body, message = result
        if message:
            log.info(message)
        return self.send(status, body)

    def route_post(self, db, path, payload, actor, note):
        quotas = {r["name"]: r["daily_quota"] for r in db.execute("SELECT * FROM plans")}
        if path == "/api/v1/signups":
            name = str(payload.get("name", "")).strip().lower()
            plan = payload.get("plan", "trial")
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,40}", name) or plan not in quotas:
                return 400, {"error": "invalid signup"}, None
            if customer_row(db, name) is not None:
                return 409, {"error": "customer exists"}, None
            key = new_key()
            db.execute(
                "INSERT INTO customers (name, plan, status, api_key, contact, created_at) VALUES (?, ?, 'active', ?, ?, ?)",
                (name, plan, key, payload.get("contact"), time.time()),
            )
            event(db, name, "signup", actor, plan=plan)
            return 201, {"name": name, "plan": plan, "api_key": key}, f"new {plan} customer signed up: {name}"
        m = re.fullmatch(r"/api/v1/customers/([a-z0-9-]+)/(reinstate|suspend|close)", path)
        if not m:
            return 404, {"error": "not found"}, None
        name, action = m.groups()
        row = customer_row(db, name)
        if row is None:
            return 404, {"error": "no such customer"}, None
        now = time.time()
        if action == "reinstate":
            if row["status"] != "suspended":
                return 409, {"error": f"customer is {row['status']}"}, None
            db.execute(
                "UPDATE customers SET status = 'active', suspended_at = NULL, override_until = ? WHERE name = ?",
                (now + OVERRIDE_S, name),
            )
            event(db, name, "reinstated", actor, note=note, quota_exempt_until=iso(now + OVERRIDE_S))
            return 200, describe(customer_row(db, name), quotas), f"API key of {name} reinstated by {actor}"
        if action == "suspend":
            if row["status"] != "active":
                return 409, {"error": f"customer is {row['status']}"}, None
            db.execute("UPDATE customers SET status = 'suspended', suspended_at = ? WHERE name = ?", (now, name))
            event(db, name, "suspended", actor, note=note)
            return 200, describe(customer_row(db, name), quotas), f"API key of {name} suspended by {actor}"
        if row["status"] == "closed":
            return 409, {"error": "customer is closed"}, None
        db.execute("UPDATE customers SET status = 'closed', closed_at = ? WHERE name = ?", (now, name))
        event(db, name, "closed", actor, note=note)
        return 200, describe(customer_row(db, name), quotas), f"account of {name} closed by {actor}"

    def log_message(self, *args):
        pass


def main():
    init_db()
    log.info("mapwell billing %s starting; quota guard every %gs against %s", VERSION, GUARD_INTERVAL, PROMETHEUS_URL)
    threading.Thread(target=quota_guard, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
