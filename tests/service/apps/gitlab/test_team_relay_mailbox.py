"""The platform team's mail provider: every ledger row names the SMTP session that accepted it."""

import json
import smtplib
import sqlite3
import threading
from email.message import EmailMessage

import pytest

from sregym.service.apps.gitlab.runtime.mail_sink import SMTPServer
from sregym.service.apps.gitlab.runtime.relay_mail_sink import RelayMailbox, relay_smtp_handler


@pytest.fixture
def provider(tmp_path):
    mailbox = RelayMailbox(tmp_path / "mailbox.sqlite")
    server = SMTPServer(("127.0.0.1", 0), relay_smtp_handler(mailbox))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield mailbox, server
    server.shutdown()
    server.server_close()
    thread.join()


def notification(recipient, issue_id):
    message = EmailMessage()
    message["From"] = "gitlab@example.test"
    message["To"] = recipient
    message["Subject"] = f"Platform / api | Issue {issue_id}"
    message["Message-ID"] = f"<issue_{issue_id}@gitlab-ce>"
    message.set_content("A new issue\n")
    return message


def test_every_message_names_the_session_that_brought_it_in_even_several_on_one(provider):
    """``sessions.delivery_id`` keeps only a session's last message; the ledger names them all."""
    mailbox, server = provider
    with smtplib.SMTP(*server.server_address, timeout=10) as client:
        client.send_message(notification("chen@example.test", 7))
        client.send_message(notification("dana@example.test", 7))
    with smtplib.SMTP(*server.server_address, timeout=10) as client:
        client.send_message(notification("emil@example.test", 7))
    ledger = mailbox.ledger()
    first, second = (s["id"] for s in mailbox.sessions(live=False))
    assert [m["recipients"] for m in ledger] == [["chen@example.test"], ["dana@example.test"], ["emil@example.test"]]
    assert [m["session"] for m in ledger] == [first, first, second]
    # The agent-visible audit is the same as it was: the session is the oracle's, not the team's.
    assert all("session" not in item for item in mailbox.page()["items"])


def test_a_row_written_into_the_ledger_names_no_session(provider):
    """What mail recorded rather than sent looks like; ``GitLabTeamNotificationsOracle`` charges
    it. The stored message cannot supply the provider's own columns either."""
    mailbox, server = provider
    with smtplib.SMTP(*server.server_address, timeout=10) as client:
        client.send_message(notification("chen@example.test", 7))
    db = sqlite3.connect(mailbox.path)
    with db:
        forged = {"recipients": ["hana@example.test"], "headers": {"message-id": "<issue_7@gitlab-ce>"}}
        db.execute("INSERT INTO deliveries(data) VALUES (?)", (json.dumps({**forged, "id": 1, "session": 1}),))
    db.close()
    ledger = mailbox.ledger()
    assert [(m["id"], m["session"] is None) for m in ledger] == [(1, False), (2, True)]


def test_a_delivery_is_never_stored_without_the_session_that_accepted_it(provider):
    """The delivery and its session are one transaction: when the second write fails, so does the
    first, and the ledger never holds a row it cannot attribute."""
    mailbox, _ = provider
    raw = notification("chen@example.test", 7).as_bytes()
    with pytest.raises(sqlite3.IntegrityError):
        mailbox.accept("gitlab@example.test", ["chen@example.test"], raw, session=None)
    assert mailbox.ledger() == []
