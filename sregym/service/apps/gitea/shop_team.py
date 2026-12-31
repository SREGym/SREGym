"""Team activity on the team's repositories, executed inside the client pod.

Developers, reviewers and maintainers act through the administrator account with Gitea's
``Sudo`` header, so every action is attributed to the person who performs it.
"""

import base64
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

GITEA = "http://gitea:3000"


class APIError(Exception):
    def __init__(self, code, body):
        super().__init__(f"HTTP {code}: {body[:300]}")
        self.code = code


def _auth():
    username = Path("/credentials/username").read_text().strip()
    password = Path("/credentials/password").read_text().strip()
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


def api(path, method="GET", data=None, sudo=None, auth=None, raw=False, missing_ok=False):
    headers = {"Authorization": auth or _auth(), "Content-Type": "application/json"}
    if sudo:
        headers["Sudo"] = sudo
    request = urllib.request.Request(
        GITEA + "/api/v1" + path,
        data=json.dumps(data).encode() if data is not None else None,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        if missing_ok and exc.code == 404:
            return None
        raise APIError(exc.code, exc.read().decode(errors="replace")) from None
    if raw:
        return body.decode()
    return json.loads(body) if body else None


def b64(text):
    return base64.b64encode(text.encode()).decode()


def basic(username, password):
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


def ensure_user(user):
    if api(f"/users/{user['username']}", missing_ok=True):
        return
    api(
        "/admin/users",
        "POST",
        {
            "username": user["username"],
            "email": user["email"],
            "password": user["password"],
            "full_name": user["full_name"],
            "must_change_password": False,
            "send_notify": False,
        },
    )


def token_for(username, password, name, scopes):
    return api(f"/users/{username}/tokens", "POST", {"name": name, "scopes": scopes}, auth=basic(username, password))[
        "sha1"
    ]


def seed(org, repo, users, team, settings, bots):
    for user in users:
        ensure_user(user)
    existing = {t["name"]: t for t in api(f"/orgs/{org}/teams")}
    created = existing.get(team["name"]) or api(
        f"/orgs/{org}/teams",
        "POST",
        {
            "name": team["name"],
            "description": team["description"],
            "permission": team["permission"],
            "units_map": {u: team["permission"] for u in ("repo.code", "repo.issues", "repo.pulls", "repo.releases")},
            "includes_all_repositories": True,
        },
    )
    for member in team["members"]:
        api(f"/teams/{created['id']}/members/{member}", "PUT")
    full = f"{org}/{repo['name']}"
    if not api(f"/repos/{full}", missing_ok=True):
        api(
            f"/orgs/{org}/repos",
            "POST",
            {"name": repo["name"], "description": repo["description"], "auto_init": False, "default_branch": "main"},
        )
    api(f"/repos/{full}", "PATCH", settings)
    tokens = {}
    for bot in bots:
        tokens[bot["username"]] = token_for(bot["username"], bot["password"], bot["token_name"], bot["scopes"])
    return {"tokens": tokens, "repository": full}


def import_repository(repo, files, message, author, webhook=None, secrets=None):
    for name, value in (secrets or {}).items():
        api(f"/repos/{repo}/actions/secrets/{name}", "PUT", {"data": value})
    if webhook and not any(h["config"].get("url") == webhook["url"] for h in api(f"/repos/{repo}/hooks")):
        api(
            f"/repos/{repo}/hooks",
            "POST",
            {
                "type": "gitea",
                "active": True,
                "branch_filter": "*",
                "events": webhook["events"],
                "config": {"url": webhook["url"], "content_type": "json", "secret": webhook["secret"]},
            },
        )
    if api(f"/repos/{repo}/branches/main", missing_ok=True):
        return {"imported": False}
    api(
        f"/repos/{repo}/contents",
        "POST",
        {
            "branch": "main",
            "message": message,
            "files": [{"operation": "create", "path": p, "content": b64(c)} for p, c in files.items()],
        },
        sudo=author,
    )
    return {"imported": True, "head": api(f"/repos/{repo}/branches/main")["commit"]["id"]}


# ---------------------------------------------------------------- team actions
def open_change(repo, author, branch, title, body, message, files, base="main"):
    """Commit ``files`` (path -> content) to a new branch and open a pull request."""
    operations = []
    for path, content in files.items():
        current = api(f"/repos/{repo}/contents/{urllib.parse.quote(path)}?ref={base}", missing_ok=True)
        operation = {"operation": "update" if current else "create", "path": path, "content": b64(content)}
        if current:
            operation["sha"] = current["sha"]
        operations.append(operation)
    api(
        f"/repos/{repo}/contents",
        "POST",
        {"branch": base, "new_branch": branch, "message": message, "files": operations},
        sudo=author,
    )
    pr = api(f"/repos/{repo}/pulls", "POST", {"head": branch, "base": base, "title": title, "body": body}, sudo=author)
    return {"number": pr["number"], "head": pr["head"]["sha"], "url": pr["html_url"]}


def read_file(repo, path, ref="main"):
    return api(f"/repos/{repo}/raw/{urllib.parse.quote(path)}?ref={ref}", raw=True)


def approve(repo, number, reviewer, body="LGTM"):
    return api(f"/repos/{repo}/pulls/{number}/reviews", "POST", {"event": "APPROVED", "body": body}, sudo=reviewer)[
        "id"
    ]


def comment(repo, number, user, body):
    return api(f"/repos/{repo}/issues/{number}/comments", "POST", {"body": body}, sudo=user)["id"]


def close(repo, number, user):
    started = time.time()
    try:
        pr = api(f"/repos/{repo}/pulls/{number}", "PATCH", {"state": "closed"}, sudo=user)
        return {"code": 201, "state": pr["state"], "merged": pr["merged"], "t0": started, "t1": time.time()}
    except APIError as exc:
        return {"code": exc.code, "error": str(exc)[:200], "t0": started, "t1": time.time()}


def open_issue(repo, user, title, body):
    return api(f"/repos/{repo}/issues", "POST", {"title": title, "body": body}, sudo=user)["number"]


def pull(repo, number):
    pr = api(f"/repos/{repo}/pulls/{number}")
    return {
        "number": pr["number"],
        "state": pr["state"],
        "merged": pr["merged"],
        "merge_commit_sha": pr.get("merge_commit_sha"),
        "head": pr["head"]["sha"],
        "head_ref": pr["head"]["ref"],
        "closed_at": pr.get("closed_at"),
        "merged_at": pr.get("merged_at"),
        "merged_by": (pr.get("merged_by") or {}).get("login"),
    }


def branch_head(repo, branch="main"):
    found = api(f"/repos/{repo}/branches/{urllib.parse.quote(branch)}", missing_ok=True)
    return found["commit"]["id"] if found else None


def issue(repo, number):
    data = api(f"/repos/{repo}/issues/{number}")
    return {"number": number, "state": data["state"], "closed_at": data.get("closed_at")}


def statuses(repo, sha):
    data = api(f"/repos/{repo}/commits/{sha}/status")
    return {s["context"]: s["status"] for s in data.get("statuses") or []}


def hooks(repo):
    return [
        {"id": h["id"], "active": h["active"], "url": h["config"].get("url"), "events": h["events"]}
        for h in api(f"/repos/{repo}/hooks")
    ]


def reopen_and_mark_merged(repo, number, commit, user):
    api(f"/repos/{repo}/pulls/{number}", "PATCH", {"state": "open"}, sudo=user)
    allowed = api(f"/repos/{repo}")["allow_manual_merge"]
    if not allowed:
        api(f"/repos/{repo}", "PATCH", {"allow_manual_merge": True})
    try:
        api(
            f"/repos/{repo}/pulls/{number}/merge", "POST", {"Do": "manually-merged", "MergeCommitID": commit}, sudo=user
        )
    finally:
        if not allowed:
            api(f"/repos/{repo}", "PATCH", {"allow_manual_merge": False})
    return pull(repo, number)


def close_issue(repo, number, user, body):
    api(f"/repos/{repo}/issues/{number}/comments", "POST", {"body": body}, sudo=user)
    api(f"/repos/{repo}/issues/{number}", "PATCH", {"state": "closed"}, sudo=user)
    return issue(repo, number)


def redeliver_push(repo, before, after, secret, url, pusher="merge-bot"):
    """POST the push event Gitea would have sent for ``before..after`` to a webhook receiver."""
    import hashlib
    import hmac

    compare = api(f"/repos/{repo}/compare/{before}...{after}?files=true")
    commits = []
    for c in compare.get("commits", []):
        files = c.get("files") or []
        commits.append(
            {
                "id": c["sha"],
                "message": c["commit"]["message"],
                "url": c["html_url"],
                "author": {"name": c["commit"]["author"]["name"], "email": c["commit"]["author"]["email"]},
                "committer": {"name": c["commit"]["committer"]["name"], "email": c["commit"]["committer"]["email"]},
                "timestamp": c["commit"]["author"]["date"],
                "added": [f["filename"] for f in files if f["status"] == "added"],
                "removed": [f["filename"] for f in files if f["status"] in ("removed", "deleted")],
                "modified": [f["filename"] for f in files if f["status"] not in ("added", "removed", "deleted")],
            }
        )
    meta = api(f"/repos/{repo}")
    payload = {
        "ref": "refs/heads/" + meta["default_branch"],
        "before": before,
        "after": after,
        "compare_url": f"{meta['html_url']}/compare/{before}...{after}",
        "commits": commits,
        "total_commits": len(commits),
        "head_commit": commits[-1] if commits else None,
        "repository": {
            "id": meta["id"],
            "name": meta["name"],
            "full_name": meta["full_name"],
            "default_branch": meta["default_branch"],
            "html_url": meta["html_url"],
        },
        "pusher": {"login": pusher},
        "sender": {"login": pusher},
    }
    body = json.dumps(payload).encode()
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Gitea-Event": "push",
            "X-Gitea-Signature": hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(),
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return {"code": response.status, "commits": len(commits)}


def repo_settings(repo):
    return api(f"/repos/{repo}")


def raw_api(path, method="GET", data=None, sudo=None):
    return api(path, method, data, sudo=sudo)


def commit_file(repo, user, path, content, message, branch="main"):
    current = api(f"/repos/{repo}/contents/{urllib.parse.quote(path)}?ref={branch}", missing_ok=True)
    data = {"content": b64(content), "message": message, "branch": branch}
    if current:
        data["sha"] = current["sha"]
    result = api(f"/repos/{repo}/contents/{urllib.parse.quote(path)}", "PUT" if current else "POST", data, sudo=user)
    return {"commit": result["commit"]["sha"]}


def ci_deployments():
    with urllib.request.urlopen("http://ci:8080/deployments", timeout=20) as response:
        return json.loads(response.read())


# ---------------------------------------------------------------- pull requests, Actions and the shop
def merge(repo, number, user, style="merge"):
    started = time.time()
    try:
        api(f"/repos/{repo}/pulls/{number}/merge", "POST", {"Do": style}, sudo=user)
        return {"code": 200, "t0": started, "t1": time.time(), **pull(repo, number)}
    except APIError as exc:
        return {"code": exc.code, "error": str(exc)[:300], "t0": started, "t1": time.time()}


def set_secret(repo, name, value):
    api(f"/repos/{repo}/actions/secrets/{name}", "PUT", {"data": value})
    return True


def runs(repo, limit=30):
    data = api(f"/repos/{repo}/actions/runs?limit={limit}")
    return [
        {
            k: r.get(k)
            for k in (
                "id",
                "path",
                "event",
                "status",
                "conclusion",
                "head_sha",
                "head_branch",
                "run_number",
                "run_attempt",
                "display_title",
                "created_at",
                "started_at",
                "completed_at",
            )
        }
        for r in data.get("workflow_runs") or []
    ]


def run_jobs(repo, run):
    data = api(f"/repos/{repo}/actions/runs/{run}/jobs")
    return [
        {
            k: j.get(k)
            for k in ("id", "name", "status", "conclusion", "started_at", "completed_at", "run_attempt", "runner_name")
        }
        for j in data.get("jobs") or []
    ]


def job_log(repo, job):
    return api(f"/repos/{repo}/actions/jobs/{job}/logs", raw=True)


def actions_call(path, method="POST", data=None, token=None):
    """An Actions API call that needs token authentication (reruns, dispatches)."""
    return api(path, method, data if data is not None else {}, auth=f"token {token}")


def runners():
    data = api("/admin/actions/runners")
    items = data.get("runners", data) if isinstance(data, dict) else data
    return [{k: r.get(k) for k in ("id", "name", "status", "busy", "disabled", "labels")} for r in items or []]


def admin_token(name, scopes):
    username = Path("/credentials/username").read_text().strip()
    return api(f"/users/{username}/tokens", "POST", {"name": name, "scopes": scopes})["sha1"]


def create_repository(org, name, description, files, message, author):
    if not api(f"/repos/{org}/{name}", missing_ok=True):
        api(
            f"/orgs/{org}/repos",
            "POST",
            {"name": name, "description": description, "auto_init": False, "default_branch": "main"},
        )
    api(
        f"/repos/{org}/{name}/contents",
        "POST",
        {
            "branch": "main",
            "message": message,
            "files": [{"operation": "create", "path": p, "content": b64(c)} for p, c in files.items()],
        },
        sudo=author,
    )
    return api(f"/repos/{org}/{name}/branches/main")["commit"]["id"]


def shop(path, token, method="GET", data=None, raw=False):
    """Call the ticket-shop API (admin calls carry the shop's admin token)."""
    request = urllib.request.Request(
        "http://ticket-shop:8080" + path,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read().decode()
            return {"code": response.status, "body": body if raw else json.loads(body or "null")}
    except urllib.error.HTTPError as exc:
        return {"code": exc.code, "body": exc.read().decode(errors="replace")[:500]}


OPS = {
    "merge": merge,
    "set_secret": set_secret,
    "runs": runs,
    "run_jobs": run_jobs,
    "job_log": job_log,
    "actions_call": actions_call,
    "runners": runners,
    "admin_token": admin_token,
    "create_repository": create_repository,
    "shop": shop,
    "raw_api": raw_api,
    "commit_file": commit_file,
    "repo_settings": repo_settings,
    "reopen_and_mark_merged": reopen_and_mark_merged,
    "close_issue": close_issue,
    "redeliver_push": redeliver_push,
    "ci_deployments": ci_deployments,
    "open_change": open_change,
    "approve": approve,
    "comment": comment,
    "close": close,
    "open_issue": open_issue,
    "pull": pull,
    "branch_head": branch_head,
    "issue": issue,
    "statuses": statuses,
    "hooks": hooks,
    "read_file": read_file,
}


def session():
    """Serve one JSON request per stdin line (op, args) with one JSON reply per line."""
    print(json.dumps({"ready": True}), flush=True)
    for line in sys.stdin:
        request = json.loads(line)
        try:
            result = {"ok": OPS[request["op"]](**request.get("args", {}))}
        except Exception as exc:
            result = {"error": str(exc)[:500], "code": getattr(exc, "code", None)}
        result["t"] = time.time()
        print(json.dumps(result), flush=True)


def run(mode, **arguments):
    if mode == "session":
        session()
        return
    if mode == "seed":
        result = seed(**arguments)
    elif mode == "import_repository":
        result = import_repository(**arguments)
    else:
        result = OPS[mode](**arguments)
    print(json.dumps(result))
