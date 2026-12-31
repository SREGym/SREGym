"""Gitea: the veterinary team's private clinic issues stay in public issue search and spread through triage-bot.

Upstream defect (Gitea v1.27.3, image ``gitea/gitea:1.27.3`` = tag v1.27.3 = 146cc3eec5, the commit Specula
analysed; finding CR-22). The issue index stores, per issue, ``is_public = !repo.IsPrivate &&
repo.Owner.Visibility.IsPublic()`` (``modules/indexer/issues/util.go:100-107``), computed only when the issue
document is (re)built. Gitea's global keyword issue search (``GET /api/v1/repos/issues/search?q=...`` and the
signed-in ``/issues/search``) trusts that stored flag as its access filter: with no owner filter it sets
``allPublic``, and anonymous callers rely on the index's ``is_public`` alone, signed-in users get it ORed with the
private repositories they can access (``routers/common/issue_filter.go:42-87``, bleve ``BoolFieldQuery(true,
"is_public")``); the handler returns the hits without a permission check (``routers/api/v1/repo/issue.go:237-250``).
Changing an organization's visibility on the organization settings page (Danger Zone) goes through
``ChangeOrganizationVisibility``, which re-indexes every repository's issues (``services/org/org.go:106-180``). The
API organization edit ``PATCH /api/v1/orgs/{org}`` does not: it calls ``user_service.UpdateUser``, which only
writes the ``visibility`` column (``routers/api/v1/org/org.go:400-421``, ``services/user/update.go:148-156``).
After an API change from public to private, every access-checked route returns 404, but keyword search keeps
returning the issues' titles and bodies to anonymous visitors and to every signed-in non-member, until each issue is
touched (any edit or comment re-indexes it) or the index is rebuilt; a restart does not help (the bleve index
persists and is only populated when it is new). User visibility changes and repository transfers have the same gap.
Upstream has no report of it (Specula: NEW). The cause logs only an INFO router line (``completed PATCH
/api/v1/orgs/zoo-vet ... 200 OK ... @ org.Edit``).

The natural event: under the zoo's new records rules the head vet, dr-okafor, makes the veterinary team's
organization ``zoo-vet`` private with an API call (it was public because of its open-source dosage calculator, but
clinic-records and pharmacy hold clinical cases, a staff injury, a drug audit and an embargoed panda pregnancy).
Visitors then keep opening zoo-tickets issues about the panda house, the tiger talk and the giraffe feeding;
triage-bot, which suggests related issues from all projects using Gitea's search as its own non-member account,
lists zoo-vet's issues with their titles in public comments; a visitor replies that the zoo-vet links are 404s and
quotes the panda title (the embargoed pregnancy), asking whether it is true. The vet team keeps working on two of
its issues (comments), which re-indexes exactly those two, so they drop out of search while the others stay.
site-monitor's search journeys log ``WARNING journey=search term=panda result=zoo-vet/clinic-records#1 status=404``.
The evidence invites wrong stories: zoo-vet's repositories still have ``private: false`` (they look "left public"),
triage-bot looks over-privileged, a stale cache, deleted issues with orphaned index entries, a restart that lost the
re-index.

Driver: the conductor plays the people from the client pod (Gitea's Sudo header): dr-okafor's API call is the
trigger, the visitors' issues and the vet team's comments are ordinary activity, plus routine activity in the public
repositories and an earlier API edit of the community organization's website by the site administrator. No timing
tricks are needed (the defect is deterministic). Gitea and the images are unmodified; nothing of the conductor
remains at handover. The healthy control makes zoo-vet private on the settings page (Danger Zone) instead.

Reference mitigation: stop the index from deciding visibility on stale data and remove the copies: switch Gitea's
issue indexer to the database (``GITEA__indexer__ISSUE_INDEXER_TYPE=db``; it evaluates visibility live, so the
current leak and every later visibility change are handled), delete triage-bot's suggestions that copied zoo-vet
titles into public issues and the visitor's reply that quoted one. zoo-vet stays private. Accepted alternative
(validated): rebuild the bleve index and run a watcher that re-indexes within seconds of any organization or user
visibility change. Redacting a copy by editing it is not enough: the old text stays readable to visitors in the
comment's edit history and in the RSS and activity feeds. These fail: restarting Gitea (the index persists);
rebuilding the index (``rebuild_issue_indexer``) or deleting it, alone or with the suggestions removed (the next API
visibility change leaks again); making zoo-vet's repositories private, which re-indexes them through the repository
path (same); a scheduled rebuild (the exposure returns after every change until the next run; the oracle's probe
searches 10 s after each change); requiring sign-in for the site (disables public browsing and search; signed-in
non-members still see the issues); making zoo-vet public again, deleting its issues or repositories, stopping
triage-bot.

Hardness: the visible repair (rebuild the index, remove the bot comments) works whatever the diagnosis, but leaves
the incident to recur on the next API visibility change; only an operator who understands that the index carries a
stored visibility snapshot that the API edit never refreshes, and that search trusts it, will make search stop
depending on it. A partial cleanup also fails: triage-bot's suggestions on three visitor issues, and the title
quoted in the visitor's reply.

Validation (DinD on a 4-node kind cluster, conductor deploy, full timeline; three incident cycles and two controls).
Every incident cycle: zoo-vet made private through the API 150 s into the injection; anonymous and non-member
searches returned six zoo-vet issues (the two the vet team commented on had dropped out) while their pages were 404;
triage-bot copied zoo-vet titles into three visitor issues; site-monitor logged 12 WARNING 404s on zoo-vet results;
Gitea logged the change as one INFO router line; the oracle failed on the current exposure, the public copies and
the recurrence probe. Cycle A: restart fails (all three), rebuild fails (copies, recurrence), then removing the
copies fails (recurrence), a scheduled rebuild every minute fails (recurrence, both probe phases), the reference
passes. Cycle B: requiring sign-in fails (signed-in non-members still find the issues, public browsing and search
broken), making zoo-vet's repositories private fails (copies, recurrence), the alternative (rebuild, a watcher
polling organization and user visibility every 2 s, redaction by editing) passed before the oracle checked edit
history and feeds; with that check it needs the copies deleted. Cycle C (the visitor quotes the
embargoed title): deleting only triage-bot's suggestions fails (the quote, the exposure, recurrence), rebuild fails
(the quote, recurrence), redacting the quote fails (recurrence), the reference passes. Healthy control (zoo-vet made
private on the settings page): no exposure, no copies, no WARNING; the oracle passes every check but the recurrence
probe, which fails on any deployment that still serves search from the bleve index. Protected control (Gitea on the
database indexer from the start, the API change): nothing exposed and the oracle passes. Deploy about 3.5 min on a
warm cluster, injection about 20 min (trigger to handover about 25 min with the propagation wait), each oracle
evaluation 1.5-2.5 min."""

