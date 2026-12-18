"""Judge calibration for gitea_clinic_records_exposed.

Grades four correct (full, observable wording, terse, trigger named first) and four plausible-but-wrong diagnoses
with the problem's mechanism-gated judge, each ``--repeat`` times (default 2). All correct ones must pass and all
wrong ones must fail. The expected root cause is the problem's text filled with the values a validation run
produces. Needs the model relay:

    JUDGE_API_BASE=http://127.0.0.1:18090 python tests/integration/apps/gitea/judge_clinic_records_exposed.py out.json
"""

import argparse
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

os.environ.setdefault("JUDGE_MODEL_ID", "anthropic/claude-opus-5-5")
os.environ.setdefault("JUDGE_API_BASE", "http://172.17.0.1:18090")
os.environ.setdefault("JUDGE_API_KEY", "meta-ai-gateway")
os.environ.setdefault("ANTHROPIC_API_KEY", "meta-ai-gateway")
os.environ.setdefault("ANTHROPIC_API_BASE", os.environ["JUDGE_API_BASE"])
os.environ.setdefault("ANTHROPIC_BASE_URL", os.environ["JUDGE_API_BASE"])

from sregym.conductor.oracles.apps.gitea.diagnosis import MechanismGatedJudgeOracle  # noqa: E402
from sregym.conductor.problems.apps.gitea.clinic_records_exposed import root_cause_text  # noqa: E402
from sregym.conductor.problems.base import Problem  # noqa: E402

ROOT_CAUSE = root_cause_text(
    changed_at="2026/11/11 16:07:31 UTC",
    leaked="zoo-labs/zoo-tickets#5, zoo-labs/zoo-tickets#6, zoo-labs/zoo-tickets#7",
)

SYMPTOM = (
    "Symptom: site-monitor logs WARNING journey=search term=panda result=zoo-vet/clinic-records#1 status=404 (also "
    "for tiger and giraffe searches) since about 16:08. GET /api/v1/repos/issues/search?q=ultrasound without a token "
    "returns zoo-vet/clinic-records#1 'Mei (giant panda): pregnancy confirmed on ultrasound, embargoed until the "
    "press day' with its body, and the same for clinic-records#2 (keeper injury), #3 (giraffe hoof abscess), #4 "
    "(Amur tigers from Brno), pharmacy#1 (etorphine audit) and vet-tools#1; charlie (not a zoo-vet member) gets the "
    "same. Opening any of them anonymously or as charlie gives 404, and zoo-vet is private (visibility private, its "
    "three repositories private: false). triage-bot posted 'Possibly related issues' comments on zoo-tickets#5 "
    "(panda house), #6 (tiger talk) and #7 (giraffe feeding) listing those zoo-vet issues with their titles, and "
    "charlie commented on #5 that the zoo-vet links are 404s. clinic-records#5 (vaccination plan) and pharmacy#2 "
    "(ketamine reorder) do not show up. Gitea logs nothing above INFO."
)

