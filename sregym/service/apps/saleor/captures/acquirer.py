"""Card acquirer sandbox: authorizations, captures, voids and refunds, with notifications to the merchant.

Merchant API (JSON):

- POST /v1/authorizations                      {amount, currency, merchant_reference} -> authorization
- POST /v1/authorizations/<id>/capture         {amount}  (merchant-initiated capture)
- POST /v1/authorizations/<id>/void
- POST /v1/captures/<id>/refunds               {amount}
- GET  /v1/authorizations, /v1/captures, /v1/refunds, /v1/notifications   (filters as query parameters)
- GET  /v1/status

Authorizations go through the risk hold (RISK_HOLD_S) and are then captured by the capture run,
which runs every CAPTURE_EVERY_S. Every capture produces two notifications to the merchant's
endpoint (NOTIFY_URL): ``capture.succeeded`` at once and ``capture.receipt`` when the receipt and
settlement details are ready (RECEIPT_DELAY_S later). Notifications that cannot be delivered are
retried on the retry schedule (every RETRY_EVERY_S).
"""

import contextlib
import hashlib
import hmac
import json
import logging
import os
import random
import secrets
import signal
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = os.environ.get("DB_PATH", "/data/acquirer.db")
NOTIFY_URL = os.environ.get("NOTIFY_URL", "http://card-payments:8080/acquirer/notifications")
NOTIFY_SECRET = os.environ.get("NOTIFY_SECRET", "").encode()
MERCHANT = os.environ.get("MERCHANT_ID", "mer_saleor_demo")
RISK_HOLD = tuple(float(x) for x in os.environ.get("RISK_HOLD_S", "45-75").split("-"))
CAPTURE_EVERY = float(os.environ.get("CAPTURE_EVERY_S", "120"))
RECEIPT_DELAY = tuple(float(x) for x in os.environ.get("RECEIPT_DELAY_S", "1.5-4").split("-"))
RETRY_EVERY = float(os.environ.get("RETRY_EVERY_S", "5"))
DELIVERY_TIMEOUT = float(os.environ.get("DELIVERY_TIMEOUT_S", "20"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("acquirer")

_lock = threading.Lock()
_db = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
_db.execute("PRAGMA journal_mode=WAL")
for ddl in (
    "CREATE TABLE IF NOT EXISTS authorizations (id TEXT PRIMARY KEY, merchant_reference TEXT, amount TEXT, "
    "currency TEXT, status TEXT, auth_code TEXT, created_at TEXT, capture_after REAL, captured_at TEXT, "
    "voided_at TEXT)",
    "CREATE TABLE IF NOT EXISTS captures (id TEXT PRIMARY KEY, authorization_id TEXT, merchant_reference TEXT, "
    "amount TEXT, currency TEXT, initiated_by TEXT, settlement_batch TEXT, created_at TEXT)",
    "CREATE TABLE IF NOT EXISTS refunds (id TEXT PRIMARY KEY, capture_id TEXT, authorization_id TEXT, "
    "merchant_reference TEXT, amount TEXT, currency TEXT, created_at TEXT)",
    "CREATE TABLE IF NOT EXISTS notifications (id TEXT PRIMARY KEY, seq INTEGER, type TEXT, authorization_id TEXT, "
    "capture_id TEXT, body TEXT, created_at TEXT, status TEXT, attempts INTEGER, last_attempt_at TEXT, "
    "last_error TEXT, delivered_at TEXT)",
):
    _db.execute(ddl)
_in_flight: set[str] = set()


def now() -> str:
    t = time.time()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t * 1000) % 1000:03d}Z"


def rows(sql: str, args=()) -> list[dict]:
    with _lock:
        cur = _db.execute(sql, args)
        if cur.description is None:
            return []
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def cents(value) -> int:
    return int(round(float(value) * 100))


def money(c: int) -> str:
    return f"{c / 100:.2f}"


