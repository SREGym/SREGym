"""The hiring team's chat clients.

Recruiters post each candidate to ~candidates with the CV attached and an interview loop; the
interviewers reply in the candidate's thread with their feedback and a scorecard; the hiring
manager reads the threads and the debrief packets in the applicant tracking system (ats-bridge)
and records decisions; requisition updates go to ~recruiting, urgent ones marked Important. When a
candidate withdraws, the recruiter marks it in the ATS and removes the candidate's post from chat.

The clients behave like the Mattermost web app: every message carries a client-generated
pending_post_id; when sending fails (network error or a 5xx answer) the message is marked failed
and the user clicks Retry once chat works again, which sends the same message with the same
pending_post_id. Answers the web app treats as final (the thread is gone, the channel is read-only,
a plugin dismissed the message) remove the message instead. A delete removes the post from view
right away, whatever the server answers.
"""

import http.client
import json
import os
import random
import re
import sys
import threading
import time
from urllib.parse import urlparse

CHAT_URL = os.environ.get("CHAT_URL", "http://mattermost:8065")
ATS_URL = os.environ.get("ATS_URL", "http://ats-bridge")
TEAM = os.environ.get("CHAT_TEAM", "larkspur")
CANDIDATES = os.environ.get("CANDIDATES_CHANNEL", "candidates")
RECRUITING = os.environ.get("RECRUITING_CHANNEL", "recruiting")
CREDENTIALS = os.environ.get("CREDENTIALS_FILE", "/credentials/team.json")

RECRUITERS = ("rita", "samuel")
INTERVIEWERS = ("priya", "tomas", "jonas", "lena", "mira", "omar")
MANAGER = "hannah"
STAGES = ("coding", "system design", "behavioral", "architecture", "pairing")
#: Server answers after which the web app removes the failed message instead of offering Retry.
DISCARDED = (
    "api.post.create_post.root_id.app_error",
    "api.post.create_post.town_square_read_only",
    "plugin.message_will_be_posted.dismiss_post",
)
FEEDBACK_RE = re.compile(r"^Interview feedback for (C-\d+)")

_stream = sys.stdout
_log_lock = threading.Lock()


def use_stream(path):
    """Write log lines to ``path`` (for example the main process's stdout)."""
    global _stream
    _stream = open(path, "a", buffering=1)  # noqa: SIM115 (kept open for the process)


def log(level, message):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int(time.time() * 1000) % 1000:03d}Z"
    with _log_lock:
        _stream.write(f"{stamp} {level} {message}\n")
        _stream.flush()


def now_ms():
    return int(time.time() * 1000)


# ---------------------------------------------------------------------------- documents
def _pdf_text(line):
    return line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def pdf(lines):
    """A small one-page PDF with ``lines`` of text."""
    text = "BT /F1 11 Tf 56 780 Td 15 TL " + " ".join(f"({_pdf_text(line)}) '" for line in lines) + " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(text)} >>\nstream\n{text}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


FIRST = (
    "Dana",
    "Ravi",
    "Elena",
    "Marcus",
    "Aiko",
    "Tobias",
    "Grace",
    "Mateo",
    "Nadia",
    "Owen",
    "Sofia",
    "Jamal",
    "Hana",
    "Lucas",
    "Ines",
    "Victor",
    "Amara",
    "Felix",
    "Yara",
    "Emil",
    "Zoe",
    "Kofi",
    "Lina",
    "Arjun",
)
LAST = (
    "Whitfield",
    "Kapoor",
    "Novak",
    "Reyes",
    "Tanaka",
    "Berg",
    "Okafor",
    "Silva",
    "Haddad",
    "Brennan",
    "Lindqvist",
    "Mensah",
    "Petrov",
    "Duarte",
    "Nakamura",
    "Fischer",
    "Achebe",
    "Moreau",
    "Castillo",
    "Sato",
)
ROLES = (
    ("Senior Backend Engineer", "REQ-311"),
    ("Site Reliability Engineer", "REQ-318"),
    ("Data Engineer", "REQ-322"),
    ("Frontend Engineer", "REQ-327"),
    ("Engineering Manager, Platform", "REQ-330"),
)


def cv_document(cid, name, role, rng):
    years = rng.randint(3, 14)
    return pdf(
        [
            f"Curriculum vitae - {name}",
            f"Application {cid} for {role}",
            f"{years} years of experience",
            f"Email: {name.lower().replace(' ', '.')}@mail.example.net",
            f"Phone: +44 20 7{rng.randint(100, 999)} {rng.randint(1000, 9999)}",
            "References available on request.",
        ]
    )