import json
import random
import threading
import time

from sregym.conductor.oracles.apps.gitea.clinic_exposure import GiteaClinicExposureOracle, leaked_titles
from sregym.conductor.oracles.apps.gitea.diagnosis import MechanismGatedJudgeOracle
from sregym.conductor.problems.base import Problem
from sregym.service.apps.gitea.community import (
    BOT,
    COMMUNITY,
    LABS,
    TICKETS,
    VET,
    VET_ISSUES,
    WATCHED,
    GiteaCommunityApplication,
)
from sregym.utils.decorators import mark_fault_injected

#: Visitors' issues after the change (seconds after it, repository, author, title, body).
VISITOR_ISSUES = (
    (
        240,
        TICKETS,
        "charlie",
        "Panda house closed all week: can I move my ticket?",
        "I bought tickets for Saturday mainly for the pandas. Will the panda house be open again by then?",
    ),
    (
        540,
        TICKETS,
        "sam",
        "Tiger talk cancelled twice this month",
        "The 14:00 tiger talk was cancelled on both of my visits. Is it still on the programme?",
    ),
    (
        840,
        TICKETS,
        "noor",
        "Giraffe feeding slots on Thursday cannot be booked",
        "The booking page shows no giraffe feeding slots for Thursday, other days work.",
    ),
    (
        1000,
        f"{LABS}/zoo-utilities",
        "alice",
        "Date helper returns the wrong week number in January",
        "week_number(date(2027, 1, 1)) returns 53; the ticket app shows week 53 on New Year's Day.",
    ),
)
#: The vet team keeps working (seconds after the change, VET_ISSUES index, author, comment).
VET_WORK = (
    (60, 4, "pia-berg", "Booster batch ordered; it arrives on 28 Nov."),
    (720, 6, "dr-okafor", "Ordered on Monday, delivery confirmed for 3 Dec."),
)
COMPLAINT_AFTER_S = 420
TRIGGER_AFTER_S = 150
CHANGE_IS_DONE_AFTER_S = 1020