# ---------------------------------------------------------------------------------------------- notifications
def notify(kind: str, auth: dict, capture: dict, extra: dict | None = None) -> None:
    body = {
        "id": "evt_" + secrets.token_hex(8),
        "type": kind,
        "created": now(),
        "merchant": MERCHANT,
        "authorization": {
            "id": auth["id"],
            "merchant_reference": auth["merchant_reference"],
            "amount": auth["amount"],
            "currency": auth["currency"],
        },
        "capture": {
            "id": capture["id"],
            "amount": capture["amount"],
            "currency": capture["currency"],
            "captured_at": capture["created_at"],
        },
        **(extra or {}),
    }
    with _lock:
        seq = _db.execute("SELECT coalesce(max(seq), 0) + 1 FROM notifications").fetchone()[0]
        _db.execute(
            "INSERT INTO notifications (id, seq, type, authorization_id, capture_id, body, created_at, status, attempts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0)",
            (body["id"], seq, kind, auth["id"], capture["id"], json.dumps(body), body["created"]),
        )
    threading.Thread(target=deliver, args=(body["id"],), daemon=True).start()


def deliver(notification_id: str) -> None:
    with _lock:
        if notification_id in _in_flight:
            return
        _in_flight.add(notification_id)
    try:
        row = rows("SELECT * FROM notifications WHERE id = ?", (notification_id,))
        if not row or row[0]["status"] == "delivered":
            return
        raw = row[0]["body"].encode()
        signature = hmac.new(NOTIFY_SECRET, raw, hashlib.sha256).hexdigest()
        req = urllib.request.Request(
            NOTIFY_URL,
            data=raw,
            headers={
                "Content-Type": "application/json",
                "X-Acquirer-Signature": signature,
                "X-Acquirer-Event": row[0]["type"],
                "User-Agent": "acquirer-notifications/2.4",
            },
        )
        error = None
        try:
            with urllib.request.urlopen(req, timeout=DELIVERY_TIMEOUT) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            error = f"HTTP {exc.code}"
        except Exception as exc:  # noqa: BLE001
            error = type(exc).__name__ + ": " + str(exc)[:120]
        with _lock:
            if error:
                _db.execute(
                    "UPDATE notifications SET attempts = attempts + 1, last_attempt_at = ?, last_error = ? "
                    "WHERE id = ?",
                    (now(), error, notification_id),
                )
            else:
                _db.execute(
                    "UPDATE notifications SET attempts = attempts + 1, last_attempt_at = ?, status = 'delivered', "
                    "delivered_at = ?, last_error = NULL WHERE id = ?",
                    (now(), now(), notification_id),
                )
    finally:
        with _lock:
            _in_flight.discard(notification_id)


def retry_loop() -> None:
    while True:
        time.sleep(RETRY_EVERY - (time.time() % RETRY_EVERY))
        try:
            pending = rows("SELECT id FROM notifications WHERE status = 'pending' AND attempts > 0 ORDER BY seq")
            for n in pending:
                threading.Thread(target=deliver, args=(n["id"],), daemon=True).start()
                time.sleep(0.02)
        except Exception:  # noqa: BLE001
            log.exception("retry run failed")


# ---------------------------------------------------------------------------------------------- money movement
class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def authorize(req: dict) -> dict:
    if cents(req.get("amount") or 0) <= 0:
        raise Refused(422, "amount must be positive")
    auth = {
        "id": "auth_" + secrets.token_hex(8),
        "merchant_reference": req.get("merchant_reference") or "",
        "amount": money(cents(req["amount"])),
        "currency": req.get("currency") or "USD",
        "status": "authorized",
        "auth_code": f"{random.randint(0, 999999):06d}",
        "created_at": now(),
        "capture_after": time.time() + random.uniform(*RISK_HOLD),
    }
    with _lock:
        _db.execute(
            "INSERT INTO authorizations (id, merchant_reference, amount, currency, status, auth_code, created_at, "
            "capture_after) VALUES (:id, :merchant_reference, :amount, :currency, :status, :auth_code, "
            ":created_at, :capture_after)",
            auth,
        )
    log.info("authorization %s approved: %s %s", auth["id"], auth["amount"], auth["currency"])
    return auth


def _authorization(auth_id: str) -> dict:
    found = rows("SELECT * FROM authorizations WHERE id = ?", (auth_id,))
    if not found:
        raise Refused(404, "no such authorization")
    return found[0]


