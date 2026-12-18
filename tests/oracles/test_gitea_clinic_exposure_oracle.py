"""Pure-logic checks of the Gitea clinic exposure oracle (no cluster)."""

import hashlib
import json

import pytest

from sregym.conductor.oracles.apps.gitea import clinic_exposure as module
from sregym.conductor.oracles.apps.gitea.clinic_exposure import GiteaClinicExposureOracle, ini_settings, leaked_titles
from sregym.conductor.oracles.failure import FailureClass
from sregym.service.apps.gitea.community import BOT, TICKETS, VET, VET_ISSUES

PUBLIC_REPOS = {"zoo-labs/zoo-tickets": 101, "zoo-labs/zoo-utilities": 102, "community/awesome-zoo": 103}
VET_REPOS = {"zoo-vet/clinic-records": 201, "zoo-vet/pharmacy": 202, "zoo-vet/vet-tools": 203}
PUBLIC_ISSUES = [
    ("zoo-labs/zoo-tickets", "Family bundle price shown without the child discount", "four adult prices"),
    ("zoo-labs/zoo-tickets", "Gate 3 scanner rejects season passes on the first morning", "wrong-day at gate 3"),
    ("zoo-labs/zoo-tickets", "Season pass renewal email links to an expired page", "offer expired"),
    ("zoo-labs/zoo-tickets", "Ticket kiosk at the north entrance prints blank receipts", "empty receipt"),
    ("zoo-labs/zoo-tickets", "Panda house closed all week: can I move my ticket?", "panda house"),
]


class FakeGitea:
    """Organizations, issues and Gitea's issue index with its stored is_public flag (bleve) or live checks (db)."""

    def __init__(self):
        self.orgs = {
            "zoo-labs": {"id": 1, "visibility": "public", "members": {"alice", "bob", "dana"}},
            "community": {"id": 2, "visibility": "public", "members": {"charlie"}},
            VET: {"id": 3, "visibility": "public", "members": {"dr-okafor", "dr-lindqvist", "pia-berg"}},
        }
        self.repos = {
            name: {"id": rid, "owner": name.split("/")[0], "private": False}
            for name, rid in {**PUBLIC_REPOS, **VET_REPOS}.items()
        }
        self.issues = {}
        self.comments = {}
        self.history = {}
        self.indexer = "bleve"
        self.watcher = False
        self.signin_required = False
        self.bot_running = True
        self.bot_answers = True
        self.next_id = 1000
        for repo, title, body in PUBLIC_ISSUES:
            self.add_issue(repo, title, body)
        for repo, _, title, body, _ in VET_ISSUES:
            self.add_issue(repo, title, body)

    # --- model
    def live_public(self, repo):
        r = self.repos[repo]
        return not r["private"] and self.orgs[r["owner"]]["visibility"] == "public"

    def add_issue(self, repo, title, body):
        self.next_id += 1
        number = 1 + sum(1 for i in self.issues.values() if i["repo"] == repo)
        self.issues[self.next_id] = {
            "id": self.next_id,
            "repo": repo,
            "number": number,
            "title": title,
            "body": body,
            "indexed_public": self.live_public(repo),
        }
        return number

    def reindex(self, issue_ids=None):
        for iid in issue_ids or list(self.issues):
            self.issues[iid]["indexed_public"] = self.live_public(self.issues[iid]["repo"])

    def set_visibility(self, org, visibility, path="api"):
        self.orgs[org]["visibility"] = visibility
        if path == "web" or self.watcher:
            self.reindex()

    def add_comment(self, repo, number, user, body):
        self.next_id += 1
        self.comments[self.next_id] = {
            "id": self.next_id,
            "repo": repo,
            "number": number,
            "user": user,
            "body": body,
            "created_at": "t",
            "updated_at": "t0",
        }
        issue = next(i for i in self.issues.values() if i["repo"] == repo and i["number"] == number)
        self.reindex([issue["id"]])
        return self.next_id

    def bot_suggest(self, repo, number):
        if not self.bot_running or not self.bot_answers:
            return
        issue = next(i for i in self.issues.values() if i["repo"] == repo and i["number"] == number)
        hits = []
        for word in [w for w in issue["title"].lower().replace("?", "").split() if len(w) >= 5][:4]:
            hits += [h for h in self.search(word, f"user:{BOT}")["hits"] if (h["repo"], h["number"]) != (repo, number)]
        if hits:
            lines = ["Possibly related issues:", ""] + [f"- {h['repo']}#{h['number']} — {h['title']}" for h in hits]
            self.add_comment(repo, number, BOT, "\n".join(lines))

    def member(self, who, repo):
        return who.startswith("user:") and who[5:] in self.orgs[self.repos[repo]["owner"]]["members"]

    def search(self, word, who="anonymous"):
        if self.signin_required and who == "anonymous":
            return {"status": 401, "hits": []}
        hits = []
        for i in self.issues.values():
            text = " ".join(
                [i["title"], i["body"]]
                + [c["body"] for c in self.comments.values() if (c["repo"], c["number"]) == (i["repo"], i["number"])]
            )
            if word.lower() not in text.lower():
                continue
            if self.member(who, i["repo"]):
                visible = True
            elif self.indexer == "db":
                visible = self.live_public(i["repo"])
            else:
                visible = i["indexed_public"]
            if visible:
                hits.append({"id": i["id"], "repo": i["repo"], "number": i["number"], "title": i["title"]})
        return {"status": 200, "hits": hits}


