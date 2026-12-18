"""Returns desk: refunds customer returns through Saleor, as a Saleor App (MANAGE_ORDERS, HANDLE_PAYMENTS).

Returns are scanned at the dock and refunded in batches (about every ten minutes), and customer
service refunds the odd single return in between. For each return the desk grants a refund on the
order (orderGrantRefundCreate) and asks the payment app to execute it
(transactionRequestRefundForGrantedRefund). A line of two items that comes back in two parcels is
two returns, each refunded separately. Once a minute it follows up on its open returns:
refunded returns are closed, failed refunds are resubmitted, and refunds that are still not
completed after REFUND_SLA_MIN minutes are reported. Open returns: GET /queue.
"""

import calendar
import json
import logging
import os
import random
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8080"))
API = os.environ.get("SALEOR_API_URL", "http://svc-saleor-api:8000/graphql/")
TOKEN = os.environ["SALEOR_APP_TOKEN"]
DB_PATH = os.environ.get("DB_PATH", "/data/returns.db")
BATCH_EVERY = tuple(float(x) for x in os.environ.get("BATCH_EVERY_MIN", "8-12").split("-"))
BATCH_SIZE = tuple(int(x) for x in os.environ.get("BATCH_SIZE", "6-9").split("-"))
SINGLE_EVERY = tuple(float(x) for x in os.environ.get("SINGLE_EVERY_MIN", "3-6").split("-"))
SLA_MIN = float(os.environ.get("REFUND_SLA_MIN", "10"))
RESUBMIT_EVERY_MIN = float(os.environ.get("RESUBMIT_EVERY_MIN", "15"))
TWO_PARCELS = float(os.environ.get("TWO_PARCEL_SHARE", "0.5"))
REASONS = [
    "Item damaged in transit",
    "Wrong size",
    "No longer needed",
    "Arrived too late",
    "Not as described",
    "Ordered by mistake",
    "Better price elsewhere",
    "Defective",
]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("returns")

_lock = threading.Lock()
_db = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
_db.execute(
    "CREATE TABLE IF NOT EXISTS returns (id INTEGER PRIMARY KEY, rma TEXT UNIQUE, order_id TEXT, order_number TEXT, "
    "granted_refund_id TEXT, amount TEXT, currency TEXT, reason TEXT, status TEXT, submissions INTEGER, "
    "created_at REAL, last_submit_at REAL, closed_at REAL, note TEXT)"
)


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


RECENT = """query($after:String){orders(first:100,after:$after,sortBy:{field:CREATED_AT,direction:DESC}){
  pageInfo{hasNextPage endCursor}
  edges{node{id number created chargeStatus status total{gross{amount currency}}
    grantedRefunds{id}
    transactions{id chargedAmount{amount}}
    lines{id quantity totalPrice{gross{amount}}}}}}}"""
GRANT = """mutation($o:ID!,$a:Decimal!,$r:String!,$t:ID!){orderGrantRefundCreate(id:$o,input:{amount:$a,reason:$r,
  transactionId:$t}){grantedRefund{id status amount{amount currency}} errors{field code message}}}"""
REQUEST = """mutation($g:ID!){transactionRequestRefundForGrantedRefund(grantedRefundId:$g){
  transaction{id} errors{field code message}}}"""
STATUS = """query($id:ID!){order(id:$id){number grantedRefunds{id status}}}"""


def candidates(limit: int) -> list[dict]:
    """Card-paid orders placed 2 to 120 minutes ago that have no return yet."""
    taken = {r["order_id"] for r in db("SELECT order_id FROM returns")}
    found, after, now = [], None, time.time()
    for _ in range(3):
        page = gql(RECENT, {"after": after})["orders"]
        for edge in page["edges"]:
            o = edge["node"]
            age = now - calendar.timegm(time.strptime(o["created"][:19], "%Y-%m-%dT%H:%M:%S"))
            tx = [t for t in o["transactions"] if float(t["chargedAmount"]["amount"]) > 0]
            if (
                o["id"] in taken
                or o["grantedRefunds"]
                or not tx
                or o["chargeStatus"] != "FULL"
                or o["status"] == "CANCELED"
                or not 120 <= age <= 7200
                or not o["lines"]
            ):
                continue
            found.append({"order": o, "transaction": tx[0]})
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    random.shuffle(found)
    return found[:limit]


def _rma() -> str:
    n = db("SELECT count(*) AS n FROM returns")[0]["n"]
    return f"RMA-{1001 + n}"


def submit(rma: str, granted_refund_id: str) -> list[dict]:
    errors = gql(REQUEST, {"g": granted_refund_id})["transactionRequestRefundForGrantedRefund"]["errors"]
    db("UPDATE returns SET submissions = submissions + 1, last_submit_at = ? WHERE rma = ?", (time.time(), rma))
    return errors


