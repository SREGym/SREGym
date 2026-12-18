"""Dispatch: the warehouse's Saleor App (MANAGE_ORDERS) that picks, packs and ships card orders.

Every wave (WAVE_EVERY_S) it picks up the card orders that are authorized and waiting for their
capture, and follows them. An order whose payment is captured (chargeStatus FULL) is picked from the warehouses that hold its allocations, handed to the carrier
and recorded in Saleor with orderFulfill; the shipment is kept in the dispatch ledger
(GET /shipments). Orders are never shipped before the money is captured: an order that is still
not captured HOLD_SLA_MIN minutes after it was placed is reported as on hold (GET /holds).

Every parcel goes out with a packing slip carrying the acquirer's receipt reference for the
payment, read from the order's card transaction. A parcel whose payment carried no receipt went
out with an incomplete slip, so dispatch keeps the order on a reconciliation list (GET /receipts)
and reports it until the receipt is on the transaction.
"""

import calendar
import json
import logging
import os
import random
import sqlite3
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PORT = int(os.environ.get("PORT", "8080"))
API = os.environ.get("SALEOR_API_URL", "http://svc-saleor-api:8000/graphql/")
TOKEN = os.environ["SALEOR_APP_TOKEN"]
DB_PATH = os.environ.get("DB_PATH", "/data/dispatch.db")
WAVE_EVERY = float(os.environ.get("WAVE_EVERY_S", "20"))
HOLD_SLA_MIN = float(os.environ.get("HOLD_SLA_MIN", "15"))
RECEIPT_SLA_MIN = float(os.environ.get("RECEIPT_SLA_MIN", "2"))
REPORT_EVERY_MIN = float(os.environ.get("HOLD_REPORT_EVERY_MIN", "10"))
CARRIERS = ["UPS", "DHL", "FedEx", "USPS"]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("dispatch")

_lock = threading.Lock()
_db = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
_db.execute(
    "CREATE TABLE IF NOT EXISTS shipments (id INTEGER PRIMARY KEY, order_id TEXT UNIQUE, order_number TEXT, "
    "carrier TEXT, tracking TEXT, fulfillment_id TEXT, shipped_at REAL)"
)
_db.execute(
    "CREATE TABLE IF NOT EXISTS watch (order_id TEXT PRIMARY KEY, order_number TEXT, first_seen REAL, closed_at REAL)"
)
_db.execute(
    "CREATE TABLE IF NOT EXISTS holds (order_id TEXT PRIMARY KEY, order_number TEXT, since REAL, "
    "last_reported REAL, charge_status TEXT, amount TEXT, currency TEXT, released_at REAL)"
)
_db.execute(
    "CREATE TABLE IF NOT EXISTS receipts (order_id TEXT PRIMARY KEY, order_number TEXT, since REAL, "
    "last_reported REAL, capture TEXT, reconciled_at REAL)"
)
STATS = {"shipped": 0, "waves": 0, "errors": 0}
RECEIPT_KEY = "acquirer.capture"


