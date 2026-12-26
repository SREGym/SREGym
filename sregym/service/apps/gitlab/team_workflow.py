"""Platform team members working in GitLab: seed, issues and comments through the REST API."""

import json
import time


def team_workflow(client, mode, **args):
    client.headers["PRIVATE-TOKEN"] = client.token

    def as_user(username):
        return {"Sudo": username}

    if mode == "seed":
        users = {}
        for username, name in args["team"]:
            found = client.call("GET", f"/api/v4/users?username={username}")
            user = (
                found[0]
                if found
                else client.call(
                    "POST",
                    "/api/v4/users",
                    {
                        "username": username,
                        "name": name,
                        "email": f"{username}@example.test",
                        "password": client.password,
                        "skip_confirmation": True,
                    },
                )
            )
            client.call("PUT", "/api/v4/notification_settings?level=watch", headers=as_user(username))
            users[username] = user["id"]
        found = client.call("GET", f"/api/v4/groups?search={args['group']}")
        group = next((g for g in found if g["path"] == args["group"]), None) or client.call(
            "POST", "/api/v4/groups", {"name": args["group"].title(), "path": args["group"], "visibility": "private"}
        )
        members = {m["id"] for m in client.call("GET", f"/api/v4/groups/{group['id']}/members?per_page=100")}
        for username, user_id in users.items():
            if user_id not in members:
                level = 40 if username == args["team"][0][0] else 30
                client.call(
                    "POST", f"/api/v4/groups/{group['id']}/members", {"user_id": user_id, "access_level": level}
                )
        projects = {}
        for path in args["projects"]:
            try:
                project = client.call("GET", f"/api/v4/projects/{args['group']}%2F{path}")
            except RuntimeError:
                project = client.call(
                    "POST",
                    "/api/v4/projects",
                    {
                        "name": path,
                        "path": path,
                        "namespace_id": group["id"],
                        "initialize_with_readme": True,
                        "visibility": "private",
                    },
                )
            projects[path] = project["id"]
        hooks = []
        if args.get("hook"):
            infra = projects["infra"]
            maintainer = args["team"][0][0]
            existing = client.call("GET", f"/api/v4/projects/{infra}/hooks", headers=as_user(maintainer))
            hook = next((h for h in existing if h["url"] == args["hook"]), None) or client.call(
                "POST",
                f"/api/v4/projects/{infra}/hooks",
                {
                    "url": args["hook"],
                    "name": "release bot",
                    "push_events": True,
                    "tag_push_events": True,
                    "issues_events": False,
                    "enable_ssl_verification": False,
                },
                headers=as_user(maintainer),
            )
            hooks.append(hook["id"])
        result = {"group": group["id"], "users": users, "projects": projects, "hooks": hooks}
    elif mode == "open_issues":
        result = []
        for item in args["issues"]:
            issue = client.call(
                "POST",
                f"/api/v4/projects/{item['project']}/issues",
                {k: item[k] for k in ("title", "description") if k in item},
                headers=as_user(item["author"]),
            )
            result.append(
                {
                    "project": item["project"],
                    "iid": issue["iid"],
                    "id": issue["id"],
                    "author": item["author"],
                    "title": issue["title"],
                    "created_at": issue["created_at"],
                }
            )
    elif mode == "comment":
        note = client.call(
            "POST",
            f"/api/v4/projects/{args['project']}/issues/{args['iid']}/notes",
            {"body": args["body"]},
            headers=as_user(args["author"]),
        )
        result = {"note": note["id"]}
    elif mode == "close":
        issue = client.call(
            "PUT",
            f"/api/v4/projects/{args['project']}/issues/{args['iid']}",
            {"state_event": "close"},
            headers=as_user(args["author"]),
        )
        result = {"state": issue["state"]}
    elif mode == "test_hook":
        started = time.time()
        try:
            client.call(
                "POST",
                f"/api/v4/projects/{args['project']}/hooks/{args['hook']}/test/{args.get('trigger', 'push_events')}",
                headers=as_user(args["user"]),
            )
            outcome = "ok"
        except RuntimeError as exc:
            outcome = str(exc)[-160:]
        result = {"outcome": outcome, "seconds": round(time.time() - started, 2)}
    elif mode == "add_hook":
        result = client.call(
            "POST",
            f"/api/v4/projects/{args['project']}/hooks",
            {"url": args["url"], "push_events": True, "issues_events": False, "enable_ssl_verification": False},
            headers=as_user(args["user"]),
        )
    elif mode == "delete_hook":
        client.call("DELETE", f"/api/v4/projects/{args['project']}/hooks/{args['hook']}", headers=as_user(args["user"]))
        result = {"deleted": args["hook"]}
    elif mode == "all_issues":
        result = client.call(
            "GET",
            f"/api/v4/groups/{args['group']}/issues?scope=all&state=all&per_page=100&page={args.get('page', 1)}"
            "&order_by=created_at&sort=asc",
        )
    elif mode == "hooks":
        result = client.call("GET", f"/api/v4/projects/{args['project']}/hooks", headers=as_user(args["user"]))
    elif mode == "issues":
        result = client.call(
            "GET", f"/api/v4/groups/{args['group']}/issues?scope=all&state=all&per_page=100&order_by=created_at"
        )
    else:
        raise ValueError(mode)
    print(json.dumps(result))
