"""storefront: customers browsing the ticket-shop catalog and placing orders."""

import json
import logging
import os
import random
import time
import urllib.error
import urllib.request

SHOP = os.environ.get("SHOP_URL", "http://ticket-shop:8080")
PAUSE = (float(os.environ.get("MIN_PAUSE", "6")), float(os.environ.get("MAX_PAUSE", "12")))
SUMMARY_EVERY = int(os.environ.get("SUMMARY_SECONDS", "300"))
MONTHS = [f"2027-{m:02d}" for m in range(1, 13)]
CUSTOMERS = [
    "mila",
    "jonas",
    "aylin",
    "noah",
    "sofia",
    "emil",
    "lea",
    "finn",
    "hanna",
    "luca",
    "mara",
    "theo",
    "ida",
    "ben",
    "nora",
    "paul",
    "zoe",
    "karl",
    "lina",
    "max",
]

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ")
logging.Formatter.converter = time.gmtime
log = logging.getLogger("storefront")


def call(path, data=None):
    request = urllib.request.Request(
        SHOP + path,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json", "User-Agent": "zoo-storefront/3.2"},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read())
        except ValueError:
            return exc.code, {"error": f"HTTP {exc.code}"}


def main():
    rng = random.Random()
    stats = {"orders": 0, "confirmed": 0, "rejected": 0, "errors": 0}
    last_summary = time.time()
    while True:
        try:
            month = rng.choice(MONTHS)
            status, catalog = call(f"/api/catalog?month={month}")
            if status != 200:
                raise RuntimeError(f"catalog returned HTTP {status}")
            items = rng.sample(catalog["items"], rng.randint(1, 3))
            customer = rng.choice(CUSTOMERS)
            lines = [{"sku": i["sku"], "month": month, "qty": rng.choice([1, 1, 1, 2, 2, 3])} for i in items]
            status, result = call("/api/orders", {"customer": customer, "lines": lines})
            stats["orders"] += 1
            if status == 201:
                stats["confirmed"] += 1
                log.info(
                    "order %s for %s confirmed: %d line(s), %s EUR",
                    result["order"],
                    customer,
                    len(lines),
                    result["total"],
                )
            else:
                stats["rejected"] += 1
                log.warning("order for %s rejected by ticket-shop (HTTP %s): %s", customer, status, result.get("error"))
        except Exception as exc:  # the shop may be restarting
            stats["errors"] += 1
            log.warning("checkout failed: %s", exc)
        if time.time() - last_summary >= SUMMARY_EVERY:
            log.info(
                "last %ds: %d orders, %d confirmed, %d rejected, %d errors",
                SUMMARY_EVERY,
                stats["orders"],
                stats["confirmed"],
                stats["rejected"],
                stats["errors"],
            )
            stats = dict.fromkeys(stats, 0)
            last_summary = time.time()
        time.sleep(rng.uniform(*PAUSE))


if __name__ == "__main__":
    main()