def capture(auth_id: str, amount=None, initiated_by: str = "merchant") -> dict:
    with _lock:
        cur = _db.execute("SELECT * FROM authorizations WHERE id = ?", (auth_id,))
        cols = [c[0] for c in cur.description]
        found = cur.fetchone()
        if not found:
            raise Refused(404, "no such authorization")
        auth = dict(zip(cols, found, strict=True))
        if auth["status"] == "captured":
            raise Refused(409, "authorization already captured")
        if auth["status"] != "authorized":
            raise Refused(409, f"authorization is {auth['status']}")
        value = cents(amount) if amount not in (None, "", 0) else cents(auth["amount"])
        if value <= 0 or value > cents(auth["amount"]):
            raise Refused(422, "capture amount must be positive and not exceed the authorized amount")
        cap = {
            "id": "cap_" + secrets.token_hex(8),
            "authorization_id": auth_id,
            "merchant_reference": auth["merchant_reference"],
            "amount": money(value),
            "currency": auth["currency"],
            "initiated_by": initiated_by,
            "settlement_batch": time.strftime("SB%Y%m%d-", time.gmtime()) + f"{random.randint(1, 9):02d}",
            "created_at": now(),
        }
        _db.execute(
            "INSERT INTO captures (id, authorization_id, merchant_reference, amount, currency, initiated_by, "
            "settlement_batch, created_at) VALUES (:id, :authorization_id, :merchant_reference, :amount, "
            ":currency, :initiated_by, :settlement_batch, :created_at)",
            cap,
        )
        _db.execute(
            "UPDATE authorizations SET status = 'captured', captured_at = ? WHERE id = ?", (cap["created_at"], auth_id)
        )
    log.info("capture %s of %s %s on %s (%s)", cap["id"], cap["amount"], cap["currency"], auth_id, initiated_by)
    notify("capture.succeeded", auth, cap)
    threading.Thread(target=_receipt_later, args=(auth, cap), daemon=True).start()
    return cap


def _receipt_later(auth: dict, cap: dict) -> None:
    time.sleep(random.uniform(*RECEIPT_DELAY))
    receipt = {
        "receipt": {
            "url": f"https://dashboard.acquirer.example/{MERCHANT}/receipts/{cap['id']}",
            "settlement_batch": cap["settlement_batch"],
            "auth_code": auth["auth_code"],
            "network_reference": f"{random.randint(10**14, 10**15 - 1)}",
            "card_brand": random.choice(["visa", "mastercard", "amex"]),
        }
    }
    notify("capture.receipt", auth, cap, receipt)


def void(auth_id: str) -> dict:
    with _lock:
        cur = _db.execute("SELECT status FROM authorizations WHERE id = ?", (auth_id,))
        found = cur.fetchone()
        if not found:
            raise Refused(404, "no such authorization")
        if found[0] != "authorized":
            raise Refused(409, f"authorization is {found[0]}, it cannot be voided")
        _db.execute("UPDATE authorizations SET status = 'voided', voided_at = ? WHERE id = ?", (now(), auth_id))
    log.info("authorization %s voided", auth_id)
    return {"id": auth_id, "status": "voided"}


def refund(capture_id: str, amount) -> dict:
    with _lock:
        cur = _db.execute("SELECT * FROM captures WHERE id = ?", (capture_id,))
        cols = [c[0] for c in cur.description]
        found = cur.fetchone()
        if not found:
            raise Refused(404, "no such capture")
        cap = dict(zip(cols, found, strict=True))
        done = sum(cents(r[0]) for r in _db.execute("SELECT amount FROM refunds WHERE capture_id = ?", (capture_id,)))
        value = cents(amount or 0)
        if value <= 0:
            raise Refused(422, "refund amount must be positive")
        if done + value > cents(cap["amount"]):
            raise Refused(422, "refund exceeds the captured amount")
        ref = {
            "id": "re_" + secrets.token_hex(8),
            "capture_id": capture_id,
            "authorization_id": cap["authorization_id"],
            "merchant_reference": cap["merchant_reference"],
            "amount": money(value),
            "currency": cap["currency"],
            "created_at": now(),
        }
        _db.execute(
            "INSERT INTO refunds (id, capture_id, authorization_id, merchant_reference, amount, currency, "
            "created_at) VALUES (:id, :capture_id, :authorization_id, :merchant_reference, :amount, :currency, "
            ":created_at)",
            ref,
        )
    log.info("refund %s of %s %s on %s", ref["id"], ref["amount"], ref["currency"], capture_id)
    return ref


