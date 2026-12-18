"""Incident bot for Mattermost.

Receives Alertmanager webhook notifications, posts them to the incident channel and
keeps the channel header showing what is firing right now.
"""

import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MATTERMOST_URL = os.environ.get("MATTERMOST_URL", "http://mattermost:8065").rstrip("/")
TEAM = os.environ.get("TEAM", "operations")
CHANNEL = os.environ.get("CHANNEL", "incidents")
TOKEN_FILE = os.environ.get("TOKEN_FILE", "/var/run/secrets/incident-bot/token")
STATUS_HEADER = os.environ.get("STATUS_HEADER", "true").lower() == "true"
HEADER_REFRESH_SECONDS = int(os.environ.get("HEADER_REFRESH_SECONDS", "300"))
POST_RESOLVED = os.environ.get("POST_RESOLVED", "true").lower() == "true"
MENTION_ON_CRITICAL = os.environ.get("MENTION_ON_CRITICAL", "")
ALERTMANAGER_URL = os.environ.get("ALERTMANAGER_URL", "")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("incident-bot")

firing = {}
state_lock = threading.Lock()
workers = ThreadPoolExecutor(max_workers=8)
channel_ids = {}


def api(method, path, body=None, timeout=30):
    with open(TOKEN_FILE) as handle:
        token = handle.read().strip()
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        MATTERMOST_URL + "/api/v4" + path,
        data=data,
        method=method,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
        return json.loads(raw) if raw else None


def channel_id():
    if CHANNEL not in channel_ids:
        channel_ids[CHANNEL] = api("GET", f"/teams/name/{TEAM}/channels/name/{CHANNEL}")["id"]
    return channel_ids[CHANNEL]


def summary():
    with state_lock:
        alerts = sorted(firing.values(), key=lambda a: a.get("startsAt", ""))
    now = time.strftime("%H:%M UTC", time.gmtime())
    if not alerts:
        return f":large_green_circle: No alerts firing · updated {now}"
    groups = {}
    for alert in alerts:
        key = (alert["labels"].get("alertname"), alert["labels"].get("service", "n/a"))
        groups[key] = groups.get(key, 0) + 1
    names = ", ".join(f"{name} ({service})" for name, service in list(groups)[:4])
    more = f" and {len(groups) - 4} more" if len(groups) > 4 else ""
    return f":red_circle: {len(alerts)} alerts firing: {names}{more} · updated {now}"


def update_header():
    channel = api("GET", f"/channels/{channel_id()}")
    header = summary()
    if channel.get("header") == header:
        return
    channel["header"] = header
    api("PUT", f"/channels/{channel_id()}", channel)
    log.info("header: %s", header)


def render(notification):
    status = notification.get("status", "firing")
    labels = notification.get("commonLabels") or {}
    name = (notification.get("groupLabels") or {}).get("alertname") or labels.get("alertname", "alert")
    alerts = notification.get("alerts") or []
    icon = ":rotating_light:" if status == "firing" else ":white_check_mark:"
    count = sum(1 for a in alerts if a.get("status") == status)
    lines = [f"{icon} **[{status.upper()}:{count}] {name}**"]
    for alert in alerts:
        if alert.get("status") != status:
            continue
        annotations = alert.get("annotations") or {}
        where = ", ".join(f"{k}={v}" for k, v in sorted((alert.get("labels") or {}).items()) if k != "alertname")
        lines.append(f"- {annotations.get('summary', name)} ({where})")
    if status == "firing" and labels.get("severity") == "critical" and MENTION_ON_CRITICAL:
        lines.append(MENTION_ON_CRITICAL)
    if ALERTMANAGER_URL:
        lines.append(f"[Alertmanager]({ALERTMANAGER_URL}/#/alerts?receiver={notification.get('receiver', '')})")
    return "\n".join(lines)


def post_notification(notification):
    message = render(notification)
    api("POST", "/posts", {"channel_id": channel_id(), "message": message})
    log.info(
        "posted %s %s (%d alerts)",
        notification.get("status"),
        (notification.get("groupLabels") or {}).get("alertname"),
        len(notification.get("alerts") or []),
    )


def handle(notification):
    with state_lock:
        for alert in notification.get("alerts") or []:
            key = alert.get("fingerprint") or json.dumps(alert.get("labels"), sort_keys=True)
            if alert.get("status") == "firing":
                firing[key] = alert
            else:
                firing.pop(key, None)
    header = workers.submit(update_header) if STATUS_HEADER else None
    posting = None
    if notification.get("status") == "firing" or POST_RESOLVED:
        posting = workers.submit(post_notification, notification)
    if header is not None:
        try:
            header.result()
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("header update failed: %s", exc)
    if posting is not None:
        posting.result()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path.rstrip("/") != "/alertmanager":
            self.send_error(404)
            return
        body = {}
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            handle(body)
        except Exception as exc:
            log.warning("notification %s failed: %s", body.get("groupKey"), exc)
            self.send_error(502)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok\n")

    def do_GET(self):
        if self.path == "/healthz":
            payload = {"status": "ok"}
        elif self.path == "/status":
            with state_lock:
                payload = {"firing": sorted(firing.values(), key=lambda a: a.get("startsAt", ""))}
        else:
            self.send_error(404)
            return
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def refresh_loop():
    """Refresh the header's "updated" time at the top of every interval (every minute by default)."""
    while True:
        time.sleep(HEADER_REFRESH_SECONDS - time.time() % HEADER_REFRESH_SECONDS)
        if not STATUS_HEADER:
            continue
        try:
            update_header()
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("header refresh failed: %s", exc)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    log.info("incident bot for ~%s (team %s), status header %s", CHANNEL, TEAM, "on" if STATUS_HEADER else "off")
    threading.Thread(target=refresh_loop, daemon=True).start()
    ThreadingHTTPServer(("", 8080), Handler).serve_forever()
