"""Seeding, people's actions and read-only inspection for the zoo's Gitea, run inside the client pod.

People act through the administrator account with Gitea's ``Sudo`` header (API) or through their own
web session (settings pages), so every action is attributed to the person who performs it. Visitors are
anonymous requests.
"""

import base64
import concurrent.futures
import http.cookiejar
import json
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


def _basic(username, password):
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


def _admin():
    return _basic(Path("/credentials/username").read_text().strip(), Path("/credentials/password").read_text().strip())


def request(url, method="GET", data=None, headers=None, timeout=60):
    req = urllib.request.Request(
        url, data=json.dumps(data).encode() if data is not None else None, headers=headers or {}, method=method
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers


def api(path, method="GET", data=None, sudo=None, auth=None, missing_ok=False, anonymous=False):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if not anonymous:
        headers["Authorization"] = auth or _admin()
    if sudo:
        headers["Sudo"] = sudo
    code, body, _ = request(GITEA + "/api/v1" + path, method, data, headers)
    if code >= 400:
        if missing_ok and code == 404:
            return None
        raise APIError(code, body.decode(errors="replace"))
    return json.loads(body) if body else None


def b64(text):
    return base64.b64encode(text.encode()).decode()


# ---------------------------------------------------------------- seeding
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


def ensure_org(org):
    if not api(f"/orgs/{org['name']}", missing_ok=True):
        api(
            "/orgs",
            "POST",
            {
                "username": org["name"],
                "full_name": org["full_name"],
                "description": org["description"],
                "visibility": org["visibility"],
            },
            sudo=org.get("owner"),
        )
    teams = {t["name"]: t for t in api(f"/orgs/{org['name']}/teams?limit=50")}
    for team in org.get("teams", []):
        found = teams.get(team["name"])
        if not found:
            found = api(
                f"/orgs/{org['name']}/teams",
                "POST",
                {
                    "name": team["name"],
                    "description": team["description"],
                    "permission": team["permission"],
                    "units_map": {
                        u: team["permission"]
                        for u in ("repo.code", "repo.issues", "repo.pulls", "repo.releases", "repo.wiki")
                    },
                    "includes_all_repositories": True,
                },
            )
        for member in team["members"]:
            api(f"/teams/{found['id']}/members/{member}", "PUT")


def ensure_repo(repo):
    owner, name = repo["full_name"].split("/")
    if api(f"/repos/{owner}/{name}", missing_ok=True):
        return
    endpoint = f"/orgs/{owner}/repos" if repo.get("org", True) else "/user/repos"
    api(
        endpoint,
        "POST",
        {
            "name": name,
            "description": repo["description"],
            "private": repo.get("private", False),
            "auto_init": True,
            "default_branch": "main",
        },
        sudo=repo["creator"],
    )
    if repo.get("readme"):
        current = api(f"/repos/{owner}/{name}/contents/README.md")
        api(
            f"/repos/{owner}/{name}/contents/README.md",
            "PUT",
            {
                "content": b64(repo["readme"]),
                "sha": current["sha"],
                "message": "Describe the project",
            },
            sudo=repo["creator"],
        )
    time.sleep(repo.get("pause", 0))


def create_issue(item):
    created = api(
        f"/repos/{item['repo']}/issues", "POST", {"title": item["title"], "body": item["body"]}, sudo=item["author"]
    )
    for reply in item.get("replies", []):
        api(
            f"/repos/{item['repo']}/issues/{created['number']}/comments",
            "POST",
            {"body": reply["body"]},
            sudo=reply["author"],
        )
    if item.get("closed"):
        api(f"/repos/{item['repo']}/issues/{created['number']}", "PATCH", {"state": "closed"}, sudo=item["author"])
    return created["number"]


def seed(users, orgs, repos, issues, stars, tokens):
    for user in users:
        ensure_user(user)
    for org in orgs:
        ensure_org(org)
    for repo in repos:
        ensure_repo(repo)
    existing = {}
    for repo in {i["repo"] for i in issues}:
        existing[repo] = {i["title"] for i in all_issues(repo)}
    todo = [i for i in issues if i["title"] not in existing[i["repo"]]]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(create_issue, todo))
    for username, full_name in stars:
        api(f"/user/starred/{full_name}", "PUT", sudo=username)
    issued = {}
    for item in tokens:
        token = api(
            f"/users/{item['username']}/tokens",
            "POST",
            {"name": item["name"], "scopes": item["scopes"]},
            auth=_basic(item["username"], item["password"]),
        )
        issued[item["username"]] = token["sha1"]
    return {"issues_created": len(todo), "tokens": issued}


def all_issues(repo, state="all", auth=None, anonymous=False):
    out, page = [], 1
    while True:
        batch = (
            api(f"/repos/{repo}/issues?state={state}&type=issues&limit=50&page={page}", auth=auth, anonymous=anonymous)
            or []
        )
        out += batch
        if len(batch) < 50:
            return out
        page += 1


