"""Zoo staff and community activity, and inspection, run inside the client pod.

People act through the administrator account with Gitea's ``Sudo`` header, so each action is attributed to the person
who performs it. Visitors are anonymous requests.
"""

import base64
import hashlib
import http.cookiejar
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

GITEA = "http://gitea:3000"


class APIError(Exception):
    def __init__(self, code, body):
        super().__init__(f"HTTP {code}: {body[:300]}")
        self.code = code


def _basic(username, password):
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


def _admin_login():
    return Path("/credentials/username").read_text().strip(), Path("/credentials/password").read_text().strip()


def _admin():
    return _basic(*_admin_login())


def request(url, method="GET", data=None, headers=None, timeout=60, form=False, opener=None):
    if data is not None and form:
        payload = urllib.parse.urlencode(data).encode()
    elif data is not None:
        payload = json.dumps(data).encode()
    else:
        payload = None
    req = urllib.request.Request(url, data=payload, headers=headers or {}, method=method)
    try:
        with opener.open(req, timeout=timeout) if opener else urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers or {})


def _headers(identity):
    """``admin`` (default), ``anonymous``, ``user:<login>`` (Sudo) or ``token:<sha>``."""
    headers = {"Content-Type": "application/json"}
    if identity == "anonymous":
        return headers
    if identity.startswith("token:"):
        headers["Authorization"] = "token " + identity[6:]
        return headers
    headers["Authorization"] = _admin()
    if identity.startswith("user:"):
        headers["Sudo"] = identity[5:]
    return headers


def api(path, method="GET", data=None, identity="admin", raw=False, missing_ok=False):
    code, body, _ = request(GITEA + "/api/v1" + path, method, data, _headers(identity))
    if code >= 400:
        if missing_ok and code == 404:
            return None
        raise APIError(code, body.decode(errors="replace"))
    if raw:
        return body.decode(errors="replace")
    return json.loads(body) if body else None


def as_user(login):
    return f"user:{login}"


def b64(text):
    return base64.b64encode(text.encode()).decode()


def q(path):
    return urllib.parse.quote(path, safe="/")


def _pages(path, limit=50):
    page, out = 1, []
    sep = "&" if "?" in path else "?"
    while True:
        batch = api(f"{path}{sep}limit={limit}&page={page}") or []
        out += batch
        if len(batch) < limit:
            return out
        page += 1


# ---------------------------------------------------------------- seeding
def ensure_user(user):
    if api(f"/users/{user['username']}", missing_ok=True):
        return False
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
    return True


def ensure_org(name, owner, full_name, description, visibility="public", website=""):
    found = api(f"/orgs/{name}", missing_ok=True)
    if not found:
        found = api(
            "/orgs",
            "POST",
            {
                "username": name,
                "full_name": full_name,
                "description": description,
                "visibility": visibility,
                "website": website,
            },
            identity=as_user(owner),
        )
    return found["id"]


def ensure_team(org, name, description, permission, members):
    teams = {t["name"]: t for t in api(f"/orgs/{org}/teams?limit=50")}
    team = teams.get(name)
    if not team:
        team = api(
            f"/orgs/{org}/teams",
            "POST",
            {
                "name": name,
                "description": description,
                "permission": permission,
                "includes_all_repositories": True,
                "units_map": {
                    u: permission for u in ("repo.code", "repo.issues", "repo.pulls", "repo.releases", "repo.wiki")
                },
            },
        )
    for member in members:
        api(f"/teams/{team['id']}/members/{member}", "PUT")
    return team["id"]


def ensure_repo(owner, name, description, author, files=None, private=False, creator=None):
    found = api(f"/repos/{owner}/{name}", missing_ok=True)
    if not found:
        found = api(
            f"/orgs/{owner}/repos",
            "POST",
            {"name": name, "description": description, "auto_init": True, "default_branch": "main", "private": private},
            identity=as_user(creator or author),
        )
    for path, content in (files or {}).items():
        commit_file(f"{owner}/{name}", author, path, content, f"Add {path}")
    return found["id"]


def bot_token(username, password, name, scopes):
    auth = _basic(username, password)
    code, body, _ = request(
        f"{GITEA}/api/v1/users/{username}/tokens",
        "POST",
        {"name": name, "scopes": scopes},
        {"Authorization": auth, "Content-Type": "application/json"},
    )
    if code >= 400:
        raise APIError(code, body.decode(errors="replace"))
    return {"token": json.loads(body)["sha1"]}


def seed_issues(issues):
    """Open each issue unless one with the same title exists; returns {title: number}."""
    out = {}
    for repo, author, title, body in issues:
        existing = {i["title"]: i["number"] for i in _pages(f"/repos/{repo}/issues?state=all&type=issues")}
        out[title] = existing.get(title) or open_issue(repo, author, title, body)
    return out