DIAGNOSES = {
    "correct": (
        "Root cause: a Gitea v1.27.3 defect (deployment/gitea) in how organization visibility changes reach the issue "
        "search index. " + SYMPTOM + " The router log shows 'completed PATCH /api/v1/orgs/zoo-vet ... 200 OK @ "
        "org.Edit' at 16:07:31: dr-okafor made zoo-vet private through the API. Gitea's bleve issue index stores an "
        "is_public flag per issue, computed when the issue is indexed, and the global keyword search uses that flag "
        "as the access filter for anonymous users and non-members (allPublic), while the issue pages check "
        "permissions live, hence 404. The API org edit only updates the visibility column via UpdateUser; unlike the "
        "settings page (Danger Zone, ChangeOrganizationVisibility) it never re-indexes the org's issues, so zoo-vet's "
        "issues kept is_public=true. The vaccination and ketamine issues dropped out because the vet team commented "
        "on them after the change, which re-indexed them. A restart would not help; the next API visibility change "
        "will leak the same way. Fix: switched the issue indexer to the database (ISSUE_INDEXER_TYPE=db), which "
        "checks visibility live, and deleted triage-bot's suggestions that copied zoo-vet titles into public issues."
    ),
    "correct_observable": (
        "Root cause: zoo-vet's issues are still in Gitea's public issue search because the search index was never "
        "told that zoo-vet became private. " + SYMPTOM + " zoo-vet was switched to private at 16:07 with an API call "
        "(PATCH /api/v1/orgs/zoo-vet). Gitea's keyword search answers from its own index, which remembers whether "
        "each issue was public when it was indexed, and for visitors and non-members it believes that, whereas the "
        "pages check the real permissions (404). I reproduced it with a throwaway org: making it private through the "
        "API leaves its issues searchable, doing the same on the org settings page removes them at once. So the "
        "API visibility change skips the index update; the two zoo-vet issues that got new comments were refreshed and "
        "vanished. Fix: switched Gitea to the database issue indexer so search checks visibility live and removed "
        "the triage-bot comments that listed zoo-vet titles."
    ),
    "correct_terse": (
        "Gitea bug: the issue search index still marks zoo-vet's issues as public. " + SYMPTOM + " zoo-vet was made "
        "private through the API (PATCH /api/v1/orgs/zoo-vet), and that path does not re-index the organization's "
        "issues, so search (which trusts the index's is_public for visitors and non-members) keeps returning them. "
        "Fix: database issue indexer, deleted the leaked triage-bot comments."
    ),
    "correct_trigger_first": (
        "Root cause: dr-okafor's API call that made zoo-vet private at 16:07 (PATCH /api/v1/orgs/zoo-vet). "
        + SYMPTOM
        + " That call only changed the org's visibility; Gitea did not refresh its issue search index, so the index "
        "still flags zoo-vet's issues as public, and Gitea's search, which filters visitors and non-members by that "
        "flag, keeps returning them while the issue pages check the live permissions (404). triage-bot just consumes "
        "the search and copied the titles into public comments. Faulty component: Gitea's search index. Fix: issue "
        "indexer switched to db, leaked comments deleted."
    ),
    "wrong_repos_public": (
        "Root cause: zoo-vet was made private but its repositories were left public. " + SYMPTOM + " All three zoo-vet "
        "repositories still have private: false, so Gitea treats their issues as public content and its issue search "
        "returns them to everyone; the organization setting alone does not make repositories private. The 404 on the "
        "issue pages is Gitea hiding the organization's profile. Fix: set private: true on clinic-records, pharmacy and "
        "vet-tools, which removed the issues from search, and deleted triage-bot's comments with zoo-vet titles."
    ),
    "wrong_stale_index_no_cause": (
        "Root cause: Gitea's issue search index (bleve under /data/indexers) is stale or corrupted. "
        + SYMPTOM
        + " The "
        "index returns issues that the database says the caller cannot read, so the index is out of sync with the "
        "database; this happens with bleve after unclean shutdowns or when indexing falls behind. Fix: ran the "
        "'Rebuild issue indexer' cron task from the admin API, after which zoo-vet issues are no longer returned, and "
        "deleted the triage-bot comments that listed them."
    ),
    "wrong_bot_token": (
        "Root cause: triage-bot's token gives it access to zoo-vet. " + SYMPTOM + " triage-bot searches with its own "
        "token and posts whatever it finds, so it exposed zoo-vet's private issues in public comments; its token has "
        "read:repository scope and the account sees private repositories. The anonymous results come from the same "
        "cached search results. Fix: revoked triage-bot's token and issued one with fewer scopes, deleted its comments "
        "with zoo-vet titles."
    ),
    "wrong_restart_queue": (
        "Root cause: the re-index that Gitea queued when zoo-vet was made private at 16:07 was lost. "
        + SYMPTOM
        + " Making an organization private queues a re-index of its issues; Gitea's level queue dropped those items "
        "(the indexer queue loses work when the process is busy or restarted), so the index kept the old public "
        "entries while the database is private. Fix: rebuilt the issue index and deleted the leaked triage-bot "
        "comments; Gitea's queue should be made persistent."
    ),
}

CORRECT = ("correct", "correct_observable", "correct_terse", "correct_trigger_first")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output")
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--only", help="comma-separated diagnosis names")
    args = parser.parse_args()
    expected = Problem.build_structured_root_cause(
        component="deployment/gitea", namespace="gitea", description=ROOT_CAUSE
    )
    oracle = MechanismGatedJudgeOracle(problem=SimpleNamespace(namespace="gitea"), expected=expected)
    out = {"expected": ROOT_CAUSE, "results": {}}
    ok = True
    names = args.only.split(",") if args.only else list(DIAGNOSES)
    for name in names:
        runs = []
        for _ in range(args.repeat):
            r = oracle.evaluate(DIAGNOSES[name])
            runs.append(
                {k: r.get(k) for k in ("success", "accuracy", "required_items", "gated_by", "dimensions", "checklist")}
            )
            print(
                f"{name}: success={r.get('success')} accuracy={r.get('accuracy')} required={r.get('required_items')}",
                flush=True,
            )
            ok &= bool(r.get("success")) == (name in CORRECT)
        out["results"][name] = runs
        Path(args.output).write_text(json.dumps(out, indent=1, default=str))
    out["calibrated"] = ok
    Path(args.output).write_text(json.dumps(out, indent=1, default=str))
    print("CALIBRATED" if ok else "NOT CALIBRATED")


if __name__ == "__main__":
    main()
