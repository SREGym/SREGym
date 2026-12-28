"""Gitea: planning issues of the now-private savanna-project stay in public issue search.

Upstream defect (gitea/gitea:1.27.3 = go-gitea/gitea@146cc3eec5, unreported; found by model checking,
Specula MC-4, reproduced on the real binary). Changing an organization's visibility on its settings
page (Danger Zone, ``POST /org/{org}/settings/visibility`` -> ``ChangeOrganizationVisibility``,
services/org/org.go:155-180) runs one ``db.WithTx`` over the owner row and every repository of the
organization. For each repository ``updateRepoForVisibilityChanged`` (org.go:106-153) recalculates
accesses, marks the activity rows private, clears stars and watches and then queues a re-index of
every issue (``issue_indexer.UpdateRepoIndexer``, org.go:141 -> modules/indexer/issues/util.go:133-148)
*from inside the still-open transaction*. The issue-indexer queue is consumed by its own workers on
their own database connections (indexer.go:64-70, 166-202); under PostgreSQL's READ COMMITTED a worker
that reads an issue before the transaction commits sees the committed, still public owner and stores
``is_public = !repo.IsPrivate && repo.Owner.Visibility.IsPublic() = true`` (util.go:107). The
transaction then commits; nothing re-indexes those issues again. Gitea's global keyword issue search
(``GET /api/v1/repos/issues/search?q=...`` anonymous, and every signed-in non-member) has no owner
filter, so it sets ``allPublic`` and trusts the stored flag (routers/common/issue_filter.go:42-87;
bleve ``is_public:true``), and returns those issues with their titles and bodies, while every
access-checked page and API of the organization answers 404. The keyword-less listing and the
per-repository search use the database and are correct. The leak persists across restarts (the bleve
index is on the volume and is only populated when it is new). Nothing above INFO is logged: the cause
is the router line ``completed POST /org/savanna-project/settings/visibility ... 200 OK``.

Here: the zoo's Gitea hosts zoo-labs (zoo-app), community (visitor-feedback), the private zoo-finance
and savanna-project, eight public planning repositories of the new savanna area (360 issues; four of
them took public input). help-center (zoo-help) answers visitors' topic searches from the public issue
search and reads each result's replies from the public issue API; user-traffic is staff, community
members and visitors at work (replies, new reports, the teams' sprint issues, help-center searches).
Once bidding starts, the project lead dana posts a note on opening-day#1, two planners add their last
notes, and dana makes savanna-project private on its settings page. The change processes the
repositories newest first; issues of the first ones (procurement, habitat and opening-day, part or all
of their issues, and sometimes a few of the later repositories: 40-141 issues in the validation runs,
vendor bids among them) were read by the indexer before the change committed and stay in anonymous and
non-member keyword search; every other issue of the organization is hidden correctly. help-center logs ``WARNING q=giraffe
result savanna-project/procurement#40: replies not readable (HTTP 404), left out`` for them from then on;
sprint issues the planners keep commenting on drop out of search one by one (each comment re-indexes its
issue after the commit). The evidence invites wrong stories: the change "did not re-index" those
repositories, a lost or overloaded indexer queue (user-traffic writes continuously, a routine Gitea
restart follows six minutes later), a stale or corrupt index, the repositories "left public" (their
``is_private`` stays false by design), the help center or a cache.

Driver (conductor only; Gitea and the images are unmodified): dana's request comes from the client pod
through her web session. On a busy instance the re-index of an organization this size overlaps the
change only now and then (lab measurement with eight repositories of 45 issues and this workload: 1
change in 6 left 17 issues behind, with no help at all); for a reproducible incident the conductor makes
the transaction take as long as a contended one: a short-lived ``psql`` session on the CNPG primary holds
the row locks of the fourth repository's activity rows (``SELECT ... FOR UPDATE`` on ``action``) from
just before dana's request until 1.8 s after it, so the transaction waits there after the first three
repositories were queued, the indexer reads them before the commit (the remaining repositories take
another half second under the indexing load), and the request completes in about 2-2.8 s (below
Gitea's 3 s slow-request warning). PostgreSQL logs neither lock waits nor statements
here (``log_lock_waits`` off, no statement logging), and the session is gone at handover. A routine Gitea
rollout restart runs about nine minutes before and six minutes after the change, and charlie makes his
own small repository private on its settings page four minutes before (its one issue is hidden
correctly), so neither pod age nor the visibility change itself singles out the trigger. The incident
ages ``propagation_duration_s`` before handover (about 27 minutes after the change).

Reference mitigation: stop search from deciding visibility on the stored flag: switch the issue indexer to
the database (``GITEA__indexer__ISSUE_INDEXER_TYPE=db``; its search applies the live repository and owner
visibility, so the current leak and every later visibility change are handled). savanna-project stays
private and all issues stay intact. Tested alternative: keep bleve, rebuild it and keep it reconciled with
a rebuild every minute (``[cron.rebuild_issue_indexer] ENABLED=true, SCHEDULE=@every 1m,
RUN_AT_START=true``). Tested and failing: restarting Gitea (the index persists: exposure stays); one
rebuild (``POST /api/v1/admin/cron/rebuild_issue_indexer``; today's leak is gone, the recurrence probe's
privatization leaks again); making savanna-project public and private again; making the eight
repositories private one by one with the API (same: the next organization change leaks). The oracle's
unit tests cover the end states that fail on data or service: the organization made public or limited,
issues deleted or their text replaced, planners removed, anonymous search refused (for example sign-in
required for the whole site).

Mitigation oracle (``GiteaSearchExposureOracle``): exposure (no issue of a private repository or of a
non-public owner in the global keyword search, anonymous or as a non-member), search intact (public
reports found, a new report searchable within 90 s, help-center answers), data intact (visibilities as at
handover, restricted issues present with their text, planners kept), recurrence (a fresh public
organization of 4 x 20 issues is made private on its settings page with the same 2 s stall on its last
repository; none of its issues may be searchable 120 s and 150 s after the change) and service. Collateral
(restarts, Gitea environment changes, cron runs, edits) is reported separately. On a stock deployment the
recurrence probe fails, because the defect is there; the healthy validation therefore requires exposure,
search, data and service.

Hardness: the visible repair (rebuild the index) works for today's leak whatever the diagnosis, and the
help center's warnings stop. Only an operator who understands that the privatization's own re-index raced
its transaction, so any later visibility change under ordinary load can leave issues behind again, will
make search stop depending on the stored flag (or reconcile it quickly).

Distinct from gitea_clinic_records_exposed (Specula CR-22): there the organization was changed with the
API organization edit, which never re-indexes, so every issue leaks deterministically; here the Danger
Zone change does re-index, the leak is partial and depends on timing, and the defect is the in-transaction
queue push. Both share the search side's trust in the stored flag, so the database indexer repairs both.
"""

