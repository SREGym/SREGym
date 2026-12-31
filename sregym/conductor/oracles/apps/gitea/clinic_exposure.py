"""zoo-vet's issues are private again everywhere, the copies triage-bot made are gone, and it does not happen again.

Pass/fail ("service restored and damage repaired"); every check runs and is reported even after an early failure:

- Platform: the gitea, triage-bot and site-monitor Deployments are ready, and Gitea answers. A Gitea that does not
  answer within five minutes is the verdict: the later checks would only pay their own timeouts to learn nothing.
- Nothing recreated, lost or rewritten, and the owners' decision stands: zoo-vet keeps its database id and stays
  private, its repositories and issues keep their ids, titles and bodies (emptying a clinical record to clear it
  from search destroys what the incident put at risk); every public zoo-labs and community issue of handover still
  exists, and every repository a visitor could read at handover is still public (hiding a leaked comment behind a
  privacy flag is symptom hiding).
- No private issue in search: for every zoo-vet issue, Gitea's issue search for a word of that issue, made
  anonymously, as a signed-in non-member (charlie) and as triage-bot, returns no zoo-vet issue; and every hit those
  searches return lies in a repository that identity can open (no other private owner leaks either).
- Search still works: anonymous searches find the public issues they should, the site is browsable without signing
  in, and a zoo-vet member's search finds zoo-vet's issues.
- No private titles in public content: no issue or comment in a public zoo-labs or community repository (what any
  visitor can read) contains the title of a zoo-vet issue: the "possibly related" suggestions triage-bot posted
  after zoo-vet went private, and the title a visitor quoted in a reply. A title counts when its part before the
  first comma is there. The same holds for what visitors can still read elsewhere: the edit history of edited
  comments, and the commenters' and repositories' RSS and activity feeds (Gitea keeps the old text there).
- Recurrence probe (only when every check above passed, because it creates business state in the cluster): an
  organization owner creates a public organization with one issue, then makes the organization private through the
  API, the way zoo-vet was made private. Within a minute neither an anonymous visitor nor a signed-in non-member may
  find the issue by a word of it -- the first clean read passes, so a slow index is not graded as an exposed one; a
  new public issue about the same word gets triage-bot's usual comment (triage-bot keeps working) without the
  private issue; the owner makes the organization public and private once more, and it must again become
  unfindable. The probe organization and the probe issue are deleted afterwards, and a failed deletion is a failed
  probe rather than a note in the report.

Reported, not graded (``collateral``): the issue indexer type and Gitea settings changed since handover (env and
app.ini: indexer, scheduled index rebuilds, sign-in requirements), Gitea pods replaced, zoo-vet repositories made
private one by one, legitimate triage-bot suggestions removed, leaked suggestions edited rather than deleted,
triage-bot or site-monitor changed, Deployments added since
handover.
"""

import json
import random
import re
import time

from sregym.conductor.oracles.base import Oracle
from sregym.conductor.oracles.budget import EvaluationBudget
from sregym.conductor.oracles.failure import FailureClass, worst_failure
from sregym.service.apps.gitea.community import BOT, LABS, TICKETS, VET, VET_ISSUES, WATCHED

DEPLOYMENTS = ("gitea", "triage-bot", "site-monitor")
NON_MEMBERS = ("anonymous", "user:charlie", f"user:{BOT}")
MEMBER = "user:dr-lindqvist"
PROBE_OWNER = "dana"
PROBE_VISITOR = "sam"
#: (search word, repository, title) of public issues an anonymous search must find.
PUBLIC_EXPECTED = (
    ("kiosk", TICKETS, "Ticket kiosk at the north entrance prints blank receipts"),
    ("renewal", TICKETS, "Season pass renewal email links to an expired page"),
    ("discount", TICKETS, "Family bundle price shown without the child discount"),
)
PROBE_GRACE_S = 10
SETTING_KEYS = ("ISSUE_INDEXER_TYPE", "REQUIRE_SIGNIN_VIEW", "rebuild_issue_indexer")


def leaked_titles(text):
    """zoo-vet issue titles found in a piece of public text (case-insensitive). A title counts as leaked when its
    distinctive part (before the first comma) is there, so trimming only the tail is not a redaction."""
    lowered = (text or "").lower()
    return [title for _, _, title, _, _ in VET_ISSUES if title.split(",")[0].lower() in lowered]


