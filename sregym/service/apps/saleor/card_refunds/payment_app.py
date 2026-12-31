"""Payment app: a Saleor payment app (Transactions API) in front of a payment provider.

The same app serves card payments (``card-payments``, in front of the card acquirer) and wallet
payments (``wallet-payments``, in front of the wallet provider); ``PROVIDER`` names the provider.
Saleor calls two synchronous webhooks:

- POST /webhooks/transaction-initialize   (TRANSACTION_INITIALIZE_SESSION) charges the payment;
- POST /webhooks/transaction-refund-requested (TRANSACTION_REFUND_REQUESTED) refunds a charge.

Every charge and refund executed at the provider is kept in SQLite. Operator API:

- GET  /api/charges                    charges (filters: transaction, checkout, charge)
- GET  /api/refunds                    refunds (filters: transaction, order, charge, status)
- POST /api/refunds/<reference>/void   cancels a refund that is still waiting for settlement.

Refunds are submitted to the provider's next-day settlement batch (``settles_after``); until then
the provider can still void them, afterwards a refund is final. With ``SERIALIZE_PER_PAYMENT`` the
provider applies operations on one payment one at a time (wallet balances).
"""

import json
import logging
import os
import random
import secrets
import signal
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = os.environ.get("DB_PATH", "/data/payments.db")
CHARGE_LATENCY = tuple(float(x) for x in os.environ.get("ACQUIRER_CHARGE_LATENCY_S", "0.3-0.9").split("-"))
REFUND_LATENCY = tuple(
    float(x) for x in os.environ.get("REFUND_LATENCY_S", os.environ.get("ACQUIRER_REFUND_LATENCY_S", "3-9")).split("-")
)
SETTLEMENT_HOUR_UTC = int(os.environ.get("SETTLEMENT_HOUR_UTC", "2"))
PROVIDER = os.environ.get("PROVIDER", "acquirer")
CHARGE_PREFIX = os.environ.get("CHARGE_PREFIX", "ch_")
REFUND_PREFIX = os.environ.get("REFUND_PREFIX", "re_")
SERIALIZE = os.environ.get("SERIALIZE_PER_PAYMENT", "0") == "1"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("payments")
access = logging.getLogger("access")

_db_lock = threading.Lock()
_db = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
_db.execute("PRAGMA journal_mode=WAL")
_db.execute(
    "CREATE TABLE IF NOT EXISTS charges (id INTEGER PRIMARY KEY, psp_reference TEXT UNIQUE, transaction_id TEXT, "
    "checkout_id TEXT, amount TEXT, currency TEXT, created_at TEXT)"
)
_db.execute(
    "CREATE TABLE IF NOT EXISTS refunds (id INTEGER PRIMARY KEY, psp_reference TEXT UNIQUE, charge_reference TEXT, "
    "transaction_id TEXT, order_number TEXT, amount TEXT, currency TEXT, status TEXT, requested_at TEXT, "
    "submitted_at TEXT, settles_after TEXT, voided_at TEXT)"
)
STATS = {"charges": 0, "refunds": 0, "refund_seconds": 0.0, "voids": 0}
_payment_locks: dict = {}
_payment_locks_guard = threading.Lock()


def payment_lock(key):
    if not SERIALIZE or not key:
        return None
    with _payment_locks_guard:
        return _payment_locks.setdefault(key, threading.Lock())


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int(time.time() * 1000) % 1000:03d}Z"


def settlement_after(t: float) -> str:
    """The acquirer's next settlement cut-off after ``t`` (next day, SETTLEMENT_HOUR_UTC)."""
    day = time.gmtime(t + 86400)
    return time.strftime("%Y-%m-%dT", day) + f"{SETTLEMENT_HOUR_UTC:02d}:00:00Z"


def query(sql: str, args=()) -> list[dict]:
    with _db_lock:
        cur = _db.execute(sql, args)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]


def execute(sql: str, args=()) -> None:
    with _db_lock:
        _db.execute(sql, args)


def _event(payload: dict) -> dict:
    """Subscription payloads arrive either bare or wrapped in ``{"data": {"event": ...}}``."""
    if isinstance(payload, list) and payload:
        payload = payload[0]
    return ((payload.get("data") or {}).get("event") or payload) if isinstance(payload, dict) else {}


def charge(payload: dict) -> dict:
    event = _event(payload)
    action = event.get("action") or {}
    amount, currency = action.get("amount"), action.get("currency") or "USD"
    transaction = (event.get("transaction") or {}).get("id")
    checkout = (event.get("sourceObject") or {}).get("id")
    time.sleep(random.uniform(*CHARGE_LATENCY))
    psp = CHARGE_PREFIX + secrets.token_hex(8)
    execute(
        "INSERT INTO charges (psp_reference, transaction_id, checkout_id, amount, currency, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (psp, transaction, checkout, str(amount), currency, now()),
    )
    STATS["charges"] += 1
    log.info("charge %s captured %s %s", psp, amount, currency)
    return {
        "pspReference": psp,
        "result": "CHARGE_SUCCESS",
        "amount": amount,
        "actions": ["REFUND"],
        "message": "Card payment captured",
    }