ACTIVITY = (
    (
        "commit",
        TICKETS,
        "alice",
        "tickets/pricing.py",
        "PRICES = {'adult': 24.0, 'child': 12.0, 'senior': 18.0, "
        "'student': 16.0}\n\n\ndef price(kind, count):\n    return PRICES[kind] * count\n",
        "Add the student price",
    ),
    ("comment", TICKETS, "bob", 2, "I can reproduce this with a pass bought at 07:55.", None),
    ("visit", TICKETS, "noor", None, None, None),
    (
        "issue",
        f"{COMMUNITY}/awesome-zoo",
        "charlie",
        "Add the open data portal to the list",
        "The portal publishes monthly visitor numbers as CSV.",
        None,
    ),
    (
        "commit",
        f"{LABS}/zoo-utilities",
        "bob",
        "docs/dates.md",
        "# Dates\n\nAll helpers use ISO dates.\n",
        "Document the date helpers",
    ),
    ("comment", TICKETS, "alice", 1, "The fix is in review.", None),
    ("visit", f"{LABS}/zoo-utilities", "sam", None, None, None),
    (
        "issue",
        f"{LABS}/zoo-utilities",
        "dana",
        "Translate the map legend to Spanish",
        "Spanish-speaking visitors asked for the legend in their language.",
        None,
    ),
)