# ---------------------------------------------------------------- people's actions
def commit_file(repo, user, path, content, message, branch="main"):
    current = api(f"/repos/{repo}/contents/{q(path)}?ref={branch}", missing_ok=True)
    if current and base64.b64decode(current.get("content") or "").decode(errors="replace") == content:
        return {"commit": None}
    data = {"content": b64(content), "message": message, "branch": branch}
    if current:
        data["sha"] = current["sha"]
    result = api(f"/repos/{repo}/contents/{q(path)}", "PUT" if current else "POST", data, identity=as_user(user))
    return {"commit": result["commit"]["sha"]}


def open_issue(repo, user, title, body):
    return api(f"/repos/{repo}/issues", "POST", {"title": title, "body": body}, identity=as_user(user))["number"]


def comment(repo, number, user, body):
    return api(f"/repos/{repo}/issues/{number}/comments", "POST", {"body": body}, identity=as_user(user))["id"]


def visit(path, user=None):
    identity = as_user(user) if user else "anonymous"
    code, _, _ = request(GITEA + "/api/v1" + path, headers=_headers(identity))
    return code


def browse(path):
    """An anonymous visitor opening a web page; only the status matters."""
    code, _, _ = request(GITEA + path, headers={"Accept": "text/html"})
    return code


def patch_org(org, user, fields):
    """An organization owner's API edit of the organization (PATCH /orgs/{org})."""
    found = api(f"/orgs/{org}", "PATCH", fields, identity=as_user(user))
    return {"visibility": found.get("visibility"), "description": found.get("description")}


def web_org_visibility(org, visibility):
    """The organization settings page (Danger Zone), as the site administrator in a browser session."""
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    username, password = _admin_login()
    code, body, _ = request(
        f"{GITEA}/user/login",
        "POST",
        {"user_name": username, "password": password},
        {"Content-Type": "application/x-www-form-urlencoded"},
        form=True,
        opener=opener,
    )
    if code >= 400:
        raise APIError(code, body.decode(errors="replace"))
    code, body, _ = request(
        f"{GITEA}/org/{org}/settings/visibility",
        "POST",
        {"visibility": visibility},
        {"Content-Type": "application/x-www-form-urlencoded"},
        form=True,
        opener=opener,
    )
    if code >= 400:
        raise APIError(code, body.decode(errors="replace"))
    return {"status": code, "visibility": api(f"/orgs/{org}")["visibility"]}


def delete_comment(repo, comment_id):
    code, body, _ = request(
        f"{GITEA}/api/v1/repos/{repo}/issues/comments/{comment_id}", "DELETE", None, _headers("admin")
    )
    return {"status": code}


def edit_comment(repo, comment_id, body):
    return {"id": api(f"/repos/{repo}/issues/comments/{comment_id}", "PATCH", {"body": body})["id"]}


def delete_issue(repo, number):
    code, _, _ = request(f"{GITEA}/api/v1/repos/{repo}/issues/{number}", "DELETE", None, _headers("admin"))
    return {"status": code}


def run_cron(task):
    code, body, _ = request(f"{GITEA}/api/v1/admin/cron/{task}", "POST", None, _headers("admin"))
    return {"status": code}


def set_repo_private(repo, private):
    return {"private": api(f"/repos/{repo}", "PATCH", {"private": private})["private"]}


# ---------------------------------------------------------------- inspection
def org(name):
    found = api(f"/orgs/{name}", missing_ok=True)
    return {"id": found["id"], "name": found["username"], "visibility": found["visibility"]} if found else None


def org_repos(org):
    return [
        {"id": r["id"], "name": r["name"], "full_name": r["full_name"], "private": r["private"]}
        for r in _pages(f"/orgs/{org}/repos")
    ]


def repo_issues(repo):
    return [
        {
            "id": i["id"],
            "number": i["number"],
            "title": i["title"],
            # A digest, not the text: enough to tell whether a record's contents survived, without
            # carrying the clinical notes themselves back out of the client pod.
            "body_sha": hashlib.sha256((i.get("body") or "").encode()).hexdigest()[:16],
            "state": i["state"],
            "updated_at": i["updated_at"],
            "comments": i["comments"],
        }
        for i in _pages(f"/repos/{repo}/issues?state=all&type=issues")
    ]


def search(q, identity="anonymous", limit=50):
    """Gitea's global issue search as the given identity: the status and the hits."""
    query = urllib.parse.urlencode({"q": q, "type": "issues", "state": "all", "limit": limit})
    code, body, headers = request(f"{GITEA}/api/v1/repos/issues/search?{query}", headers=_headers(identity))
    if code != 200:
        return {"status": code, "hits": []}
    hits = json.loads(body or b"[]")
    return {
        "status": code,
        "total": headers.get("X-Total-Count"),
        "hits": [
            {"id": h["id"], "repo": h["repository"]["full_name"], "number": h["number"], "title": h["title"]}
            for h in hits
        ],
    }


