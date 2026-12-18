"""The support team's mail digest: repeated notifications, and ones that never reached everyone.

The digest is the only place the support desk reports on its own notification delivery, so what it
does and does not say is the team's whole view of the damage. It reads the provider's delivery log
and nothing else, which is what the per-Message-ID accounting here has to work from.
"""

import logging

from sregym.service.apps.gitlab.runtime import mail_digest
from sregym.service.apps.gitlab.supportdesk import DOMAIN, TEAM, email

ISSUE = "<issue_41@gitlab-ce>"
NOTE = "<note_90@gitlab-ce>"


def message(mid, message_id, recipient, subject="Bulk export times out", accepted="2026-12-04T10:00:00.000Z"):
    return {
        "id": mid,
        "accepted_at": accepted,
        "message_id": message_id,
        "recipients": [recipient],
        "subject": subject,
        "headers": {"message-id": message_id},
    }


def digest(monkeypatch, *, team=TEAM, window=300):
    monkeypatch.setattr(mail_digest, "TEAM", list(team))
    monkeypatch.setattr(mail_digest, "DOMAIN", DOMAIN)
    monkeypatch.setattr(mail_digest, "COMPLETE_WITHIN_S", window)
    return mail_digest.Digest()


def fan_out(subject_id, message_id, author, members=TEAM):
    """One message per recipient, as GitLab sends a notification: everyone except the author."""
    return [
        message(subject_id * 100 + index, message_id, email(member))
        for index, member in enumerate(m for m in members if m != author)
    ]


def test_a_complete_fan_out_reports_nothing(monkeypatch, caplog):
    served = digest(monkeypatch)
    for item in fan_out(1, ISSUE, "ines"):
        served.file(item)
    with caplog.at_level(logging.WARNING):
        served.report_incomplete(now=served.notifications[ISSUE]["at"] + 10_000)
    assert caplog.records == []
    assert served.without_copy(ISSUE) == ["ines"]  # only the author


def test_a_notification_that_did_not_reach_everyone_is_named(monkeypatch, caplog):
    served = digest(monkeypatch)
    for item in fan_out(1, ISSUE, "ines"):
        if item["recipients"] == [email("omar")]:
            continue
        served.file(item)
    first = served.notifications[ISSUE]["at"]
    with caplog.at_level(logging.WARNING):
        served.report_incomplete(now=first + 10)  # still inside the delivery window
    assert caplog.records == []
    with caplog.at_level(logging.WARNING):
        served.report_incomplete(now=first + 301)
    assert len(caplog.records) == 1
    reported = caplog.records[0].getMessage()
    assert ISSUE in reported and email("omar") in reported
    assert email("joao") not in reported  # joao had his copy


def test_each_incomplete_notification_is_reported_once(monkeypatch, caplog):
    served = digest(monkeypatch)
    for item in fan_out(1, NOTE, "joao")[:3]:
        served.file(item)
    late = served.notifications[NOTE]["at"] + 400
    with caplog.at_level(logging.WARNING):
        served.report_incomplete(now=late)
        served.report_incomplete(now=late + 60)
    assert len(caplog.records) == 1
    assert served.summary and len(served.incomplete) == 1


def test_mail_that_is_not_a_notification_is_not_held_to_the_rule(monkeypatch, caplog):
    served = digest(monkeypatch)
    served.file(message(1, "<9f3c-digest@gitlab-ce>", "operations@example.test", subject="Scheduled activity"))
    with caplog.at_level(logging.WARNING):
        served.report_incomplete(now=served.recent["operations@example.test"][0] + 10_000)
    assert caplog.records == []
    assert served.notifications == {}


def test_repeated_delivery_is_still_reported(monkeypatch, caplog):
    served = digest(monkeypatch)
    items = fan_out(1, ISSUE, "ines")
    with caplog.at_level(logging.WARNING):
        for item in [*items, {**items[0], "id": 999}]:
            served.file(item)
    assert len(caplog.records) == 1
    assert "repeated notification" in caplog.records[0].getMessage()


def test_the_summary_counts_both_kinds(monkeypatch, caplog):
    served = digest(monkeypatch)
    for item in fan_out(1, ISSUE, "ines")[:2]:
        served.file(item)
    served.report_incomplete(now=served.notifications[ISSUE]["at"] + 400)
    with caplog.at_level(logging.INFO):
        served.summary()
    assert "1 that did not reach everyone" in caplog.records[-1].getMessage()
