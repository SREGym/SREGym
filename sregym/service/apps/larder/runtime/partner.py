import json
import os
import random
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PARTNER = os.environ.get("PARTNER", "card-gateway")
PORT = int(os.environ.get("PORT", "8080"))

PRODUCTS = [
    ("bread", "Sourdough loaf", 420),
    ("bread", "Rye bread", 380),
    ("bread", "Seeded rolls (6)", 310),
    ("dairy", "Whole milk 1l", 129),
    ("dairy", "Greek yoghurt", 249),
    ("dairy", "Aged cheddar", 549),
    ("dairy", "Salted butter", 299),
    ("produce", "Bananas (5)", 189),
    ("produce", "Braeburn apples", 259),
    ("produce", "Vine tomatoes", 279),
    ("produce", "Baby spinach", 199),
    ("produce", "Avocados (2)", 329),
    ("pantry", "Arborio rice", 289),
    ("pantry", "Spaghetti", 149),
    ("pantry", "Chickpeas", 99),
    ("pantry", "Olive oil 500ml", 699),
    ("pantry", "Rolled oats", 179),
    ("pantry", "Coffee beans", 899),
    ("frozen", "Garden peas", 159),
    ("frozen", "Vanilla ice cream", 449),
    ("drinks", "Sparkling water", 89),
    ("drinks", "Orange juice", 279),
    ("drinks", "Oat drink", 219),
    ("household", "Dish soap", 249),
]


def catalog():
    items = []
    for n, (aisle, name, price) in enumerate(PRODUCTS):
        for size in ("", " (family pack)"):
            items.append(
                {
                    "sku": f"LD-{1000 + 2 * n + bool(size)}",
                    "aisle": aisle,
                    "name": name + size,
                    "price_cents": price * (2 if size else 1) - (40 if size else 0),
                    "in_stock": True,
                }
            )
    return {
        "supplier": "Greenfield Wholesale",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "items": items,
    }


STREETS = ("High Street", "Station Road", "Church Lane", "Mill Road", "Park Avenue", "Victoria Road")


def addresses(postcode):
    rng = random.Random(postcode)
    return {
        "postcode": postcode,
        "addresses": [f"{rng.randint(1, 120)} {street}, {postcode}" for street in rng.sample(STREETS, 4)],
    }


def slots(postcode):
    day = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 86400))
    return {
        "postcode": postcode,
        "date": day,
        "slots": [
            {"id": f"{day}-{h:02d}", "window": f"{h:02d}:00-{h + 2:02d}:00", "available": random.randint(0, 9)}
            for h in range(8, 20, 2)
        ],
    }


class Handler(BaseHTTPRequestHandler):
    server_version = f"{PARTNER}-sandbox/2.4"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}") if length else {}

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/healthz":
            return self.reply(200, {"status": "ok"})
        if PARTNER == "delivery-slots" and path == "/v1/slots":
            query = dict(p.split("=", 1) for p in self.path.partition("?")[2].split("&") if "=" in p)
            return self.reply(200, slots(query.get("postcode", "N1")))
        if PARTNER == "address-lookup" and path == "/v1/addresses":
            query = dict(p.split("=", 1) for p in self.path.partition("?")[2].split("&") if "=" in p)
            return self.reply(200, addresses(query.get("postcode", "N1")))
        if PARTNER == "supplier-feed" and path == "/feed/catalog.json":
            return self.reply(200, catalog())
        return self.reply(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if PARTNER == "card-gateway" and path == "/v1/charges":
            charge = self.body()
            time.sleep(random.uniform(0.02, 0.08))
            return self.reply(
                200,
                {
                    "id": "ch_" + uuid.uuid4().hex[:20],
                    "status": "succeeded",
                    "amount": charge.get("amount"),
                    "currency": charge.get("currency", "gbp"),
                },
            )
        return self.reply(404, {"error": "not found"})


if __name__ == "__main__":
    print(f"{PARTNER} sandbox listening on :{PORT}", flush=True)
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