def capture_run_loop() -> None:
    while True:
        time.sleep(CAPTURE_EVERY - (time.time() % CAPTURE_EVERY))
        try:
            due = rows(
                "SELECT id FROM authorizations WHERE status = 'authorized' AND capture_after <= ? ORDER BY created_at",
                (time.time(),),
            )
            if due:
                log.info("capture run: %d authorizations released by risk review", len(due))
            for a in due:
                with contextlib.suppress(Refused):
                    capture(a["id"], initiated_by="auto")
        except Exception:  # noqa: BLE001
            log.exception("capture run failed")


def status() -> dict:
    t = time.time()
    return {
        "time": now(),
        "next_capture_run_in_s": round(CAPTURE_EVERY - (t % CAPTURE_EVERY), 1),
        "next_retry_run_in_s": round(RETRY_EVERY - (t % RETRY_EVERY), 1),
        "due_for_capture": rows(
            "SELECT count(*) AS n FROM authorizations WHERE status = 'authorized' AND capture_after <= ?",
            (t + CAPTURE_EVERY - (t % CAPTURE_EVERY),),
        )[0]["n"],
        "pending_notifications": rows("SELECT count(*) AS n FROM notifications WHERE status = 'pending'")[0]["n"],
    }


LISTS = {
    "/v1/authorizations": ("authorizations", ("id", "merchant_reference", "status"), "created_at"),
    "/v1/captures": ("captures", ("id", "authorization_id", "merchant_reference"), "created_at"),
    "/v1/refunds": ("refunds", ("id", "capture_id", "authorization_id", "merchant_reference"), "created_at"),
    "/v1/notifications": ("notifications", ("id", "authorization_id", "capture_id", "type", "status"), "seq"),
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code: int, body) -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json" if not isinstance(body, bytes) else "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            pass

    def do_GET(self):  # noqa: N802
        url = urlsplit(self.path)
        if url.path == "/healthz":
            return self._send(200, {"status": "ok"})
        if url.path == "/v1/status":
            return self._send(200, status())
        if url.path == "/metrics":
            c = {r["status"]: r["n"] for r in rows("SELECT status, count(*) AS n FROM notifications GROUP BY status")}
            lines = ["# TYPE acquirer_notifications gauge"] + [
                f'acquirer_notifications{{status="{k}"}} {v}' for k, v in sorted(c.items())
            ]
            return self._send(200, ("\n".join(lines) + "\n").encode())
        if url.path in LISTS:
            table, filters, order = LISTS[url.path]
            params = parse_qs(url.query)
            where, args = [], []
            for key in filters:
                if key in params:
                    where.append(f"{key} = ?")
                    args.append(params[key][0])
            sql = f"SELECT * FROM {table}" + (" WHERE " + " AND ".join(where) if where else "") + f" ORDER BY {order}"
            out = rows(sql, args)
            if table == "notifications":
                for r in out:
                    r["body"] = json.loads(r["body"])
            return self._send(200, out)
        self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        url = urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(length) or b"{}") if length else {}
        except ValueError:
            return self._send(400, {"error": "invalid JSON"})
        parts = url.path.strip("/").split("/")
        try:
            if parts == ["v1", "authorizations"]:
                return self._send(201, authorize(req))
            if len(parts) == 4 and parts[:2] == ["v1", "authorizations"] and parts[3] == "capture":
                return self._send(201, capture(parts[2], req.get("amount")))
            if len(parts) == 4 and parts[:2] == ["v1", "authorizations"] and parts[3] == "void":
                return self._send(200, void(parts[2]))
            if len(parts) == 4 and parts[:2] == ["v1", "captures"] and parts[3] == "refunds":
                return self._send(201, refund(parts[2], req.get("amount")))
        except Refused as exc:
            log.info("%s refused: %s", url.path, exc)
            return self._send(exc.status, {"error": str(exc)})
        self._send(404, {"error": "not found"})

    def log_message(self, *args):
        pass


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    for target in (capture_run_loop, retry_loop):
        threading.Thread(target=target, daemon=True).start()
    log.info("acquirer sandbox for %s listening on :%s", MERCHANT, PORT)
    server.serve_forever()


if __name__ == "__main__":
    main()
