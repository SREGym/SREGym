"""triage-bot: suggests possibly related issues on new issues."""

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

GITEA = os.environ.get("GITEA_URL", "http://gitea:3000").rstrip("/")
BOT = os.environ.get("BOT_USER", "triage-bot")
OWNERS = [o for o in os.environ.get("WATCH_OWNERS", "zoo-labs,community").split(",") if o]
POLL_S = float(os.environ.get("POLL_SECONDS", "30"))
LOOKBACK_S = float(os.environ.get("LOOKBACK_SECONDS", "900"))
MAX_SUGGESTIONS = int(os.environ.get("MAX_SUGGESTIONS", "4"))
TOKEN = Path(os.environ.get("TOKEN_FILE", "/credentials/token")).read_text().strip()
STOP = {
    "about",
    "above",
    "after",
    "again",
    "against",
    "before",
    "being",
    "below",
    "between",
    "cannot",
    "could",
    "doesn",
    "during",
    "every",
    "first",
    "from",
    "have",
    "having",
    "into",
    "issue",
    "issues",
    "itself",
    "just",
    "more",
    "most",
    "other",
    "ought",
    "please",
    "same",
    "should",
    "since",
    "some",
    "still",
    "such",
    "than",
    "that",
    "their",
    "them",
    "then",
    "there",
    "these",
    "they",
    "this",
    "those",
    "through",
    "under",
    "until",
    "very",
    "were",
    "what",
    "when",
    "where",
    "which",
    "while",
    "with",
    "would",
    "your",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("triage-bot")

STATUS = {"started": time.time(), "polls": 0, "last_poll": None, "suggested": 0, "handled": 0, "errors": 0}
HANDLED = set()


class HTTPError(Exception):
    def __init__(self, code, reason):
        super().__init__(f"HTTP {code} {reason}")
        self.code = code


def api(path, method="GET", data=None, params=None):
    url = GITEA + "/api/v1" + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(
        url,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Authorization": "token " + TOKEN, "Content-Type": "application/json", "User-Agent": "triage-bot/1.4"},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        exc.read()
        raise HTTPError(exc.code, exc.reason) from None
    return json.loads(body) if body else None


def parse_time(value):
    return time.mktime(time.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def keywords(title):
    words = []
    for word in re.findall(r"[A-Za-z]+", title.lower()):
        if len(word) >= 5 and word not in STOP and word not in words:
            words.append(word)
    return words[:4]


def related(issue):
    scores, found = {}, {}
    for word in keywords(issue["title"]):
        hits = api("/repos/issues/search", params={"q": word, "type": "issues", "state": "all", "limit": 10})
        for hit in hits or []:
            if hit["id"] == issue["id"]:
                continue
            weight = 2 if word in hit["title"].lower() else 1
            scores[hit["id"]] = scores.get(hit["id"], 0) + weight
            found[hit["id"]] = hit
    ranked = sorted(found.values(), key=lambda h: (-scores[h["id"]], -parse_time(h["updated_at"])))
    return ranked[:MAX_SUGGESTIONS]


def already_commented(full_name, number):
    comments = api(f"/repos/{full_name}/issues/{number}/comments") or []
    return any((c.get("user") or {}).get("login") == BOT for c in comments)


def suggest(issue):
    full_name = issue["repository"]["full_name"]
    number = issue["number"]
    if already_commented(full_name, number):
        return False
    hits = related(issue)
    if not hits:
        log.info("%s#%d: no related issues", full_name, number)
        return True
    lines = ["Possibly related issues:", ""]
    for hit in hits:
        state = "" if hit["state"] == "open" else " (closed)"
        lines.append(f"- {hit['repository']['full_name']}#{hit['number']} — {hit['title']}{state}")
    lines += ["", "<sub>triage-bot: issues with similar words, from all projects on this server.</sub>"]
    api(f"/repos/{full_name}/issues/{number}/comments", "POST", {"body": "\n".join(lines)})
    STATUS["suggested"] += 1
    log.info(
        "%s#%d: suggested %s",
        full_name,
        number,
        ", ".join(f"{h['repository']['full_name']}#{h['number']}" for h in hits),
    )
    return True


def poll(since):
    for owner in OWNERS:
        issues = (
            api(
                "/repos/issues/search",
                params={"owner": owner, "type": "issues", "state": "all", "since": iso(since), "limit": 50},
            )
            or []
        )
        for issue in sorted(issues, key=lambda i: i["id"]):
            if issue["id"] in HANDLED or parse_time(issue["created_at"]) < since:
                continue
            if (issue.get("user") or {}).get("login") == BOT:
                HANDLED.add(issue["id"])
                continue
            try:
                if suggest(issue):
                    HANDLED.add(issue["id"])
                    STATUS["handled"] += 1
            except (HTTPError, urllib.error.URLError, OSError) as exc:
                STATUS["errors"] += 1
                log.warning("%s#%d: %s", issue["repository"]["full_name"], issue["number"], exc)


def loop():
    since = time.time() - LOOKBACK_S
    while True:
        try:
            poll(since)
        except (HTTPError, urllib.error.URLError, OSError) as exc:
            STATUS["errors"] += 1
            log.warning("poll failed: %s", exc)
        STATUS["polls"] += 1
        STATUS["last_poll"] = time.time()
        time.sleep(POLL_S)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            body = b"ok"
        elif self.path == "/status":
            body = json.dumps(STATUS).encode()
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    log.info("watching %s every %ds", ", ".join(OWNERS), POLL_S)
    threading.Thread(target=loop, daemon=True).start()
    ThreadingHTTPServer(("", 8080), Handler).serve_forever()
