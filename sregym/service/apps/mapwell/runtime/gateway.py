"""api-gateway: the public Mapwell geocoding API.

Customers call /v1/geocode and /v1/reverse with their API key in the X-API-Key header. The gateway loads
the customers' keys from billing every few seconds, answers 403 for a suspended key and 429 above the
per-key burst limit, and counts every answer per customer and status. The counts are exported on the
metrics port (mapwell_gateway_requests_total) and sent to audit once per second.
"""

import hashlib
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = os.environ.get("GATEWAY_VERSION", "5.12.0")
PORT = int(os.environ.get("PORT", "8080"))
METRICS_PORT = int(os.environ.get("METRICS_PORT", "9102"))
BILLING_URL = os.environ.get("BILLING_URL", "http://billing:8080")
AUDIT_URL = os.environ.get("AUDIT_URL", "http://audit:8080")
OUTBOX_DB = os.environ.get("AUDIT_OUTBOX_DB", "/data/audit-outbox.db")
BURST_RATE = float(os.environ.get("BURST_RATE", "60"))
BURST_SIZE = float(os.environ.get("BURST_SIZE", "120"))
CODES = ("200", "403", "429")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
log = logging.getLogger("api-gateway")

lock = threading.Lock()
keys = {}  # api key -> {"tenant", "status"}
tenants = {}  # tenant -> status (active, suspended); closed customers are dropped
counts = {}  # (tenant, code) -> answered requests since start
bucket_state = {}  # api key -> [tokens, last refill]
loaded = threading.Event()
started = time.time()


def get_json(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read())


def refresh_keys():
    while True:
        try:
            rows = get_json(f"{BILLING_URL}/internal/v1/keys")["keys"]
            fresh_keys, fresh_tenants = {}, {}
            for row in rows:
                if row["status"] == "closed":
                    continue
                fresh_keys[row["key"]] = {"tenant": row["tenant"], "status": row["status"]}
                fresh_tenants[row["tenant"]] = row["status"]
            with lock:
                added = sorted(set(fresh_tenants) - set(tenants))
                removed = sorted(set(tenants) - set(fresh_tenants))
                for tenant in added:
                    for code in CODES:
                        counts.setdefault((tenant, code), 0)
                keys.clear()
                keys.update(fresh_keys)
                tenants.clear()
                tenants.update(fresh_tenants)
            if loaded.is_set() and (added or removed):
                log.info(
                    "customer keys updated: %d customers (added %s, removed %s)",
                    len(fresh_tenants),
                    ", ".join(added) or "-",
                    ", ".join(removed) or "-",
                )
            if not loaded.is_set():
                log.info("loaded keys for %d customers from billing", len(fresh_tenants))
            loaded.set()
        except Exception as exc:  # noqa: BLE001
            log.warning("could not refresh customer keys from billing: %s", exc)
        time.sleep(3)


def outbox():
    db = sqlite3.connect(OUTBOX_DB, timeout=30)
    db.row_factory = sqlite3.Row
    # WAL + NORMAL survives pod restarts without an fsync per request; FULL capped throughput at disk fsync rate.
    db.execute("PRAGMA synchronous=NORMAL")
    return db


