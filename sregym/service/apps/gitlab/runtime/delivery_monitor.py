"""Checks that every developer and maintainer of the platform group is notified about new issues.

Every minute: new issues of the last day in the group's projects are matched against the mail
provider's delivery audit. A member (other than the author) without a "new issue" message some
minutes after the issue was opened is reported, and so is a member who got the same message twice.
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta

GITLAB = os.environ.get("GITLAB_URL", "http://gitlab-ce")
AUDIT = os.environ.get("AUDIT_URL", "http://notification-mailbox:8080")
GROUP = os.environ.get("GROUP", "platform")
WITHIN = timedelta(minutes=int(os.environ.get("NOTIFY_WITHIN_MINUTES", "5")))
WINDOW = timedelta(hours=24)
INTERVAL = 60
REPEAT = timedelta(minutes=10)


def log(level, message):
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{stamp} {level} {message}", flush=True)


def get(base, path, token=None):
    request = urllib.request.Request(base + path, headers={"PRIVATE-TOKEN": token} if token else {})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response), response.headers


def gitlab_pages(path, token):
    page, out = 1, []
    while True:
        sep = "&" if "?" in path else "?"
        items, headers = get(GITLAB, f"{path}{sep}per_page=100&page={page}", token)
        out.extend(items)
        if not headers.get("X-Next-Page"):
            return out
        page = int(headers["X-Next-Page"])


def audit():
    path, rows = "/messages", []
    while path:
        page, _ = get(AUDIT, path)
        rows.extend(page["items"])
        path = page["next"]
    return rows


def parse(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def check(token, emails, reported):
    now = datetime.now(UTC)
    members = [
        m
        for m in gitlab_pages(f"/api/v4/groups/{GROUP}/members/all", token)
        if m.get("state") == "active" and m.get("access_level") in (30, 40)
    ]
    for member in members:
        if member["id"] not in emails:
            emails[member["id"]] = get(GITLAB, f"/api/v4/users/{member['id']}", token)[0].get("email", "").lower()
    since = urllib.parse.quote((now - WINDOW).isoformat())
    issues = gitlab_pages(f"/api/v4/groups/{GROUP}/issues?scope=all&state=all&created_after={since}", token)
    delivered = {}
    for message in audit():
        thread = message["headers"].get("message-id", "")
        for recipient in message["recipients"]:
            delivered.setdefault((thread, recipient), []).append(message["id"])
    checked = missing_total = duplicate_total = 0
    for issue in sorted(issues, key=lambda i: i["created_at"]):
        opened = parse(issue["created_at"])
        if now - opened < WITHIN:
            continue
        checked += 1
        thread = f"<issue_{issue['id']}@{urllib.parse.urlsplit(GITLAB).hostname}>"
        expected = sorted(emails[m["id"]] for m in members if m["id"] != issue["author"]["id"] and emails.get(m["id"]))
        missing = [e for e in expected if not delivered.get((thread, e))]
        twice = [e for e in expected if len(delivered.get((thread, e), [])) > 1]
        missing_total += len(missing)
        duplicate_total += len(twice)
        key = issue["web_url"]
        if (missing or twice) and now - reported.get(key, datetime.min.replace(tzinfo=UTC)) >= REPEAT:
            reported[key] = now
            ref = issue["references"]["full"]
            if missing:
                log(
                    "WARN",
                    f'{ref} "{issue["title"]}" opened {issue["created_at"]} by {issue["author"]["username"]}:'
                    f" no new-issue notification for {', '.join(missing)}",
                )
            if twice:
                log(
                    "WARN",
                    f'{ref} "{issue["title"]}": new-issue notification delivered more than once to {", ".join(twice)}',
                )
    log(
        "INFO",
        f"checked {checked} issues opened in the last 24 h: {missing_total} notifications missing,"
        f" {duplicate_total} duplicated",
    )


def main():
    with open("/credentials/token") as handle:
        token = handle.read().strip()
    emails, reported = {}, {}
    log("INFO", f"delivery monitor for group {GROUP} started")
    while True:
        try:
            check(token, emails, reported)
        except Exception as exc:  # noqa: BLE001 - keep monitoring
            log("ERROR", f"check failed: {exc!r}"[:500])
        sys.stdout.flush()
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