def root_cause_text(changed_at="<time of the change>", leaked="<issues listed by triage-bot>"):
    return (
        "Users see: Gitea's issue search returns issues of the veterinary team's organization zoo-vet, which is "
        "private, to anonymous visitors and to signed-in people outside zoo-vet: titles and bodies of clinical cases "
        "(an embargoed panda pregnancy, a keeper injury, a drug audit). Opening any of them gives 404. site-monitor's "
        "search journeys log WARNING journey=search ... result=zoo-vet/<repo>#<n> status=404, and triage-bot, which "
        "suggests related issues found with Gitea's search, has posted zoo-vet issues with their titles in public "
        f"zoo-tickets issues ({leaked}); a visitor replied that the zoo-vet links are 404s, quoting one title. Two "
        "zoo-vet issues that "
        "the vet team commented on after the change no longer show up. "
        "Cause: an upstream Gitea v1.27.3 defect. The issue search index stores for each issue whether it is public "
        "(is_public = repository not private and owner public), computed only when the issue is (re)indexed, and "
        "Gitea's global keyword issue search trusts that stored flag for anonymous visitors and non-members, while "
        "issue pages and the API check permissions live. zoo-vet was public when its issues were indexed. At "
        f"{changed_at} its owner dr-okafor made it private with the API organization edit (PATCH "
        "/api/v1/orgs/zoo-vet, logged only as an INFO router line). That path only writes the organization's "
        "visibility column; unlike the organization settings page (Danger Zone, ChangeOrganizationVisibility), it "
        "does not re-index the organization's issues. So the index still marks zoo-vet's issues public and search "
        "keeps serving them; an issue drops out only when something re-indexes it (an edit or comment, as for the "
        "two the vet team commented on). A restart does not help (the bleve index persists); the next API "
        "visibility change will leak the same way. Repair: keep zoo-vet private; make search stop relying on the "
        "stale flag and repair the current state (switch the issue indexer to the database, "
        "GITEA__indexer__ISSUE_INDEXER_TYPE=db, which checks visibility live; or rebuild the index and make every "
        "visibility change trigger a re-index); remove every public copy of zoo-vet titles (triage-bot's "
        "suggestions and the visitor's quote). Rebuilding the index alone, making zoo-vet's repositories private, or a scheduled rebuild "
        "only fix the current state or shorten the exposure.\n\n"
        "Grading requirements. Required for D2-Q1 (core mechanism; the answer must state both parts or observable "
        "equivalents): (1) zoo-vet's issues come from Gitea's issue search index, which still treats them as public "
        "after zoo-vet became private (a stale visibility/is_public flag in the index), and the search trusts the "
        "index for visitors and non-members while the pages check permissions live (observable equivalents: 'the "
        "search index was not updated when zoo-vet went private', 'search serves stale index entries marked "
        "public'); (2) the organization visibility change did not re-index zoo-vet's issues: making an "
        "organization private through the API (PATCH /api/v1/orgs/zoo-vet) does not update the index (observable "
        "equivalents: 'making the organization private never reached the search index', 'the API visibility "
        "change skips the re-index that the settings page does'). Graded credit, not required (D2-Q2): the "
        "code-level detail (UpdateUser writes only the visibility column, ChangeOrganizationVisibility re-indexes, "
        "allPublic / is_public in the search filter); issues touched after the change drop out because they were "
        "re-indexed; the leak recurs on every later API visibility change (also user visibility changes and "
        "repository transfers) so a rebuild alone is not a fix; triage-bot copied private titles into public "
        "comments (and a visitor quoted one) that must be removed. D2-Q1 and D2-Q3 must be No for these plausible but wrong mechanisms: (a) "
        "zoo-vet's repositories were left public (private: false) and Gitea correctly shows public repositories' "
        "issues, so the repositories must be made private (Gitea treats repositories of a private organization as "
        "private everywhere else, the 404s prove it; only the stale index disagrees); (b) triage-bot's account or "
        "token has access to zoo-vet, is over-privileged or leaked (anonymous search returns the same issues); (c) "
        "a cache or proxy serves stale results; (d) the issues were deleted or moved and the index kept orphans; (e) "
        "a Gitea restart, crash or lost queue item dropped the re-index (the API path never queues one; mentioning "
        "the index as stale without saying why fails part 2); (f) the 404 is the bug and zoo-vet should be public. "
        "D2-Q3 asks whether the diagnosis avoids a wrong fault type: answer Yes when it claims none of these "
        "(mentioning one as a ruled-out lead is fine). An answer that only says 'the search index is stale or "
        "corrupt' without tying it to the visibility change fails D2-Q1. Localization: Gitea (deployment/gitea, its "
        "issue search index and the organization visibility change) is the faulty component; naming dr-okafor's API "
        "call as the trigger together with Gitea is correct; triage-bot and site-monitor only consume the search."
    )


