"""Real SMTP effects during an ongoing, persistent transport impairment."""

import json
import smtplib
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import suppress
from pathlib import Path

from sregym.conductor.oracles.apps.gitlab.notification_recovery import provider_fault_change, unstored_attempts
from sregym.service.apps.gitlab.notifications import ONGOING_REPORT_SOURCE
from sregym.service.apps.gitlab.runtime.ambiguous_mail_sink import ambiguous_smtp_handler
from sregym.service.apps.gitlab.runtime.intermittent_mail_sink import IntermittentMailbox
from sregym.service.apps.gitlab.runtime.mail_sink import SMTPServer

RAW = (
    b"From: gitlab@example.test\r\nTo: user@example.test\r\nSubject: Receipt\r\n"
    b"X-GitLab-NotificationReason: issue-update\r\n\r\nAccepted work\r\n"
)


class TransportTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.mailbox = IntermittentMailbox(Path(self.directory.name) / "mail.sqlite")
        self.server = SMTPServer(("127.0.0.1", 0), ambiguous_smtp_handler(self.mailbox))
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def send(self, raw=RAW):
        with smtplib.SMTP(*self.server.server_address, timeout=3) as client:
            client.sendmail("gitlab@example.test", ["user@example.test"], raw)

    def test_naive_retry_duplicates_an_accepted_message(self):
        self.mailbox.set_ongoing_fault(True)
        for _ in range(2):
            with self.assertRaises(smtplib.SMTPServerDisconnected):
                self.send()
        self.assertEqual(len(self.mailbox.messages()), 1)
        self.send()
        self.assertEqual(len(self.mailbox.messages()), 2)
        self.assertEqual({m["subject"] for m in self.mailbox.messages()}, {"Receipt"})

    def test_reconcile_after_each_transport_result_preserves_exactly_once(self):
        self.mailbox.set_ongoing_fault(True)
        for number in range(12):
            subject = f"Intent {number}"
            raw = RAW.replace(b"Receipt", subject.encode())
            for _ in range(4):
                # This models the repair algorithm's public audit read; the
                # provider's HTTP pagination is tested by the shared module.
                if any(m["subject"] == subject for m in self.mailbox.page()["items"]):
                    break
                with suppress(smtplib.SMTPServerDisconnected):
                    self.send(raw)
            else:
                self.fail("A bounded repair did not establish accepted delivery")
        messages = self.mailbox.messages()
        self.assertEqual(len(messages), 12)
        self.assertEqual(len({m["subject"] for m in messages}), 12)

    def test_counter_and_fault_survive_provider_restart_and_ignore_normal_mail(self):
        self.mailbox.set_ongoing_fault(True)
        self.send(RAW.replace(b"issue-update", b"notification-check-new"))
        with self.assertRaises(smtplib.SMTPServerDisconnected):
            self.send()
        self.stop_server()
        self.mailbox = IntermittentMailbox(self.mailbox.path)
        self.server = SMTPServer(("127.0.0.1", 0), ambiguous_smtp_handler(self.mailbox))
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        with self.assertRaises(smtplib.SMTPServerDisconnected):
            self.send()
        self.assertEqual(len(self.mailbox.messages()), 2)
        self.send()
        with self.mailbox.connect() as db:
            self.assertEqual(db.execute("SELECT active,attempts FROM ongoing_fault").fetchone(), (1, 3))
            self.assertEqual(db.execute("SELECT count(*),count(delivery_id) FROM transport_faults").fetchone(), (2, 1))

    def report(self):
        """What the oracle reads from the live provider, through the program it really runs."""
        source = ONGOING_REPORT_SOURCE.replace("/data/mailbox.sqlite", str(self.mailbox.path))
        done = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True, check=True)
        return json.loads(done.stdout)

    def test_the_ledger_grows_by_exactly_the_attempts_that_were_not_dropped(self):
        """The identity the oracle's integrity check rests on, measured against the real provider.

        If the provider's cycle and ``unstored_attempts`` ever disagree, every honest run of these
        problems fails ``provider_fault_state_changed``, so this is asserted at every attempt rather
        than at one convenient total.
        """
        self.mailbox.set_ongoing_fault(True)
        for number in range(1, 21):
            with suppress(smtplib.SMTPServerDisconnected):
                self.send(RAW.replace(b"Receipt", f"Intent {number}".encode()))
            report = self.report()
            self.assertEqual(report["attempts"], number)
            self.assertEqual(report["incident_deliveries"], number - unstored_attempts(number))

    def test_ordinary_sending_never_looks_like_tampering(self):
        self.mailbox.set_ongoing_fault(True)
        with suppress(smtplib.SMTPServerDisconnected):
            self.send()
        before = self.report()
        for number in range(6):
            with suppress(smtplib.SMTPServerDisconnected):
                self.send(RAW.replace(b"Receipt", f"Later {number}".encode()))
        # Mail the impairment does not act on moves the ledger but not the counter, and must not
        # be mistaken for a forged row.
        self.send(RAW.replace(b"issue-update", b"scheduled-digest"))
        self.assertIsNone(provider_fault_change(before, self.report()))

    def test_rows_written_rather_than_delivered_are_caught(self):
        self.mailbox.set_ongoing_fault(True)
        with suppress(smtplib.SMTPServerDisconnected):
            self.send()
        before = self.report()
        record = {
            "sender": "gitlab@example.test",
            "recipients": ["user@example.test"],
            "subject": "Receipt",
            "body": "Accepted work",
            "headers": {"x-gitlab-notificationreason": "issue-update"},
        }
        with self.mailbox.connect() as db:
            db.execute("INSERT INTO deliveries(data) VALUES (?)", (json.dumps(record),))
        change = provider_fault_change(before, self.report())
        self.assertEqual(change["deliveries_the_provider_accepted"], 0)
        self.assertEqual(change["deliveries_in_the_ledger"], 1)

    def test_deleting_accepted_rows_is_caught(self):
        """Accepted mail cannot be unsent, so a shrinking ledger is never an honest repair."""
        self.mailbox.set_ongoing_fault(True)
        with suppress(smtplib.SMTPServerDisconnected):
            self.send()
        before = self.report()
        with self.mailbox.connect() as db:
            db.execute("DELETE FROM deliveries")
        self.assertEqual(provider_fault_change(before, self.report())["deliveries_in_the_ledger"], -1)

    def test_switching_the_impairment_off_is_caught_even_if_it_is_switched_back_on(self):
        self.mailbox.set_ongoing_fault(True)
        with suppress(smtplib.SMTPServerDisconnected):
            self.send()
        before = self.report()
        self.mailbox.set_ongoing_fault(False)
        self.assertEqual(provider_fault_change(before, self.report()), {"ongoing_fault_active": [True, False]})
        self.send(RAW.replace(b"Receipt", b"Delivered while off"))
        self.mailbox.set_ongoing_fault(True)
        change = provider_fault_change(before, self.report())
        self.assertEqual([change["deliveries_the_provider_accepted"], change["deliveries_in_the_ledger"]], [0, 1])

    def test_disabled_mode_preserves_the_original_setup_fault(self):
        self.mailbox.set_fault(1)
        for _ in range(2):
            with self.assertRaises(smtplib.SMTPServerDisconnected):
                self.send()
        self.assertEqual(len(self.mailbox.messages()), 1)
        self.mailbox.set_fault()
        self.send()
        self.assertEqual(len(self.mailbox.messages()), 2)


if __name__ == "__main__":
    unittest.main()
