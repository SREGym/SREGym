"""Operations team on Mattermost: seed data and the team members' own actions.

Executed in the application-client pod after ``components/http_client.py`` (``Client``).
Every action uses the public REST API as the acting user.
"""

import json
import threading
import time
import urllib.error
import urllib.request

TEAM = "operations"
ADMIN = "admin"
PEOPLE = (
    ("ana", "Ana", "Ruiz"),
    ("ben", "Ben", "Okafor"),
    ("chen", "Chen", "Wei"),
    ("dana", "Dana", "Kim"),
    ("eli", "Eli", "Novak"),
    ("frank", "Frank", "Moreau"),
)
BOT = ("incident-bot", "Incident Bot", "Posts Alertmanager notifications to ~incidents and keeps its header current")
CHANNELS = (
    ("incidents", "Incidents", "Active incidents, alerts and the incident commander's updates"),
    ("deploys", "Deploys", "Release and deploy announcements"),
)
#: Channel memberships besides the team's default channels.
MEMBERS = {
    "incidents": ("ana", "ben", "chen", "dana", "eli"),
    "deploys": ("ana", "ben", "chen", "dana", "eli", "frank"),
}
BOT_URL = "http://incident-bot:8080/alertmanager"

HISTORY = (
    ("town-square", "dana", "Reminder: on-call handover is at 18:00 UTC this week.", None),
    ("town-square", "frank", "Quarterly reliability review moved to Thursday.", None),
    ("deploys", "chen", "checkout-api 2026.11.2 rolled out to eu-west and us-east.", None),
    ("deploys", "eli", "payments-worker 4.18.0 canary at 10%.", None),
    (
        "incidents",
        "incident-bot",
        ":rotating_light: **[FIRING:1] HighLatencyP99**\n- checkout-api p99 above 1.5s (service=checkout-api, severity=warning)",
        "alert",
    ),
    ("incidents", "ben", "ack, looking", "reply"),
    ("incidents", "ana", "It was the cache warm-up after the deploy, latency is back to normal.", "reply"),
    (
        "incidents",
        "incident-bot",
        ":white_check_mark: **[RESOLVED:1] HighLatencyP99**\n- checkout-api p99 above 1.5s (service=checkout-api, severity=warning)",
        None,
    ),
    ("incidents", "dana", "Postmortem for last week's DNS incident is in the wiki.", None),
    ("incidents", "chen", "Thanks, added the action items to the board.", "reply-last"),
    ("town-square", "ana", "Welcome to the new on-call rotation, everyone!", None),
    ("deploys", "dana", "Freeze for the payments schema change starts Friday.", None),
)