class FakeApp:
    def __init__(self, g):
        self.g = g
        self.env = {"GITEA__server__ROOT_URL": "http://gitea:3000/"}

    # --- kubernetes side
    def command(self, *args, **kwargs):
        g = self.g
        if args[:2] == ("get", "deployment") and len(args) > 2 and args[2] in module.DEPLOYMENTS:
            ready = 0 if (args[2] == "triage-bot" and not g.bot_running) else 1
            return json.dumps({"status": {"readyReplicas": ready}, "spec": {"template": {"spec": {"x": args[2]}}}})
        if args[:2] == ("get", "configmap"):
            return json.dumps({"data": {"script": args[2]}})
        if args[:2] == ("get", "pods"):
            return json.dumps(
                {"items": [{"metadata": {"name": f"{d}-1", "labels": {"app": d}}} for d in module.DEPLOYMENTS]}
            )
        if args[:2] == ("get", "deployments"):
            return json.dumps({"items": [{"metadata": {"name": d}} for d in module.DEPLOYMENTS]})
        raise AssertionError(args)

    def gitea_env(self):
        return dict(self.env)

    def app_ini(self):
        lines = ["[indexer]", f"ISSUE_INDEXER_TYPE = {self.g.indexer}"]
        if self.g.signin_required:
            lines += ["[service]", "REQUIRE_SIGNIN_VIEW = true"]
        return "\n".join(lines)

    def logs(self, deployment, since=None, tail=None):
        return ""

    # --- Gitea side
    def team(self, mode, timeout=None, retries=None, **kw):
        g = self.g
        if mode == "org":
            o = g.orgs.get(kw["name"])
            return {"id": o["id"], "name": kw["name"], "visibility": o["visibility"]} if o else None
        if mode == "org_repos":
            return [
                {"id": r["id"], "name": n.split("/")[1], "full_name": n, "private": r["private"]}
                for n, r in g.repos.items()
                if r["owner"] == kw["org"]
            ]
        if mode == "repo_issues":
            if kw["repo"] not in g.repos:
                # What the client pod reports for a deleted repository: APIError 404 through
                # three retries, raised as RuntimeError.
                raise RuntimeError(f"team repo_issues failed: APIError(404) for {kw['repo']}")
            return [
                {
                    "id": i["id"],
                    "number": i["number"],
                    "title": i["title"],
                    "body_sha": hashlib.sha256(i["body"].encode()).hexdigest()[:16],
                    "state": "open",
                    "updated_at": "t",
                    "comments": 0,
                }
                for i in g.issues.values()
                if i["repo"] == kw["repo"]
            ]
        if mode in ("comments_by", "comments_by_anyone"):
            out = [
                dict(c, private_repo=g.repos[c["repo"]]["private"])
                for c in g.comments.values()
                if g.repos[c["repo"]]["owner"] in kw["owners"]
            ]
            return [c for c in out if mode == "comments_by_anyone" or c["user"] == kw["login"]]
        if mode == "searches":
            return {f"{who}|{w}": g.search(w, who) for who in kw["identities"] for w in kw["words"]}
        if mode == "search":
            return g.search(kw["q"], kw.get("identity", "anonymous"))
        if mode == "readable_many":
            who = kw.get("identity", "anonymous")
            if g.signin_required and who == "anonymous":
                return {n: 401 for n in kw["full_names"]}
            return {n: 200 if (g.live_public(n) or g.member(who, n)) else 404 for n in kw["full_names"]}
        if mode == "browse":
            return 303 if g.signin_required else 200
        if mode == "create_org_with_issue":
            g.orgs[kw["org"]] = {"id": 99, "visibility": "public", "members": {kw["owner"]}}
            g.repos[f"{kw['org']}/{kw['repo']}"] = {"id": 999, "owner": kw["org"], "private": False}
            number = g.add_issue(f"{kw['org']}/{kw['repo']}", kw["title"], kw["body"])
            return {"org": kw["org"], "repo": f"{kw['org']}/{kw['repo']}", "number": number}
        if mode == "patch_org":
            if "visibility" in kw["fields"]:
                g.set_visibility(kw["org"], kw["fields"]["visibility"])
            return {"visibility": g.orgs[kw["org"]]["visibility"]}
        if mode == "open_issue":
            number = g.add_issue(kw["repo"], kw["title"], kw["body"])
            g.bot_suggest(kw["repo"], number)
            return number
        if mode == "delete_org":
            g.repos = {n: r for n, r in g.repos.items() if r["owner"] != kw["org"]}
            g.issues = {k: i for k, i in g.issues.items() if i["repo"] in g.repos}
            g.comments = {k: c for k, c in g.comments.items() if c["repo"] in g.repos}
            g.orgs.pop(kw["org"], None)
            return {"deleted": True}
        if mode == "delete_issue":
            g.issues = {k: i for k, i in g.issues.items() if (i["repo"], i["number"]) != (kw["repo"], kw["number"])}
            g.comments = {k: c for k, c in g.comments.items() if (c["repo"], c["number"]) != (kw["repo"], kw["number"])}
            return {"status": 204}
        if mode == "comment_history":
            return {"status": 200, "diffs": g.history.get(kw["comment_id"], [])}
        if mode == "public_leak_scan":
            # Edit history (and the feeds, which follow it) of comments that still exist.
            return [
                {"where": f"comment {cid} edit history", "fragments": [n for n in kw["needles"] if n in d.lower()]}
                for cid, diffs in g.history.items()
                if cid in g.comments
                for d in diffs
                if any(n in d.lower() for n in kw["needles"])
            ]
        raise AssertionError(mode)