# ---------------------------------------------------------------- web sessions (settings pages)
def web_session(username, password):
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    opener.open(GITEA + "/user/login", timeout=30).read()
    form = urllib.parse.urlencode({"user_name": username, "password": password}).encode()
    opener.open(GITEA + "/user/login", data=form, timeout=30).read()
    return opener


def web_post(opener, path, fields, timeout=120):
    started = time.time()
    try:
        response = opener.open(GITEA + path, data=urllib.parse.urlencode(fields).encode(), timeout=timeout)
        body, status = response.read().decode(errors="replace"), response.status
    except urllib.error.HTTPError as exc:
        body, status = exc.read().decode(errors="replace"), exc.code
    return {"status": status, "seconds": round(time.time() - started, 3), "body": body[:300], "at": started}


def org_visibility(username, password, org, visibility, post_at=None):
    """Change an organization's visibility on its settings page (Danger Zone), at ``post_at`` if given."""
    opener = web_session(username, password)
    if post_at:
        time.sleep(max(0.0, post_at - time.time()))
    return web_post(opener, f"/org/{org}/settings/visibility", {"visibility": visibility})


def repo_visibility(username, password, repo, private):
    """Change a repository's visibility on its settings page (Danger Zone)."""
    opener = web_session(username, password)
    fields = {"action": "visibility", "private": "true" if private else "false", "confirm_repo_name": repo}
    return web_post(opener, f"/{repo}/settings", fields)


# ---------------------------------------------------------------- searches and checks
def search(q, username=None, password=None, state="all", limit=50, max_pages=40):
    """Gitea's global keyword issue search, as an anonymous visitor or as a signed-in person."""
    auth = _basic(username, password) if username else None
    hits, page, total = [], 1, None
    while page <= max_pages:
        query = urllib.parse.urlencode({"q": q, "type": "issues", "state": state, "limit": limit, "page": page})
        headers = {"Accept": "application/json"}
        if auth:
            headers["Authorization"] = auth
        code, body, response_headers = request(GITEA + "/api/v1/repos/issues/search?" + query, headers=headers)
        if code != 200:
            raise APIError(code, body.decode(errors="replace"))
        batch = json.loads(body)
        total = int(response_headers.get("X-Total-Count") or 0)
        hits += [
            {"id": i["id"], "repo": i["repository"]["full_name"], "number": i["number"], "title": i["title"]}
            for i in batch
        ]
        if len(batch) < limit:
            break
        page += 1
    return {"q": q, "total": total, "hits": hits}


def searches(queries, username=None, password=None):
    return [search(q, username, password) for q in queries]


def anonymous_status(paths):
    """HTTP status an anonymous visitor gets for each API path."""
    return {p: request(GITEA + "/api/v1" + p, headers={"Accept": "application/json"})[0] for p in paths}


def comment(repo, number, user, body):
    return api(f"/repos/{repo}/issues/{number}/comments", "POST", {"body": body}, sudo=user)["id"]


def open_issue(repo, user, title, body):
    return api(f"/repos/{repo}/issues", "POST", {"title": title, "body": body}, sudo=user)["number"]


def repo_private(repo, user, private=True):
    """Change a repository's visibility with the API (repository edit), as ``user``."""
    return {"private": api(f"/repos/{repo}", "PATCH", {"private": private}, sudo=user)["private"]}


def close_issue(repo, number, user):
    api(f"/repos/{repo}/issues/{number}", "PATCH", {"state": "closed"}, sudo=user)
    return {"closed": number}


def delete_org(org):
    """Delete an organization with its repositories (administrator)."""
    for repo in api(f"/orgs/{org}/repos?limit=50") or []:
        api(f"/repos/{org}/{repo['name']}", "DELETE")
    api(f"/orgs/{org}", "DELETE", missing_ok=True)
    return {"deleted": org}


def help_search(topic):
    query = urllib.parse.urlencode({"q": topic})
    code, body, _ = request("http://help-center:8080/search?" + query, timeout=90)
    return {"status": code, **(json.loads(body) if code == 200 else {"body": body.decode(errors="replace")[:300]})}


def run_cron(task):
    code, body, _ = request(GITEA + f"/api/v1/admin/cron/{task}", "POST", None, {"Authorization": _admin()})
    return {"status": code, "body": body.decode(errors="replace")[:200]}


def cron_tasks():
    return api("/admin/cron?limit=50")


def healthy():
    code, body, _ = request(GITEA + "/api/healthz")
    return {"status": code, "body": body.decode(errors="replace")[:300]}


def run(mode, **arguments):
    print(json.dumps(globals()[mode](**arguments)))
