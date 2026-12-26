"""The support team's SMTP mail provider: durable accepted mail and a read-only delivery log.

It stands in for a hosted mail provider. Accepted messages are stored durably before the 250
answer; every accepted SMTP transaction is kept, including repeats of the same message. A mailbox
that is over quota is deferred with 452 (the sender retries). Each message is scanned for a
moment before it is accepted. Only synthetic example.test recipients are accepted and nothing is
forwarded.

HTTP (port 8080): ``GET /messages?after=<id>&limit=<n>`` pages through the delivery log in
acceptance order; ``GET /health``.

Provider operations (``python support_mail_provider.py ctl ...`` inside the pod): read and change
the provider policy (mailbox quotas, scan time), list attempts, and release messages held in the
scanner.
"""

import email.policy
import json
import os
import random
import socketserver
import sqlite3
import sys
import threading
import time
import urllib.parse
from contextlib import closing, suppress
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DB = os.environ.get("PROVIDER_DB", "/data/provider.sqlite")
MAX_MESSAGE = 2 * 1024 * 1024
PAGE = 100
DEFAULT_POLICY = {
    "scan_min_s": 0.6,
    "scan_max_s": 1.6,
    # mailbox -> {"until": epoch, "max_attempt": n}: over quota (452) until then, for a message's first n attempts
    "over_quota": {},
    # scanner hold: messages accepted while count > 0 (and attempt >= min_attempt) wait for a release
    "hold": {"count": 0, "min_attempt": 1, "max_s": 15.0, "recipients": []},
    # one-off deferrals: the next ``count`` accepted messages (optionally only these mailboxes)
    "defer": {"count": 0, "recipients": [], "max_attempt": 1},
}
HEADER_KEYS = (
    "message-id",
    "in-reply-to",
    "references",
    "date",
    "x-gitlab-project",
    "x-gitlab-project-id",
    "x-gitlab-project-path",
    "x-gitlab-issue-id",
    "x-gitlab-issue-iid",
    "x-gitlab-notificationreason",
    "x-gitlab-discussion-id",
    "x-gitlab-group-path",
)


def connect():
    db = sqlite3.connect(DB, timeout=30, isolation_level=None)
    db.execute("PRAGMA journal_mode=WAL")
    return db


def init():
    with closing(connect()) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS deliveries (id INTEGER PRIMARY KEY, accepted_at REAL NOT NULL,"
            " data TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS attempts (id INTEGER PRIMARY KEY, at REAL NOT NULL, message_id TEXT,"
            " recipient TEXT, attempt INTEGER, outcome TEXT, held REAL, delivery INTEGER, subject TEXT)"
        )
        db.execute("CREATE TABLE IF NOT EXISTS policy (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS releases (id INTEGER PRIMARY KEY CHECK (id = 1), at REAL NOT NULL)")
        db.execute("INSERT OR IGNORE INTO policy VALUES (1, ?)", (json.dumps(DEFAULT_POLICY),))
        db.execute("INSERT OR IGNORE INTO releases VALUES (1, 0)")


def policy(db):
    data = json.loads(db.execute("SELECT data FROM policy WHERE id = 1").fetchone()[0])
    return {**DEFAULT_POLICY, **data}


LOCK = threading.Lock()


def quota_exceeded(rule, now, attempt):
    if not rule:
        return False
    if isinstance(rule, int | float):
        return rule > now
    return rule.get("until", 0) > now and attempt <= rule.get("max_attempt", 1_000_000)


