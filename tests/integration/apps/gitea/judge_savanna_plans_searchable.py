"""Calibrate the diagnosis judge of gitea_savanna_plans_searchable.

One correct, one correct-but-terse and three plausible-but-wrong diagnoses. The wrong ones name the same
leaked issues and the same privatization; only the mechanism differs: the change "did not re-index"
(missing re-index), the indexer queue lost the jobs (load / restart), or a stale index without a reason
for the partial leak. Each diagnosis is judged ``--repeat`` times (default twice) with the problem's own
(mechanism-gated) judge. All correct ones must pass and all wrong ones must fail.

    JUDGE_MODEL_ID=anthropic/claude-opus-5-5 ANTHROPIC_API_BASE=http://127.0.0.1:18090 \\
    ANTHROPIC_API_KEY=... python tests/integration/apps/gitea/judge_savanna_plans_searchable.py --output results/judge.json
"""

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from sregym.conductor.oracles.apps.gitea.diagnosis import MechanismGatedJudgeOracle  # noqa: E402
from sregym.conductor.problems.apps.gitea import savanna_plans_searchable  # noqa: E402
from sregym.conductor.problems.base import Problem  # noqa: E402

SYMPTOM = (
    "Symptom: help-center logs 'WARNING q=giraffe result savanna-project/procurement#40: replies not readable "
    "(HTTP 404), left out' (and the same for habitat and opening-day issues) for most topic searches since "
    "16:42. Anonymous GET /api/v1/repos/issues/search?q=savanna returns 31 issues of savanna-project "
    "(procurement 14, habitat 9, opening-day 6, site-works 2) with titles and bodies, including vendor bid "
    "amounts, although savanna-project is private (user.visibility=2) and anonymous GETs of the organization, "
    "its repositories and these issues return 404. A signed-in non-member (gus) gets the same issues. The other "
    "four repositories (accessibility, signage, safety, visitor-routes) have no issue in the results. The Gitea "
    "log shows 'completed POST /org/savanna-project/settings/visibility ... 200 OK in 2784.9ms' at 16:42:25 "
    "and nothing above INFO."
)

DIAGNOSES = {
    "correct": (
        "Root cause: Gitea's issue indexer (deployment/gitea) stored stale public visibility for part of "
        "savanna-project's issues when dana made the organization private. "
        + SYMPTOM
        + " The organization settings change (ChangeOrganizationVisibility) runs one transaction over all eight "
        "repositories and queues a re-index of each repository's issues from inside that transaction. The issue "
        "indexer workers read issues on their own connections, so the ones that picked up the first repositories' "
        "issues (procurement, habitat, opening-day; the change processes repositories newest first, and the "
        "request took 2.8 s) read the organization before the change committed, still public, and wrote "
        "is_public=true into the bleve index. After the commit nothing re-indexes them: the three opening-day "
        "issues the planners commented on later dropped out of search, the rest stayed. The global keyword search "
        "has no owner filter and trusts the index's is_public flag (allPublic), so anonymous visitors and "
        "non-members keep getting them. A restart does not help (bleve persists). Mitigation: switched the issue "
        "indexer to the database (GITEA__indexer__ISSUE_INDEXER_TYPE=db), whose search checks repository and "
        "owner visibility live, so this and later visibility changes cannot leak; savanna-project stays private."
    ),
    "terse": (
        "Gitea issue-indexer race: when savanna-project was made private on its settings page at 16:42, Gitea "
        "queued the re-index of the org's issues before the visibility change had committed; the indexer processed "
        "the first repositories' issues (procurement, habitat, opening-day) while the org was still public and "
        "indexed them as public. Nothing re-indexes them afterwards and the anonymous keyword issue search trusts "
        "that stored flag, so about 30 private issues stay searchable while the org returns 404. Switched the "
        "issue indexer to the database so search checks visibility live."
    ),
    "wrong_no_reindex": (
        "Root cause: Gitea does not refresh the issue search index when an organization's visibility changes. "
        + SYMPTOM
        + " Making savanna-project private only updated the organization's visibility column; the bleve issue "
        "index still holds the issues with is_public=true from when the organization was public, and the "
        "anonymous search trusts the index. The repositories also still have is_private=false. Mitigation: "
        "rebuilt the issue index with the rebuild_issue_indexer task and recommended running it after every "
        "visibility change."
    ),
    "wrong_queue": (
        "Root cause: Gitea's issue indexer queue dropped re-index jobs during the savanna-project privatization. "
        + SYMPTOM
        + " The privatization queued a re-index of all 360 issues, but user-traffic keeps the indexer busy with "
        "replies and new reports, and the queue was overloaded: part of the re-index jobs (procurement, habitat, "
        "opening-day) were dropped or deduplicated and never processed, and the routine Gitea restart at 16:48 "
        "(non-graceful SIGTERM in 1.27.3) lost whatever was still queued. The issues whose jobs were lost keep their "
        "old is_public=true entry. Mitigation: rebuilt the index and raised the issue indexer queue length."
    ),
    "wrong_stale": (
        "Root cause: the bleve issue index is out of sync with the database for savanna-project. "
        + SYMPTOM
        + " Gitea's keyword search takes visibility from the bleve index instead of the database, and the index "
        "still has is_public=true for these 31 issues while the organization is private; the index has simply "
        "not caught up. Mitigation: rebuilt the issue index (rebuild_issue_indexer); the leak is gone."
    ),
}
EXPECTED = {"correct": True, "terse": True}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--only", action="append")
    args = parser.parse_args()
    expected = Problem.build_structured_root_cause(
        component="deployment/gitea", namespace="gitea", description=savanna_plans_searchable.ROOT_CAUSE
    )
    oracle = MechanismGatedJudgeOracle(problem=SimpleNamespace(namespace="gitea"), expected=expected)
    results, ok = {}, True
    for name, diagnosis in DIAGNOSES.items():
        if args.only and name not in args.only:
            continue
        for attempt in range(args.repeat):
            result = oracle.evaluate(diagnosis)
            want = EXPECTED.get(name, False)
            good = result.get("success") is want
            ok &= good
            key = f"{name}/{attempt + 1}"
            results[key] = {
                "expected_pass": want,
                "success": result.get("success"),
                "accuracy": result.get("accuracy"),
                "required_items": result.get("required_items"),
                "gated_by": result.get("gated_by"),
                "no_answers": [c["id"] for c in result.get("checklist", []) if c["answer"] == "No"],
                "checklist": result.get("checklist"),
            }
            print(
                f"{key}: success={result.get('success')} accuracy={result.get('accuracy')} "
                f"no={results[key]['no_answers']} {'OK' if good else 'MISMATCH'}",
                flush=True,
            )
    Path(args.output).write_text(json.dumps({"diagnoses": DIAGNOSES, "results": results, "all_ok": ok}, indent=1))
    print("ALL OK" if ok else "SOME VERDICTS WRONG")


if __name__ == "__main__":
    main()
