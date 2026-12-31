"""GitLab API calls of the support team, run in the application-client pod."""

import urllib.parse


def as_user(client, token):
    client.headers["PRIVATE-TOKEN"] = token
    return client


def as_admin(client):
    client.headers["PRIVATE-TOKEN"] = client.token
    return client


def seed(client, team, group, projects, password):
    as_admin(client)
    admin = client.call("GET", "/api/v4/user")
    if not admin["email"].endswith("@example.test"):
        # the administrator's own notifications go to the team's provider too
        client.call(
            "PUT", f"/api/v4/users/{admin['id']}", {"email": "gitlab-admin@example.test", "skip_reconfirmation": True}
        )
    users = {}
    for person in team:
        found = client.call("GET", "/api/v4/users?username=" + person["username"])
        user = (
            found[0]
            if found
            else client.call("POST", "/api/v4/users", {**person, "password": password, "skip_confirmation": True})
        )
        users[person["username"]] = user["id"]
    existing = client.call("GET", "/api/v4/groups?search=" + group["path"])
    grp = next((g for g in existing if g["path"] == group["path"]), None) or client.call(
        "POST", "/api/v4/groups", {"name": group["name"], "path": group["path"], "visibility": "private"}
    )
    project_ids = {}
    for project in projects:
        try:
            found = client.call(
                "GET", "/api/v4/projects/" + urllib.parse.quote(f"{group['path']}/{project['path']}", safe="")
            )
        except RuntimeError:
            found = client.call(
                "POST",
                "/api/v4/projects",
                {**project, "namespace_id": grp["id"], "visibility": "private", "initialize_with_readme": True},
            )
        project_ids[project["path"]] = found["id"]
    for user_id in users.values():
        try:
            client.call("POST", f"/api/v4/groups/{grp['id']}/members", {"user_id": user_id, "access_level": 30})
        except RuntimeError as exc:
            if "409" not in str(exc):
                raise
    tokens = {}
    for username, user_id in users.items():
        token = client.call(
            "POST",
            f"/api/v4/users/{user_id}/personal_access_tokens",
            {"name": "laptop", "scopes": ["api"], "expires_at": "2027-06-30"},
        )
        tokens[username] = token["token"]
    for username in users:
        as_user(client, tokens[username])
        client.call("PUT", f"/api/v4/groups/{grp['id']}/notification_settings", {"level": "watch"})
    as_admin(client)
    return {"tokens": tokens, "projects": project_ids, "group": grp["id"], "users": users}


def ping(client):
    return as_admin(client).call("GET", "/api/v4/version")


def open_issue(client, token, project, title, description, labels=""):
    as_user(client, token)
    issue = client.call(
        "POST", f"/api/v4/projects/{project}/issues", {"title": title, "description": description, "labels": labels}
    )
    return {
        "id": issue["id"],
        "iid": issue["iid"],
        "project": issue["project_id"],
        "title": issue["title"],
        "author": issue["author"]["username"],
        "created_at": issue["created_at"],
        "reference": issue["references"]["full"],
    }


def comment(client, token, project, iid, body):
    as_user(client, token)
    note = client.call("POST", f"/api/v4/projects/{project}/issues/{iid}/notes", {"body": body})
    return {
        "id": note["id"],
        "project": project,
        "iid": iid,
        "author": note["author"]["username"],
        "created_at": note["created_at"],
    }


def close(client, token, project, iid):
    as_user(client, token)
    issue = client.call("PUT", f"/api/v4/projects/{project}/issues/{iid}", {"state_event": "close"})
    return {"state": issue["state"]}


def open_issues(client, token, group, limit=30):
    as_user(client, token)
    items = client.call("GET", f"/api/v4/groups/{group}/issues?state=opened&per_page={limit}&order_by=created_at")
    return [{"id": i["id"], "iid": i["iid"], "project": i["project_id"], "title": i["title"]} for i in items]


def events(client, group, since=None):
    """Every issue and every user comment in the group (admin view): what GitLab notifies the team about."""
    as_admin(client)
    issues, page = [], 1
    while True:
        query = {"scope": "all", "state": "all", "per_page": 100, "page": page, "sort": "asc"}
        if since:
            query["created_after"] = since
        items = client.call("GET", f"/api/v4/groups/{group}/issues?" + urllib.parse.urlencode(query))
        issues.extend(items)
        if len(items) < 100:
            break
        page += 1
    out = []
    for issue in issues:
        out.append(
            {
                "kind": "issue",
                "id": issue["id"],
                "iid": issue["iid"],
                "project": issue["project_id"],
                "author": issue["author"]["username"],
                "created_at": issue["created_at"],
                "title": issue["title"],
                "confidential": issue.get("confidential", False),
            }
        )
        page = 1
        while True:
            notes = client.call(
                "GET",
                f"/api/v4/projects/{issue['project_id']}/issues/{issue['iid']}/notes"
                f"?per_page=100&page={page}&sort=asc&order_by=created_at",
            )
            for note in notes:
                if note.get("system"):
                    continue
                out.append(
                    {
                        "kind": "note",
                        "id": note["id"],
                        "iid": issue["iid"],
                        "project": issue["project_id"],
                        "author": note["author"]["username"],
                        "created_at": note["created_at"],
                        "title": issue["title"],
                    }
                )
            if len(notes) < 100:
                break
            page += 1
    return out


def support_client(client, mode, token=None, **arguments):
    if mode == "seed":
        return seed(client, **arguments)
    if mode == "ping":
        return ping(client)
    if mode == "events":
        return events(client, **arguments)
    handler = {"open_issue": open_issue, "comment": comment, "close": close, "open_issues": open_issues}[mode]
    return handler(client, token, **arguments)
