"""Storefront shoppers who pay through the shop's payment apps (Saleor Transactions API).

Each shopper creates a checkout, sets the addresses and the cheapest delivery method, pays with
transactionInitialize (gateway ``card-payments``, or one of ``PAYMENT_GATEWAYS`` by its share) and
completes the checkout.
"""

import json
import logging
import os
import random
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8080"))
API = os.environ.get("SALEOR_API_URL", "http://svc-saleor-api:8000/graphql/")
CHANNEL = os.environ.get("CHANNEL", "default-channel")
GATEWAY = os.environ.get("PAYMENT_GATEWAY", "card-payments")
# "card-payments:0.65,wallet-payments:0.35": gateway and share of the shoppers who pay with it
GATEWAYS = [
    (g.split(":")[0], float(g.split(":")[1]) if ":" in g else 1.0)
    for g in os.environ.get("PAYMENT_GATEWAYS", GATEWAY).split(",")
    if g
]
LABELS = {"card-payments": "by card", "wallet-payments": "by wallet"}
EVERY = tuple(float(x) for x in os.environ.get("ORDER_EVERY_S", "15-45").split("-"))
WARMUP_ORDERS = int(os.environ.get("WARMUP_ORDERS", "0"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("storefront")
STATS = {"orders": 0, "failures": 0}

FIRST = [
    "anna",
    "ben",
    "carla",
    "david",
    "emma",
    "felix",
    "grace",
    "henry",
    "iris",
    "jack",
    "kate",
    "liam",
    "mia",
    "noah",
    "olivia",
    "paul",
    "rosa",
    "sam",
    "tina",
    "victor",
    "wendy",
    "yusuf",
    "zoe",
    "maria",
    "lucas",
]
LAST = [
    "miller",
    "garcia",
    "nguyen",
    "smith",
    "khan",
    "rossi",
    "novak",
    "brown",
    "silva",
    "jones",
    "meyer",
    "kowalski",
    "dubois",
    "martin",
    "lopez",
    "young",
    "clark",
    "evans",
    "turner",
    "baker",
]
ADDR = {
    "firstName": "Sam",
    "lastName": "Rivera",
    "streetAddress1": "41 Elm Street",
    "city": "New York",
    "postalCode": "10001",
    "country": "US",
    "countryArea": "NY",
}


def gql(q: str, v: dict) -> dict:
    r = urllib.request.Request(
        API, data=json.dumps({"query": q, "variables": v}).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(r, timeout=60) as resp:
        return json.loads(resp.read())


def data(body: dict, key: str) -> dict:
    payload = (body.get("data") or {}).get(key)
    if body.get("errors") or payload is None or payload.get("errors"):
        raise RuntimeError(f"{key}: {body.get('errors') or (payload or {}).get('errors')}")
    return payload


def variants() -> list[str]:
    d = gql(
        "query($c:String!){products(first:60,channel:$c,filter:{stockAvailability:IN_STOCK,isPublished:true})"
        "{edges{node{variants{id quantityAvailable}}}}}",
        {"c": CHANNEL},
    )
    return [
        v["id"]
        for e in data(d, "products")["edges"]
        for v in (e["node"]["variants"] or [])
        if (v.get("quantityAvailable") or 0) > 5
    ]


def pick_gateway() -> str:
    return random.choices([g for g, _ in GATEWAYS], weights=[w for _, w in GATEWAYS])[0]


def place_order(pool: list[str], gateway: str | None = None) -> dict:
    gateway = gateway or pick_gateway()
    email = f"{random.choice(FIRST)}.{random.choice(LAST)}{random.randint(1, 99)}@example.com"
    lines = [{"quantity": random.randint(1, 2), "variantId": v} for v in random.sample(pool, random.randint(1, 3))]
    c = data(
        gql(
            "mutation($c:String!,$e:String!,$l:[CheckoutLineInput!]!){checkoutCreate(input:{channel:$c,"
            "email:$e,lines:$l}){checkout{id isShippingRequired} errors{field code message}}}",
            {"c": CHANNEL, "e": email, "l": lines},
        ),
        "checkoutCreate",
    )["checkout"]
    cid = c["id"]
    time.sleep(random.uniform(0.3, 1.2))
    if c["isShippingRequired"]:
        a = gql(
            "mutation($id:ID!,$a:AddressInput!){checkoutShippingAddressUpdate(id:$id,shippingAddress:$a)"
            "{checkout{shippingMethods{id price{amount}}} errors{field code message}} "
            "checkoutBillingAddressUpdate(id:$id,billingAddress:$a){errors{field code message}}}",
            {"id": cid, "a": ADDR},
        )
        methods = data(a, "checkoutShippingAddressUpdate")["checkout"]["shippingMethods"]
        m = min(methods, key=lambda m: m["price"]["amount"])
        data(
            gql(
                "mutation($id:ID!,$m:ID!){checkoutDeliveryMethodUpdate(id:$id,deliveryMethodId:$m)"
                "{checkout{id} errors{field code message}}}",
                {"id": cid, "m": m["id"]},
            ),
            "checkoutDeliveryMethodUpdate",
        )
    else:
        data(
            gql(
                "mutation($id:ID!,$a:AddressInput!){checkoutBillingAddressUpdate(id:$id,billingAddress:$a)"
                "{errors{field code message}}}",
                {"id": cid, "a": ADDR},
            ),
            "checkoutBillingAddressUpdate",
        )
    time.sleep(random.uniform(0.3, 1.2))
    pay = data(
        gql(
            "mutation($id:ID!,$g:String!){transactionInitialize(id:$id,paymentGateway:{id:$g,data:{}}){"
            "transaction{id} transactionEvent{type message} errors{field code message}}}",
            {"id": cid, "g": gateway},
        ),
        "transactionInitialize",
    )
    if (pay.get("transactionEvent") or {}).get("type") != "CHARGE_SUCCESS":
        raise RuntimeError(f"payment not captured: {pay.get('transactionEvent')}")
    o = data(
        gql(
            "mutation($id:ID!){checkoutComplete(id:$id){order{number total{gross{amount currency}}} "
            "errors{field code message}}}",
            {"id": cid},
        ),
        "checkoutComplete",
    )["order"]
    o["gateway"] = gateway
    return o


def shop_once(pool: list[str]) -> None:
    try:
        o = place_order(pool)
        STATS["orders"] += 1
        log.info(
            "order #%s placed, %s %s paid %s",
            o["number"],
            o["total"]["gross"]["amount"],
            o["total"]["gross"]["currency"],
            LABELS.get(o["gateway"], "with " + o["gateway"]),
        )
    except Exception as exc:  # noqa: BLE001
        STATS["failures"] += 1
        log.warning("checkout failed: %s", str(exc)[:300])


def loop() -> None:
    pool: list[str] = []
    while not pool:
        try:
            pool = variants()
        except Exception as exc:  # noqa: BLE001
            log.warning("catalog not available: %s", exc)
            time.sleep(10)
    for _ in range(WARMUP_ORDERS):
        shop_once(pool)
    refreshed = time.time()
    while True:
        time.sleep(random.uniform(*EVERY))
        if time.time() - refreshed > 600:
            try:
                pool = variants() or pool
                refreshed = time.time()
            except Exception:  # noqa: BLE001
                pass
        shop_once(pool)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path == "/healthz":
            body, ctype = b'{"status":"ok"}', "application/json"
        elif self.path == "/metrics":
            body = (
                f"# TYPE storefront_orders_total counter\nstorefront_orders_total {STATS['orders']}\n"
                f"# TYPE storefront_checkout_failures_total counter\n"
                f"storefront_checkout_failures_total {STATS['failures']}\n"
            ).encode()
            ctype = "text/plain; version=0.0.4"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    threading.Thread(target=loop, daemon=True).start()
    log.info("storefront shoppers started")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
