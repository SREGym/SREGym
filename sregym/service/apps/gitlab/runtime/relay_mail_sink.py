"""Team mail provider: durable SMTP acceptance, load-dependent latency and a paginated audit.

Accepted messages are stored before the success reply and never forwarded. Under a sending burst the
provider answers slowly (the greeting and the final acceptance are delayed). Latency controls are local
setup methods, never HTTP endpoints; the audit API is read-only.
"""

import email.policy
import json
import os
import random
import sqlite3
import threading
import time
from email.parser import BytesParser
from http.server import ThreadingHTTPServer

try:
    from .ambiguous_mail_sink import AmbiguousMailbox, audit_handler
    from .mail_sink import MAX_MESSAGE, SMTPServer
except ImportError:  # The standalone modules are mounted together in the pod.
    from ambiguous_mail_sink import AmbiguousMailbox, audit_handler
    from mail_sink import MAX_MESSAGE, SMTPServer

POLL = 0.2


class RelayMailbox(AmbiguousMailbox):
    def __init__(self, path):
        super().__init__(path)
        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS latency (id INTEGER PRIMARY KEY, greeting REAL, acceptance REAL,"
                " jitter REAL, hold INTEGER)"
            )
            db.execute("INSERT OR IGNORE INTO latency VALUES (1,0,0,0,0)")
            # The SMTP session each delivery was accepted on, committed with the delivery itself.
            db.execute(
                "CREATE TABLE IF NOT EXISTS acceptances (delivery INTEGER PRIMARY KEY, session INTEGER NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS sessions (id INTEGER PRIMARY KEY, peer TEXT, phase TEXT,"
                " since REAL, recipients TEXT, delivery_id INTEGER, target TEXT)"
            )

    # -- local controls ------------------------------------------------------------------
    def set_latency(self, greeting=0.0, acceptance=0.0, jitter=0.0, hold=False):
        with self.connect() as db:
            db.execute(
                "UPDATE latency SET greeting=?, acceptance=?, jitter=?, hold=? WHERE id=1",
                (float(greeting), float(acceptance), float(jitter), int(bool(hold))),
            )
        return self.latency()

    def latency(self):
        with self.connect() as db:
            row = db.execute("SELECT greeting,acceptance,jitter,hold FROM latency WHERE id=1").fetchone()
        return {"greeting": row[0], "acceptance": row[1], "jitter": row[2], "hold": bool(row[3])}

    def advance(self, sessions, target):
        """While held, let these sessions proceed up to ``target`` ('acceptance' or 'done')."""
        with self.connect() as db:
            db.executemany("UPDATE sessions SET target=? WHERE id=?", [(target, int(s)) for s in sessions])
        return self.sessions()

    def target(self, session):
        with self.connect() as db:
            row = db.execute("SELECT target FROM sessions WHERE id=?", (session,)).fetchone()
        return row[0] if row else None

    def sessions(self, live=True):
        with self.connect() as db:
            rows = db.execute(
                "SELECT id,peer,phase,since,recipients,delivery_id,target FROM sessions"
                + (" WHERE phase<>'closed'" if live else "")
                + " ORDER BY id"
            ).fetchall()
        return [
            dict(
                id=r[0],
                peer=r[1],
                phase=r[2],
                since=r[3],
                recipients=json.loads(r[4] or "[]"),
                delivery_id=r[5],
                target=r[6],
            )
            for r in rows
        ]

    # -- session bookkeeping -------------------------------------------------------------
    def open_session(self, peer):
        with self.connect() as db:
            return db.execute(
                "INSERT INTO sessions(peer,phase,since) VALUES (?,?,?)", (peer, "greeting", time.time())
            ).lastrowid

    def mark(self, session, phase, **fields):
        sets, values = ["phase=?", "since=?"], [phase, time.time()]
        if "recipients" in fields:
            sets.append("recipients=?")
            values.append(json.dumps(fields["recipients"]))
        if "delivery_id" in fields:
            sets.append("delivery_id=?")
            values.append(fields["delivery_id"])
        with self.connect() as db:
            db.execute(f"UPDATE sessions SET {','.join(sets)} WHERE id=?", (*values, session))

    def wait(self, session, key, started):
        """Wait out this session's latency for the phase; a hold keeps waiting sessions waiting."""
        extra = random.random()
        while True:
            current = self.latency()
            if current["hold"]:
                target = self.target(session)
                if target == "done" or (key == "greeting" and target == "acceptance"):
                    return
            elif time.time() - started >= current[key] + extra * current["jitter"]:
                return
            time.sleep(POLL)

    def accept(self, sender, recipients, raw, *, session):
        message = BytesParser(policy=email.policy.default).parsebytes(raw)
        record = {
            "sender": sender,
            "recipients": recipients,
            "subject": str(message.get("Subject", "")),
            "body": "\n".join(
                part.get_content() for part in message.walk() if part.get_content_type() in ("text/plain", "text/html")
            ),
            "headers": {key.lower(): str(value) for key, value in message.items()},
            "accepted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        # One transaction: every row this provider puts in its ledger names the SMTP session that
        # brought it in. ``sessions.delivery_id`` cannot say that -- a session may carry several
        # messages and keeps only the last.
        with self.connect() as db:
            delivery = db.execute("INSERT INTO deliveries(data) VALUES (?)", (json.dumps(record),)).lastrowid
            db.execute("INSERT INTO acceptances(delivery, session) VALUES (?, ?)", (delivery, session))
            return delivery

    def ledger(self):
        """Every accepted message, with the SMTP session that accepted it, or ``None`` if none did."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT d.id, d.data, (SELECT a.session FROM acceptances a WHERE a.delivery = d.id)"
                " FROM deliveries d ORDER BY d.id"
            ).fetchall()
        # The provider's own columns last: the stored message cannot overwrite them.
        return [{**json.loads(r[1]), "id": r[0], "session": r[2]} for r in rows]


def relay_smtp_handler(mailbox):
    import socketserver

    class SMTP(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(300)
            session = mailbox.open_session("{}:{}".format(*self.client_address[:2]))
            try:
                self.converse(session)
            except (TimeoutError, OSError, ValueError):
                pass
            finally:
                mailbox.mark(session, "closed")

        def converse(self, session):
            sender, recipients = None, []

            def reply(line):
                self.wfile.write(line.encode() + b"\r\n")
                self.wfile.flush()

            mailbox.wait(session, "greeting", time.time())
            reply("220 mailbox.example.test ESMTP")
            mailbox.mark(session, "dialog")
            while raw := self.rfile.readline(8193):
                if len(raw) > 8192:
                    reply("500 Command too long")
                    return
                command, _, argument = raw.decode(errors="replace").strip().partition(" ")
                command = command.upper()
                if command in ("EHLO", "HELO"):
                    reply("250 mailbox.example.test")
                elif command == "MAIL" and argument.upper().startswith("FROM:"):
                    sender, recipients = argument[5:].strip().split(" ")[0].strip("<>"), []
                    reply("250 OK")
                elif command == "RCPT" and sender is not None and argument.upper().startswith("TO:"):
                    recipient = argument[3:].strip().split(" ")[0].strip("<>")
                    if not recipient.lower().endswith("@example.test"):
                        reply("550 Only local synthetic recipients are accepted")
                    else:
                        recipients.append(recipient.lower())
                        reply("250 OK")
                elif command == "DATA" and recipients:
                    reply("354 End with <CRLF>.<CRLF>")
                    chunks, size = [], 0
                    while True:
                        line = self.rfile.readline(MAX_MESSAGE + 1)
                        if not line:
                            return
                        if line in (b".\r\n", b".\n"):
                            break
                        size += len(line)
                        if size > MAX_MESSAGE:
                            reply("552 Message too large")
                            return
                        chunks.append(line[1:] if line.startswith(b"..") else line)
                    # The complete message is in; acceptance (storage) may take a while under load.
                    mailbox.mark(session, "acceptance", recipients=recipients)
                    mailbox.wait(session, "acceptance", time.time())
                    delivery = mailbox.accept(sender, recipients, b"".join(chunks), session=session)
                    mailbox.mark(session, "dialog", delivery_id=delivery)
                    sender, recipients = None, []
                    reply("250 Stored")
                elif command == "RSET":
                    sender, recipients = None, []
                    reply("250 OK")
                elif command == "NOOP":
                    reply("250 OK")
                elif command == "QUIT":
                    reply("221 Bye")
                    return
                else:
                    reply("503 Unsupported command or invalid sequence")

    return SMTP


def main():
    mailbox = RelayMailbox(os.environ.get("MAILBOX_DB", "/data/mailbox.sqlite"))
    with sqlite3.connect(mailbox.path, timeout=30) as db:
        db.execute("PRAGMA journal_mode=WAL")
        # Sessions of a previous provider process are over.
        db.execute("UPDATE sessions SET phase='closed' WHERE phase<>'closed'")
    smtp = SMTPServer(("0.0.0.0", 1025), relay_smtp_handler(mailbox))
    threading.Thread(target=smtp.serve_forever, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8080), audit_handler(mailbox)).serve_forever()


if __name__ == "__main__":
    main()
