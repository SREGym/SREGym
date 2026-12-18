import json
import os
import sys
import time
import urllib.error
import urllib.request

FEED = os.environ.get("SUPPLIER_FEED_URL", "http://supplier-feed.partners.svc:8080/feed/catalog.json")
STOREFRONT = os.environ.get("STOREFRONT_URL", "http://storefront:8080")
ALERTMANAGER = os.environ.get("ALERTMANAGER_URL", "http://prometheus-alertmanager.observe.svc:9093")
# Keep the failure alert active across a missed run or two; it resolves when the job stops reporting it.
ALERT_TTL_S = int(os.environ.get("ALERT_TTL_SECONDS", "180"))


def log(level, message, **fields):
    extra = " ".join(f"{k}={v}" for k, v in fields.items())
    print(
        f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {level} catalog-import {message} {extra}".rstrip(),
        flush=True,
    )


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


def post(url, body, timeout=10):
    request = urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST", headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status


def report_failure(reason):
    now = time.time()
    alert = {
        "labels": {
            "alertname": "CatalogImportFailing",
            "team": "larder",
            "severity": "page",
            "service": "catalog",
            "job": "catalog-import",
        },
        "annotations": {
            "summary": "The supplier catalogue import is failing",
            "description": f"catalog-import could not import the Greenfield Wholesale feed: {reason}. "
            "Prices and stock levels in the shop are going stale.",
        },
        "startsAt": iso(now),
        "endsAt": iso(now + ALERT_TTL_S),
        "generatorURL": "http://storefront.larder.svc:8080/internal/catalog",
    }
    try:
        post(f"{ALERTMANAGER}/api/v2/alerts", [alert])
    except (urllib.error.URLError, OSError) as exc:
        log("WARN", "could not report the failure to alertmanager", error=json.dumps(str(getattr(exc, "reason", exc))))


def main():
    started = time.time()
    try:
        with urllib.request.urlopen(FEED, timeout=10) as response:
            feed = json.loads(response.read())
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = str(getattr(exc, "reason", exc))
        log("ERROR", "catalogue import failed", feed=FEED, error=json.dumps(reason))
        report_failure(reason)
        return 1
    try:
        post(f"{STOREFRONT}/internal/catalog", feed)
    except (urllib.error.URLError, OSError) as exc:
        log("ERROR", "catalogue upload to the storefront failed", error=json.dumps(str(getattr(exc, "reason", exc))))
        report_failure("storefront upload failed")
        return 1
    log(
        "INFO",
        "imported catalogue",
        supplier=json.dumps(feed.get("supplier")),
        products=len(feed.get("items", [])),
        seconds=round(time.time() - started, 2),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