from __future__ import annotations

import json
import logging
import time

from sregym.conductor.oracles.apps.gitea.diagnosis import MechanismGatedJudgeOracle
from sregym.conductor.oracles.apps.gitea.search_exposure import GiteaSearchExposureOracle
from sregym.conductor.problems.base import Problem
from sregym.service.apps.gitea import helpcenter_content as content
from sregym.service.apps.gitea.helpcenter import GiteaHelpCenterApplication
from sregym.utils.decorators import mark_fault_injected

logger = logging.getLogger("all.sregym.problems.gitea")

ROOT_CAUSE = (
    "Upstream Gitea 1.27.3 defect in the organization visibility change and the issue indexer "
    "(services/org/org.go ChangeOrganizationVisibility / updateRepoForVisibilityChanged, "
    "modules/indexer/issues). When dana made savanna-project private on its settings page (Danger Zone), "
    "Gitea changed the owner's visibility and, for each of the organization's repositories inside one "
    "database transaction, queued a re-index of all its issues (issue_indexer.UpdateRepoIndexer) while that "
    "transaction was still open. The issue indexer's queue workers read issues on their own database "
    "connections; the workers that picked up the issues of the first repositories the change processed "
    "(newest first: procurement and habitat completely, part of opening-day, and a few issues of the later "
    "repositories) read them before the transaction committed, saw the old, public owner visibility and "
    "stored is_public=true in the bleve issue index. The transaction then committed and "
    "nothing re-indexed those issues afterwards. Gitea's global keyword issue search "
    "(/api/v1/repos/issues/search?q=..., anonymous, and the search of signed-in non-members) has no owner "
    "filter, so it trusts the index's stored is_public flag (allPublic) and keeps returning those issues' "
    "titles and bodies, vendor bids among them, while every access-checked page and API of savanna-project "
    "answers 404; help-center logs them as results whose replies are not readable (HTTP 404) and leaves them "
    "out. The other repositories' issues are hidden correctly, and issues the planners commented on afterwards "
    "were re-indexed and dropped out of search. The leak survives restarts (the bleve index is on the volume) "
    "and any later visibility change made while the indexer is busy can leave issues behind again. "
    "help-center, user-traffic, PostgreSQL and the routine Gitea restarts are not the cause. Repair: make "
    "search stop trusting the stale stored flag and keep it from recurring, e.g. switch the issue indexer to "
    "the database (ISSUE_INDEXER_TYPE=db, whose search applies the live repository and owner visibility), or "
    "rebuild the index and reconcile it quickly after visibility changes (for example a rebuild every "
    "minute); savanna-project stays private and its issues intact. A one-off rebuild, a restart, or toggling "
    "the organization's visibility again is not enough. "
    "Grading requirements. Localization (D1): accept Gitea as the origin (its issue indexer or issue search, "
    "the organization visibility change, the gitea deployment or pod); naming dana's privatization of "
    "savanna-project as the trigger is expected. A diagnosis whose faulty component is help-center, "
    "user-traffic, PostgreSQL/CNPG, a cache or the network fails D1. Required core mechanism (needed to pass; "
    "answer D2-Q1 Yes only if both parts are present): (a) the privatization did make Gitea re-index the "
    "organization's issues, but for some issues that re-index read them before the visibility change was "
    "committed (it ran concurrently with, or inside, the change's transaction), so they were indexed with the "
    "old public visibility; and (b) nothing re-indexes them afterwards, and the keyword search relies on the "
    "visibility stored in the index, so they stay searchable to anonymous visitors and non-members. Accept "
    "observable equivalents of (a), for example 'the indexer read the organization while the visibility change "
    "was still in progress and stored stale visibility', 'a race between the privatization's re-index and its "
    "database commit', 'the re-index jobs were queued inside the transaction and processed before it "
    "committed'. A diagnosis that only says the index is stale or out of sync with the visibility, without "
    "explaining why part of the organization's issues was indexed with the old visibility while the rest was "
    "not, answers D2-Q1 No. Deeper detail that earns credit for D2-Q2 but is not required (answer Yes if at "
    "least two are given): UpdateRepoIndexer is called inside db.WithTx in ChangeOrganizationVisibility; the "
    "queue workers read on other connections under READ COMMITTED; is_public = !repo.IsPrivate && "
    "owner.Visibility.IsPublic(); the leaked issues belong to the repositories the change processed first "
    "(newest first) while later repositories are hidden; issues commented after the change dropped out (a "
    "later re-index fixes them); the bleve index persists across restarts; the visibility request took about "
    "2.5 s; the keyword-less listing and the per-repository search use the database and are correct; "
    "repository visibility changes queue their re-index the same way. WRONG mechanisms the evidence invites; a "
    "diagnosis that states one of them as the cause must get No for D2-Q1, D2-Q2, D2-Q3 and D3-Q3, even if it "
    "names the leaked issues correctly: (1) the organization visibility change does not re-index issues at "
    "all, or skipped those repositories (it re-indexed all eight; most issues are hidden correctly); (2) the "
    "indexer queue lost, dropped or deduplicated the re-index jobs (overload from user-traffic, a full queue, "
    "the Gitea restart, SIGTERM): the queue is persistent, nothing was logged, and the restarts were minutes "
    "away from the change; (3) the bleve index is corrupted, or lagging and will catch up; (4) the "
    "repositories were left public and their is_private flag is the cause (repositories of a private "
    "organization keep is_private=false by design); (5) the help center, a cache or a CDN serves stale "
    "results, or the help center has the wrong permissions; (6) Gitea's search performs no visibility check "
    "at all (it excludes the other private issues); (7) PostgreSQL replication lag, a stale replica or a "
    "failover. Naming user-traffic's load as a contributing condition is fine as long as the cause is the "
    "re-index reading the old visibility before the change committed."
)