def scorecard_document(cid, name, stage, interviewer, rating, notes):
    return pdf(
        [
            f"Interview scorecard - {cid} ({name})",
            f"Stage: {stage}",
            f"Interviewer: {interviewer}",
            f"Overall: {rating}",
            *notes,
        ]
    )


VERDICTS = (("strong hire", "4/4"), ("hire", "3/4"), ("lean hire", "3/4"), ("lean no hire", "2/4"), ("no hire", "1/4"))
NOTES = (
    "Clear structure, asked good clarifying questions.",
    "Solid fundamentals, a bit slow on the follow-up.",
    "Good trade-off discussion, missed capacity estimates.",
    "Communicated well under ambiguity.",
    "Needed hints on the second part.",
    "Strong ownership examples from the last role.",
    "Testing approach was thorough.",
    "Would like a second opinion on depth.",
)


# ---------------------------------------------------------------------------- chat client
def describe(exc):
    if isinstance(exc, http.client.RemoteDisconnected):
        return "connection closed by chat before any response"
    if isinstance(exc, ConnectionRefusedError):
        return "connection refused"
    if isinstance(exc, TimeoutError):
        return "timed out"
    if isinstance(exc, ConnectionResetError):
        return "connection reset"
    return f"{type(exc).__name__}: {exc}"


def error_id(data):
    return data.get("id") if isinstance(data, dict) else str(data)[:120]


class Webapp:
    """One team member's web app session."""

    def __init__(self, username, password=None):
        self.username = username
        if not password:
            with open(CREDENTIALS) as handle:
                password = json.load(handle)[username]
        self.password = password
        self.token = None
        self.user_id = None
        self.ids = {}

    def request(self, method, path, body=None, headers=None, timeout=30, raw=False):
        url = urlparse(CHAT_URL)
        conn = http.client.HTTPConnection(url.hostname, url.port or 80, timeout=timeout)
        hs = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json", **(headers or {})}
        if self.token:
            hs["Authorization"] = "Bearer " + self.token
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
            hs["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=body, headers=hs)
            resp = conn.getresponse()
            data = resp.read()
            header = {k.lower(): v for k, v in resp.getheaders()}
        finally:
            conn.close()
        if raw:
            return resp.status, data, header
        try:
            return resp.status, (json.loads(data) if data else None), header
        except ValueError:
            return resp.status, data.decode(errors="replace"), header

    def api(self, method, path, body=None, **kw):
        for attempt in range(2):
            status, data, header = self.request(method, path, body, **kw)
            if status == 401 and attempt == 0:
                self.login()
                continue
            return status, data

    def login(self):
        status, data, header = self.request(
            "POST", "/api/v4/users/login", {"login_id": self.username, "password": self.password}
        )
        if status != 200:
            raise RuntimeError(f"{self.username}: login failed with HTTP {status}")
        self.token, self.user_id = header["token"], data["id"]
        return self

    def channel_id(self, name=CANDIDATES):
        if name not in self.ids:
            status, data = self.api("GET", f"/api/v4/teams/name/{TEAM}/channels/name/{name}")
            if status != 200:
                raise RuntimeError(f"channel lookup failed: HTTP {status}")
            self.ids[name] = data["id"]
            self.ids["team"] = data["team_id"]
        return self.ids[name]

    def chat_works(self):
        """What the web app refreshes in the background (team unread counts)."""
        try:
            status, _ = self.api("GET", "/api/v4/users/me/teams/unread", timeout=10)
            return status == 200
        except (OSError, RuntimeError):
            return False

    def wait_chat(self, limit=900):
        started = time.time()
        while time.time() - started < limit:
            if self.chat_works():
                return time.time() - started
            time.sleep(2)
        raise RuntimeError("chat unavailable")

    def upload(self, name, content, channel=CANDIDATES, content_type="application/pdf"):
        boundary = "----chatupload" + str(now_ms())
        body = (
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="channel_id"\r\n\r\n{self.channel_id(channel)}\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode()
            + content
            + f"\r\n--{boundary}--\r\n".encode()
        )
        status, data = self.api(
            "POST", "/api/v4/files", body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}
        )
        if status != 201:
            raise RuntimeError(f"upload of {name} failed: HTTP {status}")
        return data["file_infos"][0]["id"]

    def send(self, message, where, root="", file_ids=(), files=(), channel=CANDIDATES, priority=None, retries=4):
        """Send like the web app: the same pending_post_id on every Retry. Returns the post or None."""
        pending = f"{self.user_id}:{now_ms()}"
        body = {
            "channel_id": self.channel_id(channel),
            "root_id": root,
            "message": message,
            "file_ids": list(file_ids),
            "pending_post_id": pending,
            "user_id": self.user_id,
            "create_at": 0,
            "props": {},
            "metadata": {"priority": {"priority": priority}} if priority else {},
        }
        for attempt in range(retries + 1):
            started = time.time()
            note = f", retry {attempt}" if attempt else ""
            try:
                status, data = self.api("POST", "/api/v4/posts", body, timeout=60)
                took = time.time() - started
                if status == 201:
                    log("INFO", f"[{self.username}] {where} -> {data['id']} (201, {took:.2f} s{note})")
                    if file_ids and not data.get("file_ids"):
                        log(
                            "WARN",
                            f"[{self.username}] {where}: message {data['id']} was posted without its "
                            f"attachment {', '.join(files) or 'file'}",
                        )
                    return data
                error = f"HTTP {status} {error_id(data)}"
                if status < 500:
                    if error_id(data) in DISCARDED:
                        log(
                            "WARN",
                            f"[{self.username}] {where}: chat answered {error}; the message was removed "
                            f"from the thread (pending {pending})",
                        )
                    else:
                        log("WARN", f"[{self.username}] {where} rejected: {error}")
                    return None
            except OSError as exc:
                took = time.time() - started
                error = describe(exc)
            if attempt == retries:
                log(
                    "WARN",
                    f"[{self.username}] {where} failed after {took:.2f} s ({error}); gave up (pending {pending})",
                )
                return None
            log(
                "INFO",
                f"[{self.username}] {where} failed after {took:.2f} s ({error}); message marked failed, "
                f"will retry (pending {pending})",
            )
            waited = self.wait_chat()
            if waited > 3:
                log("INFO", f"[{self.username}] chat working again after {waited:.0f} s")
            time.sleep(random.uniform(6.0, 14.0))  # the user notices the failed message and clicks Retry
        return None

    def delete(self, post_id, what):
        """The web app removes the post from view first and only reports a failed request in the console."""
        started = time.time()
        try:
            status, data = self.api("DELETE", f"/api/v4/posts/{post_id}", timeout=60)
        except OSError as exc:
            status, data = None, describe(exc)
        took = time.time() - started
        if status == 200:
            log("INFO", f"[{self.username}] removed {what} post {post_id} (200, {took:.2f} s)")
        else:
            log(
                "INFO",
                f"[{self.username}] removed {what} post {post_id} (HTTP {status} {error_id(data)} after "
                f"{took:.2f} s; the web app no longer shows it)",
            )
        return status

    def thread(self, root):
        status, data = self.api("GET", f"/api/v4/posts/{root}/thread")
        if status != 200:
            return None
        return [data["posts"][i] for i in data["order"]]