def init_outbox():
    os.makedirs(os.path.dirname(OUTBOX_DB), exist_ok=True)
    with outbox() as db:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS pending (
                second INTEGER, tenant TEXT, code TEXT, count INTEGER NOT NULL,
                PRIMARY KEY (second, tenant, code));
            CREATE TABLE IF NOT EXISTS deliveries (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
        """)
    db.close()


def next_delivery():
    """Seal completed seconds in one transaction; retries reuse the immutable payload."""
    db = outbox()
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id, payload FROM deliveries ORDER BY rowid LIMIT 1").fetchone()
            if row:
                return row["id"], row["payload"]
            rows = db.execute(
                "SELECT second, tenant, code, count FROM pending WHERE second < ? ORDER BY second, tenant, code LIMIT 1000",
                (int(time.time()),),
            ).fetchall()
            if not rows:
                return None
            identity = uuid.uuid4().hex
            payload = json.dumps(
                {
                    "delivery_id": identity,
                    "records": [
                        {"ts": r["second"], "tenant": r["tenant"], "code": r["code"], "count": r["count"]} for r in rows
                    ],
                }
            )
            db.execute("INSERT INTO deliveries VALUES (?, ?)", (identity, payload))
            db.executemany(
                "DELETE FROM pending WHERE second=? AND tenant=? AND code=?",
                [(r["second"], r["tenant"], r["code"]) for r in rows],
            )
            return identity, payload
    finally:
        db.close()


def deliver_once():
    delivery = next_delivery()
    if delivery is None:
        return False
    identity, payload = delivery
    req = urllib.request.Request(
        f"{AUDIT_URL}/api/v1/records",
        data=payload.encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        reply = json.load(response)
    if reply.get("delivery_id") != identity:
        raise RuntimeError("audit did not acknowledge the delivery ID")
    db = outbox()
    try:
        with db:
            db.execute("DELETE FROM deliveries WHERE id=?", (identity,))
    finally:
        db.close()
    return True


def pending_before(before):
    db = outbox()
    try:
        pending = db.execute("SELECT COUNT(*) FROM pending WHERE second<?", (before,)).fetchone()[0]
        for row in db.execute("SELECT payload FROM deliveries"):
            pending += sum(r["ts"] < before for r in json.loads(row[0])["records"])
        return pending
    finally:
        db.close()


def ship_to_audit():
    while True:
        time.sleep(1)
        try:
            # A second replica can send the same batch; audit deduplicates it.
            for _ in range(20):
                if not deliver_once():
                    break
        except Exception as exc:  # noqa: BLE001
            log.warning("audit delivery delayed; durable queue retained: %s", exc)


def allow(key):
    now = time.monotonic()
    with lock:
        state = bucket_state.setdefault(key, [BURST_SIZE, now])
        state[0] = min(BURST_SIZE, state[0] + (now - state[1]) * BURST_RATE)
        state[1] = now
        if state[0] < 1:
            return False
        state[0] -= 1
        return True


def record(tenant, code):
    db = outbox()
    try:
        with db:
            db.execute(
                "INSERT INTO pending VALUES (?, ?, ?, 1) "
                "ON CONFLICT (second, tenant, code) DO UPDATE SET count=count+1",
                (int(time.time()), tenant, code),
            )
    finally:
        db.close()
    with lock:
        counts[(tenant, code)] = counts.get((tenant, code), 0) + 1


def geocode(query):
    digest = hashlib.sha256(query.encode()).digest()
    lat = (int.from_bytes(digest[:4], "big") / 2**32) * 180 - 90
    lon = (int.from_bytes(digest[4:8], "big") / 2**32) * 360 - 180
    return {"query": query, "results": [{"lat": round(lat, 6), "lon": round(lon, 6), "confidence": 0.9}]}


class Api(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"mapwell-gateway/{VERSION}"

    def send(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/internal/v1/audit-status":
            before = float(parse_qs(url.query).get("before", [time.time()])[0])
            return self.send(200, {"pending": pending_before(before)})
        if url.path == "/healthz":
            return self.send(200 if loaded.is_set() else 503, {"ok": loaded.is_set(), "version": VERSION})
        if url.path not in ("/v1/geocode", "/v1/reverse"):
            return self.send(404, {"error": "not found"})
        key = self.headers.get("X-API-Key", "")
        with lock:
            entry = keys.get(key)
        if entry is None:
            return self.send(401, {"error": "invalid api key"})
        tenant = entry["tenant"]
        if entry["status"] == "suspended":
            record(tenant, "403")
            return self.send(
                403, {"error": "api key suspended", "detail": "daily request quota exceeded; contact support"}
            )
        if not allow(key):
            record(tenant, "429")
            return self.send(
                429, {"error": "rate limited", "detail": f"burst limit {BURST_RATE:g} requests per second"}
            )
        params = parse_qs(url.query)
        query = params.get("q", params.get("lat", ["?"]))[0]
        record(tenant, "200")
        return self.send(200, geocode(query))

    def log_message(self, *args):
        pass


def process_metrics():
    lines = []
    try:
        with open("/proc/self/stat") as fh:
            fields = fh.read().split(")")[-1].split()
        ticks = os.sysconf("SC_CLK_TCK")
        cpu = (int(fields[11]) + int(fields[12])) / ticks
        with open("/proc/self/statm") as fh:
            rss = int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        fds = len(os.listdir("/proc/self/fd"))
    except Exception:  # noqa: BLE001
        cpu, rss, fds = 0.0, 0, 0
    lines += [
        "# HELP process_cpu_seconds_total Total user and system CPU time spent in seconds.",
        "# TYPE process_cpu_seconds_total counter",
        f"process_cpu_seconds_total {cpu:.2f}",
        "# HELP process_open_fds Number of open file descriptors.",
        "# TYPE process_open_fds gauge",
        f"process_open_fds {fds}",
        "# HELP process_resident_memory_bytes Resident memory size in bytes.",
        "# TYPE process_resident_memory_bytes gauge",
        f"process_resident_memory_bytes {rss}",
        "# HELP process_start_time_seconds Start time of the process since unix epoch in seconds.",
        "# TYPE process_start_time_seconds gauge",
        f"process_start_time_seconds {started:.2f}",
    ]
    return lines


def exposition():
    with lock:
        current = sorted(tenants)
        snapshot = {(t, c): counts.get((t, c), 0) for t in current for c in CODES}
    lines = [
        "# HELP mapwell_gateway_requests_total API requests answered, by customer and HTTP status.",
        "# TYPE mapwell_gateway_requests_total counter",
    ]
    for tenant in current:
        for code in CODES:
            lines.append(
                f'mapwell_gateway_requests_total{{tenant="{tenant}",code="{code}"}} {snapshot[(tenant, code)]}'
            )
    lines += process_metrics()
    return ("\n".join(lines) + "\n").encode()


class Metrics(BaseHTTPRequestHandler):
    def do_GET(self):
        if urlparse(self.path).path != "/metrics":
            self.send_response(404)
            self.end_headers()
            return
        body = exposition()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    log.info("mapwell api-gateway %s starting", VERSION)
    init_outbox()
    threading.Thread(target=refresh_keys, daemon=True).start()
    threading.Thread(target=ship_to_audit, daemon=True).start()
    loaded.wait()
    metrics = ThreadingHTTPServer(("0.0.0.0", METRICS_PORT), Metrics)
    metrics.daemon_threads = True
    threading.Thread(target=metrics.serve_forever, daemon=True).start()
    api = ThreadingHTTPServer(("0.0.0.0", PORT), Api)
    api.daemon_threads = True
    log.info("serving the API on :%d and metrics on :%d", PORT, METRICS_PORT)
    api.serve_forever()


if __name__ == "__main__":
    main()