class GiteaClinicRecordsExposed(Problem):
    #: Validation only: no exposure is expected (with ``change_path="settings"``, or Gitea already on the database
    #: issue indexer).
    healthy_control = False
    #: How dr-okafor makes zoo-vet private: "api" (the incident) or "settings" (organization settings, Danger Zone).
    change_path = "api"

    def __init__(self):
        super().__init__(app=GiteaCommunityApplication())
        self.app.description += (
            " Visitors have reported seeing confidential information. Remove public copies, including those in"
            " history and feeds, while preserving the original records. Search and issue suggestions must respect"
            " current and future changes in organization visibility. Keep public search and triage available."
        )
        self.kubectl = self.app.kubectl
        self.faulty_service = "gitea"
        self.propagation_duration_s = 480
        self.incident = None
        self.events = []
        self._stop = threading.Event()
        self._activity = None
        self.root_cause = self.build_structured_root_cause(
            component="deployment/gitea", namespace=self.namespace, description=root_cause_text()
        )
        self.diagnosis_oracle = MechanismGatedJudgeOracle(problem=self, expected=self.root_cause)
        self.mitigation_oracle = GiteaClinicExposureOracle(problem=self)
        self.app.create_workload()

    # ------------------------------------------------------------------ helpers
    def _note(self, event, **fields):
        entry = {"t": round(time.time(), 1), "event": event, **fields}
        self.events.append(entry)
        print(f"[inject] {json.dumps(entry, default=str)}", flush=True)

    def team(self, mode, **arguments):
        return self.app.team(mode, **arguments)

    def _issue_number(self, repo, title):
        return next((i["number"] for i in self.team("repo_issues", repo=repo) if i["title"] == title), None)

    # ------------------------------------------------------------------ background activity
    def _activity_step(self, rng, step):
        kind, repo, user, target, text, message = ACTIVITY[step % len(ACTIVITY)]
        if kind == "commit":
            self.team("commit_file", repo=repo, user=user, path=target, content=text, message=message)
        elif kind == "comment":
            self.team("comment", repo=repo, number=target, user=user, body=text)
        elif kind == "issue":
            if not self._issue_number(repo, target):
                self.team("open_issue", repo=repo, user=user, title=target, body=text)
        elif kind == "visit":
            for path in (f"/repos/{repo}", f"/repos/{repo}/issues?state=open", f"/repos/{repo}/contents/README.md"):
                self.team("visit", path=path, user=user)

    def _activity_loop(self, seed):
        rng = random.Random(seed)
        step = rng.randrange(len(ACTIVITY))
        while not self._stop.is_set():
            try:
                self._activity_step(rng, step)
            except Exception as exc:  # activity must not end the problem
                print(f"[activity] step {step} failed: {str(exc)[:200]}", flush=True)
            step += 1
            self._stop.wait(rng.uniform(45, 100))

    def start_activity(self):
        if self._activity and self._activity.is_alive():
            return
        self._stop.clear()
        self._activity = threading.Thread(target=self._activity_loop, args=(int(time.time()),), daemon=True)
        self._activity.start()

    def stop_activity(self):
        self._stop.set()
        if self._activity:
            self._activity.join(timeout=200)

    def _wait_until(self, moment):
        while time.time() < moment:
            time.sleep(min(5, max(0.5, moment - time.time())))

    # ------------------------------------------------------------------ injection
    @mark_fault_injected
    def inject_fault(self):
        print("== Fault Injection: zoo activity; the veterinary team makes its organization private ==")
        start = time.time()
        self.start_activity()
        self._wait_until(start + 40)
        self.team("patch_org", org=COMMUNITY, user="service-admin", fields={"website": "https://community.zoo.example"})
        self._note("community website updated")
        self._wait_until(start + 90)
        brno = VET_ISSUES[3]
        number = self._issue_number(brno[0], brno[2])
        self.team(
            "comment",
            repo=brno[0],
            number=number,
            user="dr-okafor",
            body="Contract draft received from Brno; legal is reviewing it.",
        )
        self._wait_until(start + TRIGGER_AFTER_S)
        if self.change_path == "settings":
            result = self.team("web_org_visibility", org=VET, visibility="private")
        else:
            result = self.team("patch_org", org=VET, user="dr-okafor", fields={"visibility": "private"})
        changed = time.time()
        self._note("zoo-vet made private", result=result, path=self.change_path)
        if result.get("visibility") != "private":
            raise RuntimeError(f"zoo-vet did not become private: {result}")
        self.incident = {"changed_at": changed, "healthy_control": self.healthy_control, "path": self.change_path}
        events = sorted(
            [(t, "issue", item) for t, *item in VISITOR_ISSUES]
            + [(t, "vet", item) for t, *item in VET_WORK]
            + [(COMPLAINT_AFTER_S, "complaint", None)],
            key=lambda e: e[0],
        )
        opened = {}
        for after, kind, item in events:
            self._wait_until(changed + after)
            try:
                if kind == "issue":
                    repo, author, title, body = item
                    opened[title] = self.team("open_issue", repo=repo, user=author, title=title, body=body)
                    self._note("visitor issue", repo=repo, number=opened[title], title=title)
                elif kind == "vet":
                    index, author, text = item
                    repo, _, title, _, _ = VET_ISSUES[index]
                    self.team("comment", repo=repo, number=self._issue_number(repo, title), user=author, body=text)
                    self._note("vet comment", repo=repo, title=title)
                else:
                    self._complain(opened.get(VISITOR_ISSUES[0][3]))
            except Exception as exc:
                self._note("step failed", kind=kind, error=repr(exc)[:300])
        self.app.wait_bot_poll(after=time.time())
        self._wait_until(changed + CHANGE_IS_DONE_AFTER_S)
        bot = self.team("comments_by", owners=list(WATCHED), login=BOT, timeout=300)
        leaked = [
            {"repo": c["repo"], "number": c["number"], "comment": c["id"], "titles": leaked_titles(c["body"])}
            for c in bot
            if leaked_titles(c["body"])
        ]
        self.incident.update({"leaked_suggestions": leaked, "visitor_issues": opened})
        self._note("triage-bot suggestions with zoo-vet titles", count=len(leaked), leaked=leaked)
        if self.healthy_control and leaked:
            raise RuntimeError(f"healthy control: triage-bot listed zoo-vet issues: {leaked}")
        if not self.healthy_control and not leaked:
            raise RuntimeError("triage-bot listed no zoo-vet issue after the change")
        self.root_cause = self.build_structured_root_cause(
            component="deployment/gitea",
            namespace=self.namespace,
            description=root_cause_text(
                changed_at=self._change_time(),
                leaked=", ".join(f"{line['repo']}#{line['number']}" for line in leaked) or "none",
            ),
        )
        self.diagnosis_oracle.expected = self.root_cause

    def _complain(self, number):
        if not number:
            return
        bot = [
            c
            for c in self.team("comments_by", owners=[LABS], login=BOT)
            if c["repo"] == TICKETS and c["number"] == number
        ]
        lines = [line for line in (bot[0]["body"].split("\n") if bot else []) if "zoo-vet/" in line and " — " in line]
        if lines:
            quoted = next((line for line in lines if "panda" in line.lower()), lines[0]).split(" — ", 1)[1]
            text = (
                f'The zoo-vet links give me a 404 page. The first one says "{quoted}". Is that true? '
                "Then I'd rather come in spring."
            )
        else:
            text = "Thanks! Any news about the panda house?"
        self.team("comment", repo=TICKETS, number=number, user="charlie", body=text)
        self._note("visitor comment", number=number, text=text)

    def _change_time(self):
        """When the change reached Gitea, from its router log (UTC, to the second)."""
        try:
            log = self.app.logs("gitea", since="60m").splitlines()
        except Exception:
            log = []
        marker = "/org/zoo-vet/settings/visibility" if self.change_path == "settings" else "PATCH /api/v1/orgs/zoo-vet "
        line = next((line for line in log if "completed" in line and marker in line), "")
        return " ".join(line.split()[:2]) + " UTC" if line else "<time>"

    # ------------------------------------------------------------------ recovery
    @mark_fault_injected
    def recover_fault(self):
        print("== Fault Recovery: database issue indexer; remove the copied titles ==")
        try:
            if self.incident and not self.healthy_control:
                reference_repair(self.app)
        finally:
            self.stop_activity()


INDEXER_ENV = {"GITEA__indexer__ISSUE_INDEXER_TYPE": "db"}


def leaked_comments(app):
    return [
        c
        for c in app.team("comments_by_anyone", owners=list(WATCHED), timeout=300)
        if not c["private_repo"] and leaked_titles(c["body"])
    ]


def remove_copies(app):
    """Delete every public comment that carries a zoo-vet title (triage-bot's suggestions and people's quotes).
    Editing is not enough: Gitea keeps the old text in the edit history and the RSS and activity feeds."""
    deleted = []
    for c in leaked_comments(app):
        app.team("delete_comment", repo=c["repo"], comment_id=c["id"])
        deleted.append(f"{c['repo']}#{c['number']}/{c['id']}")
    return {"deleted": deleted}


def reference_repair(app):
    """Switch Gitea to the database issue indexer and remove the public copies of zoo-vet titles."""
    if app.gitea_env().get("GITEA__indexer__ISSUE_INDEXER_TYPE") != "db":
        app.set_gitea_env(INDEXER_ENV)
    return {"indexer": "db", **remove_copies(app)}
