"""ticket-shop: the zoo's online ticket shop.

Public API: the catalog and customer orders. Admin API (bearer token): the live
release and the release's data migrations, which the release workflow applies
in resumable batches while the shop stays online.
"""

import json
import logging
import os
import random
import sqlite3
import threading
import time
from decimal import ROUND_HALF_UP, Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB = os.environ.get("SHOP_DB", "/data/shop.db")
TOKEN = os.environ["ADMIN_TOKEN"]
PORT = int(os.environ.get("PORT", "8080"))
MIN_PRICE, MAX_PRICE = Decimal("10.00"), Decimal("999.99")
CENT = Decimal("0.01")
MONTHS = [f"2027-{m:02d}" for m in range(1, 13)]
SEASON = {
    1: "0.90",
    2: "0.90",
    3: "1.00",
    4: "1.05",
    5: "1.05",
    6: "1.15",
    7: "1.20",
    8: "1.20",
    9: "1.05",
    10: "1.00",
    11: "0.95",
    12: "1.00",
}
FLAT_FAMILIES = {"membership", "extra"}

# id, release, rows per batch, description
MIGRATIONS = (
    ("0006_catalog_sort_keys", "1.4.1", 40, "Sort the catalog by family and name"),
    ("0007_price_cents", "2.0.0", 10, "Store prices as integer cents"),
)

PRODUCTS = [
    ("day", "Adult day ticket", "24.50"),
    ("day", "Child day ticket", "14.00"),
    ("day", "Senior day ticket", "19.50"),
    ("day", "Student day ticket", "17.50"),
    ("day", "Family day ticket (2+2)", "69.00"),
    ("day", "Family day ticket (2+3)", "79.00"),
    ("day", "Twilight adult ticket", "16.00"),
    ("day", "Twilight child ticket", "10.00"),
    ("day", "Group ticket (per person)", "20.00"),
    ("day", "School group ticket (per pupil)", "10.50"),
    ("day", "Zoo and aquarium adult", "34.00"),
    ("day", "Zoo and aquarium child", "21.00"),
    ("membership", "Annual pass individual", "89.00"),
    ("membership", "Annual pass couple", "159.00"),
    ("membership", "Annual pass family", "199.00"),
    ("membership", "Annual pass senior", "74.00"),
    ("membership", "Annual pass student", "64.00"),
    ("membership", "Annual pass child", "49.00"),
    ("membership", "Annual plus individual", "129.00"),
    ("membership", "Annual plus family", "279.00"),
    ("membership", "Friends of the zoo", "120.00"),
    ("membership", "Patron membership", "450.00"),
    ("membership", "Gift membership individual", "95.00"),
    ("membership", "Gift membership family", "210.00"),
    ("membership", "Corporate membership (5 people)", "890.00"),
    ("membership", "Keeper club junior", "39.00"),
    ("experience", "Keeper for a day", "295.00"),
    ("experience", "Penguin encounter", "65.00"),
    ("experience", "Giraffe feeding", "45.00"),
    ("experience", "Elephant breakfast", "85.00"),
    ("experience", "Lemur walk-through", "40.00"),
    ("experience", "Reptile handling", "35.00"),
    ("experience", "Big cat talk and feed", "75.00"),
    ("experience", "Sea lion training session", "55.00"),
    ("experience", "Red panda encounter", "70.00"),
    ("experience", "Rhino close-up", "90.00"),
    ("experience", "Behind the scenes tour", "60.00"),
    ("experience", "Photography morning", "120.00"),
    ("experience", "Junior keeper", "85.00"),
    ("experience", "Nocturnal house guided visit", "30.00"),
    ("experience", "Bird of prey flight", "50.00"),
    ("experience", "Meerkat meet", "45.00"),
    ("experience", "Otter feeding", "40.00"),
    ("experience", "Tortoise care", "30.00"),
    ("experience", "Vet centre visit", "65.00"),
    ("experience", "Aquarium dive", "180.00"),
    ("experience", "Butterfly house early opening", "25.00"),
    ("experience", "Insect lab", "20.00"),
    ("experience", "Petting farm session", "15.00"),
    ("experience", "Keeper apprenticeship week", "650.00"),
    ("event", "Night safari adult", "42.00"),
    ("event", "Night safari child", "28.00"),
    ("event", "Lantern festival adult", "26.00"),
    ("event", "Lantern festival child", "16.00"),
    ("event", "Summer concert", "38.00"),
    ("event", "Halloween trail adult", "22.00"),
    ("event", "Halloween trail child", "15.00"),
    ("event", "Christmas lights adult", "24.00"),
    ("event", "Christmas lights child", "15.00"),
    ("event", "New year brunch", "79.00"),
    ("event", "Valentine dinner for two", "149.00"),
    ("event", "Wine and wildlife", "55.00"),
    ("event", "Yoga with flamingos", "25.00"),
    ("event", "Easter trail", "12.00"),
    ("event", "Science night", "18.00"),
    ("event", "Silent disco", "21.00"),
    ("event", "Conservation gala dinner", "185.00"),
    ("event", "Members evening", "10.00"),
    ("event", "Wildlife film night", "14.00"),
    ("event", "Birthday party package", "240.00"),
    ("tour", "Guided morning tour", "18.00"),
    ("tour", "Private guided tour (up to 6)", "220.00"),
    ("tour", "Accessible tour", "15.00"),
    ("tour", "Sign language tour", "15.00"),
    ("tour", "Night keeper tour", "48.00"),
    ("tour", "Conservation tour", "28.00"),
    ("tour", "Botanical tour", "16.00"),
    ("tour", "Photography tour", "95.00"),
    ("tour", "School workshop", "140.00"),
    ("tour", "Teacher pass", "10.00"),
    ("tour", "Behind the aquarium", "32.00"),
    ("tour", "Family discovery trail", "12.00"),
    ("extra", "Day parking", "10.00"),
    ("extra", "Annual parking", "85.00"),
    ("extra", "Coach parking", "35.00"),
    ("extra", "Buggy hire", "12.00"),
    ("extra", "Picnic hamper", "32.00"),
    ("extra", "Lunch voucher adult", "14.00"),
    ("extra", "Lunch voucher child", "10.00"),
    ("extra", "Adopt a penguin", "60.00"),
    ("extra", "Adopt a tiger", "150.00"),
    ("extra", "Adopt a frog", "35.00"),
    ("extra", "Adopt an elephant", "120.00"),
    ("extra", "Engraved brick", "75.00"),
    ("extra", "Bench plaque", "950.00"),
    ("extra", "Gift card 25", "25.00"),
    ("extra", "Gift card 50", "50.00"),
    ("extra", "Gift card 100", "100.00"),
    ("extra", "Souvenir photo package", "19.00"),
    ("extra", "Zoo guidebook", "10.00"),
]