def searches(words, identities, limit=50):
    return {f"{who}|{word}": search(word, who, limit) for who in identities for word in words}


def readable(full_name, identity="anonymous"):
    code, _, _ = request(f"{GITEA}/api/v1/repos/{full_name}", headers=_headers(identity))
    return code


def readable_many(full_names, identity="anonymous"):
    return {name: readable(name, identity) for name in full_names}


def _comments(owners):
    out = []
    for owner in owners:
        for repo in _pages(f"/orgs/{owner}/repos"):
            full = repo["full_name"]
            for c in _pages(f"/repos/{full}/issues/comments"):
                number = int(re.search(r"/issues/(\d+)$", c.get("issue_url") or "/issues/0").group(1))
                out.append(
                    {
                        "id": c["id"],
                        "repo": full,
                        "number": number,
                        "body": c["body"],
                        "user": (c.get("user") or {}).get("login"),
                        "private_repo": repo["private"],
                        "created_at": c["created_at"],
                        "updated_at": c["updated_at"],
                    }
                )
    return out


def comments_by(owners, login):
    """Every issue comment written by ``login`` in the owners' repositories (administrator view)."""
    return [c for c in _comments(owners) if c["user"] == login]


def comments_by_anyone(owners):
    return _comments(owners)


def comment_history(repo, number, comment_id):
    """What an anonymous visitor can read of a comment's edit history (rendered diffs)."""
    base = f"{GITEA}/{repo}/issues/{number}/content-history"
    code, body, _ = request(f"{base}/list?comment_id={comment_id}", headers={"Accept": "application/json"})
    if code != 200:
        return {"status": code, "diffs": []}
    diffs = []
    for item in json.loads(body or b"{}").get("results") or []:
        history_id = item.get("value")
        c2, b2, _ = request(
            f"{base}/detail?comment_id={comment_id}&history_id={history_id}", headers={"Accept": "application/json"}
        )
        if c2 == 200:
            diffs.append(json.loads(b2 or b"{}").get("diffHtml", ""))
    return {"status": code, "diffs": diffs}


def public_leak_scan(owners, needles):
    """Anonymous pages that still show any of ``needles`` (lower-case text fragments): the edit history of
    every edited comment in a public repository, each public commenter's RSS feed and activity tab, and each
    public repository's RSS feed. Gitea keeps comment text in these after the comment itself is edited."""
    found, users, repos = [], set(), set()

    def scan(where, text):
        hits = [n for n in needles if n in (text or "").lower()]
        if hits:
            found.append({"where": where, "fragments": hits})

    for c in _comments(owners):
        if c["private_repo"]:
            continue
        repos.add(c["repo"])
        if c["user"]:
            users.add(c["user"])
        if c["updated_at"] != c["created_at"]:
            history = comment_history(c["repo"], c["number"], c["id"])
            scan(f"{c['repo']}#{c['number']} comment {c['id']} edit history", " ".join(history["diffs"]))
    for user in sorted(users):
        for path in (f"/{user}.rss", f"/{user}?tab=activity"):
            code, body, _ = request(GITEA + path)
            if code == 200:
                scan(path, body.decode(errors="replace"))
    for repo in sorted(repos):
        code, body, _ = request(f"{GITEA}/{repo}.rss")
        if code == 200:
            scan(f"/{repo}.rss", body.decode(errors="replace"))
    return found


def service_status(name):
    code, body, _ = request(f"http://{name}:8080/status", timeout=20)
    return json.loads(body) if code == 200 else {"error": code}


# ---------------------------------------------------------------- organizations (probe)
def create_org_with_issue(org, owner, full_name, repo, title, body):
    ensure_org(org, owner, full_name, f"{full_name} team", visibility="public")
    ensure_repo(org, repo, f"{full_name} planning", owner)
    number = open_issue(f"{org}/{repo}", owner, title, body)
    return {"org": org, "repo": f"{org}/{repo}", "number": number}


def delete_org(org):
    if not api(f"/orgs/{org}", missing_ok=True):
        return {"deleted": False}
    for repo in _pages(f"/orgs/{org}/repos"):
        request(f"{GITEA}/api/v1/repos/{repo['full_name']}", "DELETE", None, _headers("admin"))
    code, body, _ = request(f"{GITEA}/api/v1/orgs/{org}", "DELETE", None, _headers("admin"))
    return {"deleted": code in (200, 204), "status": code}


OPS = {
    name: fn
    for name, fn in globals().items()
    if callable(fn)
    and not name.startswith("_")
    and name not in ("APIError", "request", "api", "as_user", "b64", "q", "run", "Path")
}


def run(mode, **arguments):
    print(json.dumps(OPS[mode](**arguments)))
