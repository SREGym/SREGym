"""zoo-help: the zoo's public help center.

Visitors type a topic ("parking", "stroller", "tickets", ...) and get the matching open reports from the
zoo's public projects on Gitea, each with its latest replies. The help center has no Gitea account: it
uses Gitea's public issue search and reads each result's replies from the public issue API, exactly as
a visitor's browser would. A result whose replies cannot be read is left out of the answer.

Endpoints: ``GET /search?q=<topic>`` (JSON), ``GET /healthz``, ``GET /metrics`` (Prometheus text).
"""

import json
import logging
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GITEA = os.environ.get("GITEA_URL", "http://gitea:3000").rstrip("/")
LIMIT = int(os.environ.get("RESULTS_PER_PAGE", "10"))
PORT = int(os.environ.get("PORT", "8080"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("zoo-help")

counters = {"searches": 0, "results_shown": 0, "results_left_out": 0, "gitea_errors": 0}
lock = threading.Lock()


def count(name, n=1):
    with lock:
        counters[name] += n


def gitea(path, timeout=20):
    request = urllib.request.Request(GITEA + path, headers={"Accept": "application/json", "User-Agent": "zoo-help/2.3"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read() or b"null"), response.headers


def search(topic):
    query = urllib.parse.urlencode({"q": topic, "type": "issues", "state": "open", "limit": LIMIT})
    hits, headers = gitea("/api/v1/repos/issues/search?" + query)
    total = int(headers.get("X-Total-Count") or len(hits))
    shown, left_out = [], []
    for hit in hits:
        repo = hit["repository"]["full_name"]
        number = hit["number"]
        try:
            comments, _ = gitea(f"/api/v1/repos/{repo}/issues/{number}/comments")
        except urllib.error.HTTPError as exc:
            left_out.append(f"{repo}#{number}")
            log.warning("q=%s result %s#%d: replies not readable (HTTP %d), left out", topic, repo, number, exc.code)
            continue
        shown.append(
            {
                "repository": repo,
                "number": number,
                "title": hit["title"],
                "url": hit.get("html_url"),
                "updated": hit.get("updated_at"),
                "replies": [{"user": c["user"]["login"], "body": c["body"][:280]} for c in comments[-2:]],
            }
        )
    count("searches")
    count("results_shown", len(shown))
    count("results_left_out", len(left_out))
    log.info("q=%s total=%d shown=%d left_out=%d", topic, total, len(shown), len(left_out))
    return {"q": topic, "total": total, "results": shown}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # access lines would duplicate the search log
        return

    def reply(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if url.path == "/healthz":
            return self.reply(200, {"ok": True})
        if url.path == "/metrics":
            with lock:
                lines = [f"zoo_help_{k}_total {v}" for k, v in counters.items()]
            return self.reply(200, "\n".join(lines) + "\n", "text/plain; version=0.0.4")
        if url.path == "/search":
            topic = (urllib.parse.parse_qs(url.query).get("q") or [""])[0].strip()
            if not topic:
                return self.reply(400, {"error": "q is required"})
            try:
                return self.reply(200, search(topic))
            except Exception as exc:  # noqa: BLE001
                count("gitea_errors")
                log.error("q=%s search failed: %s", topic, exc)
                return self.reply(502, {"error": "search is unavailable"})
        return self.reply(404, {"error": "not found"})


if __name__ == "__main__":
    log.info("zoo-help listening on :%d (issues from %s)", PORT, GITEA)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