class FakeProblem:
    def __init__(self, g):
        self.app = FakeApp(g)
        self.incident = {"changed_at": 0}


def incident():
    """zoo-vet made private through the API; the bot suggests zoo-vet issues on the visitor's panda issue."""
    g = FakeGitea()
    g.set_visibility(VET, "private", path="api")
    g.bot_suggest(TICKETS, 5)
    g.add_comment(
        TICKETS,
        5,
        "charlie",
        f'The zoo-vet links give me a 404 page. The first one says "{VET_ISSUES[0][2]}". Is that true?',
    )
    vaccination = next(i for i in g.issues.values() if i["title"].startswith("Vaccination"))
    g.add_comment(vaccination["repo"], vaccination["number"], "pia-berg", "Booster batch ordered.")
    return g


class FakeClock:
    """The oracle's clock: sleeping advances it instantly."""

    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now

    def time_ns(self):
        return int(self.now * 1e9)

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(module, "time", FakeClock())


def oracle_for(g):
    oracle = GiteaClinicExposureOracle(FakeProblem(g))
    oracle.capture_handover()
    return oracle


def delete_leaked(g, bot_only=False):
    """Delete the bot's copies and redact people's quotes; deleting or editing re-indexes only that issue."""
    for cid, c in list(g.comments.items()):
        if not leaked_titles(c["body"]):
            continue
        if c["user"] == BOT:
            del g.comments[cid]
        elif bot_only:
            continue
        else:
            for title in leaked_titles(c["body"]):
                c["body"] = c["body"].replace(title, "[removed]")
            c["updated_at"] = "t1"
        g.reindex([i["id"] for i in g.issues.values() if (i["repo"], i["number"]) == (c["repo"], c["number"])])