def decide(sender, recipients, raw):
    """Scan, then accept (durably) or defer one SMTP transaction. Returns the SMTP answer."""
    message = BytesParser(policy=email.policy.default).parsebytes(raw)
    headers = {k.lower(): str(v) for k, v in message.items() if k.lower() in HEADER_KEYS}
    message_id = headers.get("message-id", "")
    subject = str(message.get("Subject", ""))
    recipient = recipients[0] if len(recipients) == 1 else ",".join(recipients)
    with LOCK, closing(connect()) as db:
        current = policy(db)
        now = time.time()
        attempt = (
            1
            + db.execute(
                "SELECT count(*) FROM attempts WHERE message_id = ? AND recipient = ?", (message_id, recipient)
            ).fetchone()[0]
        )
        over = [r for r in recipients if quota_exceeded(current["over_quota"].get(r), now, attempt)]
        defer = current["defer"]
        forced = (
            defer.get("count", 0) > 0
            and attempt <= defer.get("max_attempt", 1)
            and (not defer.get("recipients") or recipient in defer["recipients"])
        )
        if over or forced:
            if forced:
                current["defer"] = {**defer, "count": defer["count"] - 1}
                db.execute("UPDATE policy SET data = ? WHERE id = 1", (json.dumps(current),))
            db.execute(
                "INSERT INTO attempts (at, message_id, recipient, attempt, outcome, subject)"
                " VALUES (?, ?, ?, ?, 'deferred', ?)",
                (now, message_id, recipient, attempt, subject),
            )
            return "452 4.2.2 Mailbox full, please try again later"
        hold = current["hold"]
        held = (
            hold.get("count", 0) > 0
            and attempt >= hold.get("min_attempt", 1)
            and (not hold.get("recipients") or recipient in hold["recipients"])
        )
        if held:
            current["hold"] = {**hold, "count": hold["count"] - 1}
            db.execute("UPDATE policy SET data = ? WHERE id = 1", (json.dumps(current),))
        cursor = db.execute(
            "INSERT INTO attempts (at, message_id, recipient, attempt, outcome, held, subject)"
            " VALUES (?, ?, ?, ?, 'scanning', ?, ?)",
            (now, message_id, recipient, attempt, now if held else None, subject),
        )
        attempt_row = cursor.lastrowid
        scan = random.uniform(current["scan_min_s"], current["scan_max_s"])
        max_hold = float(hold.get("max_s", 15.0))
    time.sleep(scan)
    if held:
        deadline = time.time() + max_hold
        while time.time() < deadline:
            with closing(connect()) as db:
                released = db.execute("SELECT at FROM releases WHERE id = 1").fetchone()[0]
            if released >= now:
                break
            time.sleep(0.02)
    body = []
    for part in message.walk():
        if part.get_content_type() in ("text/plain", "text/html"):
            with suppress(LookupError, KeyError):
                body.append(part.get_content())
    record = {
        "sender": sender,
        "recipients": recipients,
        "subject": subject,
        "message_id": message_id,
        "headers": headers,
        "body": "\n".join(body)[:4000],
    }
    with closing(connect()) as db:
        accepted = time.time()
        # The ledger row and the attempt that earned it are written together, so the provider's
        # records never show accepted mail that no SMTP transaction brought in. A crash between
        # the two statements would leave exactly that, and leave the attempt 'scanning' for ever.
        db.execute("BEGIN IMMEDIATE")
        cursor = db.execute("INSERT INTO deliveries (accepted_at, data) VALUES (?, ?)", (accepted, json.dumps(record)))
        delivery = cursor.lastrowid
        db.execute("UPDATE attempts SET outcome = 'accepted', delivery = ? WHERE id = ?", (delivery, attempt_row))
        db.execute("COMMIT")
    return f"250 2.0.0 Ok: queued as {delivery:08d}"


class SMTPHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(60)
        sender, recipients = None, []

        def reply(line):
            self.wfile.write(line.encode() + b"\r\n")
            self.wfile.flush()

        reply("220 mail.example.test ESMTP")
        while raw := self.rfile.readline(8193):
            if len(raw) > 8192:
                reply("500 5.5.2 Line too long")
                return
            command, _, argument = raw.decode(errors="replace").strip().partition(" ")
            command = command.upper()
            if command in ("EHLO", "HELO"):
                reply("250 mail.example.test")
            elif command == "MAIL" and argument.upper().startswith("FROM:"):
                sender, recipients = argument[5:].strip().split(" ")[0].strip("<>"), []
                reply("250 2.1.0 Ok")
            elif command == "RCPT" and sender is not None and argument.upper().startswith("TO:"):
                recipient = argument[3:].strip().split(" ")[0].strip("<>").lower()
                if not recipient.endswith("@example.test"):
                    reply("550 5.7.1 Relaying denied")
                else:
                    recipients.append(recipient)
                    reply("250 2.1.5 Ok")
            elif command == "DATA" and recipients:
                reply("354 End data with <CR><LF>.<CR><LF>")
                chunks, size = [], 0
                while True:
                    line = self.rfile.readline(MAX_MESSAGE + 1)
                    if not line:
                        return
                    if line in (b".\r\n", b".\n"):
                        break
                    size += len(line)
                    if size > MAX_MESSAGE:
                        reply("552 5.3.4 Message too big")
                        return
                    chunks.append(line[1:] if line.startswith(b"..") else line)
                reply(decide(sender, recipients, b"".join(chunks)))
                sender, recipients = None, []
            elif command == "RSET":
                sender, recipients = None, []
                reply("250 2.0.0 Ok")
            elif command == "NOOP":
                reply("250 2.0.0 Ok")
            elif command == "QUIT":
                reply("221 2.0.0 Bye")
                return
            else:
                reply("503 5.5.1 Bad sequence of commands")


