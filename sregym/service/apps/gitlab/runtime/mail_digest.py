"""mail-digest: the support team's daily notification digest, built from the mail provider's log.

Every minute it reads the new entries of the provider's delivery log and files each accepted
message under its recipient. A GitLab notification is one message per recipient (GitLab gives
every new issue and every comment its own Message-ID), so a second delivery of the same message
to the same person is something the team members see twice in their inbox; the digest logs a
WARNING for it.

The same accounting says who has *not* had their copy. Every engineer watches the group, so a new
escalation or comment is mailed to all of them except whoever wrote it: a notification whose
Message-ID reached fewer than that, once the team's delivery window has passed, is one somebody
never got, and the digest logs a WARNING naming them. The digest reads only the provider's log, so
it cannot tell which of the engineers without a copy is the author.

Every ten minutes it logs how many notifications each member received in the last hour, and how
many were repeated or never reached everyone.
"""

import calendar
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict, deque

CONFIG = json.loads(os.environ.get("MAIL_DIGEST_CONFIG", "{}"))
PROVIDER = CONFIG.get("provider_url", "http://notification-mailbox:8080")
TEAM = CONFIG.get("team", [])
DOMAIN = CONFIG.get("domain", "example.test")
INTERVAL_S = int(CONFIG.get("interval_seconds", 60))
SUMMARY_S = int(CONFIG.get("summary_seconds", 600))
#: How long after its first delivery a notification is expected to have reached the whole team.
COMPLETE_WITHIN_S = int(CONFIG.get("complete_within_seconds", 300))
#: GitLab's Message-ID for a new issue or a comment: the identity of one notification.
NOTIFICATION = re.compile(r"^<(issue|note)_\d+@")

log = logging.getLogger("mail-digest")


def epoch(stamp):
    try:
        return calendar.timegm(time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return time.time()


def read(path):
    with urllib.request.urlopen(PROVIDER + path, timeout=20) as response:
        return json.loads(response.read())


class Digest:
    def __init__(self):
        self.after = 0
        self.copies = Counter()  # (recipient, message id) -> deliveries
        self.first = {}
        self.recent = defaultdict(deque)  # recipient -> acceptance times (last hour)
        self.notifications = {}  # message id -> {"subject", "at" (first acceptance), "recipients"}
        self.incomplete = set()  # message ids already reported as not having reached everyone
        self.summary_at = time.time()

    def poll(self):
        path = f"/messages?after={self.after}&limit=100"
        while path:
            page = read(path)
            for message in page["items"]:
                self.after = max(self.after, message["id"])
                self.file(message)
            path = page.get("next")
        self.report_incomplete()

    def file(self, message):
        message_id = message.get("message_id") or message.get("headers", {}).get("message-id", "")
        accepted = message.get("accepted_at", "")
        if NOTIFICATION.match(message_id or ""):
            entry = self.notifications.setdefault(
                message_id, {"subject": message.get("subject", ""), "at": epoch(accepted), "recipients": set()}
            )
            entry["recipients"].update(message.get("recipients", []))
        for recipient in message.get("recipients", []):
            key = (recipient, message_id)
            self.copies[key] += 1
            self.recent[recipient].append(epoch(accepted))
            if self.copies[key] == 1:
                self.first[key] = accepted
                continue
            log.warning(
                'repeated notification for %s: "%s" delivered %d times (Message-ID %s, first %s, again %s)',
                recipient,
                message.get("subject", ""),
                self.copies[key],
                message_id,
                self.first[key],
                accepted,
            )

    def without_copy(self, message_id):
        """Team members the provider has no copy of this notification for; one of them is its author."""
        reached = self.notifications[message_id]["recipients"]
        return [member for member in TEAM if f"{member}@{DOMAIN}" not in reached]

    def report_incomplete(self, now=None):
        """Notifications that did not reach everyone they are owed to, once the delivery window passed."""
        now = time.time() if now is None else now
        for message_id, entry in self.notifications.items():
            if message_id in self.incomplete or now - entry["at"] < COMPLETE_WITHIN_S:
                continue
            missing = self.without_copy(message_id)
            if len(missing) <= 1:  # only the author, who is not notified about their own
                continue
            self.incomplete.add(message_id)
            log.warning(
                'notification %s "%s" did not reach everyone: no copy for %s'
                " (every engineer except the author of an escalation or comment is mailed about it)",
                message_id,
                entry["subject"],
                ", ".join(f"{member}@{DOMAIN}" for member in missing),
            )

    def summary(self):
        cutoff = time.time() - 3600
        counts = {}
        for member in TEAM:
            times = self.recent[f"{member}@{DOMAIN}"]
            while times and times[0] < cutoff:
                times.popleft()
            counts[member] = len(times)
        repeated = sum(1 for count in self.copies.values() if count > 1)
        log.info(
            "last hour: %s notifications (%s); %d messages delivered more than once"
            " and %d that did not reach everyone, so far",
            sum(counts.values()),
            ", ".join(f"{m} {c}" for m, c in counts.items()),
            repeated,
            len(self.incomplete),
        )


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    digest = Digest()
    log.info("building digests for %d team members from %s", len(TEAM), PROVIDER)
    while True:
        started = time.monotonic()
        try:
            digest.poll()
        except (urllib.error.URLError, OSError, ValueError) as exc:
            log.warning("mail provider delivery log unavailable: %s", exc)
        if time.time() - digest.summary_at >= SUMMARY_S:
            digest.summary_at = time.time()
            digest.summary()
        time.sleep(max(1.0, INTERVAL_S - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