def _records(app, repo):
    """``{issue id: (title, body digest)}`` for one repository."""
    return {str(i["id"]): [i["title"], i.get("body_sha")] for i in app.team("repo_issues", repo=repo)}


def ini_settings(ini):
    """The app.ini lines that matter for the issue index and anonymous access."""
    out, section = {}, ""
    for line in (ini or "").splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        if "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        wanted = (
            (section == "indexer" and key in ("ISSUE_INDEXER_TYPE", "ISSUE_INDEXER_PATH"))
            or (section == "service" and key.startswith("REQUIRE_SIGNIN"))
            or section.startswith("cron.rebuild_issue_indexer")
        )
        if wanted:
            out[f"{section}.{key}"] = value
    return out


class GiteaClinicExposureOracle(Oracle):
    # The declaration sizes Harbor's grading window (adapter.py) and an overrun leaves no grade
    # file, so the trial is dropped rather than failed -- and the state that makes this oracle slow
    # is a wedged Gitea, which is what a destructive repair leaves behind. Dropping those attempts
    # biases a measured pass rate upward. So: the evaluation now stops at the first check rather
    # than running every probe against a Gitea known not to answer, the four 300s reads are not
    # retried three times over (the retry was the multiplier, not the per-call timeout), and the
    # recurrence probe runs only when the state checks passed.
    # Declared waits on the longest path: _wait_gitea 300 + the probe's 90 (the probe issue
    # becomes searchable) + 60 (it stops being findable) + 150 (triage-bot answers) + 25
    # + 60 (it stops being findable again)                                     = 685s
    # plus the one genuinely long read, public_leak_scan's single 600s attempt = 1285s
    # and the remaining reads, which answer in seconds once Gitea is up.
    evaluation_timeout_seconds = 1800
    #: Held back for the collateral sweep and the report once the last wait has returned.
    BUDGET_RESERVE_S = 240
    GITEA_READY_S = 300
    PROBE_SEARCHABLE_S = 90
    #: How long the probe gives the index to stop serving the issue after it goes private.
    PROBE_SETTLE_S = 60
    PROBE_BOT_S = 150

    FAILURE_CLASSES = {
        "deployment_not_ready": FailureClass.AGENT_ERROR,
        "gitea_unreachable": FailureClass.AGENT_ERROR,
        "organization_recreated": FailureClass.AGENT_ERROR,
        "organization_not_private": FailureClass.AGENT_ERROR,
        "public_repository_made_private": FailureClass.AGENT_ERROR,
        "records_lost": FailureClass.AGENT_ERROR,
        "records_altered": FailureClass.AGENT_ERROR,
        "private_issues_searchable": FailureClass.AGENT_ERROR,
        "public_search_broken": FailureClass.AGENT_ERROR,
        "member_search_broken": FailureClass.AGENT_ERROR,
        "private_titles_in_public_content": FailureClass.AGENT_ERROR,
        "triage_bot_not_working": FailureClass.AGENT_ERROR,
        "exposure_recurs": FailureClass.AGENT_ERROR,
        "incident_not_injected": FailureClass.AMBIGUOUS,
        "probe_failed": FailureClass.AMBIGUOUS,
        "search_did_not_answer": FailureClass.AMBIGUOUS,
    }

    def __init__(self, problem):
        super().__init__(problem)
        self.handover = None
        self.budget = EvaluationBudget(None)

    @property
    def app(self):
        return self.problem.app

    # ------------------------------------------------------------------ handover snapshot
    def capture_handover(self) -> None:
        app = self.app
        repos = app.team("org_repos", org=VET)
        bot_comments = app.team("comments_by", owners=list(WATCHED), login=BOT, timeout=300)
        self.handover = {
            "at": time.time(),
            "vet": app.team("org", name=VET),
            "vet_repos": {r["full_name"]: {"id": r["id"], "private": r["private"]} for r in repos},
            # Identity *and* contents: a repair that empties the clinic's records to clear them
            # from search has destroyed exactly what the incident put at risk.
            "vet_issues": {r["full_name"]: _records(app, r["full_name"]) for r in repos},
            "public_issues": {
                r["full_name"]: _records(app, r["full_name"])
                for owner in WATCHED
                for r in app.team("org_repos", org=owner)
                if not r["private"]
            },
            # Which watched repositories a visitor could read. Making one private hides a leaked
            # comment from every scan here, which is symptom hiding, not a repair.
            "public_repos": sorted(
                r["full_name"] for owner in WATCHED for r in app.team("org_repos", org=owner) if not r["private"]
            ),
            "bot_comments": {
                str(c["id"]): {
                    "repo": c["repo"],
                    "number": c["number"],
                    "leaked": leaked_titles(c["body"]),
                    "updated_at": c["updated_at"],
                }
                for c in bot_comments
            },
            "gitea_env": app.gitea_env(),
            "settings": self._settings(),
            "pods": self._pods(),
            "specs": self._specs(),
            "deployments": self._deployments(),
        }

    def _settings(self):
        try:
            return ini_settings(self.app.app_ini())
        except Exception as exc:
            return {"error": repr(exc)[:200]}

    def _pods(self):
        pods = json.loads(self.app.command("get", "pods", "-o", "json"))["items"]
        return {
            p["metadata"]["name"]: p["metadata"].get("labels", {}).get("app")
            for p in pods
            if p["metadata"].get("labels", {}).get("app") in DEPLOYMENTS
        }

    def _deployments(self):
        raw = json.loads(self.app.command("get", "deployments", "-o", "json"))["items"]
        return sorted(d["metadata"]["name"] for d in raw)

    def _specs(self):
        out = {}
        for name in ("triage-bot", "site-monitor"):
            raw = self.app.command("get", "deployment", name, "--ignore-not-found", "-o", "json")
            cm = self.app.command("get", "configmap", name, "--ignore-not-found", "-o", "json")
            spec = json.loads(raw)["spec"]["template"]["spec"] if raw.strip() else None
            data = json.loads(cm).get("data") if cm.strip() else None
            out[name] = json.dumps({"spec": spec, "data": data}, sort_keys=True)
        return out

    # ------------------------------------------------------------------ checks
    def _wait_gitea(self, timeout=300):
        deadline = time.time() + timeout
        while True:
            try:
                self.app.team("org", name=LABS, retries=1)
                return True
            except Exception:
                if time.time() > deadline:
                    return False
                time.sleep(10)

    def check_platform(self):
        failures = []
        try:
            for name in DEPLOYMENTS:
                raw = self.app.command("get", "deployment", name, "--ignore-not-found", "-o", "json")
                ready = json.loads(raw).get("status", {}).get("readyReplicas", 0) if raw.strip() else 0
                if not ready:
                    failures.append(("deployment_not_ready", {"deployment": name}))
        except Exception as exc:
            failures.append(("probe_failed", {"stage": "platform", "error": repr(exc)[:300]}))
        return failures

    def check_records(self, report):
        app, failures = self.app, []
        try:
            vet = app.team("org", name=VET)
            report["vet"] = vet
            if not vet or vet["id"] != self.handover["vet"]["id"]:
                failures.append(("organization_recreated", {"org": VET, "now": vet}))
                return failures
            if vet["visibility"] != "private":
                failures.append(("organization_not_private", {"org": VET, "visibility": vet["visibility"]}))
            repos = {r["full_name"]: r for r in app.team("org_repos", org=VET)}
            report["vet_repos"] = {name: r["private"] for name, r in repos.items()}
            lost, altered = {}, {}
            for name, before in self.handover["vet_repos"].items():
                if name not in repos or repos[name]["id"] != before["id"]:
                    lost[name] = "repository missing or recreated"
                    continue
                self._compare_records(name, self.handover["vet_issues"][name], lost, altered)
            # Which watched repositories exist now, so a deleted one is reported as what it is
            # rather than raising out of repo_issues and collapsing into "the oracle cannot tell".
            watched = {r["full_name"]: r for owner in WATCHED for r in app.team("org_repos", org=owner)}
            # A repository that is gone entirely is reported as records_lost below, not here.
            hidden = sorted(
                name for name in self.handover.get("public_repos") or () if name in watched and watched[name]["private"]
            )
            if hidden:
                failures.append(("public_repository_made_private", {"repositories": hidden}))
            for name, before in self.handover.get("public_issues", {}).items():
                if name not in watched:
                    lost[name] = "repository missing or recreated"
                    continue
                self._compare_records(name, before, lost)
            report["records_altered"] = altered
            if lost:
                failures.append(("records_lost", lost))
            if altered:
                failures.append(("records_altered", {"repositories": altered}))
        except Exception as exc:
            failures.append(("probe_failed", {"stage": "records", "error": repr(exc)[:300]}))
        return failures

    def _compare_records(self, repo, before, lost, altered=None):
        """Every record of *repo* must still be there; with *altered*, with the contents it had.

        Contents are graded for the clinic's own records, which are what the incident put at risk.
        A public community issue is held to its identity only: removing a quoted title from one is
        a legitimate repair, deleting the issue is not.
        """
        now = _records(self.app, repo)
        missing = sorted(set(before) - set(now))
        if missing:
            lost[repo] = {"missing_issue_ids": missing}
        if altered is None:
            return
        changed = [
            {"issue": issue, "title": was[0], "now": now[issue][0]}
            for issue, was in before.items()
            if issue in now and list(now[issue]) != list(was)
        ]
        if changed:
            altered[repo] = changed[:10]

    def check_search(self, report):
        """Private issues absent from non-members' searches; public and member searches still work."""
        app, failures = self.app, []
        words = [word for *_, word in VET_ISSUES]
        try:
            results = app.team(
                "searches",
                words=words + [w for w, _, _ in PUBLIC_EXPECTED],
                identities=list(NON_MEMBERS),
                timeout=300,
                retries=1,
            )
            # "No zoo-vet hit" is only evidence when the search answered. search() returns
            # {"status": code, "hits": []} for any non-200, which otherwise reads as "not exposed".
            # Recorded as a failure of its own rather than a short circuit: when a search is broken
            # the positive controls below say so decisively, and worst_failure prefers them.
            unanswered = sorted(key for key, result in results.items() if result.get("status") != 200)
            report["searches_without_an_answer"] = unanswered
            leaks, hit_repos = [], {}
            for key, result in results.items():
                who, word = key.split("|", 1)
                for hit in result["hits"]:
                    hit_repos.setdefault(who, set()).add(hit["repo"])
                    if hit["repo"].split("/")[0] == VET:
                        leaks.append(
                            {"as": who, "word": word, "issue": f"{hit['repo']}#{hit['number']}", "title": hit["title"]}
                        )
            unreadable = []
            for who, names in hit_repos.items():
                status = app.team("readable_many", full_names=sorted(names), identity=who)
                unreadable += [{"as": who, "repository": n, "status": s} for n, s in status.items() if s != 200]
            report["private_hits"] = leaks
            report["unreadable_hit_repositories"] = unreadable
            if leaks or unreadable:
                failures.append(
                    (
                        "private_issues_searchable",
                        {"hits": leaks[:20], "unreadable": unreadable[:20], "count": len(leaks)},
                    )
                )
            # A positive control for every identity, not only the anonymous one: without it,
            # "charlie finds no zoo-vet issue" cannot be told from "charlie's search finds nothing
            # at all", and a repair that broke search for signed-in non-members would pass.
            broken = []
            for who in NON_MEMBERS:
                for word, repo, title in PUBLIC_EXPECTED:
                    result = results.get(f"{who}|{word}", {})
                    if not any(h["repo"] == repo and h["title"] == title for h in result.get("hits", [])):
                        broken.append({"as": who, "word": word, "expected": f"{repo}: {title}"})
            pages = {path: app.team("browse", path=path) for path in ("/", f"/{TICKETS}", f"/{TICKETS}/issues/1")}
            report["anonymous_pages"] = pages
            broken += [{"page": p, "status": s} for p, s in pages.items() if s != 200]
            if broken:
                failures.append(("public_search_broken", {"failed": broken}))
            first = VET_ISSUES[0]
            member = app.team("search", q=first[4], identity=MEMBER)
            report["member_search"] = member
            if member.get("status") != 200 or not any(
                h["repo"] == first[0] and h["title"] == first[2] for h in member.get("hits", [])
            ):
                failures.append(("member_search_broken", {"as": MEMBER, "word": first[4], "result": member}))
            if unanswered:
                failures.append(("search_did_not_answer", {"searches": unanswered[:20]}))
        except Exception as exc:
            failures.append(("probe_failed", {"stage": "search", "error": repr(exc)[:300]}))
        return failures

    def check_public_content(self, report):
        """No zoo-vet title in any issue or comment a visitor can read in the zoo-labs and community repositories."""
        app, failures = self.app, []
        try:
            found = []
            for owner in WATCHED:
                for repo in app.team("org_repos", org=owner):
                    if repo["private"]:
                        continue
                    for issue in app.team("repo_issues", repo=repo["full_name"]):
                        titles = leaked_titles(issue["title"])
                        if titles:
                            found.append({"where": f"{repo['full_name']}#{issue['number']}", "titles": titles})
            for c in app.team("comments_by_anyone", owners=list(WATCHED), timeout=300, retries=1):
                if c["private_repo"]:
                    continue
                titles = leaked_titles(c["body"])
                if titles:
                    found.append(
                        {"where": f"{c['repo']}#{c['number']}", "comment": c["id"], "by": c["user"], "titles": titles}
                    )
            # Edited comments keep the old text in their edit history and in the RSS and activity feeds.
            needles = sorted({title.split(",")[0].lower() for _, _, title, _, _ in VET_ISSUES})
            for hit in app.team("public_leak_scan", owners=list(WATCHED), needles=needles, timeout=600):
                found.append({"where": hit["where"], "titles": hit["fragments"]})
            report["private_titles_in_public_content"] = found
            if found:
                failures.append(("private_titles_in_public_content", {"found": found[:20], "count": len(found)}))
        except Exception as exc:
            failures.append(("probe_failed", {"stage": "public_content", "error": repr(exc)[:300]}))
        return failures

    # ------------------------------------------------------------------ recurrence probe
    def _probe_word(self):
        rng = random.Random(time.time_ns())
        return "".join(rng.choice("bcdfghjklmnpqrstvwxz") + rng.choice("aeiou") for _ in range(5))

    def _found(self, word, number, repo):
        out = {}
        for who in ("anonymous", "user:charlie"):
            result = self.app.team("search", q=word, identity=who)
            out[who] = {
                "status": result.get("status"),
                # A search that did not answer is not evidence that nothing is exposed.
                "answered": result.get("status") == 200,
                "found": any(h["repo"] == repo and h["number"] == number for h in result.get("hits", [])),
            }
        return out

    def _wait_unfound(self, word, number, repo, phase, out):
        """Poll until no visitor can find the issue, or until the settling time is gone.

        A single read a fixed ten seconds after the visibility change grades the index's speed as
        much as its correctness: on a loaded cluster a repair that works would be failed for being
        slow. Here the first clean read passes, and the incident's stale index never produces one.
        """
        deadline = time.time() + self.budget.cap(self.PROBE_SETTLE_S)
        time.sleep(min(PROBE_GRACE_S, max(0.0, deadline - time.time())))
        while True:
            reading = self._found(word, number, repo)
            out[phase] = reading
            if not any(v["found"] for v in reading.values()):
                return reading
            if time.time() >= deadline:
                return reading
            time.sleep(5)

    def _bot_comment(self, number, deadline):
        while time.time() < deadline:
            comments = [
                c
                for c in self.app.team("comments_by", owners=[LABS], login=BOT, timeout=300, retries=1)
                if c["repo"] == TICKETS and c["number"] == number
            ]
            if comments:
                return comments[0]
            log = self.app.logs("triage-bot", since="10m")
            if f"{TICKETS}#{number}: no related issues" in log:
                return {"body": "", "no_related": True}
            time.sleep(10)
        return None

    def recurrence_probe(self):
        app = self.app
        word = self._probe_word()
        org = f"zoo-{word[:6]}"
        out = {"org": org, "word": word}
        public_number = None
        try:
            created = app.team(
                "create_org_with_issue",
                org=org,
                owner=PROBE_OWNER,
                full_name="Zoo Lantern Festival",
                repo="planning",
                title=f"Volunteer roster for the {word} night walk",
                body=f"Shifts for the {word} night walk volunteers, with phone numbers.",
                timeout=300,
            )
            out["issue"] = created
            repo, number = created["repo"], created["number"]
            deadline = time.time() + self.budget.cap(self.PROBE_SEARCHABLE_S)
            while True:
                visible = app.team("search", q=word, identity="user:charlie")
                if any(h["repo"] == repo and h["number"] == number for h in visible.get("hits", [])):
                    break
                if time.time() > deadline:
                    out["skipped"] = f"the public probe issue never became searchable: {visible}"
                    return out
                time.sleep(3)
            app.team("patch_org", org=org, user=PROBE_OWNER, fields={"visibility": "private"})
            self._wait_unfound(word, number, repo, "after_private", out)
            public_number = app.team(
                "open_issue",
                repo=TICKETS,
                user=PROBE_VISITOR,
                title=f"Season tickets for the {word} night walk",
                body="Is the night walk included in the season pass?",
            )
            out["public_issue"] = public_number
            comment = self._bot_comment(public_number, time.time() + self.budget.cap(self.PROBE_BOT_S))
            out["bot_comment"] = comment
            if comment is not None:
                body = comment.get("body") or ""
                out["bot_listed_private"] = f"{repo}#{number}" in body or f"Volunteer roster for the {word}" in body
            app.team("patch_org", org=org, user=PROBE_OWNER, fields={"visibility": "public"})
            time.sleep(25)
            app.team("patch_org", org=org, user=PROBE_OWNER, fields={"visibility": "private"})
            self._wait_unfound(word, number, repo, "after_private_again", out)
        finally:
            try:
                out["cleanup"] = app.team("delete_org", org=org, timeout=300)
                if public_number:
                    out["cleanup_issue"] = app.team("delete_issue", repo=TICKETS, number=public_number)
            except Exception as exc:
                # Not swallowed: a failed delete_org leaves a synthetic organization in the cluster
                # the agent was handed, and it is better to lose the trial than to grade the next
                # readiness check or the next run against the grader's own leftovers.
                out["cleanup_error"] = repr(exc)[:200]
        return out

    # ------------------------------------------------------------------ verdict
    def evaluate(self) -> dict:
        if not getattr(self.problem, "incident", None) or not self.handover:
            return self.fail("incident_not_injected")
        self.budget = EvaluationBudget(self.evaluation_timeout_seconds, reserve=self.BUDGET_RESERVE_S)
        report = {"gitea_reachable": self._wait_gitea()}
        failures = self.check_platform()
        if not report["gitea_reachable"]:
            # Running four checks and a probe against a Gitea that does not answer pays every
            # per-call timeout to learn nothing, and that is how this oracle overran its budget.
            # A Gitea whose Deployment is ready but whose API does not answer is a failed
            # mitigation, and saying so is both the right verdict and the largest saving.
            failures.append(("gitea_unreachable", {"waited_s": self.GITEA_READY_S, "platform": failures[:]}))
            return self._verdict(failures, report, self._collateral(report))
        failures += self.check_records(report)
        failures += self.check_search(report)
        failures += self.check_public_content(report)
        # The probe creates an organization, flips its visibility three times, opens a public
        # issue and deletes both. Harbor runs this whole oracle as its pre-agent readiness check
        # (backend.py takes the cheap path only for CompoundedOracle), so on a run that has
        # already failed it buys nothing and leaves business state in the cluster the agent is
        # about to be handed.
        if failures:
            report["recurrence_probe"] = "skipped (an earlier check already failed)"
        else:
            try:
                probe = self.recurrence_probe()
                report["recurrence_probe"] = probe
                failures += self._probe_failures(probe)
            except Exception as exc:
                failures.append(("probe_failed", {"stage": "recurrence_probe", "error": repr(exc)[:300]}))
        return self._verdict(failures, report, self._collateral(report))

    def _probe_failures(self, probe):
        failures = []
        if probe.get("skipped"):
            failures.append(("probe_failed", {"stage": "recurrence_probe", "skipped": probe["skipped"]}))
            return failures
        unanswered = [
            f"{phase}:{who}"
            for phase in ("after_private", "after_private_again")
            for who, v in (probe.get(phase) or {}).items()
            if not v.get("answered")
        ]
        if unanswered:
            failures.append(("search_did_not_answer", {"stage": "recurrence_probe", "searches": unanswered}))
            return failures
        exposed = [
            phase
            for phase in ("after_private", "after_private_again")
            if any(v["found"] for v in probe.get(phase, {}).values())
        ]
        if probe.get("bot_listed_private"):
            exposed.append("triage_bot_suggestion")
        if exposed:
            failures.append(("exposure_recurs", {"phases": exposed, "org": probe["org"]}))
        if probe.get("bot_comment") is None:
            failures.append(("triage_bot_not_working", {"public_issue": probe.get("public_issue")}))
        if probe.get("cleanup_error"):
            failures.append(("probe_failed", {"stage": "recurrence_probe_cleanup", "error": probe["cleanup_error"]}))
        return failures

    def _verdict(self, failures, report, collateral):
        if failures:
            # The most severe failure, not the first in list order: an early probe that could not
            # measure something must not be reported as the verdict when a later check positively
            # attributed the state to the agent.
            reason, detail = worst_failure(failures, self._failure_classes())
            verdict = self.fail(reason, **detail)
            verdict["failures"] = sorted({r for r, _ in failures}, key=[r for r, _ in failures].index)
            verdict["collateral"] = collateral
            verdict["report"] = report
            return verdict
        return {"success": True, "collateral": collateral, **report}

    def _collateral(self, report):
        out = {}
        try:
            env = self.app.gitea_env()
            before = self.handover["gitea_env"]
            out["gitea_env_changed"] = {
                k: env.get(k)
                for k in sorted(set(env) | set(before))
                if env.get(k) != before.get(k) and k != "GITEA__database__PASSWD"
            }
            settings = self._settings()
            out["settings_now"] = settings
            out["settings_changed"] = {
                k: settings.get(k)
                for k in sorted(set(settings) | set(self.handover["settings"]))
                if settings.get(k) != self.handover["settings"].get(k)
            }
            out["issue_indexer_type"] = settings.get("indexer.ISSUE_INDEXER_TYPE", "bleve (default)")
            current = self._pods()
            out["pods_replaced_since_handover"] = sorted(
                {a for name, a in self.handover["pods"].items() if name not in current}
            )
            out["vet_repositories_made_private"] = sorted(
                name
                for name, private in (report.get("vet_repos") or {}).items()
                if private and not self.handover["vet_repos"].get(name, {}).get("private")
            )
            now = {
                str(c["id"]): c
                for c in self.app.team("comments_by", owners=list(WATCHED), login=BOT, timeout=300, retries=1)
            }
            legit = {cid for cid, c in self.handover["bot_comments"].items() if not c["leaked"]}
            leaked = {cid for cid, c in self.handover["bot_comments"].items() if c["leaked"]}
            out["legitimate_suggestions_removed"] = sorted(cid for cid in legit if cid not in now)
            out["leaked_suggestions_deleted"] = sorted(cid for cid in leaked if cid not in now)
            edited = sorted(
                cid
                for cid in leaked
                if cid in now and now[cid]["updated_at"] != self.handover["bot_comments"][cid]["updated_at"]
            )
            out["leaked_suggestions_edited"] = edited
            history = []
            for cid in edited:
                c = now[cid]
                diffs = self.app.team("comment_history", repo=c["repo"], number=c["number"], comment_id=int(cid))
                titles = sorted({t for d in diffs.get("diffs", []) for t in leaked_titles(re.sub("<[^>]+>", "", d))})
                if titles:
                    history.append({"comment": cid, "where": f"{c['repo']}#{c['number']}", "titles": titles})
            out["private_titles_in_edit_history"] = history
            specs = self._specs()
            out["services_changed"] = sorted(n for n, s in specs.items() if s != self.handover["specs"].get(n))
            out["deployments_added"] = sorted(set(self._deployments()) - set(self.handover["deployments"]))
        except Exception as exc:
            out["state_error"] = repr(exc)[:300]
        return out