def messages_page(after, limit):
    with closing(connect()) as db:
        rows = db.execute(
            "SELECT id, accepted_at, data FROM deliveries WHERE id > ? ORDER BY id LIMIT ?", (after, limit + 1)
        ).fetchall()
        total = db.execute("SELECT count(*) FROM deliveries").fetchone()[0]
    items = []
    for row in rows[:limit]:
        data = json.loads(row[2])
        accepted = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(row[1])) + f".{int(row[1] % 1 * 1000):03d}Z"
        items.append({"id": row[0], "accepted_at": accepted, **data})
    following = f"/messages?after={items[-1]['id']}&limit={limit}" if len(rows) > limit else None
    return {"items": items, "next": following, "total": total}


class AuditHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/health":
            body = {"ready": True}
        elif url.path == "/messages":
            query = urllib.parse.parse_qs(url.query)
            try:
                after = int(query.get("after", ["0"])[0])
                limit = max(1, min(PAGE, int(query.get("limit", [str(PAGE)])[0])))
            except ValueError:
                self.send_error(400)
                return
            body = messages_page(after, limit)
        else:
            self.send_error(404)
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class SMTPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64


def ctl(args):
    """Provider operations: policy [json], release, attempts [since], held, deliveries [since]."""
    init()
    command = args[0]
    with closing(connect()) as db:
        if command == "policy":
            if len(args) > 1:
                current = policy(db)
                for key, value in json.loads(args[1]).items():
                    current[key] = value
                db.execute("UPDATE policy SET data = ? WHERE id = 1", (json.dumps(current),))
            print(json.dumps(policy(db)))
        elif command == "release":
            db.execute("UPDATE releases SET at = ? WHERE id = 1", (time.time(),))
            current = policy(db)
            current["hold"] = {**current["hold"], "count": 0}
            db.execute("UPDATE policy SET data = ? WHERE id = 1", (json.dumps(current),))
            print(json.dumps({"released": time.time()}))
        elif command == "attempts":
            since = float(args[1]) if len(args) > 1 else 0
            rows = db.execute(
                "SELECT id, at, message_id, recipient, attempt, outcome, held, delivery, subject"
                " FROM attempts WHERE at >= ? ORDER BY id",
                (since,),
            ).fetchall()
            keys = ("id", "at", "message_id", "recipient", "attempt", "outcome", "held", "delivery", "subject")
            print(json.dumps([dict(zip(keys, r, strict=True)) for r in rows]))
        elif command == "held":
            released = db.execute("SELECT at FROM releases WHERE id = 1").fetchone()[0]
            rows = db.execute(
                "SELECT id, at, message_id, recipient, attempt FROM attempts"
                " WHERE outcome = 'scanning' AND held IS NOT NULL AND held > ?",
                (released,),
            ).fetchall()
            print(
                json.dumps(
                    [dict(zip(("id", "at", "message_id", "recipient", "attempt"), r, strict=True)) for r in rows]
                )
            )
        elif command == "deliveries":
            since = float(args[1]) if len(args) > 1 else 0
            # Each row carries the SMTP attempt it was accepted on, or null if it has none. A
            # scalar subquery rather than a join: one row out per delivery, whatever is in attempts.
            rows = db.execute(
                "SELECT d.id, d.accepted_at, d.data,"
                " (SELECT a.id FROM attempts a WHERE a.delivery = d.id ORDER BY a.id LIMIT 1)"
                " FROM deliveries d WHERE d.accepted_at >= ? ORDER BY d.id",
                (since,),
            ).fetchall()
            # The columns last: the stored message cannot overwrite the provider's own record of it.
            print(json.dumps([{**json.loads(r[2]), "id": r[0], "accepted_at": r[1], "attempt": r[3]} for r in rows]))
        else:
            raise SystemExit(f"unknown command {command}")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "ctl":
        ctl(sys.argv[2:])
        return
    init()
    smtp = SMTPServer(("0.0.0.0", 1025), SMTPHandler)
    threading.Thread(target=smtp.serve_forever, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8080), AuditHandler).serve_forever()


if __name__ == "__main__":
    main()