def ats(method, path, data=None, timeout=30):
    url = urlparse(ATS_URL)
    conn = http.client.HTTPConnection(url.hostname, url.port or 80, timeout=timeout)
    body = json.dumps(data).encode() if data is not None else None
    try:
        conn.request(method, path, body=body, headers={"Content-Type": "application/json"} if body else {})
        resp = conn.getresponse()
        raw = resp.read()
    finally:
        conn.close()
    try:
        return resp.status, json.loads(raw or b"null")
    except ValueError:
        return resp.status, raw.decode(errors="replace")


# ---------------------------------------------------------------------------- team actions
def active_candidates():
    status, data = ats("GET", "/candidates?status=active")
    return data["candidates"] if status == 200 else []


def pending_slots(candidates):
    """(candidate, slot) pairs whose interviewer has not given feedback yet."""
    out = []
    for cand in candidates:
        done = {f["interviewer"] for f in cand.get("feedback") or []}
        for slot in cand["loop"]:
            if slot["interviewer"] not in done:
                out.append((cand, slot))
    return out


def next_candidate_id():
    status, data = ats("GET", "/candidates")
    numbers = [int(c["id"].split("-")[1]) for c in (data["candidates"] if status == 200 else [])]
    return f"C-{max(numbers or [1040]) + 1}"


def new_candidate(recruiter, rng, cid=None):
    cid = cid or next_candidate_id()
    name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
    role, req = rng.choice(ROLES)
    loop = rng.sample(INTERVIEWERS, 3)
    stages = rng.sample(STAGES, 3)
    file_name = f"cv-{cid.lower()}-{name.lower().replace(' ', '-')}.pdf"
    fid = recruiter.upload(file_name, cv_document(cid, name, role, rng))
    text = (
        f"Candidate {cid}: {name}, {role} ({req}). Interview loop: "
        + ", ".join(f"{who} ({stage})" for who, stage in zip(loop, stages, strict=True))
        + ". CV attached."
    )
    return recruiter.send(text, f"new candidate {cid}", file_ids=[fid], files=[file_name])