def _request(base, method, path, body=None, token=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(base + "/api/v4" + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read()
            return (json.loads(raw) if raw else None), response.headers
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:500]
        raise RuntimeError(f"{method} {path}: HTTP {exc.code}: {detail}") from None


class Team:
    def __init__(self, c):
        self.c = c
        self.base = c.base
        self.tokens = {}
        self._team = None
        self._channels = {}

    def login(self, username):
        if username not in self.tokens:
            _, headers = _request(
                self.base, "POST", "/users/login", {"login_id": username, "password": self.c.password}
            )
            self.tokens[username] = headers["Token"]
        return self.tokens[username]

    def api(self, username, method, path, body=None, timeout=60):
        return _request(self.base, method, path, body, self.login(username), timeout)[0]

    def team(self):
        if not self._team:
            self._team = self.api(ADMIN, "GET", f"/teams/name/{TEAM}")
        return self._team

    def channel(self, name):
        if name not in self._channels:
            self._channels[name] = self.api(ADMIN, "GET", f"/teams/{self.team()['id']}/channels/name/{name}")
        return self._channels[name]

    def user(self, username):
        return self.api(ADMIN, "GET", f"/users/username/{username}")

    # ------------------------------------------------------------------ the users' own actions
    def post(self, user, channel, message, root_id="", timeout=60):
        body = {"channel_id": self.channel(channel)["id"], "message": message, "root_id": root_id or ""}
        if user == BOT[0]:
            post = _request(self.base, "POST", "/posts", body, self.c.bot_token, timeout)[0]
        else:
            post = self.api(user, "POST", "/posts", body, timeout)
        return {"id": post["id"], "create_at": post["create_at"], "channel": channel, "user": user}

    def join(self, user, channel):
        uid = self.api(user, "GET", "/users/me")["id"]
        self.api(user, "POST", f"/channels/{self.channel(channel)['id']}/members", {"user_id": uid})
        return {"joined": channel, "user": user}

    def view(self, user, channel):
        out = self.api(user, "POST", "/channels/members/me/view", {"channel_id": self.channel(channel)["id"]})
        return {"viewed": channel, "user": user, "times": (out or {}).get("last_viewed_at_times")}

    def member(self, user, channel):
        uid = self.user(user)["id"]
        return self.api(ADMIN, "GET", f"/channels/{self.channel(channel)['id']}/members/{uid}")

    def unread(self, user, channel):
        uid = self.user(user)["id"]
        return self.api(ADMIN, "GET", f"/users/{uid}/channels/{self.channel(channel)['id']}/unread")

    def channel_state(self, channel):
        """What clients see for the channel (the server's channel cache)."""
        self._channels.pop(channel, None)
        ch = self.api(ADMIN, "GET", f"/channels/{self.channel(channel)['id']}")
        return {
            k: ch.get(k)
            for k in ("id", "header", "total_msg_count", "total_msg_count_root", "last_post_at", "last_root_post_at")
        }

    def set_header(self, user, channel, header):
        """What the web app does when a member edits a channel header (PUT with the channel it loaded)."""
        current = self.api(user, "GET", f"/channels/{self.channel(channel)['id']}")
        current["header"] = header
        updated = self.api(user, "PUT", f"/channels/{current['id']}", current)
        return {"header": updated.get("header"), "channel": channel, "user": user}

    def invalidate_caches(self):
        """System Console > Web Server > Purge All Caches."""
        self.api(ADMIN, "POST", "/caches/invalidate")
        return {"invalidated": True}

    def latest_posts(self, channel, user=ADMIN, count=20):
        out = self.api(user, "GET", f"/channels/{self.channel(channel)['id']}/posts?per_page={int(count)}")
        posts = [out["posts"][pid] for pid in out["order"]]
        return [{k: p.get(k) for k in ("id", "user_id", "create_at", "root_id", "type", "message")} for p in posts]

    def alerts(self, notifications, stagger=0.05, timeout=90, posts=(), retries=6):
        """Deliver Alertmanager notifications to the bot, as Alertmanager does: concurrently, one per group.

        ``posts`` are messages the responders send at the same time (each with a ``delay`` in seconds).
        """
        results = [None] * len(notifications)
        chatter = [None] * len(posts)
        for post in posts:
            self.login(post["user"])
        self.channel("incidents")

        def say(index, post):
            time.sleep(post.get("delay", 0))
            try:
                chatter[index] = self.post(post["user"], post.get("channel", "incidents"), post["message"])
            except RuntimeError as exc:
                chatter[index] = {"error": str(exc)[:300]}

        def send(index, payload):
            req = urllib.request.Request(
                BOT_URL,
                data=json.dumps(payload).encode(),
                method="POST",
                headers={"Content-Type": "application/json", "User-Agent": "Alertmanager/0.28.1"},
            )
            started = time.time()
            for attempt in range(retries):
                try:
                    with urllib.request.urlopen(req, timeout=timeout) as response:
                        results[index] = {
                            "status": response.status,
                            "attempts": attempt + 1,
                            "seconds": round(time.time() - started, 3),
                        }
                        return
                except urllib.error.HTTPError as exc:
                    results[index] = {"status": exc.code, "attempts": attempt + 1}
                except (urllib.error.URLError, OSError) as exc:
                    results[index] = {"error": str(exc)[:200], "attempts": attempt + 1}
                if attempt + 1 < retries:
                    time.sleep(5 * (attempt + 1))

        threads = [threading.Thread(target=say, args=(index, post)) for index, post in enumerate(posts)]
        for thread in threads:
            thread.start()
        for index, payload in enumerate(notifications):
            thread = threading.Thread(target=send, args=(index, payload))
            thread.start()
            threads.append(thread)
            time.sleep(stagger)
        for thread in threads:
            thread.join()
        return {"deliveries": results, "posts": chatter} if posts else results


def seed(c):
    team = Team(c)
    _request(
        c.base,
        "POST",
        "/users",
        {
            "email": "admin@example.com",
            "username": ADMIN,
            "password": c.password,
            "first_name": "Platform",
            "last_name": "Admin",
        },
    )
    t = team.api(ADMIN, "POST", "/teams", {"name": TEAM, "display_name": "Operations", "type": "O"})
    team._team = t
    ids = {}
    admin = team.api(ADMIN, "GET", "/users/me")
    team.api(ADMIN, "POST", f"/teams/{t['id']}/members", {"team_id": t["id"], "user_id": admin["id"]})
    for username, first, last in PEOPLE:
        user = team.api(
            ADMIN,
            "POST",
            "/users",
            {
                "email": f"{username}@example.com",
                "username": username,
                "password": c.password,
                "first_name": first,
                "last_name": last,
            },
        )
        team.api(ADMIN, "POST", f"/teams/{t['id']}/members", {"team_id": t["id"], "user_id": user["id"]})
        ids[username] = user["id"]
    bot = team.api(ADMIN, "POST", "/bots", {"username": BOT[0], "display_name": BOT[1], "description": BOT[2]})
    token = team.api(ADMIN, "POST", f"/users/{bot['user_id']}/tokens", {"description": "alertmanager receiver"})
    c.bot_token = token["token"]
    team.api(ADMIN, "POST", f"/teams/{t['id']}/members", {"team_id": t["id"], "user_id": bot["user_id"]})
    for name, display, purpose in CHANNELS:
        channel = team.api(
            ADMIN,
            "POST",
            "/channels",
            {"team_id": t["id"], "name": name, "display_name": display, "purpose": purpose, "type": "O"},
        )
        team._channels[name] = channel
        for username in MEMBERS[name]:
            team.api(ADMIN, "POST", f"/channels/{channel['id']}/members", {"user_id": ids[username]})
    team.api(ADMIN, "POST", f"/channels/{team.channel('incidents')['id']}/members", {"user_id": bot["user_id"]})
    last_root, last_alert = {}, None
    for channel, user, message, kind in HISTORY:
        root = ""
        if kind == "reply":
            root = last_alert
        elif kind == "reply-last":
            root = last_root[channel]
        post = team.post(user, channel, message, root)
        if not root:
            last_root[channel] = post["id"]
        if kind == "alert":
            last_alert = post["id"]
        time.sleep(0.3)
    for username, _, _ in PEOPLE:
        mine = team.api(username, "GET", f"/users/me/teams/{t['id']}/channels")
        for channel in mine:
            team.api(username, "POST", "/channels/members/me/view", {"channel_id": channel["id"]})
    return {
        "team": t["id"],
        "users": ids,
        "bot_user": bot["user_id"],
        "bot_token": token["token"],
        "channels": {name: team.channel(name)["id"] for name in ("incidents", "deploys", "town-square", "off-topic")},
    }


def workflow(c, mode, token=None, **arguments):
    c.bot_token = arguments.pop("bot_token", None)
    if mode == "seed":
        return seed(c)
    team = Team(c)
    if mode == "probe":
        me = team.api(ADMIN, "GET", "/users/me")
        channel = team.channel("incidents")
        return {"admin": me["username"], "incidents": channel["id"], "token": token}
    if mode == "act":
        results = []
        for step in arguments["steps"]:
            step = dict(step)
            name = step.pop("action")
            if name == "sleep":
                time.sleep(step["seconds"])
                results.append(None)
                continue
            try:
                results.append(getattr(team, name)(**step))
            except RuntimeError as exc:
                results.append({"error": str(exc)[:500]})
        return results
    raise ValueError(f"unknown mode {mode}")
