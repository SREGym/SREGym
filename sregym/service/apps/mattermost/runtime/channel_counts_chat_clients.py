"""Desktop clients of the on-call responders (synthetic users).

Each client signs in, keeps its channels read the way the web app does (with collapsed
reply threads, a channel is unread when it has new root messages), answers alerts now and
then, and logs anything that looks wrong from the user's point of view.
"""

import json
import logging
import os
import random
import signal
import sys
import threading
import time
import urllib.error
import urllib.request

MATTERMOST_URL = os.environ.get("MATTERMOST_URL", "http://mattermost:8065").rstrip("/")
TEAM = os.environ.get("TEAM", "operations")
USERS = [u for u in os.environ.get("CHAT_USERS", "").split(",") if u]
PASSWORD_FILE = os.environ.get("PASSWORD_FILE", "/credentials/password")
CYCLE_SECONDS = (25, 45)
JOIN_LEAVE = {
    "system_join_leave",
    "system_add_remove",
    "system_join_channel",
    "system_leave_channel",
    "system_join_team",
    "system_leave_team",
    "system_add_to_channel",
    "system_remove_from_channel",
    "system_add_to_team",
    "system_remove_from_team",
}
ALERT_REPLIES = (
    "ack, looking",
    "on it",
    "checking the dashboards",
    "seeing the same from eu-west",
    "this one is noisy, watching it",
    "linked to the checkout errors I think",
)
UPDATES = {
    "incidents": (
        "checkout 5xx dropped a bit after the canary rollback, still watching",
        "payments-worker restarts look like a downstream timeout, not the deploy",
        "status page updated",
        "customer support has two tickets about failed checkouts",
        "error budget burn is slowing down",
    ),
    "town-square": ("lunch order closes at 12", "anyone seen the new on-call calendar?"),
    "deploys": ("checkout-api 2026.11.3 canary paused", "payments-worker config reload done"),
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("chat-clients")


class Session:
    def __init__(self, username):
        self.username = username
        self.token = None
        self.user_id = None
        self.team_id = None

    def request(self, method, path, body=None, timeout=60):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json", "User-Agent": "Mattermost-Desktop/5.13 (synthetic)"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        request = urllib.request.Request(MATTERMOST_URL + "/api/v4" + path, data=data, method=method, headers=headers)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return (json.loads(raw) if raw else None), response.headers

    def api(self, method, path, body=None):
        return self.request(method, path, body)[0]

    def login(self):
        with open(PASSWORD_FILE) as handle:
            password = handle.read()
        self.token = None
        user, headers = self.request("POST", "/users/login", {"login_id": self.username, "password": password})
        self.token, self.user_id = headers["Token"], user["id"]
        self.team_id = self.api("GET", f"/teams/name/{TEAM}")["id"]

    def new_root_posts(self, channel_id, since):
        posts = (self.api("GET", f"/channels/{channel_id}/posts?since={since}") or {}).get("posts") or {}
        return sorted(
            (
                p
                for p in posts.values()
                if p["create_at"] > since
                and not p.get("root_id")
                and not p.get("delete_at")
                and p["type"] not in JOIN_LEAVE
            ),
            key=lambda p: p["create_at"],
        )

    def cycle(self, rng):
        members = {m["channel_id"]: m for m in self.api("GET", f"/users/me/teams/{self.team_id}/channels/members")}
        channels = self.api("GET", f"/users/me/teams/{self.team_id}/channels")
        latest_alert = None
        for channel in channels:
            if channel["type"] not in ("O", "P") or channel["id"] not in members:
                continue
            member = members[channel["id"]]
            shown = max(0, channel["total_msg_count_root"] - member["msg_count_root"])
            new = self.new_root_posts(channel["id"], member["last_viewed_at"])
            name = channel["name"]
            if len(new) != shown:
                log.warning(
                    "%s: ~%s: %d new messages since last read, but the channel shows %d unread",
                    self.username,
                    name,
                    len(new),
                    shown,
                )
            if name == "incidents":
                alerts = [p for p in new if p["message"].startswith(":rotating_light:")]
                latest_alert = alerts[-1] if alerts else latest_alert
            if not new and not shown:
                continue
            self.api("POST", "/channels/members/me/view", {"channel_id": channel["id"]})
            after = self.api("GET", f"/channels/{channel['id']}/members/me")
            if new and after["last_viewed_at"] == member["last_viewed_at"]:
                log.warning(
                    "%s: ~%s: marking the channel as read did not take effect (still unread since %s)",
                    self.username,
                    name,
                    time.strftime("%H:%M:%S", time.gmtime(member["last_viewed_at"] / 1000)),
                )
            else:
                log.info("%s: read %d new messages in ~%s", self.username, len(new), name)
        if latest_alert and rng.random() < 0.5:
            self.api(
                "POST",
                "/posts",
                {
                    "channel_id": latest_alert["channel_id"],
                    "root_id": latest_alert["id"],
                    "message": rng.choice(ALERT_REPLIES),
                },
            )
            log.info("%s: replied to an alert in ~incidents", self.username)
        elif rng.random() < 0.12:
            name = rng.choice(["incidents", "incidents", "town-square", "deploys"])
            channel = next((c for c in channels if c["name"] == name), None)
            if channel:
                self.api("POST", "/posts", {"channel_id": channel["id"], "message": rng.choice(UPDATES[name])})
                log.info("%s: posted in ~%s", self.username, name)


def run(username, seed):
    rng = random.Random(seed)
    session = Session(username)
    time.sleep(rng.uniform(0, 10))
    while True:
        try:
            if not session.token:
                session.login()
                log.info("%s: signed in", username)
            session.cycle(rng)
        except urllib.error.HTTPError as exc:
            log.warning("%s: request failed: HTTP %s %s", username, exc.code, exc.reason)
            if exc.code == 401:
                session.token = None
        except (urllib.error.URLError, OSError, ValueError, KeyError) as exc:
            log.warning("%s: request failed: %s", username, exc)
        time.sleep(rng.uniform(*CYCLE_SECONDS))


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    log.info("chat clients for %s", ", ".join(USERS))
    threads = [threading.Thread(target=run, args=(user, hash(user) & 0xFFFF), daemon=True) for user in USERS]
    for thread in threads:
        thread.start()
    while True:
        time.sleep(3600)
