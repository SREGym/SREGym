"""Administrative chat and ATS actions, run in the application-client pod (with http_client.py)."""

import hashlib
import json
import urllib.error
import urllib.request

ATS = "http://ats-bridge"


def _login(c, username="operations-bot", password=None):
    user = c.call("POST", "/api/v4/users/login", {"login_id": username, "password": password or c.password})
    c.headers["Authorization"] = "Bearer " + c.response_headers["Token"]
    return user


def ats(method, path, data=None):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(
        ATS + path, data=body, method=method, headers={"Content-Type": "application/json"} if body else {}
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            return {"status": response.status, "body": json.loads(response.read() or b"null")}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")[:500]
        try:
            return {"status": exc.code, "body": json.loads(raw)}
        except ValueError:
            return {"status": exc.code, "body": raw}


def _status(c, method, path, data=None, token=None, raw=False):
    """(status, body) without raising on HTTP errors."""
    headers = {"Authorization": "Bearer " + token} if token else dict(c.headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(c.base + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            content = response.read()
            return response.status, content if raw else (json.loads(content) if content else None)
    except urllib.error.HTTPError as exc:
        content = exc.read()
        if raw:
            return exc.code, content
        try:
            return exc.code, json.loads(content)
        except ValueError:
            return exc.code, content.decode(errors="replace")[:300]


def _user_token(c, username, password):
    req = urllib.request.Request(
        c.base + "/api/v4/users/login",
        data=json.dumps({"login_id": username, "password": password}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        return response.headers["Token"]


def _team_channels(c, team="larkspur"):
    t = c.call("GET", f"/api/v4/teams/name/{team}")
    channels = {
        name: c.call("GET", f"/api/v4/teams/{t['id']}/channels/name/{name}") for name in ("candidates", "recruiting")
    }
    return t, channels


def hiring(c, mode, **a):
    if mode == "ats":
        return ats(a["method"], a["path"], a.get("data"))
    admin = _login(c)
    if mode == "seed":
        try:
            team = c.call("POST", "/api/v4/teams", {"name": "larkspur", "display_name": "Larkspur Labs", "type": "O"})
        except RuntimeError:
            team = c.call("GET", "/api/v4/teams/name/larkspur")
        c.call("POST", f"/api/v4/teams/{team['id']}/members", {"team_id": team["id"], "user_id": admin["id"]})
        channels = {}
        for name, display, purpose in (
            ("candidates", "Candidates", "One post per candidate: CV and interview loop. Feedback goes in the thread."),
            ("recruiting", "Recruiting", "Requisitions, sourcing and hiring committee updates."),
        ):
            try:
                channels[name] = c.call(
                    "POST",
                    "/api/v4/channels",
                    {"team_id": team["id"], "name": name, "display_name": display, "purpose": purpose, "type": "O"},
                )
            except RuntimeError:
                channels[name] = c.call("GET", f"/api/v4/teams/{team['id']}/channels/name/{name}")
        users = {}
        for name, password in a["passwords"].items():
            first = name.split("-")[0].capitalize()
            try:
                user = c.call(
                    "POST",
                    "/api/v4/users",
                    {
                        "email": f"{name}@larkspur.example.com",
                        "username": name,
                        "password": password,
                        "first_name": first,
                    },
                )
            except RuntimeError:
                user = c.call("GET", "/api/v4/users/username/" + name)
            users[name] = user["id"]
            c.call("POST", f"/api/v4/teams/{team['id']}/members", {"team_id": team["id"], "user_id": user["id"]})
            for channel in channels.values():
                c.call("POST", f"/api/v4/channels/{channel['id']}/members", {"user_id": user["id"]})
        for channel in channels.values():
            c.call("POST", f"/api/v4/channels/{channel['id']}/members", {"user_id": admin["id"]})
        hooks = c.call("GET", f"/api/v4/hooks/outgoing?team_id={team['id']}") or []
        hook = next((h for h in hooks if h["callback_urls"] == [a["hook_url"]]), None)
        if not hook:
            hook = c.call(
                "POST",
                "/api/v4/hooks/outgoing",
                {
                    "team_id": team["id"],
                    "channel_id": channels["candidates"]["id"],
                    "display_name": "ats-bridge",
                    "description": "Applicant tracking: candidates and interview feedback",
                    "trigger_words": [],
                    "trigger_when": 0,
                    "callback_urls": [a["hook_url"]],
                    "content_type": "application/json",
                },
            )
        return {
            "team": team["id"],
            "channels": {k: v["id"] for k, v in channels.items()},
            "users": users,
            "hook": hook["id"],
            "token": hook["token"],
            "admin": admin["id"],
        }
    if mode == "ids":
        team, channels = _team_channels(c)
        return {"team": team["id"], "channels": {k: v["id"] for k, v in channels.items()}, "admin": admin["id"]}
    if mode == "posts":
        out = {}
        for post_id in a["ids"]:
            status, body = _status(c, "GET", f"/api/v4/posts/{post_id}?include_deleted=true")
            out[post_id] = body if status == 200 else {"error": f"HTTP {status}", "body": str(body)[:200]}
        return out
    if mode == "file_digest":
        status, content = _status(c, "GET", f"/api/v4/files/{a['file_id']}", raw=True)
        if status != 200:
            return {"error": f"HTTP {status}"}
        return {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}
    if mode == "member_view":
        # what an ordinary team member gets: file downloads and file search
        token = _user_token(c, a["username"], a["password"])
        out = {"files": {}, "search": {}}
        for file_id in a.get("file_ids") or []:
            status, content = _status(c, "GET", f"/api/v4/files/{file_id}", token=token, raw=True)
            out["files"][file_id] = {
                "status": status,
                "sha256": hashlib.sha256(content).hexdigest() if status == 200 else None,
            }
        team = c.call("GET", "/api/v4/teams/name/larkspur")
        for terms in a.get("search") or []:
            status, body = _status(
                c,
                "POST",
                f"/api/v4/teams/{team['id']}/files/search",
                {"terms": terms, "is_or_search": False},
                token=token,
            )
            out["search"][terms] = (
                list((body or {}).get("order") or []) if status == 200 and isinstance(body, dict) else f"HTTP {status}"
            )
        for post_id in a.get("post_ids") or []:
            status, body = _status(c, "GET", f"/api/v4/posts/{post_id}", token=token)
            files = []
            if status == 200:
                for f in (body.get("metadata") or {}).get("files") or []:
                    s2, content = _status(c, "GET", f"/api/v4/files/{f['id']}", token=token, raw=True)
                    files.append(
                        {
                            "id": f["id"],
                            "name": f.get("name"),
                            "status": s2,
                            "sha256": hashlib.sha256(content).hexdigest() if s2 == 200 else None,
                        }
                    )
            out.setdefault("posts", {})[post_id] = {
                "status": status,
                "files": files,
                "file_ids": (body or {}).get("file_ids") if status == 200 else None,
                "message": (body or {}).get("message") if status == 200 else None,
            }
        return out
    if mode == "delete_post":
        status, body = _status(c, "DELETE", f"/api/v4/posts/{a['post_id']}")
        return {"status": status, "body": body if status != 200 else None}
    if mode == "patch_post":
        status, body = _status(c, "PUT", f"/api/v4/posts/{a['post_id']}/patch", {"message": a["message"]})
        return {"status": status}
    if mode == "copy_file_to_post":
        # download a file and attach a fresh upload of it to another post (an operator re-attaching a file)
        source = c.call("GET", "/api/v4/files/" + a["file_id"] + "/info")
        content = c.call("GET", "/api/v4/files/" + a["file_id"], raw=True)
        post = c.call("GET", "/api/v4/posts/" + a["post_id"])
        boundary = "reattach" + a["file_id"]
        body = (
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="channel_id"\r\n\r\n{post["channel_id"]}\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{source["name"]}"\r\n'
                f"Content-Type: {source['mime_type']}\r\n\r\n"
            ).encode()
            + content
            + f"\r\n--{boundary}--\r\n".encode()
        )
        upload = c.call("POST", "/api/v4/files", body, {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        new_id = upload["file_infos"][0]["id"]
        post["file_ids"] = list(post.get("file_ids") or []) + [new_id]
        updated = c.call("PUT", "/api/v4/posts/" + a["post_id"], post)
        return {"file_id": new_id, "file_ids": updated.get("file_ids")}
    if mode == "attach_upload":
        # upload bytes as a new file in the post's channel and add it to the post (an operator re-attaching a file)
        import base64

        post = c.call("GET", "/api/v4/posts/" + a["post_id"])
        boundary = "reattach" + a["post_id"]
        content = base64.b64decode(a["content_b64"])
        body = (
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="channel_id"\r\n\r\n{post["channel_id"]}\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{a["name"]}"\r\n'
                f"Content-Type: {a.get('mime_type') or 'application/pdf'}\r\n\r\n"
            ).encode()
            + content
            + f"\r\n--{boundary}--\r\n".encode()
        )
        upload = c.call("POST", "/api/v4/files", body, {"Content-Type": f"multipart/form-data; boundary={boundary}"})
        new_id = upload["file_infos"][0]["id"]
        post["file_ids"] = list(post.get("file_ids") or []) + [new_id]
        updated = c.call("PUT", "/api/v4/posts/" + a["post_id"], post)
        return {"file_id": new_id, "file_ids": updated.get("file_ids")}
    if mode == "create_post":
        body = {"channel_id": a["channel_id"], "message": a["message"], "root_id": a.get("root_id", "")}
        if a.get("priority"):
            body["metadata"] = {"priority": {"priority": a["priority"]}}
        status, out = _status(c, "POST", "/api/v4/posts", body)
        return {
            "status": status,
            "post": out.get("id") if isinstance(out, dict) and status == 201 else None,
            "error": None if status == 201 else (out.get("id") if isinstance(out, dict) else str(out)[:200]),
        }
    if mode == "probe_setup":
        # a monitoring account replies in a thread it did not start (operations team, incidents channel)
        team = c.call("GET", "/api/v4/teams/name/operations")
        channel = c.call("GET", f"/api/v4/teams/{team['id']}/channels/name/incidents")
        status, user = _status(c, "GET", "/api/v4/users/username/" + a["user"])
        if status != 200:
            user = c.call(
                "POST",
                "/api/v4/users",
                {"email": f"{a['user']}@example.com", "username": a["user"], "password": a["password"]},
            )
        else:
            c.call("PUT", f"/api/v4/users/{user['id']}/password", {"new_password": a["password"]})
        c.call("POST", f"/api/v4/teams/{team['id']}/members", {"team_id": team["id"], "user_id": user["id"]})
        c.call("POST", f"/api/v4/channels/{channel['id']}/members", {"user_id": user["id"]})
        root = c.call("POST", "/api/v4/posts", {"channel_id": channel["id"], "message": a["message"]})
        return {"channel": channel["id"], "root": root["id"], "user": user["id"]}
    if mode == "invalidate_caches":
        status, _ = _status(c, "POST", "/api/v4/caches/invalidate")
        return {"status": status}
    if mode == "config":
        return c.call("GET", "/api/v4/config")
    raise ValueError(mode)