def db(sql: str, args=()) -> list[dict]:
    with _lock:
        cur = _db.execute(sql, args)
        if cur.description is None:
            return []
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def gql(query: str, variables: dict | None = None) -> dict:
    req = urllib.request.Request(
        API,
        data=json.dumps({"query": query, "variables": variables or {}}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = json.loads(resp.read())
    if body.get("errors"):
        raise RuntimeError(body["errors"][0].get("message", "GraphQL error"))
    return body["data"]


ORDER_FIELDS = """id number created status chargeStatus total{gross{amount currency}} totalCharged{amount}
    transactions{id metadata{key value}}
    lines{id isShippingRequired quantity quantityFulfilled allocations{quantity warehouse{id}}
    variant{preorder{endDate} stocks{quantity quantityAllocated warehouse{id}}}}"""
AWAITING = (
    """query($after:String){orders(first:100,after:$after,filter:{status:[UNFULFILLED],
  chargeStatus:[NONE,PARTIAL],authorizeStatus:[FULL,PARTIAL]},sortBy:{field:CREATED_AT,direction:ASC}){
  pageInfo{hasNextPage endCursor} edges{node{"""
    + ORDER_FIELDS
    + """}}}}"""
)
BY_ID = """query($ids:[ID!]){orders(first:100,filter:{ids:$ids}){edges{node{""" + ORDER_FIELDS + """}}}}"""
FULFILL = """mutation($o:ID!,$lines:[OrderFulfillLineInput!]!,$t:String!){orderFulfill(order:$o,input:{lines:$lines,
  notifyCustomer:false,trackingNumber:$t}){fulfillments{id} errors{field code message}}}"""


def awaiting_capture() -> list[dict]:
    """Card orders placed and authorized, waiting for the money to be captured."""
    out, after = [], None
    for _ in range(10):
        page = gql(AWAITING, {"after": after})["orders"]
        out += [e["node"] for e in page["edges"] if e["node"]["transactions"]]
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    return out


def watched() -> list[dict]:
    ids = [r["order_id"] for r in db("SELECT order_id FROM watch WHERE closed_at IS NULL ORDER BY first_seen")]
    out = []
    for i in range(0, len(ids), 100):
        out += [e["node"] for e in gql(BY_ID, {"ids": ids[i : i + 100]})["orders"]["edges"]]
    return out


def receipt_ref(o: dict) -> str:
    """The acquirer's receipt reference on the order's card transaction, for the packing slip."""
    for t in o.get("transactions") or []:
        for entry in t.get("metadata") or []:
            if entry.get("key") == RECEIPT_KEY and entry.get("value"):
                return entry["value"]
    return ""


def note_receipt(o: dict) -> None:
    """Record the slip's receipt reference, and chase it while the payment carries none.

    The receipt follows the capture by a second or two, so a slip printed in between is normal
    and is only worth reporting once the receipt is RECEIPT_SLA_MIN minutes overdue.
    """
    capture, now = receipt_ref(o), time.time()
    row = db("SELECT * FROM receipts WHERE order_id = ?", (o["id"],))
    if not row:
        db(
            "INSERT INTO receipts (order_id, order_number, since, last_reported, capture, reconciled_at) "
            "VALUES (?, ?, ?, 0, ?, ?)",
            (o["id"], o["number"], now, capture, now if capture else None),
        )
        row = db("SELECT * FROM receipts WHERE order_id = ?", (o["id"],))
    if capture:
        if not row[0]["reconciled_at"]:
            db("UPDATE receipts SET capture = ?, reconciled_at = ? WHERE order_id = ?", (capture, now, o["id"]))
            log.info("order #%s: receipt %s is on the payment, packing slip reconciled", o["number"], capture)
        return
    if row[0]["reconciled_at"]:
        db("UPDATE receipts SET capture = '', reconciled_at = NULL WHERE order_id = ?", (o["id"],))
    overdue_min = (now - row[0]["since"]) / 60
    if overdue_min >= RECEIPT_SLA_MIN and now - (row[0]["last_reported"] or 0) >= REPORT_EVERY_MIN * 60:
        db("UPDATE receipts SET last_reported = ? WHERE order_id = ?", (now, o["id"]))
        log.warning(
            "order #%s: no acquirer receipt on the payment %d min after the parcel went out, "
            "packing slip incomplete (charge status %s, charged %.2f)",
            o["number"],
            int(overdue_min),
            o["chargeStatus"],
            float(o["totalCharged"]["amount"]),
        )


def unreconciled_order_ids() -> list[str]:
    return [r["order_id"] for r in db("SELECT order_id FROM receipts WHERE reconciled_at IS NULL ORDER BY since")]


def ship(o: dict) -> None:
    if db("SELECT 1 FROM shipments WHERE order_id = ?", (o["id"],)):
        return
    lines = []
    for ln in o["lines"]:
        if not ln["isShippingRequired"]:
            continue  # digital items are delivered by Saleor itself
        todo = ln["quantity"] - ln["quantityFulfilled"]
        stocks, left = [], todo
        for a in ln["allocations"] or []:
            take = min(left, a["quantity"])
            if take > 0:
                stocks.append({"quantity": take, "warehouse": a["warehouse"]["id"]})
                left -= take
        if left > 0 and not stocks and not (ln.get("variant") or {}).get("preorder"):
            # not reserved at checkout (stock not tracked for the variant): pick from the fullest shelf
            shelves = sorted((ln.get("variant") or {}).get("stocks") or [], key=lambda st: -st["quantity"])
            if shelves:
                stocks.append({"quantity": left, "warehouse": shelves[0]["warehouse"]["id"]})
        if todo > 0 and stocks:
            lines.append({"orderLineId": ln["id"], "stocks": stocks})
    if not lines:
        log.info("order #%s: nothing to pick", o["number"])
        return
    carrier = random.choice(CARRIERS)
    tracking = f"{carrier[:2].upper()}{random.randint(10**9, 10**10 - 1)}"
    out = gql(FULFILL, {"o": o["id"], "lines": lines, "t": tracking})["orderFulfill"]
    if out["errors"]:
        STATS["errors"] += 1
        log.warning("order #%s: shipment not recorded: %s", o["number"], out["errors"][0]["message"])
        return
    db(
        "INSERT INTO shipments (order_id, order_number, carrier, tracking, fulfillment_id, shipped_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (o["id"], o["number"], carrier, tracking, ",".join(f["id"] for f in out["fulfillments"]), time.time()),
    )
    released = db("SELECT since FROM holds WHERE order_id = ? AND released_at IS NULL", (o["id"],))
    if released:
        db("UPDATE holds SET released_at = ? WHERE order_id = ?", (time.time(), o["id"]))
    STATS["shipped"] += 1
    log.info(
        "order #%s shipped with %s %s%s", o["number"], carrier, tracking, " (released from hold)" if released else ""
    )
    note_receipt(o)


def hold(o: dict, age_min: float) -> None:
    now = time.time()
    row = db("SELECT * FROM holds WHERE order_id = ?", (o["id"],))
    amount, currency = o["total"]["gross"]["amount"], o["total"]["gross"]["currency"]
    if not row:
        db(
            "INSERT INTO holds (order_id, order_number, since, last_reported, charge_status, amount, currency) "
            "VALUES (?, ?, ?, 0, ?, ?, ?)",
            (o["id"], o["number"], now, o["chargeStatus"], str(amount), currency),
        )
        row = db("SELECT * FROM holds WHERE order_id = ?", (o["id"],))
    else:
        db("UPDATE holds SET charge_status = ?, released_at = NULL WHERE order_id = ?", (o["chargeStatus"], o["id"]))
    if now - (row[0]["last_reported"] or 0) >= REPORT_EVERY_MIN * 60:
        db("UPDATE holds SET last_reported = ? WHERE order_id = ?", (now, o["id"]))
        log.warning(
            "order #%s on hold: payment not captured %d min after the order was placed (charge status %s, "
            "%.2f %s, charged %.2f)",
            o["number"],
            int(age_min),
            o["chargeStatus"],
            float(amount),
            currency,
            float(o["totalCharged"]["amount"]),
        )


def age_min(o: dict) -> float:
    return (time.time() - calendar.timegm(time.strptime(o["created"][:19], "%Y-%m-%dT%H:%M:%S"))) / 60


def wave() -> None:
    STATS["waves"] += 1
    for o in awaiting_capture():
        db(
            "INSERT OR IGNORE INTO watch (order_id, order_number, first_seen) VALUES (?, ?, ?)",
            (o["id"], o["number"], time.time()),
        )
    for o in watched():
        try:
            if o["status"] not in ("UNFULFILLED", "PARTIALLY_FULFILLED"):
                db("UPDATE watch SET closed_at = ? WHERE order_id = ?", (time.time(), o["id"]))
                if o["status"] == "FULFILLED" and not db("SELECT 1 FROM shipments WHERE order_id = ?", (o["id"],)):
                    log.info("order #%s was fulfilled outside dispatch, nothing picked", o["number"])
                if db("SELECT 1 FROM holds WHERE order_id = ? AND released_at IS NULL", (o["id"],)):
                    db("UPDATE holds SET released_at = ? WHERE order_id = ?", (time.time(), o["id"]))
                    log.info("order #%s is %s, removed from the hold list", o["number"], o["status"].lower())
                continue
            if o["chargeStatus"] == "FULL":
                ship(o)
                if db("SELECT 1 FROM shipments WHERE order_id = ?", (o["id"],)):
                    db("UPDATE watch SET closed_at = ? WHERE order_id = ?", (time.time(), o["id"]))
                continue
            if age_min(o) >= HOLD_SLA_MIN:
                hold(o, age_min(o))
        except Exception as exc:  # noqa: BLE001
            STATS["errors"] += 1
            log.warning("order #%s: dispatch failed: %s", o.get("number"), str(exc)[:200])
    reconcile_receipts()


def reconcile_receipts() -> None:
    """Re-read the shipped orders whose packing slip had no receipt reference."""
    ids = unreconciled_order_ids()
    for i in range(0, len(ids), 100):
        try:
            for e in gql(BY_ID, {"ids": ids[i : i + 100]})["orders"]["edges"]:
                note_receipt(e["node"])
        except Exception as exc:  # noqa: BLE001
            STATS["errors"] += 1
            log.warning("receipt reconciliation failed: %s", str(exc)[:200])


def loop() -> None:
    while True:
        time.sleep(WAVE_EVERY - (time.time() % WAVE_EVERY))
        try:
            wave()
        except Exception as exc:  # noqa: BLE001
            STATS["errors"] += 1
            log.warning("dispatch wave failed: %s", str(exc)[:200])


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body, content_type="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        url = urlsplit(self.path)
        if url.path == "/healthz":
            return self._send(200, {"status": "ok"})
        if url.path == "/holds":
            out = db(
                "SELECT order_number, since, charge_status, amount, currency FROM holds WHERE released_at IS NULL "
                "ORDER BY since"
            )
            for r in out:
                r["on_hold_since"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r.pop("since")))
            return self._send(200, out)
        if url.path == "/receipts":
            out = db(
                "SELECT order_number, since FROM receipts WHERE reconciled_at IS NULL AND since <= ? ORDER BY since",
                (time.time() - RECEIPT_SLA_MIN * 60,),
            )
            for r in out:
                r["shipped_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r.pop("since")))
            return self._send(200, out)
        if url.path == "/shipments":
            params = parse_qs(url.query)
            where, args = "", ()
            if "order" in params:
                where, args = " WHERE order_number = ?", (params["order"][0],)
            out = db(
                f"SELECT order_id, order_number, carrier, tracking, fulfillment_id, shipped_at FROM shipments{where} "
                "ORDER BY id",
                args,
            )
            for r in out:
                r["shipped_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["shipped_at"]))
            return self._send(200, out)
        if url.path == "/metrics":
            held = db("SELECT count(*) AS n FROM holds WHERE released_at IS NULL")[0]["n"]
            unreceipted = db(
                "SELECT count(*) AS n FROM receipts WHERE reconciled_at IS NULL AND since <= ?",
                (time.time() - RECEIPT_SLA_MIN * 60,),
            )[0]["n"]
            lines = [
                "# TYPE dispatch_shipped_total counter",
                f"dispatch_shipped_total {STATS['shipped']}",
                "# TYPE dispatch_errors_total counter",
                f"dispatch_errors_total {STATS['errors']}",
                "# TYPE dispatch_orders_on_hold gauge",
                f"dispatch_orders_on_hold {held}",
                "# TYPE dispatch_shipments_without_receipt gauge",
                f"dispatch_shipments_without_receipt {unreceipted}",
            ]
            return self._send(200, ("\n".join(lines) + "\n").encode(), "text/plain; version=0.0.4")
        self._send(404, {"error": "not found"})

    def log_message(self, *args):
        pass


def main() -> None:
    threading.Thread(target=loop, daemon=True).start()
    log.info("dispatch listening on :%s", PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
