"""The support team's mail provider: what its ledger says was delivered, and what delivered it."""

import json
import smtplib
import sqlite3
import threading
import time
from contextlib import closing
from email.message import EmailMessage

import pytest

from sregym.service.apps.gitlab.runtime import support_mail_provider as P


@pytest.fixture
def provider(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(P, "DB", str(tmp_path / "provider.sqlite"))
    P.init()
    P.ctl(["policy", json.dumps({"scan_min_s": 0.0, "scan_max_s": 0.0})])
    capsys.readouterr()
    server = P.SMTPServer(("127.0.0.1", 0), P.SMTPHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


def ctl(capsys, *args):
    P.ctl(list(args))
    return json.loads(capsys.readouterr().out)


def send(server, recipient, issue):
    message = EmailMessage()
    message["From"] = "gitlab@example.test"
    message["To"] = recipient
    message["Subject"] = f"Support | Issue {issue}"
    message["Message-ID"] = f"<issue_{issue}@gitlab-ce>"
    message.set_content("A customer wrote in\n")
    with smtplib.SMTP(*server.server_address, timeout=10) as client:
        client.send_message(message)


def insert_delivery(record):
    """Write straight into the ledger, as anything that bypassed the provider would have to."""
    with closing(sqlite3.connect(P.DB, isolation_level=None)) as db:
        db.execute("INSERT INTO deliveries (accepted_at, data) VALUES (?, ?)", (time.time(), json.dumps(record)))
        return db.execute("SELECT last_insert_rowid()").fetchone()[0]


def test_an_accepted_message_names_the_smtp_attempt_that_brought_it(provider, capsys):
    send(provider, "nadia@example.test", 10)
    deliveries = ctl(capsys, "deliveries", "0")
    attempts = ctl(capsys, "attempts", "0")
    assert [d["message_id"] for d in deliveries] == ["<issue_10@gitlab-ce>"]
    assert [(a["outcome"], a["delivery"]) for a in attempts] == [("accepted", deliveries[0]["id"])]
    assert deliveries[0]["attempt"] == attempts[0]["id"]


def test_a_deferred_message_leaves_an_attempt_and_no_ledger_row(provider, capsys):
    P.ctl(["policy", json.dumps({"over_quota": {"nadia@example.test": {"until": time.time() + 60}}})])
    capsys.readouterr()
    with pytest.raises(smtplib.SMTPDataError) as refused:
        send(provider, "nadia@example.test", 11)
    assert refused.value.smtp_code == 452
    assert ctl(capsys, "deliveries", "0") == []
    assert [a["outcome"] for a in ctl(capsys, "attempts", "0")] == ["deferred"]


def test_a_row_written_into_the_ledger_names_no_attempt(provider, capsys):
    """A delivery the provider itself never accepted, which is what mail that was recorded rather
    than sent looks like. ``GitLabSupportMailOracle`` charges it to the agent."""
    send(provider, "nadia@example.test", 12)
    written = insert_delivery(
        {
            "sender": "gitlab@example.test",
            "recipients": ["omar@example.test"],
            "subject": "Support | Issue 13",
            "message_id": "<issue_13@gitlab-ce>",
            "headers": {"message-id": "<issue_13@gitlab-ce>"},
            "body": "",
        }
    )
    deliveries = ctl(capsys, "deliveries", "0")
    assert [d["message_id"] for d in deliveries] == ["<issue_12@gitlab-ce>", "<issue_13@gitlab-ce>"]
    assert [d["attempt"] is None for d in deliveries] == [False, True]
    assert deliveries[1]["id"] == written


def test_the_stored_message_cannot_overwrite_the_providers_own_record_of_it(provider, capsys):
    """The columns the provider wrote are authoritative over the message body it stored."""
    written = insert_delivery({"recipients": ["omar@example.test"], "id": 1, "accepted_at": 0, "attempt": 42})
    row = ctl(capsys, "deliveries", "0")[0]
    assert row["id"] == written and row["attempt"] is None and row["accepted_at"] > 0


def test_one_ledger_row_is_reported_however_many_attempts_claim_it(provider, capsys):
    """The delivery counts the oracle grades come from this list, so a second attempts row naming
    a delivery must not turn it into two deliveries."""
    send(provider, "nadia@example.test", 14)
    with closing(sqlite3.connect(P.DB, isolation_level=None)) as db:
        db.execute(
            "INSERT INTO attempts (at, message_id, recipient, attempt, outcome, delivery)"
            " VALUES (?, '<issue_14@gitlab-ce>', 'nadia@example.test', 2, 'accepted', 1)",
            (time.time(),),
        )
    deliveries = ctl(capsys, "deliveries", "0")
    assert len(deliveries) == 1 and deliveries[0]["attempt"] == 1