def open_return(c: dict) -> None:
    o, tx = c["order"], c["transaction"]
    line = random.choice(o["lines"])
    total = round(float(line["totalPrice"]["gross"]["amount"]), 2)
    parcels = 2 if line["quantity"] == 2 and random.random() < TWO_PARCELS else 1
    amount = round(total / parcels, 2)
    currency = o["total"]["gross"]["currency"]
    reason = random.choice(REASONS)
    for parcel in range(parcels):
        if parcel:
            time.sleep(random.uniform(1.0, 3.0))
        rma = _rma()
        grant = gql(GRANT, {"o": o["id"], "a": str(amount), "r": f"{rma}: {reason}", "t": tx["id"]})[
            "orderGrantRefundCreate"
        ]
        if grant["errors"]:
            log.info("%s order #%s: refund not granted: %s", rma, o["number"], grant["errors"][0]["message"])
            return
        gid = grant["grantedRefund"]["id"]
        db(
            "INSERT INTO returns (rma, order_id, order_number, granted_refund_id, amount, currency, reason, status, "
            "submissions, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'requested', 0, ?)",
            (rma, o["id"], o["number"], gid, str(amount), currency, reason, time.time()),
        )
        errors = submit(rma, gid)
        if errors:
            log.warning(
                "%s order #%s: refund request rejected: %s (%s)",
                rma,
                o["number"],
                errors[0]["message"],
                errors[0]["code"],
            )
        else:
            log.info("%s order #%s: refund of %.2f %s requested (%s)", rma, o["number"], amount, currency, reason)


def intake(n: int, label: str) -> None:
    try:
        batch = candidates(n)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not load orders for %s: %s", label, exc)
        return
    if label == "batch":
        log.info("dock batch: %d returns scanned", len(batch))
    for c in batch:
        try:
            open_return(c)
        except Exception as exc:  # noqa: BLE001
            log.warning("order #%s: return failed: %s", c["order"]["number"], exc)
        time.sleep(random.uniform(1.0, 3.0))


def follow_up() -> None:
    now = time.time()
    for r in db("SELECT * FROM returns WHERE status NOT IN ('refunded', 'closed') ORDER BY id"):
        try:
            grants = gql(STATUS, {"id": r["order_id"]})["order"]["grantedRefunds"]
        except Exception as exc:  # noqa: BLE001
            log.warning("%s: status check failed: %s", r["rma"], exc)
            continue
        status = next((g["status"] for g in grants if g["id"] == r["granted_refund_id"]), None)
        age_min = (now - r["created_at"]) / 60
        if status == "SUCCESS":
            db("UPDATE returns SET status = 'refunded', closed_at = ? WHERE rma = ?", (now, r["rma"]))
            log.info("%s order #%s: refunded %.2f %s", r["rma"], r["order_number"], float(r["amount"]), r["currency"])
        elif status is None:
            db(
                "UPDATE returns SET status = 'closed', closed_at = ?, note = 'granted refund removed' WHERE rma = ?",
                (now, r["rma"]),
            )
            log.warning("%s order #%s: granted refund no longer exists, return closed", r["rma"], r["order_number"])
        elif status in ("FAILURE", "NONE"):
            if r["submissions"] >= 4:
                db("UPDATE returns SET status = 'failed' WHERE rma = ?", (r["rma"],))
                log.warning(
                    "%s order #%s: refund failed %d times, needs manual handling",
                    r["rma"],
                    r["order_number"],
                    r["submissions"],
                )
                continue
            log.info("%s order #%s: refund %s, resubmitting", r["rma"], r["order_number"], status.lower())
            errors = submit(r["rma"], r["granted_refund_id"])
            if errors:
                log.warning(
                    "%s order #%s: resubmit rejected: %s (%s)",
                    r["rma"],
                    r["order_number"],
                    errors[0]["message"],
                    errors[0]["code"],
                )
        elif status == "PENDING" and age_min >= SLA_MIN:
            db("UPDATE returns SET status = 'overdue' WHERE rma = ?", (r["rma"],))
            log.warning(
                "%s order #%s: refund of %.2f %s not completed after %d min (status PENDING)",
                r["rma"],
                r["order_number"],
                float(r["amount"]),
                r["currency"],
                int(age_min),
            )
            if now - (r["last_submit_at"] or 0) >= RESUBMIT_EVERY_MIN * 60:
                errors = submit(r["rma"], r["granted_refund_id"])
                if errors:
                    log.warning(
                        "%s order #%s: resubmit rejected: %s (%s)",
                        r["rma"],
                        r["order_number"],
                        errors[0]["message"],
                        errors[0]["code"],
                    )


def scheduler() -> None:
    next_batch = time.time() + random.uniform(*BATCH_EVERY) * 60
    next_single = time.time() + random.uniform(*SINGLE_EVERY) * 60
    next_follow = time.time() + 60
    while True:
        now = time.time()
        if now >= next_follow:
            follow_up()
            next_follow = now + 60
        if now >= next_batch:
            intake(random.randint(*BATCH_SIZE), "batch")
            next_batch = time.time() + random.uniform(*BATCH_EVERY) * 60
        elif now >= next_single:
            intake(1, "single")
            next_single = time.time() + random.uniform(*SINGLE_EVERY) * 60
        time.sleep(2)


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body, content_type="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        if self.path == "/healthz":
            return self._send(200, {"status": "ok"})
        if self.path == "/queue":
            rows = db(
                "SELECT rma, order_number, amount, currency, reason, status, submissions, created_at FROM returns "
                "WHERE status NOT IN ('refunded', 'closed') ORDER BY id"
            )
            for r in rows:
                r["opened"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r.pop("created_at")))
            return self._send(200, rows)
        if self.path == "/metrics":
            counts = {r["status"]: r["n"] for r in db("SELECT status, count(*) AS n FROM returns GROUP BY status")}
            lines = ["# TYPE returns_total gauge"] + [
                f'returns_total{{status="{s}"}} {n}' for s, n in sorted(counts.items())
            ]
            return self._send(200, ("\n".join(lines) + "\n").encode(), "text/plain; version=0.0.4")
        self._send(404, {"error": "not found"})

    def log_message(self, *args):
        pass


def main() -> None:
    threading.Thread(target=scheduler, daemon=True).start()
    log.info("returns desk listening on :%s", PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
