"""Card payments: a Saleor payment app (Transactions API) in front of the card acquirer.

Saleor calls the synchronous webhooks:

- POST /webhooks/transaction-initialize        (TRANSACTION_INITIALIZE_SESSION) authorizes the card;
- POST /webhooks/transaction-charge-requested  (TRANSACTION_CHARGE_REQUESTED) captures it now;
- POST /webhooks/transaction-cancel-requested  (TRANSACTION_CANCELATION_REQUESTED) voids it;
- POST /webhooks/transaction-refund-requested  (TRANSACTION_REFUND_REQUESTED) refunds a capture.

The acquirer captures authorizations itself after its risk review and notifies us at
POST /acquirer/notifications:

- ``capture.succeeded``: reported to Saleor with transactionEventReport (CHARGE_SUCCESS);
- ``capture.receipt``: the receipt and settlement details, stored on the Saleor transaction
  (metadata and the receipt link) with transactionUpdate.
"""

import hashlib
import hmac
import json
import logging
import os
import signal
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

PORT = int(os.environ.get("PORT", "8080"))
API = os.environ.get("SALEOR_API_URL", "http://svc-saleor-api:8000/graphql/")
TOKEN = os.environ.get("SALEOR_APP_TOKEN", "")
ACQUIRER = os.environ.get("ACQUIRER_URL", "http://card-acquirer:8080").rstrip("/")
NOTIFY_SECRET = os.environ.get("ACQUIRER_NOTIFY_SECRET", "").encode()
NOTIFY_CONCURRENCY = int(os.environ.get("NOTIFY_CONCURRENCY", "8"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("payments")
access = logging.getLogger("access")
STATS = {"authorizations": 0, "captures_reported": 0, "receipts_stored": 0, "notification_errors": 0}
_slots = threading.BoundedSemaphore(NOTIFY_CONCURRENCY)


class AcquirerError(Exception):
    pass


def acquirer(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(
        ACQUIRER + path,
        method=method,
        data=json.dumps(body or {}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:200]
        raise AcquirerError(f"acquirer {method} {path}: HTTP {exc.code} {detail}") from None


def saleor(query: str, variables: dict) -> dict:
    req = urllib.request.Request(
        API,
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read())
    if body.get("errors"):
        raise RuntimeError(body["errors"][0].get("message", "GraphQL error"))
    return body["data"]


def _event(payload: dict) -> dict:
    """Subscription payloads arrive either bare or wrapped in ``{"data": {"event": ...}}``."""
    if isinstance(payload, list) and payload:
        payload = payload[0]
    return ((payload.get("data") or {}).get("event") or payload) if isinstance(payload, dict) else {}


# ---------------------------------------------------------------------------------------------- Saleor webhooks
def initialize(payload: dict) -> dict:
    event = _event(payload)
    action = event.get("action") or {}
    transaction = (event.get("transaction") or {}).get("id")
    auth = acquirer(
        "POST",
        "/v1/authorizations",
        {"amount": action.get("amount"), "currency": action.get("currency"), "merchant_reference": transaction},
    )
    STATS["authorizations"] += 1
    log.info("authorization %s for transaction %s: %s %s", auth["id"], transaction, auth["amount"], auth["currency"])
    return {
        "pspReference": auth["id"],
        "result": "AUTHORIZATION_SUCCESS",
        "amount": action.get("amount"),
        "actions": ["CHARGE", "CANCEL"],
        "message": "Card authorized",
    }


def charge_requested(payload: dict) -> dict:
    event = _event(payload)
    action = event.get("action") or {}
    transaction = event.get("transaction") or {}
    cap = acquirer(
        "POST", f"/v1/authorizations/{transaction.get('pspReference')}/capture", {"amount": action.get("amount")}
    )
    log.info("capture %s of %s requested by Saleor for transaction %s", cap["id"], cap["amount"], transaction.get("id"))
    return {"pspReference": cap["id"], "result": "CHARGE_SUCCESS", "amount": cap["amount"], "actions": ["REFUND"]}


def cancel_requested(payload: dict) -> dict:
    event = _event(payload)
    transaction = event.get("transaction") or {}
    acquirer("POST", f"/v1/authorizations/{transaction.get('pspReference')}/void")
    log.info("authorization %s voided for transaction %s", transaction.get("pspReference"), transaction.get("id"))
    return {
        "pspReference": transaction.get("pspReference") + "-void",
        "result": "CANCEL_SUCCESS",
        "amount": (event.get("action") or {}).get("amount"),
        "actions": [],
    }


def refund_requested(payload: dict) -> dict:
    event = _event(payload)
    action = event.get("action") or {}
    transaction = event.get("transaction") or {}
    captures = acquirer("GET", f"/v1/captures?authorization_id={transaction.get('pspReference')}")
    if not captures:
        raise AcquirerError(f"no capture for authorization {transaction.get('pspReference')}")
    ref = acquirer("POST", f"/v1/captures/{captures[0]['id']}/refunds", {"amount": action.get("amount")})
    log.info(
        "refund %s of %s on capture %s for transaction %s",
        ref["id"],
        ref["amount"],
        captures[0]["id"],
        transaction.get("id"),
    )
    return {"pspReference": ref["id"], "result": "REFUND_SUCCESS", "amount": ref["amount"]}


# ---------------------------------------------------------------------------------------------- acquirer notifications
REPORT = """mutation($id:ID!,$psp:String!,$amount:PositiveDecimal!,$msg:String){transactionEventReport(id:$id,
  type:CHARGE_SUCCESS,pspReference:$psp,amount:$amount,availableActions:[REFUND],message:$msg){
  alreadyProcessed errors{field code message}}}"""
RECEIPT = """mutation($id:ID!,$md:[MetadataInput!],$url:String){transactionUpdate(id:$id,transaction:{metadata:$md,
  externalUrl:$url}){errors{field code message}}}"""


def capture_succeeded(note: dict) -> None:
    auth, cap = note["authorization"], note["capture"]
    out = saleor(
        REPORT,
        {"id": auth["merchant_reference"], "psp": cap["id"], "amount": cap["amount"], "msg": "Captured by acquirer"},
    )["transactionEventReport"]
    if out["errors"]:
        raise RuntimeError(f"transactionEventReport: {out['errors'][0]['message']}")
    STATS["captures_reported"] += 1
    log.info(
        "capture %s of %s %s reported for transaction %s%s",
        cap["id"],
        cap["amount"],
        cap["currency"],
        auth["merchant_reference"],
        " (already recorded)" if out["alreadyProcessed"] else "",
    )


def capture_receipt(note: dict) -> None:
    auth, cap, receipt = note["authorization"], note["capture"], note.get("receipt") or {}
    metadata = [
        {"key": "acquirer.capture", "value": cap["id"]},
        {"key": "acquirer.settlement_batch", "value": receipt.get("settlement_batch", "")},
        {"key": "acquirer.auth_code", "value": receipt.get("auth_code", "")},
        {"key": "acquirer.network_reference", "value": receipt.get("network_reference", "")},
        {"key": "acquirer.card_brand", "value": receipt.get("card_brand", "")},
    ]
    out = saleor(RECEIPT, {"id": auth["merchant_reference"], "md": metadata, "url": receipt.get("url")})[
        "transactionUpdate"
    ]
    if out["errors"]:
        raise RuntimeError(f"transactionUpdate: {out['errors'][0]['message']}")
    STATS["receipts_stored"] += 1
    log.info(
        "receipt for capture %s stored on transaction %s (batch %s)",
        cap["id"],
        auth["merchant_reference"],
        receipt.get("settlement_batch"),
    )


NOTIFICATIONS = {"capture.succeeded": capture_succeeded, "capture.receipt": capture_receipt}
ROUTES = {
    "/webhooks/transaction-initialize": initialize,
    "/webhooks/transaction-charge-requested": charge_requested,
    "/webhooks/transaction-cancel-requested": cancel_requested,
    "/webhooks/transaction-refund-requested": refund_requested,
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
        path = urlsplit(self.path).path
        if path == "/healthz":
            return self._send(200, {"status": "ok"})
        if path == "/metrics":
            lines = []
            for key, value in STATS.items():
                lines += [f"# TYPE payments_{key}_total counter", f"payments_{key}_total {value}"]
            return self._send(200, ("\n".join(lines) + "\n").encode(), "text/plain; version=0.0.4")
        self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        started = time.monotonic()
        path = urlsplit(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        status, body = 404, {"error": "not found"}
        if path == "/acquirer/notifications":
            status, body = self.notification(raw)
        elif path in ROUTES:
            try:
                status, body = 200, ROUTES[path](json.loads(raw or b"{}"))
            except AcquirerError as exc:
                log.info("webhook %s: %s", path, exc)
                status, body = 502, {"error": str(exc)[:200]}
            except Exception as exc:  # noqa: BLE001
                log.exception("webhook %s failed", path)
                status, body = 500, {"error": str(exc)[:200]}
        self._send(status, body)
        access.info('"POST %s" %s %.2fs', path, status, time.monotonic() - started)

    def notification(self, raw: bytes) -> tuple[int, dict]:
        expected = hmac.new(NOTIFY_SECRET, raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, self.headers.get("X-Acquirer-Signature", "")):
            return 401, {"error": "bad signature"}
        note = json.loads(raw)
        handler = NOTIFICATIONS.get(note.get("type"))
        if handler is None:
            return 200, {"ignored": note.get("type")}
        with _slots:
            try:
                handler(note)
            except Exception as exc:  # noqa: BLE001
                STATS["notification_errors"] += 1
                log.warning("notification %s (%s) not processed: %s", note.get("id"), note.get("type"), str(exc)[:200])
                return 500, {"error": str(exc)[:200]}
        return 200, {"received": note.get("id")}

    def log_message(self, *args):
        pass


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True

    def stop(*_):
        log.info("shutting down")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    log.info("card payments listening on :%s", PORT)
    server.serve_forever()
    server.server_close()


if __name__ == "__main__":
    main()