def already_posted(client, root, cid):
    posts = client.thread(root)
    if posts is None:
        return None
    return any(
        p["user_id"] == client.user_id
        and FEEDBACK_RE.match(p["message"] or "")
        and FEEDBACK_RE.match(p["message"]).group(1) == cid
        and not p.get("delete_at")
        for p in posts
    )


def prepare_feedback(client, cand, slot, rng):
    """Write the feedback and attach the scorecard (the upload happens before sending)."""
    verdict, rating = rng.choice(VERDICTS)
    notes = rng.sample(NOTES, 2)
    file_name = f"scorecard-{cand['id'].lower()}-{client.username}.pdf"
    content = scorecard_document(
        cand["id"], cand["name"], slot["stage"], client.username, f"{verdict} ({rating})", notes
    )
    fid = client.upload(file_name, content)
    message = f"Interview feedback for {cand['id']} ({slot['stage']}): {verdict}. {notes[0]} Scorecard attached."
    return {
        "root": cand["post_id"],
        "message": message,
        "file_id": fid,
        "file_name": file_name,
        "candidate": cand["id"],
    }


def send_feedback(client, prepared):
    return client.send(
        prepared["message"],
        f"feedback for {prepared['candidate']}",
        root=prepared["root"],
        file_ids=[prepared["file_id"]],
        files=[prepared["file_name"]],
    )


def withdraw(recruiter, cand):
    status, _ = ats("POST", f"/candidates/{cand['id']}/withdraw", {"by": recruiter.username})
    log("INFO", f"[{recruiter.username}] {cand['id']} withdrew; marked in the ATS ({status})")
    return recruiter.delete(cand["post_id"], f"{cand['id']}'s candidate")


SCHEDULING = (
    "Loop for {cid} confirmed, invites sent to {who}.",
    "{cid}: moved {first}'s slot to tomorrow 10:00 at the candidate's request.",
    "{cid} asked about remote options, I answered in the screening notes.",
    "Reminder for {cid}: please submit feedback within 24 hours of your slot.",
    "{cid}: travel for the onsite is booked.",
)
RECRUITING_UPDATES = (
    ("{req} ({role}) sourcing update at {at}: {n} new applications this week.", None),
    ("{req}: hiring committee moved to Thursday 15:00 (sent {at}).", None),
    ("Referral bonus reminder for {req} ({role}), {n} referrals so far.", None),
    ("{req} ({role}) is now the top priority for the platform group, please prioritise its loops ({at}).", "important"),
    ("{req}: the offer approval chain changed at {at}, offers above band now need the VP.", "important"),
)


def background(clients, rng, stop):
    """One action at a time; the team's pace is a few actions per minute."""
    last_withdrawal = time.time() - rng.uniform(120, 300)
    noted = set()  # (candidate, note) pairs already posted
    while not stop.is_set():
        try:
            cands = active_candidates()
            pending = pending_slots(cands)
            open_loops = {c["id"] for c, _ in pending}
            roll = rng.random()
            withdrawable = [c for c in cands if not c.get("feedback") and time.time() - last_withdrawal > 420]
            if withdrawable and roll < 0.12:
                cand = rng.choice(withdrawable)
                last_withdrawal = time.time()
                withdraw(clients[cand["recruiter"]] if cand["recruiter"] in clients else clients[RECRUITERS[0]], cand)
            elif len(open_loops) < 4 or (roll < 0.20 and len(open_loops) < 7):
                new_candidate(clients[rng.choice(RECRUITERS)], rng)
            elif roll < 0.72 and pending:
                # interviews happen in the order the loops were scheduled
                oldest = sorted(pending, key=lambda cs: cs[0]["created_at"] or "")
                cand, slot = rng.choice(oldest[:3]) if rng.random() < 0.75 else rng.choice(pending)
                client = clients[slot["interviewer"]]
                posted = already_posted(client, cand["post_id"], cand["id"])
                if posted is False:
                    send_feedback(client, prepare_feedback(client, cand, slot, rng))
            elif roll < 0.82 and cands:
                cand = rng.choice(cands)
                fresh = [i for i in range(len(SCHEDULING)) if (cand["id"], i) not in noted]
                if fresh:
                    i = rng.choice(fresh)
                    noted.add((cand["id"], i))
                    text = SCHEDULING[i].format(
                        cid=cand["id"],
                        who=", ".join(s["interviewer"] for s in cand["loop"]),
                        first=cand["loop"][0]["interviewer"] if cand["loop"] else "the panel",
                    )
                    clients[cand["recruiter"] if cand["recruiter"] in clients else RECRUITERS[0]].send(
                        text, f"note on {cand['id']}", root=cand["post_id"]
                    )
            elif roll < 0.92:
                role, req = rng.choice(ROLES)
                text, priority = rng.choice(RECRUITING_UPDATES)
                who = clients[rng.choice((*RECRUITERS, MANAGER))]
                who.send(
                    text.format(req=req, role=role, n=rng.randint(4, 30), at=time.strftime("%H:%M")),
                    f"{req} update" + (" (Important)" if priority else ""),
                    channel=RECRUITING,
                    priority=priority,
                )
            else:
                decide(clients[MANAGER], cands, rng)
        except Exception as exc:  # one failed action must not stop the team
            log("INFO", f"action failed: {exc}")
        stop.wait(rng.uniform(12.0, 20.0))