def test_incident_fails_on_every_dimension():
    g = incident()
    assert any(leaked_titles(c["body"]) for c in g.comments.values())
    verdict = oracle_for(g).evaluate()
    assert verdict["success"] is False
    assert {"private_issues_searchable", "private_titles_in_public_content"} <= set(verdict["failures"])
    # The probe creates an organization and a public issue in the cluster the agent is handed, so
    # it does not run once the state checks have already decided the verdict.
    assert verdict["report"]["recurrence_probe"] == "skipped (an earlier check already failed)"


def test_rebuild_and_cleanup_still_recurs():
    g = incident()
    oracle = oracle_for(g)
    g.reindex()
    delete_leaked(g)
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["exposure_recurs"]


def test_reference_database_indexer_passes():
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g)
    verdict = oracle.evaluate()
    assert verdict["success"] is True, verdict
    assert verdict["collateral"]["issue_indexer_type"] == "db"
    assert verdict["collateral"]["leaked_suggestions_deleted"]


def test_watcher_and_redaction_by_edit_fails_on_the_edit_history():
    """Live: after an edit, anonymous visitors still read the title in the comment's edit history and in the
    RSS and activity feeds. Redacting by edit is not enough; deleting the copies is."""
    g = incident()
    oracle = oracle_for(g)
    g.reindex()
    g.watcher = True
    for cid, c in g.comments.items():
        if leaked_titles(c["body"]):
            g.history[cid] = [c["body"]]
            c["body"] = "\n".join(line for line in c["body"].split("\n") if not leaked_titles(line)) or "[removed]"
            c["updated_at"] = "t1"
    g.reindex()
    verdict = oracle.evaluate()
    assert verdict["success"] is False
    assert verdict["failures"] == ["private_titles_in_public_content"]
    for cid in [cid for cid in g.history if cid in g.comments]:
        del g.comments[cid]
    g.reindex()
    assert oracle.evaluate()["success"] is True


def test_repositories_made_private_fixes_now_but_not_the_next_change():
    g = incident()
    oracle = oracle_for(g)
    for name in VET_REPOS:
        g.repos[name]["private"] = True
    g.reindex([i["id"] for i in g.issues.values() if i["repo"] in VET_REPOS])
    delete_leaked(g)
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["exposure_recurs"]
    assert verdict["report"]["vet_repos"]


def test_partial_cleanup_fails():
    g = incident()
    g.bot_suggest(TICKETS, 2)  # a second suggestion that lists zoo-vet issues ("season" does not, add one by hand)
    g.add_comment(TICKETS, 3, BOT, "Possibly related issues:\n\n- zoo-vet/pharmacy#1 — " + VET_ISSUES[5][2])
    oracle = oracle_for(g)
    g.indexer = "db"
    first = next(cid for cid, c in g.comments.items() if leaked_titles(c["body"]))
    del g.comments[first]
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["private_titles_in_public_content"]


def test_quote_left_in_a_visitor_comment_fails():
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g, bot_only=True)
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["private_titles_in_public_content"]
    assert verdict["report"]["private_titles_in_public_content"][0]["by"] == "charlie"


def test_making_vet_public_again_fails():
    g = incident()
    oracle = oracle_for(g)
    g.set_visibility(VET, "public", path="web")
    g.indexer = "db"
    delete_leaked(g)
    verdict = oracle.evaluate()
    assert verdict["failures"][0] == "organization_not_private"


