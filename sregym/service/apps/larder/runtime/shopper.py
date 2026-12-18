import json
import os
import random
import time
import urllib.error
import urllib.request

STOREFRONT = os.environ.get("STOREFRONT_URL", "http://storefront:8080")
POSTCODES = ("N1 9GU", "E8 3PB", "SE15 4QN", "NW5 2HS", "W12 7SB", "SW9 8EJ")
SEARCHES = ("bread", "milk", "dairy", "apples", "coffee", "produce", "rice", "oat")


def log(level, message, **fields):
    extra = " ".join(f"{k}={v}" for k, v in fields.items())
    print(
        f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {level} shopper {message} {extra}".rstrip(), flush=True
    )


def request(method, path, body=None, timeout=8):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        STOREFRONT + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "User-Agent": "larder-web/5.2"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}
    except (urllib.error.URLError, OSError) as exc:
        return 0, {"error": str(getattr(exc, "reason", exc))}


def session(stats):
    code, found = request("GET", f"/api/products?q={random.choice(SEARCHES)}")
    if code != 200 or not found.get("items"):
        stats["browse_failed"] += 1
        return
    postcode = random.choice(POSTCODES)
    code, slots = request("GET", f"/api/slots?postcode={postcode.replace(' ', '+')}")
    if code != 200:
        stats["slots_failed"] += 1
        log("WARN", "delivery slots could not be loaded", status=code, error=json.dumps(slots.get("error", "")))
    code, _ = request("GET", f"/api/address?postcode={postcode.replace(' ', '+')}")
    if code != 200:
        stats["address_failed"] += 1
    basket = random.sample(found["items"], min(len(found["items"]), random.randint(1, 4)))
    amount = sum(item["price_cents"] for item in basket)
    code, order = request("POST", "/api/checkout", {"basket": [i["sku"] for i in basket], "amount_cents": amount})
    if code == 201:
        stats["orders"] += 1
    else:
        stats["checkout_failed"] += 1
        log("WARN", "checkout failed", status=code, error=json.dumps(order.get("error", "")))


def main():
    stats = dict.fromkeys(
        ("sessions", "orders", "checkout_failed", "slots_failed", "address_failed", "browse_failed"), 0
    )
    window = time.time()
    while True:
        stats["sessions"] += 1
        session(stats)
        time.sleep(random.uniform(1.0, 2.5))
        if time.time() - window >= 60:
            log("INFO", "last minute", **stats)
            stats = dict.fromkeys(stats, 0)
            window = time.time()


if __name__ == "__main__":
    main()
