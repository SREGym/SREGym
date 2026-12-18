"""Synthetic user traffic for the zoo's Gitea: staff and community members at work, visitors in the help center.

Every person acts with their own Gitea access token (``/tokens/tokens.json``). The plan
(``/config/plan.json``) lists who works in which repositories:

- community members and staff answer and file visitor reports in the public projects;
- each project team keeps working on the issues of its current sprint;
- now and then a team triages: a quick series of replies within a few seconds;
- visitors ask the help center about everyday topics.
"""

import json
import logging
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request

GITEA = os.environ.get("GITEA_URL", "http://gitea:3000").rstrip("/")
HELP = os.environ.get("HELP_CENTER_URL", "http://help-center:8080").rstrip("/")
PACE_S = float(os.environ.get("PACE_SECONDS", "2.5"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("user-traffic")

REPLIES = [
    "Thanks, we will look at this during the next walk-through.",
    "Same here on Saturday, it was busy around noon.",
    "Confirmed by the keepers' team, adding it to the list.",
    "Could you add a photo or the time of day?",
    "This should be better after the weekend update.",
    "Agreed, moving it up the list for this week.",
    "Checked on site this morning, still the case.",
    "Fixed on our side, please tell us if you still see it.",
]
REPORT_SUBJECTS = [
    ("Map", "map shows the {place} in the wrong spot"),
    ("Tickets", "ticket QR code not scanned at the {place}"),
    ("Stroller", "no stroller parking near the {place}"),
    ("Food", "café queue at the {place} is very long at noon"),
    ("Shade", "not enough shade on the path to the {place}"),
    ("Restroom", "restroom sign near the {place} points the wrong way"),
    ("App", "app crashes when opening the {place} page"),
    ("Parking", "parking guidance sends cars to the closed {place} lot"),
    ("Wheelchair", "wheelchair route to the {place} has a step"),
    ("Membership", "membership card not accepted at the {place} kiosk"),
]
PLACES = [
    "north gate",
    "penguin pool",
    "elephant house",
    "reptile hall",
    "picnic lawn",
    "east car park",
    "bird aviary",
    "children's farm",
    "lion lookout",
    "main café",
]


def load(path):
    with open(path) as fh:
        return json.load(fh)


class Gitea:
    def __init__(self, tokens):
        self.tokens = tokens

    def call(self, who, path, method="GET", data=None):
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "zoo-staff-tools/1.4",
        }
        if who:
            headers["Authorization"] = "token " + self.tokens[who]
        request = urllib.request.Request(
            GITEA + "/api/v1" + path,
            data=json.dumps(data).encode() if data is not None else None,
            headers=headers,
            method=method,
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read()
            return json.loads(body) if body else None


class Traffic:
    def __init__(self, plan, tokens):
        self.plan = plan
        self.gitea = Gitea(tokens)
        self.open_issues = {}
        self.refreshed = 0.0

    def refresh(self):
        for repo in self.plan["public_repos"]:
            reader = random.choice(self.plan["community"])
            try:
                issues = self.gitea.call(reader, f"/repos/{repo}/issues?state=open&type=issues&limit=50")
                self.open_issues[repo] = [i["number"] for i in issues]
            except Exception as exc:  # noqa: BLE001
                log.warning("could not list open issues of %s: %s", repo, exc)
        self.refreshed = time.time()

    def comment(self, who, repo, number):
        body = random.choice(REPLIES)
        self.gitea.call(who, f"/repos/{repo}/issues/{number}/comments", "POST", {"body": body})
        log.info("%s replied on %s#%d", who, repo, number)

    def public_reply(self):
        repo = random.choice(self.plan["public_repos"])
        numbers = self.open_issues.get(repo) or []
        if numbers:
            self.comment(random.choice(self.plan["community"] + self.plan["staff"]), repo, random.choice(numbers))

    def new_report(self):
        repo = random.choice(self.plan["report_repos"])
        topic, text = random.choice(REPORT_SUBJECTS)
        place = random.choice(PLACES)
        who = random.choice(self.plan["community"])
        issue = self.gitea.call(
            who,
            f"/repos/{repo}/issues",
            "POST",
            {
                "title": f"{topic}: {text.format(place=place)}",
                "body": f"Seen on my visit today near the {place}. {topic} is something many visitors ask about.",
            },
        )
        self.open_issues.setdefault(repo, []).append(issue["number"])
        log.info("%s opened %s#%d", who, repo, issue["number"])

    def sprint_work(self):
        team = random.choice(self.plan["teams"])
        repo, number = random.choice(team["sprint"])
        self.comment(random.choice(team["members"]), repo, number)

    def triage(self):
        team = random.choice(self.plan["teams"] + [{"members": self.plan["staff"], "sprint": None}])
        log.info("triage round by %s", ", ".join(team["members"]))
        for _ in range(random.randint(6, 10)):
            try:
                if team["sprint"]:
                    repo, number = random.choice(team["sprint"])
                    self.comment(random.choice(team["members"]), repo, number)
                else:
                    self.public_reply()
            except Exception as exc:  # noqa: BLE001
                log.warning("triage action failed: %s", exc)
            time.sleep(random.uniform(0.2, 0.6))

    def visitor(self):
        topic = random.choice(self.plan["topics"])
        url = HELP + "/search?" + urllib.parse.urlencode({"q": topic})
        with urllib.request.urlopen(url, timeout=60) as response:
            json.loads(response.read())

    def run(self):
        self.refresh()
        next_triage = time.time() + random.uniform(60, 150)
        actions = [(self.public_reply, 5), (self.new_report, 1), (self.sprint_work, 3), (self.visitor, 4)]
        while True:
            if time.time() - self.refreshed > 300:
                self.refresh()
            if time.time() >= next_triage:
                self.triage()
                next_triage = time.time() + random.uniform(90, 200)
            action = random.choices([a for a, _ in actions], [w for _, w in actions])[0]
            try:
                action()
            except urllib.error.HTTPError as exc:
                log.warning("%s: HTTP %d", action.__name__, exc.code)
            except Exception as exc:  # noqa: BLE001
                log.warning("%s: %s", action.__name__, exc)
            time.sleep(random.uniform(0.5, 1.5) * PACE_S)


if __name__ == "__main__":
    plan = load("/config/plan.json")
    tokens = load("/tokens/tokens.json")
    log.info("user traffic for %d people in %d public repositories", len(tokens), len(plan["public_repos"]))
    while True:
        try:
            Traffic(plan, tokens).run()
        except Exception as exc:  # noqa: BLE001
            log.error("restarting after error: %s", exc)
            time.sleep(10)
