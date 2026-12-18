import json
import os
import random
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8080"))
PARTNERS = {
    "card-gateway": os.environ.get("CARD_GATEWAY_URL", "http://card-gateway.partners.svc:8080"),
    "delivery-slots": os.environ.get("DELIVERY_SLOTS_URL", "http://delivery-slots.partners.svc:8080"),
    "address-lookup": os.environ.get("ADDRESS_LOOKUP_URL", "http://address-lookup.partners.svc:8080"),
}

lock = threading.Lock()
requests_total = {}
partner_requests = {}
partner_up = {name: 0 for name in PARTNERS}
latency_buckets = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)
latency = {}
catalog = {"items": [], "imported_at": 0.0, "supplier": None}
orders = []
last_warning = {}


def log(level, message, **fields):
    extra = " ".join(f"{k}={json.dumps(v) if isinstance(v, str) and ' ' in v else v}" for k, v in fields.items())
    print(
        f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {level} storefront {message} {extra}".rstrip(),
        flush=True,
    )


def count(table, key, amount=1):
    with lock:
        table[key] = table.get(key, 0) + amount


def observe(route, seconds):
    with lock:
        buckets = latency.setdefault(route, [0] * len(latency_buckets) + [0, 0.0])
        for i, bound in enumerate(latency_buckets):
            if seconds <= bound:
                buckets[i] += 1
        buckets[-2] += 1
        buckets[-1] += seconds


def call_partner(name, method, path, body=None, timeout=3.0):
    url = PARTNERS[name] + path
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read() or b"{}")
        count(partner_requests, (name, "ok"))
        return payload
    except (urllib.error.URLError, OSError, ValueError) as exc:
        count(partner_requests, (name, "error"))
        now = time.time()
        if now - last_warning.get(name, 0) > 30:
            last_warning[name] = now
            log("WARN", f"{name} request failed", method=method, path=path, error=str(getattr(exc, "reason", exc)))
        raise


def health_loop():
    while True:
        for name, base in PARTNERS.items():
            try:
                with urllib.request.urlopen(base + "/healthz", timeout=2) as response:
                    ok = response.status == 200
            except (urllib.error.URLError, OSError):
                ok = False
            with lock:
                partner_up[name] = 1 if ok else 0
        time.sleep(5)


def summary_loop():
    previous = {}
    while True:
        time.sleep(60)
        with lock:
            snapshot = dict(partner_requests)
        delta = {k: v - previous.get(k, 0) for k, v in snapshot.items()}
        previous = snapshot
        fields = {f"{name}_{outcome}": n for (name, outcome), n in sorted(delta.items()) if n}
        log("INFO", "partner calls in the last minute", **fields)