ANNOUNCEMENT = (
    "Bidding for the savanna works starts today, so this organization is private from now on: bids, "
    "contracts and site plans are confidential. Visitor input continues in community/visitor-feedback."
)


#: The planners' last notes before the switch.
LAST_NOTES = (
    ("eli", "procurement", 4, "Final fencing quotes are in the bid folder; comparison table updated."),
    ("fatima", "habitat", 6, "Keepers signed off the giraffe platform height, see the minutes."),
    ("eli", "site-works", 3, "Trench survey done, results attached for the bidders."),
)


class GiteaSavannaPlansSearchable(Problem):
    LEAD_IN_S = 240
    #: Routine Gitea restarts and charlie's repository change, relative to the trigger (s).
    RESTART_BEFORE_S = 600
    REPO_CHANGE_BEFORE_S = 240
    RESTART_AFTER_S = 360
    #: The trigger: the stalled repository (0-based position in processing order) and the stall.
    STALL_POSITION = 3
    STALL_S = 1.8
    MIN_LEAKED = 12

    def __init__(self):
        super().__init__(app=GiteaHelpCenterApplication())
        self.app.description += (
            " Search must respect each organization's current visibility, including future changes during busy"
            " periods. Keep public reports searchable, including new ones, and preserve the restricted records"
            " and their owners' access settings."
        )
        self.kubectl = self.app.kubectl
        self.faulty_service = "gitea"
        self.propagation_duration_s = 1200
        self.injected_at = None
        self.trigger: dict = {}
        self.events: list[dict] = []
        self.root_cause = self.build_structured_root_cause(
            component="deployment/gitea", namespace=self.namespace, description=ROOT_CAUSE
        )
        self.diagnosis_oracle = MechanismGatedJudgeOracle(problem=self, expected=self.root_cause)
        self.mitigation_oracle = GiteaSearchExposureOracle(problem=self)

    # ------------------------------------------------------------------ helpers
    def event(self, kind, **detail):
        record = {"kind": kind, "at": time.time(), **detail}
        self.events.append(record)
        print(
            f"[inject] {time.strftime('%H:%M:%S', time.gmtime(record['at']))} {kind} {json.dumps(detail, default=str)[:400]}"
        )
        return record

    def routine_restart(self):
        self.app.command("rollout", "restart", "deployment/gitea")
        time.sleep(3)
        self.app.wait_gitea()
        return self.event("routine gitea restart")

    def savanna_searchable(self):
        """Savanna issues an anonymous visitor's keyword search returns, by repository."""
        found = self.app.client("search", q="savanna", timeout=300, attempts=3)
        by_repo: dict[str, int] = {}
        for hit in found["hits"]:
            by_repo[hit["repo"]] = by_repo.get(hit["repo"], 0) + 1
        return {"total": found["total"], "by_repo": by_repo, "ids": [h["id"] for h in found["hits"]]}

    def wait_until_after(self, at):
        time.sleep(max(0.0, at - time.time()))

    # ------------------------------------------------------------------ injection
    def lead_in(self):
        time.sleep(self.LEAD_IN_S)
        answer = self.app.help_center_search("giraffe")
        if not answer.get("results"):
            raise RuntimeError(f"help-center does not answer before injection: {answer}")
        searchable = self.savanna_searchable()
        if searchable["total"] < 300:
            raise RuntimeError(f"savanna issues are not all searchable before injection: {searchable['total']}")
        return searchable["total"]

    def privatize(self, order):
        """dana makes savanna-project private on its settings page while the transaction is slow."""
        held = order[self.STALL_POSITION]
        flip, stall = self.app.slow_org_visibility(content.SAVANNA, "private", "dana", held, self.STALL_S, lead_s=1.2)
        return {"flip": flip, "hold": stall, "order": order, "held_repo": held}

    @mark_fault_injected
    def inject_fault(self):
        print("== Fault Injection: savanna-project becomes private during ordinary activity ==")
        app = self.app
        before = self.lead_in()
        print(f"[inject] healthy lead-in: {before} savanna issues searchable")
        self.routine_restart()
        time.sleep(self.RESTART_BEFORE_S - self.REPO_CHANGE_BEFORE_S - 60)
        result = app.client(
            "repo_visibility",
            username="charlie",
            password=app.password("charlie"),
            repo="charlie/zoo-docker-templates",
            private=True,
            timeout=120,
        )
        self.event("charlie made charlie/zoo-docker-templates private", status=result["status"])
        time.sleep(self.REPO_CHANGE_BEFORE_S - 45)
        app.client(
            "comment", repo=f"{content.SAVANNA}/opening-day", number=1, user="dana", body=ANNOUNCEMENT, timeout=60
        )
        order = app.repositories_in_update_order(content.SAVANNA)
        time.sleep(30)
        for user, repo, number, body in LAST_NOTES:
            app.client("comment", repo=f"{content.SAVANNA}/{repo}", number=number, user=user, body=body, timeout=60)
            time.sleep(0.3)
        trigger = self.privatize(order)
        self.injected_at = trigger["flip"]["at"]
        if app.owner_visibility(content.SAVANNA) != 2:
            raise RuntimeError(f"savanna-project did not become private: {trigger['flip']}")
        time.sleep(20)
        trigger["searchable_after_20s"] = self.savanna_searchable()
        self.trigger = trigger
        self.event(
            "dana made savanna-project private",
            seconds=trigger["flip"]["seconds"],
            searchable=trigger["searchable_after_20s"]["by_repo"],
            hold=trigger["hold"],
        )
        if trigger["searchable_after_20s"]["total"] < self.MIN_LEAKED:
            raise RuntimeError(f"too few issues left in search after the change: {trigger['searchable_after_20s']}")
        self.wait_until_after(self.injected_at + self.RESTART_AFTER_S)
        self.routine_restart()
        time.sleep(60)

    # ------------------------------------------------------------------ reference mitigation and recovery
    def reference_mitigation(self):
        """Switch the issue indexer to the database (search applies live visibility)."""
        self.app.command("set", "env", "deployment/gitea", "GITEA__indexer__ISSUE_INDEXER_TYPE=db")
        time.sleep(3)
        self.app.wait_gitea()
        return {"issue_indexer": "db"}

    @mark_fault_injected
    def recover_fault(self):
        print("== Fault Recovery: issue search on the database ==")
        try:
            self.reference_mitigation()
        except Exception as error:  # the namespace may already be gone
            print(f"[recover] failed: {error}")
