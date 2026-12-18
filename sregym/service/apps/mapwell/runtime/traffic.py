"""traffic: simulated Mapwell customer applications.

One client per open customer account calls the public API through the api-gateway Service with the
customer's own key, either at a steady rate or in periodic batches. A new customer signs up for a trial
every SIGNUP_INTERVAL seconds. Each client logs a one-line summary per minute, at WARNING when requests
failed.
"""

import http.client
import json
import logging
import os
import random
import sys
import threading
import time
import urllib.request

BILLING_URL = os.environ.get("BILLING_URL", "http://billing:8080")
GATEWAY_HOST = os.environ.get("GATEWAY_HOST", "api-gateway")
GATEWAY_PORT = int(os.environ.get("GATEWAY_PORT", "8080"))
SIGNUP_INTERVAL = float(os.environ.get("SIGNUP_INTERVAL", "480"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
log = logging.getLogger("traffic")

#: customer -> how its application calls the API
PROFILES = {
    "alder-logistics": {"rate": 15},
    "brightcart": {"rate": 6},
    "copperline": {"rate": 1.2},
    "dunmore-studio": {"rate": 0.3},
    "eastgate-freight": {"rate": 25},
    "ferrous-maps": {"batch": 400, "every": 300},
    "glasshouse-retail": {"rate": 40},
    "harborview": {"rate": 5},
    "ironbark-energy": {"rate": 1},
    "juniper-health": {"rate": 8},
    "kestrel-io": {"rate": 30},
    "larkspur-games": {"rate": 0.2},
    "meridian-bank": {"rate": 10},
    "orbitly": {"rate": 35},
    "pinecrest-apps": {"rate": 0.3},
    "quillfeather": {"rate": 0.25},
    "rivermint": {"rate": 0.2},
    "saltmarsh-ai": {"rate": 0.3},
    "tidewater-co": {"rate": 0.2},
    "umberleaf": {"rate": 0.25},
    "verdant-labs": {"rate": 0.3},
    "wrenfield": {"rate": 0.2},
    "yarrow-health": {"rate": 0.25},
    "zephyr-routes": {"rate": 0.2},
}
#: trial signups, in order
SIGNUPS = [
    "dunmore-studio",
    "orbitly",
    "pinecrest-apps",
    "quillfeather",
    "rivermint",
    "saltmarsh-ai",
    "tidewater-co",
    "umberleaf",
    "verdant-labs",
    "wrenfield",
    "yarrow-health",
    "zephyr-routes",
]
QUERIES = [
    "1600 Amphitheatre Pkwy",
    "10 Downing St",
    "Pier 39",
    "Gare du Nord",
    "Alexanderplatz 1",
    "Shibuya Crossing",
    "Harbour Bridge",
    "Plaza Mayor",
    "Union Station",
    "Dam Square",
    "Ferry Building",
    "Nyhavn 17",
]


def billing(path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"{BILLING_URL}{path}",
        data=data,
        method="POST" if body is not None else "GET",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.loads(response.read())


class Client(threading.Thread):
    def __init__(self, name, key, profile):
        super().__init__(daemon=True)
        self.name_, self.key, self.profile = name, key, profile
        self.stop = threading.Event()
        self.conn = None
        self.used = 0
        self.stats = {}
        self.last_error = {}

    def request(self):
        if self.conn is None or self.used >= 25:
            if self.conn is not None:
                self.conn.close()
            self.conn = http.client.HTTPConnection(GATEWAY_HOST, GATEWAY_PORT, timeout=10)
            self.used = 0
        self.used += 1
        path = "/v1/geocode?q=" + random.choice(QUERIES).replace(" ", "+")
        try:
            self.conn.request("GET", path, headers={"X-API-Key": self.key})
            response = self.conn.getresponse()
            body = response.read()
            status = response.status
            if status != 200:
                try:
                    self.last_error[status] = json.loads(body).get("error")
                except ValueError:
                    self.last_error[status] = body[:80].decode(errors="replace")
        except Exception as exc:  # noqa: BLE001
            status = "error"
            self.last_error["error"] = str(exc)[:80]
            self.conn = None
        self.stats[status] = self.stats.get(status, 0) + 1

    def run(self):
        batch = self.profile.get("batch")
        if batch:
            time.sleep(random.uniform(5, 30))
            while not self.stop.is_set():
                for _ in range(batch):
                    if self.stop.is_set():
                        return
                    self.request()
                    time.sleep(1 / 30)
                self.stop.wait(self.profile.get("every", 300))
            return
        rate = float(self.profile.get("rate", 0.3))
        interval = 1.0 / rate
        next_at = time.monotonic() + random.uniform(0, min(interval, 2))
        while not self.stop.is_set():
            now = time.monotonic()
            if now < next_at:
                self.stop.wait(min(next_at - now, 1))
                continue
            self.request()
            next_at += interval
            if time.monotonic() - next_at > 5:
                next_at = time.monotonic()

    def summary(self):
        stats, self.stats = self.stats, {}
        errors, self.last_error = self.last_error, {}
        total = sum(stats.values())
        if not total:
            return
        failed = total - stats.get(200, 0)
        if failed:
            detail = ", ".join(f"{k}: {errors.get(k, '')}" for k in sorted(errors, key=str))
            log.warning("%s: %d of %d requests failed in the last minute (%s)", self.name_, failed, total, detail)
        else:
            log.info("%s: %d requests ok in the last minute", self.name_, total)


def main():
    log.info("mapwell traffic starting; trial signup every %gs", SIGNUP_INTERVAL)
    clients = {}
    started = time.monotonic()
    next_signup = started + SIGNUP_INTERVAL
    next_summary = started + 60
    while True:
        try:
            customers = billing("/api/v1/customers?keys=1")["customers"]
            open_ = {c["name"]: c for c in customers if c["status"] != "closed"}
            for name, c in open_.items():
                if name not in clients:
                    clients[name] = Client(name, c["api_key"], PROFILES.get(name, {"rate": 0.3}))
                    clients[name].start()
            for name in list(clients):
                if name not in open_:
                    clients.pop(name).stop.set()
                    log.info("%s: account closed, client stopped", name)
            if time.monotonic() >= next_signup:
                next_signup += SIGNUP_INTERVAL
                existing = {c["name"] for c in customers}
                for name in SIGNUPS:
                    if name not in existing:
                        billing("/api/v1/signups", {"name": name, "plan": "trial", "contact": f"dev@{name}.example"})
                        log.info("new trial customer signed up: %s", name)
                        break
        except Exception as exc:  # noqa: BLE001
            log.warning("could not reach billing: %s", exc)
        if time.monotonic() >= next_summary:
            next_summary += 60
            for client in list(clients.values()):
                client.summary()
        time.sleep(5)


if __name__ == "__main__":
    main()