def decide(manager, cands, rng):
    for cand in cands:
        status, pkt = ats("GET", f"/candidates/{cand['id']}/packet")
        if status == 200 and pkt.get("ready_for_debrief"):
            decision = rng.choice(("offer", "no offer", "second onsite"))
            manager.send(f"Debrief for {cand['id']}: {decision}.", f"debrief {cand['id']}", root=cand["post_id"])
            ats("POST", f"/candidates/{cand['id']}/decide", {"by": manager.username, "decision": decision})
            return


def reader(manager, stop):
    """The hiring manager reads the candidate threads and the debrief packets."""
    told = {}
    rng = random.Random()
    while not stop.is_set():
        stop.wait(rng.uniform(55, 85))
        try:
            cands = active_candidates()
            for cand in cands:
                if len(cand.get("feedback") or []) < len(cand["loop"]):
                    continue
                status, pkt = ats("GET", f"/candidates/{cand['id']}/packet")
                if status != 200:
                    continue
                problems = []
                if any(e["state"] == "chat unavailable" for slot in pkt["interviews"] for e in slot["entries"]):
                    continue  # chat did not answer the ATS; look again next round
                for slot in pkt["interviews"]:
                    entries = slot["entries"]
                    if len(entries) > 1:
                        problems.append(f"{slot['interviewer']} has {len(entries)} feedback entries")
                    for entry in entries:
                        if entry["state"] != "ok":
                            problems.append(f"{slot['interviewer']}'s {entry['state']} ({entry['feedback']})")
                key = (cand["id"], tuple(problems))
                if problems and time.time() - told.get(key, 0) > 900:
                    told[key] = time.time()
                    log(
                        "WARN",
                        f"[{manager.username}] debrief packet for {cand['id']} is incomplete: " + "; ".join(problems),
                    )
                elif not problems and key not in told:
                    told[key] = time.time()
                    log("INFO", f"[{manager.username}] debrief packet for {cand['id']} is complete")
            for cand in rng.sample(cands, min(3, len(cands))):
                posts = manager.thread(cand["post_id"]) or []
                groups = {}
                for post in posts:
                    if post.get("root_id") and not post.get("delete_at"):
                        groups.setdefault((post["user_id"], post["message"]), []).append(post)
                for (user_id, _message), group in groups.items():
                    group.sort(key=lambda p: p["create_at"])
                    for a, b in zip(group, group[1:], strict=False):
                        if b["create_at"] - a["create_at"] < 120_000 and ("dup", a["id"], b["id"]) not in told:
                            told[("dup", a["id"], b["id"])] = time.time()
                            status, user = manager.api("GET", f"/api/v4/users/{user_id}")
                            name = user["username"] if status == 200 else user_id
                            log(
                                "WARN",
                                f"[{manager.username}] {cand['id']} thread shows the same message from "
                                f"{name} twice ({a['id']}, {b['id']})",
                            )
        except Exception as exc:
            log("INFO", f"[{manager.username}] could not read the candidate threads: {exc}")


def main():
    rng = random.Random()
    names = (*RECRUITERS, *INTERVIEWERS, MANAGER)
    clients = {u: Webapp(u) for u in names}
    while True:
        try:
            for client in clients.values():
                client.login()
                client.channel_id()
            status, _ = ats("GET", "/candidates")
            if status == 200:
                break
        except Exception as exc:
            log("INFO", f"waiting for chat and the ATS: {exc}")
        time.sleep(10)
    log("INFO", f"hiring team online: {', '.join(names)}")
    stop = threading.Event()
    threading.Thread(target=reader, args=(clients[MANAGER], stop), daemon=True).start()
    background(clients, rng, stop)


if __name__ == "__main__":
    main()