def metrics():
    lines = []
    with lock:
        lines.append("# HELP larder_http_requests_total Storefront HTTP requests.")
        lines.append("# TYPE larder_http_requests_total counter")
        for (route, code), n in sorted(requests_total.items()):
            lines.append(f'larder_http_requests_total{{route="{route}",code="{code}"}} {n}')
        lines.append("# HELP larder_http_request_duration_seconds Storefront request latency.")
        lines.append("# TYPE larder_http_request_duration_seconds histogram")
        for route, b in sorted(latency.items()):
            for bound, n in zip(latency_buckets, b, strict=False):
                lines.append(f'larder_http_request_duration_seconds_bucket{{route="{route}",le="{bound}"}} {n}')
            lines.append(f'larder_http_request_duration_seconds_bucket{{route="{route}",le="+Inf"}} {b[-2]}')
            lines.append(f'larder_http_request_duration_seconds_count{{route="{route}"}} {b[-2]}')
            lines.append(f'larder_http_request_duration_seconds_sum{{route="{route}"}} {b[-1]:.4f}')
        lines.append("# HELP larder_partner_requests_total Calls to partner APIs by outcome.")
        lines.append("# TYPE larder_partner_requests_total counter")
        for name in PARTNERS:
            for outcome in ("ok", "error"):
                n = partner_requests.get((name, outcome), 0)
                lines.append(f'larder_partner_requests_total{{partner="{name}",outcome="{outcome}"}} {n}')
        lines.append("# HELP larder_partner_up Whether the partner API answered its last health check.")
        lines.append("# TYPE larder_partner_up gauge")
        for name, up in sorted(partner_up.items()):
            lines.append(f'larder_partner_up{{partner="{name}"}} {up}')
        lines.append("# HELP larder_catalog_products Products in the catalogue.")
        lines.append("# TYPE larder_catalog_products gauge")
        lines.append(f"larder_catalog_products {len(catalog['items'])}")
        lines.append("# HELP larder_catalog_last_import_timestamp_seconds Time of the last catalogue import.")
        lines.append("# TYPE larder_catalog_last_import_timestamp_seconds gauge")
        lines.append(f"larder_catalog_last_import_timestamp_seconds {catalog['imported_at']:.0f}")
        lines.append("# HELP larder_orders_total Orders placed.")
        lines.append("# TYPE larder_orders_total counter")
        lines.append(f"larder_orders_total {len(orders)}")
    return "\n".join(lines) + "\n"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "larder-storefront/3.8"

    def log_message(self, fmt, *args):
        pass

    def reply(self, code, body, route, started, content_type="application/json"):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        if route != "/metrics":
            count(requests_total, (route, code))
            observe(route, time.time() - started)

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}") if length else {}

    def do_GET(self):
        started = time.time()
        path, _, query = self.path.partition("?")
        params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        if path == "/metrics":
            return self.reply(200, metrics(), path, started, "text/plain; version=0.0.4")
        if path == "/healthz":
            return self.reply(200, {"status": "ok"}, path, started)
        if path == "/api/products":
            q = params.get("q", "").lower()
            with lock:
                items = [i for i in catalog["items"] if q in i["name"].lower() or q == i["aisle"]]
            return self.reply(200, {"items": items[:50], "total": len(items)}, path, started)
        if path == "/api/slots":
            try:
                return self.reply(
                    200,
                    call_partner(
                        "delivery-slots", "GET", f"/v1/slots?postcode={params.get('postcode', 'N1')}", timeout=2.0
                    ),
                    path,
                    started,
                )
            except Exception:
                return self.reply(503, {"error": "delivery slots are temporarily unavailable"}, path, started)
        if path == "/api/address":
            try:
                return self.reply(
                    200,
                    call_partner(
                        "address-lookup", "GET", f"/v1/addresses?postcode={params.get('postcode', 'N1')}", timeout=2.0
                    ),
                    path,
                    started,
                )
            except Exception:
                return self.reply(503, {"error": "address lookup is temporarily unavailable"}, path, started)
        return self.reply(404, {"error": "not found"}, "other", started)

    def do_POST(self):
        started = time.time()
        path = self.path.split("?")[0]
        if path == "/internal/catalog":
            feed = self.body()
            with lock:
                catalog.update(items=feed.get("items", []), imported_at=time.time(), supplier=feed.get("supplier"))
            return self.reply(200, {"products": len(feed.get("items", []))}, path, started)
        if path == "/api/checkout":
            order = self.body()
            amount = int(order.get("amount_cents") or 0)
            try:
                charge = call_partner(
                    "card-gateway",
                    "POST",
                    "/v1/charges",
                    {"amount": amount, "currency": "gbp", "reference": order.get("basket")},
                )
            except Exception:
                return self.reply(502, {"error": "payment could not be taken, please try again"}, path, started)
            order_id = "LD" + uuid.uuid4().hex[:8].upper()
            with lock:
                orders.append({"id": order_id, "amount": amount, "charge": charge.get("id"), "t": time.time()})
                del orders[:-500]
            return self.reply(201, {"order": order_id, "status": "confirmed"}, path, started)
        return self.reply(404, {"error": "not found"}, "other", started)


if __name__ == "__main__":
    random.seed()
    threading.Thread(target=health_loop, daemon=True).start()
    threading.Thread(target=summary_loop, daemon=True).start()
    log("INFO", "listening", port=PORT)
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()
