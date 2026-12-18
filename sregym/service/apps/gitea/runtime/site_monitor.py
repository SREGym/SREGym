"""site-monitor: visitor journeys against the public site, once a minute."""

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GITEA = os.environ.get("GITEA_URL", "http://gitea:3000").rstrip("/")
INTERVAL_S = float(os.environ.get("INTERVAL_SECONDS", "60"))
TERMS = [t for t in os.environ.get("SEARCH_TERMS", "tickets,panda,season,tiger,backup,giraffe").split(",") if t]
PAGES = [p for p in os.environ.get("PAGES", "/,/explore/repos").split(",") if p]
ISSUE_PAGE = os.environ.get("ISSUE_PAGE", "/zoo-labs/zoo-tickets/issues/1")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("site-monitor")

STATUS = {"started": time.time(), "cycles": 0, "failed_cycles": 0, "last_cycle": None, "last_failures": []}


def fetch(url, timeout=20):
    request = urllib.request.Request(url, headers={"User-Agent": "site-monitor/2.1", "Accept": "text/html,*/*"})
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            return response.status, body, round((time.monotonic() - started) * 1000)
    except urllib.error.HTTPError as exc:
        exc.read()
        return exc.code, b"", round((time.monotonic() - started) * 1000)
    except (urllib.error.URLError, OSError) as exc:
        return None, str(getattr(exc, "reason", exc)).encode(), round((time.monotonic() - started) * 1000)


def journey_pages(failures):
    out = []
    for page in PAGES + [ISSUE_PAGE]:
        status, _, ms = fetch(GITEA + page)
        out.append(f"{page} {status}")
        if status != 200:
            failures.append(f"journey=page path={page} status={status} ms={ms}")
    return out


def journey_search(term, failures):
    query = urllib.parse.urlencode({"q": term, "type": "issues", "state": "all", "limit": 10})
    status, body, ms = fetch(f"{GITEA}/api/v1/repos/issues/search?{query}")
    if status != 200:
        failures.append(f"journey=search term={term} step=search status={status} ms={ms}")
        return f"search '{term}' failed"
    results = json.loads(body or b"[]")
    opened = 0
    for hit in results:
        path = urllib.parse.urlparse(hit.get("html_url") or "").path
        page_status, _, page_ms = fetch(GITEA + path)
        if page_status == 200:
            opened += 1
        else:
            failures.append(
                f"journey=search term={term} result={hit['repository']['full_name']}#{hit['number']} "
                f"status={page_status} ms={page_ms}"
            )
    return f"search '{term}' {opened}/{len(results)} opened"


def cycle(index):
    failures = []
    parts = journey_pages(failures)
    parts.append(journey_search(TERMS[index % len(TERMS)], failures))
    STATUS["cycles"] += 1
    STATUS["last_cycle"] = time.time()
    STATUS["last_failures"] = failures
    for failure in failures:
        log.warning(failure)
    if failures:
        STATUS["failed_cycles"] += 1
        log.warning("cycle %d: %d failed step(s): %s", index, len(failures), "; ".join(parts))
    else:
        log.info("cycle %d ok: %s", index, "; ".join(parts))


def loop():
    index = 0
    while True:
        try:
            cycle(index)
        except Exception as exc:
            log.warning("cycle %d: %s", index, exc)
        index += 1
        time.sleep(INTERVAL_S)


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
    log.info("journeys against %s every %ds", GITEA, INTERVAL_S)
    threading.Thread(target=loop, daemon=True).start()
    ThreadingHTTPServer(("", 8080), Handler).serve_forever()