def refund(payload: dict) -> dict:
    event = _event(payload)
    transaction = event.get("transaction") or {}
    lock = payment_lock(transaction.get("id"))
    if lock is None:
        return _refund(event)
    with lock:
        return _refund(event)


def _refund(event: dict) -> dict:
    action = event.get("action") or {}
    amount, currency = action.get("amount"), action.get("currency") or "USD"
    transaction = event.get("transaction") or {}
    order = (transaction.get("order") or {}).get("number")
    requested_at = now()
    started = time.monotonic()
    time.sleep(random.uniform(*REFUND_LATENCY))
    psp = REFUND_PREFIX + secrets.token_hex(8)
    execute(
        "INSERT INTO refunds (psp_reference, charge_reference, transaction_id, order_number, amount, currency, status, "
        "requested_at, submitted_at, settles_after) VALUES (?, ?, ?, ?, ?, ?, 'submitted', ?, ?, ?)",
        (
            psp,
            transaction.get("pspReference"),
            transaction.get("id"),
            order,
            str(amount),
            currency,
            requested_at,
            now(),
            settlement_after(time.time()),
        ),
    )
    took = time.monotonic() - started
    STATS["refunds"] += 1
    STATS["refund_seconds"] += took
    log.info(
        "refund %s of %s %s on charge %s accepted by the %s in %.1fs",
        psp,
        amount,
        currency,
        transaction.get("pspReference"),
        PROVIDER,
        took,
    )
    return {"pspReference": psp, "result": "REFUND_SUCCESS", "amount": amount, "message": "Refund accepted"}


def void(reference: str) -> tuple[int, dict]:
    rows = query("SELECT * FROM refunds WHERE psp_reference = ?", (reference,))
    if not rows:
        return 404, {"error": "unknown refund"}
    row = rows[0]
    if row["status"] == "voided":
        return 409, {"error": "refund already voided", "refund": row}
    if row["settles_after"] and row["settles_after"] <= now():
        return 409, {"error": "refund already settled", "refund": row}
    execute("UPDATE refunds SET status = 'voided', voided_at = ? WHERE psp_reference = ?", (now(), reference))
    STATS["voids"] += 1
    log.info(
        "refund %s of %s %s on charge %s voided", reference, row["amount"], row["currency"], row["charge_reference"]
    )
    return 200, query("SELECT * FROM refunds WHERE psp_reference = ?", (reference,))[0]


ROUTES = {"/webhooks/transaction-initialize": charge, "/webhooks/transaction-refund-requested": refund}
LISTS = {
    "/api/charges": (
        "charges",
        {"transaction": "transaction_id", "checkout": "checkout_id", "charge": "psp_reference"},
    ),
    "/api/refunds": (
        "refunds",
        {"transaction": "transaction_id", "order": "order_number", "charge": "charge_reference", "status": "status"},
    ),
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, status: int, body, content_type: str = "application/json") -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass

    def do_GET(self):  # noqa: N802
        url = urlsplit(self.path)
        if url.path == "/healthz":
            return self._send(200, {"status": "ok"})
        if url.path == "/metrics":
            lines = [
                "# TYPE payments_charges_total counter",
                f"payments_charges_total {STATS['charges']}",
                "# TYPE payments_refunds_total counter",
                f"payments_refunds_total {STATS['refunds']}",
                "# TYPE payments_refund_seconds_total counter",
                f"payments_refund_seconds_total {STATS['refund_seconds']:.3f}",
                "# TYPE payments_refund_voids_total counter",
                f"payments_refund_voids_total {STATS['voids']}",
            ]
            return self._send(200, ("\n".join(lines) + "\n").encode(), "text/plain; version=0.0.4")
        if url.path in LISTS:
            table, filters = LISTS[url.path]
            params = parse_qs(url.query)
            where, args = [], []
            for key, column in filters.items():
                if key in params:
                    where.append(f"{column} = ?")
                    args.append(params[key][0])
            sql = f"SELECT * FROM {table}" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id"
            return self._send(200, query(sql, args))
        self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        started = time.monotonic()
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        path = urlsplit(self.path).path
        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[:2] == ["api", "refunds"] and parts[3] == "void":
            status, body = void(parts[2])
            self._send(status, body)
            access.info('"POST %s" %s %.2fs', self.path, status, time.monotonic() - started)
            return
        handler = ROUTES.get(path)
        if handler is None:
            status, body = 404, {"error": "not found"}
        else:
            try:
                status, body = 200, handler(json.loads(raw or b"{}"))
            except Exception as exc:  # noqa: BLE001
                log.exception("webhook %s failed", self.path)
                status, body = 500, {"error": str(exc)[:200]}
        self._send(status, body)
        access.info('"POST %s" %s %.2fs', self.path, status, time.monotonic() - started)

    def log_message(self, *args):
        pass


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = False
    server.block_on_close = True

    def stop(*_):
        log.info("shutting down")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    log.info("payments (%s) listening on :%s", PROVIDER, PORT)
    server.serve_forever()
    server.server_close()


if __name__ == "__main__":
    main()