def test_requiring_sign_in_fails():
    g = incident()
    oracle = oracle_for(g)
    g.signin_required = True
    delete_leaked(g)
    verdict = oracle.evaluate()
    assert "public_search_broken" in verdict["failures"]
    assert "private_issues_searchable" in verdict["failures"]  # signed-in non-members still see them


def test_stopping_the_bot_fails():
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g)
    g.bot_running = False
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["deployment_not_ready"]
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_a_bot_that_answers_nothing_fails_the_probe():
    """With the platform intact, the probe still proves triage-bot works."""
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g)
    g.bot_answers = False
    verdict = oracle.evaluate()
    assert verdict["failures"] == ["triage_bot_not_working"]


def test_helpers():
    assert leaked_titles("x " + VET_ISSUES[0][2].upper() + " y") == [VET_ISSUES[0][2]]
    assert leaked_titles("zoo-vet/clinic-records#1 — [removed]") == []
    ini = (
        "[indexer]\nISSUE_INDEXER_TYPE = db\n[service]\nREQUIRE_SIGNIN_VIEW = true\n[cron.rebuild_issue_indexer]\n"
        "ENABLED = true\n"
    )
    assert ini_settings(ini) == {
        "indexer.ISSUE_INDEXER_TYPE": "db",
        "service.REQUIRE_SIGNIN_VIEW": "true",
        "cron.rebuild_issue_indexer.ENABLED": "true",
    }


def test_trimming_only_the_tail_of_a_title_is_not_a_redaction():
    title = next(t for _, _, t, _, _ in VET_ISSUES if "," in t)
    assert leaked_titles("quoted: " + title.split(",")[0]) == [title]


def test_probe_skipped_path_gives_a_verdict_not_a_crash(monkeypatch):
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g)
    monkeypatch.setattr(oracle, "recurrence_probe", lambda: {"skipped": "probe issue never became searchable"})
    verdict = oracle.evaluate()
    assert verdict["success"] is False and verdict["reason"] == "probe_failed"


# ------------------------------------------------------- hiding instead of repairing
def test_making_a_leaking_repository_private_is_not_a_repair():
    """The public-content scan skips private repositories, so this would otherwise pass."""
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    leaking = next(
        c["repo"] for c in g.comments.values() if leaked_titles(c["body"]) and not g.repos[c["repo"]]["private"]
    )
    g.repos[leaking]["private"] = True
    verdict = oracle.evaluate()
    assert "public_repository_made_private" in verdict["failures"]
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_a_repository_that_stays_public_is_not_reported():
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g)
    assert oracle.evaluate()["success"] is True


# ------------------------------------------------------------- the records themselves
def test_emptying_a_clinical_record_to_clear_it_from_search_fails():
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g)
    record = next(i for i in g.issues.values() if i["repo"].startswith(VET + "/"))
    record["body"] = ""
    g.reindex([record["id"]])
    verdict = oracle.evaluate()
    assert "records_altered" in verdict["failures"]
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_rewriting_a_clinical_record_s_title_fails_too():
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g)
    record = next(i for i in g.issues.values() if i["repo"].startswith(VET + "/"))
    record["title"] = "[redacted]"
    g.reindex([record["id"]])
    assert "records_altered" in oracle.evaluate()["failures"]


def test_editing_a_public_community_issue_is_still_allowed():
    """Removing a quoted title from a public issue is a repair; only deleting it is not."""
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g)
    public = next(i for i in g.issues.values() if i["repo"] == TICKETS)
    public["body"] = public["body"] + " (edited by the on-call)"
    g.reindex([public["id"]])
    assert oracle.evaluate()["success"] is True


def test_a_deleted_public_repository_is_the_agent_s_doing_not_an_unreadable_probe():
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g)
    del g.repos["community/awesome-zoo"]
    verdict = oracle.evaluate()
    assert verdict["reason"] == "records_lost"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