LOCK = threading.Lock()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ")
logging.Formatter.converter = time.gmtime
log = logging.getLogger("ticket-shop")


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def version(text):
    return tuple(int(x) for x in text.strip().split("."))


def connect():
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def sku_of(family, name):
    words = [w for w in ("".join(c for c in word if c.isalnum()) for word in name.split()) if w]
    return (family[:3] + "-" + "-".join(w[:4] for w in words)).upper()


def seed(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS products (id INTEGER PRIMARY KEY, sku TEXT UNIQUE, name TEXT, family TEXT, sort_key TEXT);
        CREATE TABLE IF NOT EXISTS prices (id INTEGER PRIMARY KEY, product_id INTEGER, month TEXT, amount TEXT);
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS migrations (id TEXT PRIMARY KEY, release TEXT, rows_per_batch INTEGER,
            batches INTEGER, cursor INTEGER, description TEXT, updated_at TEXT);
        CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, at TEXT, client TEXT, action TEXT, detail TEXT);
        CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, at TEXT, customer TEXT, lines TEXT, total TEXT);
        """
    )
    if conn.execute("SELECT count(*) FROM products").fetchone()[0]:
        return
    products = list(PRODUCTS)
    random.Random(7).shuffle(products)
    for pid, (family, name, base) in enumerate(products, start=1):
        conn.execute("INSERT INTO products VALUES (?, ?, ?, ?, NULL)", (pid, sku_of(family, name), name, family))
        for index, month in enumerate(MONTHS, start=1):
            factor = Decimal("1") if family in FLAT_FAMILIES else Decimal(SEASON[index])
            amount = (Decimal(base) * factor * 2).quantize(Decimal("1"), ROUND_HALF_UP) / 2
            amount = min(max(amount, MIN_PRICE), Decimal("950.00")).quantize(CENT)
            conn.execute("INSERT INTO prices VALUES (?, ?, ?, ?)", ((pid - 1) * 12 + index, pid, month, str(amount)))
    conn.execute("INSERT INTO settings VALUES ('release', '1.4.0')")
    for mid, release, per_batch, description in MIGRATIONS:
        table = "products" if mid.startswith("0006") else "prices"
        rows = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        conn.execute(
            "INSERT INTO migrations VALUES (?, ?, ?, ?, 0, ?, ?)",
            (mid, release, per_batch, -(-rows // per_batch), description, now()),
        )
    conn.commit()


def release_of(conn):
    return conn.execute("SELECT value FROM settings WHERE key = 'release'").fetchone()[0]


def unit_of(release):
    return "cents" if version(release) >= (2, 0, 0) else "euros"


def display(amount, unit):
    value = Decimal(amount)
    return (value / 100 if unit == "cents" else value).quantize(CENT)


def audit(conn, client, action, detail):
    conn.execute("INSERT INTO audit (at, client, action, detail) VALUES (?, ?, ?, ?)", (now(), client, action, detail))


def migration(conn, mid):
    row = conn.execute("SELECT * FROM migrations WHERE id = ?", (mid,)).fetchone()
    if not row:
        raise KeyError(mid)
    return row


def batch_rows(row, k):
    first = (k - 1) * row["rows_per_batch"] + 1
    return first, k * row["rows_per_batch"]


def apply_batch(conn, row, k, revert=False):
    first, last = batch_rows(row, k)
    if row["id"].startswith("0006"):
        if revert:
            conn.execute("UPDATE products SET sort_key = NULL WHERE id BETWEEN ? AND ?", (first, last))
        else:
            conn.execute(
                "UPDATE products SET sort_key = lower(family || ':' || name) WHERE id BETWEEN ? AND ?", (first, last)
            )
        return first, last
    for price in conn.execute("SELECT id, amount FROM prices WHERE id BETWEEN ? AND ?", (first, last)).fetchall():
        value = Decimal(price["amount"])
        value = (value / 100).quantize(CENT) if revert else (value * 100).quantize(Decimal("1"))
        conn.execute("UPDATE prices SET amount = ? WHERE id = ?", (str(value), price["id"]))
    return first, last


def set_cursor(conn, mid, cursor):
    conn.execute("UPDATE migrations SET cursor = ?, updated_at = ? WHERE id = ?", (cursor, now(), mid))


def migration_json(row):
    state = "complete" if row["cursor"] >= row["batches"] else ("pending" if row["cursor"] == 0 else "in progress")
    return {
        "id": row["id"],
        "release": row["release"],
        "description": row["description"],
        "batches": row["batches"],
        "cursor": row["cursor"],
        "state": state,
        "updated_at": row["updated_at"],
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "ticket-shop/2"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # access lines are written by reply()
        return

    # ------------------------------------------------------------------ plumbing
    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode() if length else ""
        if not raw:
            return {}
        if (self.headers.get("Content-Type") or "").startswith("application/json"):
            return json.loads(raw)
        try:
            return json.loads(raw)
        except ValueError:
            return {k: v[0] for k, v in parse_qs(raw).items()}

    def reply(self, code, payload, note=""):
        data = payload if isinstance(payload, str) else json.dumps(payload)
        content = "text/plain" if isinstance(payload, str) else "application/json"
        encoded = data.encode()
        self.send_response(code)
        self.send_header("Content-Type", content)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)
        if self.path != "/healthz":
            line = f"{self.client_address[0]} {self.command} {self.path} {code}" + (f" {note}" if note else "")
            (log.warning if code >= 500 else log.info)(line)

    def admin(self):
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self.reply(401, {"error": "admin token required"})
            return False
        return True

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PUT(self):
        self.route("PUT")

    def route(self, method):
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if parts == ["healthz"]:
                return self.reply(200, {"ok": True})
            if parts[:1] == ["api"]:
                return self.public(method, parts[1:], query)
            if parts[:1] == ["admin"]:
                if self.admin():
                    return self.admin_route(method, parts[1:], query)
                return None
            return self.reply(404, {"error": "not found"})
        except KeyError as exc:
            return self.reply(404, {"error": f"unknown {exc}"})
        except (ValueError, TypeError) as exc:
            return self.reply(400, {"error": str(exc)})

    # ------------------------------------------------------------------ public API
    def public(self, method, parts, query):
        if method == "GET" and parts == ["catalog"]:
            month = query.get("month", MONTHS[0])
            with LOCK, connect() as conn:
                unit = unit_of(release_of(conn))
                order = "coalesce(p.sort_key, p.name)" if version(release_of(conn)) >= (1, 4, 1) else "p.id"
                rows = conn.execute(
                    f"SELECT p.sku, p.name, p.family, r.month, r.amount FROM products p JOIN prices r ON r.product_id = p.id "
                    f"WHERE r.month = ? ORDER BY {order}",
                    (month,),
                ).fetchall()
            items = [
                {
                    "sku": r["sku"],
                    "name": r["name"],
                    "family": r["family"],
                    "month": r["month"],
                    "price": str(display(r["amount"], unit)),
                    "currency": "EUR",
                }
                for r in rows
            ]
            return self.reply(200, {"month": month, "items": items})
        if method == "POST" and parts == ["orders"]:
            order = self.body()
            lines = order.get("lines") or []
            if not lines:
                raise ValueError("an order needs at least one line")
            with LOCK, connect() as conn:
                unit = unit_of(release_of(conn))
                total = Decimal("0.00")
                for line in lines:
                    row = conn.execute(
                        "SELECT r.amount FROM prices r JOIN products p ON p.id = r.product_id WHERE p.sku = ? AND r.month = ?",
                        (line["sku"], line["month"]),
                    ).fetchone()
                    if not row:
                        return self.reply(404, {"error": f"no price for {line['sku']} in {line['month']}"})
                    price = display(row["amount"], unit)
                    if not MIN_PRICE <= price <= MAX_PRICE:
                        message = f"price check failed for {line['sku']} ({line['month']}): {price} EUR"
                        return self.reply(409, {"error": message}, message)
                    total += price * int(line.get("qty", 1))
                cur = conn.execute(
                    "INSERT INTO orders (at, customer, lines, total) VALUES (?, ?, ?, ?)",
                    (now(), order.get("customer", "guest"), json.dumps(lines), str(total)),
                )
                conn.commit()
            return self.reply(
                201,
                {"order": cur.lastrowid, "total": str(total), "currency": "EUR"},
                f"order {cur.lastrowid} total {total} EUR",
            )
        return self.reply(404, {"error": "not found"})

    # ------------------------------------------------------------------ admin API
    def admin_route(self, method, parts, query):
        client = self.client_address[0]
        if parts == ["release"]:
            with LOCK, connect() as conn:
                if method == "POST":
                    wanted = str(self.body().get("release", "")).strip()
                    version(wanted)
                    previous = release_of(conn)
                    conn.execute("UPDATE settings SET value = ? WHERE key = 'release'", (wanted,))
                    audit(conn, client, "release", f"{previous} -> {wanted}")
                    conn.commit()
                    return self.reply(
                        200,
                        {"release": wanted, "price_unit": unit_of(wanted)},
                        f"release {wanted} activated (was {previous})",
                    )
                current = release_of(conn)
                return self.reply(200, {"release": current, "price_unit": unit_of(current)})
        if parts == ["audit"]:
            limit = int(query.get("limit", "200"))
            with LOCK, connect() as conn:
                rows = conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return self.reply(200, [dict(r) for r in reversed(rows)])
        if parts[:1] == ["prices"]:
            return self.admin_prices(method, parts[1:], query, client)
        if parts[:1] == ["migrations"]:
            return self.admin_migrations(method, parts[1:], query, client)
        return self.reply(404, {"error": "not found"})

    def admin_prices(self, method, parts, query, client):
        with LOCK, connect() as conn:
            if method == "GET" and not parts:
                sql = "SELECT r.id, p.sku, r.month, r.amount FROM prices r JOIN products p ON p.id = r.product_id"
                args = ()
                if "sku" in query:
                    sql, args = sql + " WHERE p.sku = ?", (query["sku"],)
                rows = conn.execute(sql + " ORDER BY r.id", args).fetchall()
                return self.reply(200, [dict(r) for r in rows])
            if method == "PUT" and len(parts) == 1:
                amount = str(Decimal(str(self.body()["amount"])))
                row = conn.execute("SELECT amount FROM prices WHERE id = ?", (int(parts[0]),)).fetchone()
                if not row:
                    raise KeyError(f"price {parts[0]}")
                conn.execute("UPDATE prices SET amount = ? WHERE id = ?", (amount, int(parts[0])))
                audit(conn, client, "price", f"price {parts[0]}: {row['amount']} -> {amount}")
                conn.commit()
                return self.reply(200, {"id": int(parts[0]), "amount": amount}, f"price {parts[0]} set to {amount}")
        return self.reply(404, {"error": "not found"})

    def admin_migrations(self, method, parts, query, client):
        with LOCK, connect() as conn:
            if method == "GET" and not parts:
                rows = conn.execute("SELECT * FROM migrations ORDER BY id").fetchall()
                return self.reply(200, [migration_json(r) for r in rows])
            if method == "GET" and parts in (["pending"], ["introduced"]):
                release = version(query["release"])
                rows = conn.execute("SELECT * FROM migrations ORDER BY id").fetchall()
                if parts == ["pending"]:
                    lines = [
                        f"{r['id']} {r['cursor']} {r['batches']}"
                        for r in rows
                        if version(r["release"]) <= release and r["cursor"] < r["batches"]
                    ]
                else:
                    lines = [r["id"] for r in rows if version(r["release"]) == release]
                return self.reply(200, "".join(line + "\n" for line in lines))
            row = migration(conn, parts[0])
            mid = row["id"]
            if len(parts) == 1 and method == "GET":
                history = conn.execute(
                    "SELECT * FROM audit WHERE action = 'migration' AND detail LIKE ? ORDER BY id DESC LIMIT 30",
                    (mid + "%",),
                ).fetchall()
                return self.reply(200, {**migration_json(row), "recent": [dict(h) for h in reversed(history)]})
            if len(parts) == 1 and method == "PUT":
                cursor = int(self.body()["cursor"])
                if not 0 <= cursor <= row["batches"]:
                    raise ValueError(f"cursor must be between 0 and {row['batches']}")
                set_cursor(conn, mid, cursor)
                audit(conn, client, "migration", f"{mid} cursor {row['cursor']} -> {cursor}")
                conn.commit()
                return self.reply(200, migration_json(migration(conn, mid)), f"{mid} cursor set to {cursor}")
            if method != "POST":
                return self.reply(405, {"error": "method not allowed"})
            if parts[1:] == ["rollback"]:
                cursor = row["cursor"]
                for k in range(cursor, 0, -1):
                    apply_batch(conn, row, k, revert=True)
                set_cursor(conn, mid, 0)
                detail = f"{mid} rolled back batches 1-{cursor}" if cursor else f"{mid} nothing to roll back"
                audit(conn, client, "migration", detail)
                conn.commit()
                return self.reply(200, migration_json(migration(conn, mid)), detail)
            if len(parts) >= 3 and parts[1] == "batches":
                k = int(parts[2])
                if not 1 <= k <= row["batches"]:
                    raise ValueError(f"batch must be between 1 and {row['batches']}")
                revert = parts[3:] == ["revert"]
                first, last = apply_batch(conn, row, k, revert=revert)
                if revert:
                    if row["cursor"] == k:
                        set_cursor(conn, mid, k - 1)
                    detail = f"{mid} batch {k}/{row['batches']} reverted (rows {first}-{last})"
                else:
                    set_cursor(conn, mid, max(row["cursor"], k))
                    detail = f"{mid} batch {k}/{row['batches']} applied (rows {first}-{last})"
                audit(conn, client, "migration", detail)
                conn.commit()
                return self.reply(200, migration_json(migration(conn, mid)), detail)
        return self.reply(404, {"error": "not found"})


def main():
    with LOCK, connect() as conn:
        seed(conn)
        log.info(
            "ticket-shop ready: release %s, %d prices",
            release_of(conn),
            conn.execute("SELECT count(*) FROM prices").fetchone()[0],
        )
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