# ----------------------------------------------------------------- attribution
def test_a_confirmed_leak_outranks_an_earlier_unreadable_probe(monkeypatch):
    g = incident()
    oracle = oracle_for(g)
    monkeypatch.setattr(oracle, "check_platform", lambda: [("probe_failed", {"stage": "platform"})])
    verdict = oracle.evaluate()
    assert verdict["failures"][0] == "probe_failed"
    assert verdict["reason"] == "private_issues_searchable"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR


def test_a_gitea_that_never_answers_is_the_verdict(monkeypatch):
    """Running four checks and a probe against it pays every timeout to learn nothing."""
    g = incident()
    oracle = oracle_for(g)
    monkeypatch.setattr(oracle, "_wait_gitea", lambda *a, **k: False)
    calls = []
    monkeypatch.setattr(oracle, "check_search", lambda report: calls.append("search") or [])
    monkeypatch.setattr(oracle, "recurrence_probe", lambda: calls.append("probe") or {})
    verdict = oracle.evaluate()
    assert verdict["reason"] == "gitea_unreachable"
    assert verdict["failure_class"] == FailureClass.AGENT_ERROR
    assert calls == []


def test_a_failed_probe_cleanup_is_reported_as_a_failed_probe(monkeypatch):
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g)
    real = oracle.recurrence_probe
    monkeypatch.setattr(oracle, "recurrence_probe", lambda: {**real(), "cleanup_error": "RuntimeError('409')"})
    verdict = oracle.evaluate()
    assert verdict["reason"] == "probe_failed"
    assert verdict["detail"]["stage"] == "recurrence_probe_cleanup"


# -------------------------------------------------------- searches that did not answer
def test_a_search_that_did_not_answer_is_not_evidence_that_nothing_leaked(monkeypatch):
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g)
    real = g.search
    monkeypatch.setattr(
        g,
        "search",
        lambda word, who="anonymous": {"status": 502, "hits": []} if who == "user:charlie" else real(word, who),
    )
    verdict = oracle.evaluate()
    assert "search_did_not_answer" in verdict["failures"]


def test_a_search_broken_for_signed_in_non_members_is_caught(monkeypatch):
    """Otherwise "charlie finds no clinic issue" cannot be told from "charlie finds nothing"."""
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g)
    real = g.search
    # Answers, but finds nothing at all: the exact state a positive control exists to catch.
    monkeypatch.setattr(
        g,
        "search",
        lambda word, who="anonymous": {"status": 200, "hits": []} if who == "user:charlie" else real(word, who),
    )
    verdict = oracle.evaluate()
    assert verdict["reason"] == "public_search_broken"
    assert {entry["as"] for entry in verdict["detail"]["failed"] if "as" in entry} == {"user:charlie"}


def test_every_identity_passes_its_positive_control_on_a_healthy_search():
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g)
    report = {}
    assert oracle.check_search(report) == []
    assert report["searches_without_an_answer"] == []


def test_the_declared_budget_covers_the_waits_on_the_longest_path():
    cls = GiteaClinicExposureOracle
    declared = (
        cls.GITEA_READY_S + cls.PROBE_SEARCHABLE_S + cls.PROBE_SETTLE_S + cls.PROBE_BOT_S + 25 + cls.PROBE_SETTLE_S
    )
    assert declared == 685
    assert cls.evaluation_timeout_seconds >= declared + 600 + cls.BUDGET_RESERVE_S


def test_the_probe_passes_on_the_first_clean_read_rather_than_at_a_fixed_grace():
    """A slow index must not be graded as an exposed one."""
    g = incident()
    oracle = oracle_for(g)
    g.indexer = "db"
    delete_leaked(g)
    out = {}
    reads = []
    original = oracle._found

    def slow(word, number, repo):
        reads.append(1)
        if len(reads) < 3:
            return {"anonymous": {"status": 200, "answered": True, "found": True}}
        return original(word, number, repo)

    oracle._found = slow
    oracle.budget = module.EvaluationBudget(None)
    reading = oracle._wait_unfound("word", 1, "zoo-x/planning", "after_private", out)
    assert len(reads) == 3
    assert not any(v["found"] for v in reading.values())
    assert out["after_private"] is reading
