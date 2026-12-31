"""Gitea for the zoo's teams and community, with the public help center and user traffic.

On top of :class:`GiteaApplication` (gitea/gitea:1.27.3 on a 3-member CNPG cluster, default settings:
bleve issue indexer, level queues), two small standard-library Python services run in the stock python
image, each with its script in a ConfigMap:

- ``help-center`` (zoo-help) answers visitors' topic searches with the matching open reports from the
  public projects. It has no Gitea account: it uses Gitea's public issue search and reads each result's
  replies from the public issue API, leaving out a result whose replies it cannot read (logged at WARNING).
- ``user-traffic`` is the synthetic workload: staff and community members reply to and file reports in
  the public projects, project teams work on their sprint issues (each person with their own token), and
  visitors ask the help center about everyday topics.

Organizations: zoo-labs (zoo-app, the visitor app; zoo-utilities), community (visitor-feedback,
awesome-zoo), savanna-project (eight planning repositories of the new savanna area, owned by dana, team
planners: eli, fatima, alice) and zoo-finance (private, budgets).
"""

import base64
import hashlib
import hmac
import json
import subprocess
import threading
import time
from pathlib import Path

from sregym.service.apps.components.client_runner import PythonClientRunner
from sregym.service.apps.gitea import helpcenter_content as content
from sregym.service.apps.gitea.application import FIXTURES, GiteaApplication

HERE = Path(__file__).resolve().parent
RUNTIME = HERE / "runtime"
PYTHON_IMAGE = "python:3.12-alpine"
HELP_URL = "http://help-center:8080"
TOKEN_SCOPES = ["write:issue", "write:repository", "read:user", "read:organization"]


class GiteaHelpCenterApplication(GiteaApplication):
    metadata_file = HERE / "metadata_helpcenter.json"
    SERVICES = ("help-center", "user-traffic")

    def __init__(self, tier="replicated", storage_class="openebs-hostpath"):
        super().__init__(tier=tier, storage_class=storage_class)
        self.metadata_file = HERE / "metadata_helpcenter.json"
        self.load_app_json()
        self._admin_password = None

    # ------------------------------------------------------------------ people
    def admin_password(self):
        if not self._admin_password:
            secret = json.loads(self.command("get", "secret", "gitea-admin", "-o", "json"))
            self._admin_password = base64.b64decode(secret["data"]["password"]).decode()
        return self._admin_password

    def password(self, username):
        """Passwords of the seeded people, derived from the deployment's administrator secret."""
        fixture = {
            u["username"]: u["password"] for u in json.loads((FIXTURES / "import-data.json").read_text())["users"]
        }
        if username in fixture:
            return fixture[username]
        return hmac.new(self.admin_password().encode(), username.encode(), hashlib.sha256).hexdigest()[:20]

    def people(self):
        return [
            {"username": u, "full_name": n, "email": f"{u}@zoo.example", "password": self.password(u)}
            for u, n in content.PEOPLE
        ]

    # ------------------------------------------------------------------ manifests
    def service_documents(self):
        plan = self.traffic_plan()
        return [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "help-center"},
                "data": {"help_center.py": (RUNTIME / "help_center.py").read_text()},
            },
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": "help-center"},
                "spec": {"selector": {"app": "help-center"}, "ports": [{"port": 8080, "targetPort": 8080}]},
            },
            self.deployment("help-center", "help_center.py", {"GITEA_URL": "http://gitea:3000"}, port=8080),
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "user-traffic"},
                "data": {
                    "user_traffic.py": (RUNTIME / "user_traffic.py").read_text(),
                    "plan.json": json.dumps(plan, indent=1),
                },
            },
            self.deployment(
                "user-traffic",
                "user_traffic.py",
                {"GITEA_URL": "http://gitea:3000", "HELP_CENTER_URL": HELP_URL, "PACE_SECONDS": "2.5"},
                tokens=True,
            ),
        ]

    @staticmethod
    def deployment(name, script, env, port=None, tokens=False):
        mounts = [{"name": "app", "mountPath": "/app", "readOnly": True}]
        volumes = [{"name": "app", "configMap": {"name": name}}]
        if tokens:
            mounts += [
                {"name": "app", "mountPath": "/config/plan.json", "subPath": "plan.json", "readOnly": True},
                {"name": "tokens", "mountPath": "/tokens", "readOnly": True},
            ]
            volumes.append({"name": "tokens", "secret": {"secretName": f"{name}-tokens"}})
        container = {
            "name": name,
            "image": PYTHON_IMAGE,
            "imagePullPolicy": "IfNotPresent",
            "command": ["python", "-u", f"/app/{script}"],
            "env": [{"name": k, "value": v} for k, v in env.items()],
            "volumeMounts": mounts,
            "resources": {"requests": {"cpu": "20m", "memory": "48Mi"}, "limits": {"memory": "192Mi"}},
        }
        if port:
            container["ports"] = [{"containerPort": port}]
            container["readinessProbe"] = {"httpGet": {"path": "/healthz", "port": port}, "periodSeconds": 10}
        return {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": name, "labels": {"app": name}},
            "spec": {
                "replicas": 1,
                "strategy": {"type": "Recreate"},
                "selector": {"matchLabels": {"app": name}},
                "template": {
                    "metadata": {"labels": {"app": name}},
                    "spec": {
                        "automountServiceAccountToken": False,
                        "enableServiceLinks": False,
                        "containers": [container],
                        "volumes": volumes,
                    },
                },
            },
        }

    def sprint(self):
        """Issues each team works on in the current sprint (repo, number)."""
        return {
            "savanna": [[f"{content.SAVANNA}/site-works", n] for n in (3, 8, 12)]
            + [[f"{content.SAVANNA}/opening-day", n] for n in (2, 5, 9, 14)]
            + [[f"{content.SAVANNA}/signage", n] for n in (4, 11)],
            "app": [[content.APP_REPO, n] for n in (1, 2, 5, 7, 9)],
        }

    def traffic_plan(self):
        sprint = self.sprint()
        return {
            "public_repos": [
                content.APP_REPO,
                content.FEEDBACK_REPO,
                "zoo-labs/zoo-utilities",
                "community/awesome-zoo",
            ],
            "report_repos": [content.FEEDBACK_REPO, content.APP_REPO],
            "community": list(content.COMMUNITY),
            "staff": list(content.STAFF),
            "teams": [
                {"members": ["dana", "eli", "fatima"], "sprint": sprint["savanna"]},
                {"members": ["alice", "bob"], "sprint": sprint["app"]},
            ],
            "topics": list(content.TOPICS),
        }

    # ------------------------------------------------------------------ deployment
    def deploy(self):
        super().deploy()
        if not self.command("get", "secret", "user-traffic-tokens", "--ignore-not-found", "-o", "name").strip():
            self.seed()
        self.apply(self.service_documents())
        for name in self.SERVICES:
            self.command("rollout", "status", f"deployment/{name}", "--timeout=600s", timeout=620)

    def seed(self):
        people = self.people()
        orgs = [
            {
                "name": content.SAVANNA,
                "full_name": "Savanna project",
                "visibility": "public",
                "owner": "dana",
                "description": "Planning the zoo's new savanna area",
                "teams": [
                    {
                        "name": "planners",
                        "description": "Savanna planning team",
                        "permission": "write",
                        "members": list(content.PLANNERS),
                    }
                ],
            },
            {
                "name": content.FINANCE,
                "full_name": "Zoo finance",
                "visibility": "private",
                "owner": "bob",
                "description": "Budgets and forecasts",
                "teams": [],
            },
        ]
        repos = [
            {
                "full_name": f"{content.SAVANNA}/{name}",
                "description": d,
                "creator": "dana",
                "readme": f"# {name}\n\n{d}.\n",
                "pause": 1.2,
            }
            for name, d in content.SAVANNA_REPOS.items()
        ]
        repos += [
            {
                "full_name": content.APP_REPO,
                "description": "The zoo's visitor app: tickets, map and membership",
                "creator": None,
                "readme": "# zoo-app\n\nThe zoo's visitor app.\n",
            },
            {
                "full_name": content.FEEDBACK_REPO,
                "description": "Visitor feedback and reports, answered by the community",
                "creator": None,
                "readme": "# visitor-feedback\n\nReports from visitors.\n",
            },
            {
                "full_name": f"{content.FINANCE}/budgets",
                "description": "Budgets and forecasts",
                "creator": "bob",
                "private": True,
            },
        ]
        issues = content.savanna_issues() + content.public_issues() + content.finance_issues()
        stars = [
            (u, f"{content.SAVANNA}/{r}") for u in content.COMMUNITY for r in ("habitat", "opening-day", "signage")
        ]
        stars += [(u, content.APP_REPO) for u in content.COMMUNITY]
        tokens = [
            {"username": p["username"], "password": p["password"], "name": "zoo-staff-tools", "scopes": TOKEN_SCOPES}
            for p in people
        ] + [
            {"username": u, "password": self.password(u), "name": "zoo-staff-tools", "scopes": TOKEN_SCOPES}
            for u in ("alice", "bob", "charlie")
        ]
        # Members of the zoo-finance org: bob only (its creator). zoo-labs/community memberships come from the fixture.
        result = self.client(
            "seed", users=people, orgs=orgs, repos=repos, issues=issues, stars=stars, tokens=tokens, timeout=1500
        )
        self.apply(
            [
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": "user-traffic-tokens"},
                    "type": "Opaque",
                    "stringData": {"tokens.json": json.dumps(result["tokens"])},
                }
            ]
        )
        return result

    # ------------------------------------------------------------------ client-pod actions and inspection
    def client(self, mode, timeout=180, attempts=1, **arguments):
        error = None
        for attempt in range(attempts):
            try:
                return PythonClientRunner(self.command).run(
                    [HERE / "helpcenter_client.py"],
                    "run(" + repr(mode) + ", **json.loads(" + repr(json.dumps(arguments)) + "))",
                    timeout=timeout,
                )
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                error = RuntimeError(f"client {mode} failed: {str(getattr(exc, 'stderr', '') or '')[-800:]}")
                if attempt + 1 < attempts:
                    time.sleep(5 * (attempt + 1))
        raise error

    def org_visibility(self, org, visibility, as_user=None, post_at=None):
        """Change an organization's visibility on its settings page, as its owner (default: the site admin)."""
        if as_user:
            username, password = as_user, self.password(as_user)
        else:
            username, password = "service-admin", self.admin_password()
        return self.client(
            "org_visibility",
            username=username,
            password=password,
            org=org,
            visibility=visibility,
            post_at=post_at,
            timeout=300,
        )

    def slow_org_visibility(self, org, visibility, as_user, repo_id, stall_s, lead_s=1.5):
        """Change an organization's visibility while one repository's activity rows are locked.

        The person's request is sent at ``post_at`` (after their sign-in); a psql session holds the row locks
        of ``repo_id`` from before ``post_at`` until ``post_at + stall_s``, so the change's transaction waits
        there for about ``stall_s``.
        """
        post_at = time.time() + lead_s
        outcome: dict = {}

        def change():
            try:
                outcome["flip"] = self.org_visibility(org, visibility, as_user=as_user, post_at=post_at)
            except Exception as error:  # noqa: BLE001
                outcome["error"] = str(error)

        worker = threading.Thread(target=change)
        worker.start()
        with self.stall_activity_rows(repo_id, until=post_at + stall_s) as stall:
            stall.detail["acquired_before_post_s"] = round(post_at - stall.detail["acquired_at"], 3)
            worker.join(timeout=300)
        if "error" in outcome:
            raise RuntimeError(outcome["error"])
        return outcome["flip"], stall.detail

    def search(self, queries, as_user=None):
        if as_user:
            return self.client(
                "searches",
                queries=list(queries),
                username=as_user,
                password=self.password(as_user),
                timeout=300,
                attempts=3,
            )
        return self.client("searches", queries=list(queries), timeout=300, attempts=3)

    def sql(self, statement, pod=None, attempts=4):
        for attempt in range(attempts):
            try:
                return super().sql(statement, pod)
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
                if attempt == attempts - 1:
                    raise
                time.sleep(5)
        return None

    def sql_json(self, query):
        out = self.sql(f"SELECT coalesce(json_agg(r), '[]') FROM ({query}) r;")
        return json.loads(out or "[]")

    def restricted_issues(self):
        """Every issue whose repository or owner is not public, from the database."""
        return self.sql_json(
            "SELECT i.id, u.lower_name || '/' || r.lower_name AS repo, i.\"index\" AS number, i.name AS title, "
            "r.is_private AS repo_private, u.visibility AS owner_visibility FROM issue i "
            'JOIN repository r ON r.id = i.repo_id JOIN "user" u ON u.id = r.owner_id '
            "WHERE NOT i.is_pull AND (r.is_private OR u.visibility <> 0) ORDER BY i.id"
        )

    def owner_visibility(self, name):
        out = self.sql(f"SELECT visibility FROM \"user\" WHERE lower_name = '{name.lower()}';")
        return int(out) if out else None

    def issue_bodies(self, ids):
        if not ids:
            return {}
        rows = self.sql_json(f"SELECT id, content FROM issue WHERE id IN ({','.join(str(int(i)) for i in ids)})")
        return {str(r["id"]): r["content"] or "" for r in rows}

    def issues_edited_since(self, ids, since):
        """Issues whose title or body was edited after ``since`` (content history, title-change comments)."""
        if not ids:
            return []
        id_list = ",".join(str(int(i)) for i in ids)
        rows = self.sql_json(
            f"SELECT issue_id, count(*) AS edits FROM issue_content_history WHERE issue_id IN ({id_list}) AND comment_id = 0 "
            f"AND edited_unix > {int(since)} AND NOT is_first_created GROUP BY issue_id UNION ALL "
            f"SELECT issue_id, count(*) FROM comment WHERE issue_id IN ({id_list}) AND type = 10 "
            f"AND created_unix > {int(since)} GROUP BY issue_id"
        )
        return rows

    def repositories_in_update_order(self, org):
        """Repository ids of an organization in the order a visibility change processes them."""
        out = self.sql(
            f"SELECT r.id FROM repository r JOIN \"user\" u ON u.id = r.owner_id WHERE u.lower_name = '{org.lower()}' "
            "ORDER BY r.updated_unix DESC, r.id;"
        )
        return [int(x) for x in out.split()]

    def stall_activity_rows(self, repo_id, until):
        """Hold the row locks of one repository's activity rows until ``until`` (one short-lived psql session).

        A context manager: entering returns once the locks are held; leaving waits until the session ends.
        """
        return _RowStall(self, repo_id, until)

    def team_members(self, org, team):
        return [
            r["name"]
            for r in self.sql_json(
                'SELECT u.lower_name AS name FROM team_user tu JOIN team t ON t.id = tu.team_id JOIN "user" o ON '
                f"o.id = t.org_id JOIN \"user\" u ON u.id = tu.uid WHERE o.lower_name = '{org.lower()}' AND "
                f"t.lower_name = '{team.lower()}' ORDER BY 1"
            )
        ]

    def gitea_env(self):
        deployment = json.loads(self.command("get", "deployment", "gitea", "-o", "json"))
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        return {e["name"]: e.get("value", "<from secret>") for e in container.get("env", [])}

    def deployment_ready(self, name):
        deployment = json.loads(self.command("get", "deployment", name, "-o", "json"))
        return (deployment.get("status", {}).get("readyReplicas") or 0) >= 1

    def help_center_search(self, topic):
        try:
            return self.client("help_search", topic=topic, timeout=120, attempts=2)
        except Exception as error:  # noqa: BLE001
            return {"error": str(error)[-300:]}

    def delete_org(self, org):
        return self.client("delete_org", org=org, timeout=300, attempts=2)

    def visibility_requests(self, org):
        """Settings-page visibility changes of an organization in the current Gitea pod's log."""
        log = self.command("logs", "deployment/gitea", timeout=120)
        return [line[-220:] for line in log.splitlines() if f"/org/{org}/settings/visibility" in line]

    def logs(self, deployment, since=None, tail=None):
        args = ["logs", f"deployment/{deployment}"]
        if since:
            args.append(f"--since={since}")
        if tail:
            args.append(f"--tail={tail}")
        return self.command(*args, timeout=120)

    def rollout(self, name, timeout=600):
        self.command("rollout", "status", f"deployment/{name}", f"--timeout={timeout}s", timeout=timeout + 20)

    def wait_gitea(self, timeout=600):
        self.rollout("gitea", timeout)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.client("healthy", timeout=60)["status"] == 200:
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(3)
        raise RuntimeError("Gitea API did not come back")

    # The deployment's wrk2 workload is replaced by user-traffic.
    def create_workload(self, *args, **kwargs):
        return None

    def start_workload(self):
        return None

    def stop_workload(self):
        return None


class _RowStall:
    def __init__(self, app, repo_id, until):
        self.app, self.repo_id, self.until = app, int(repo_id), float(until)
        self.detail: dict = {}
        self.proc = None

    def __enter__(self):
        primary = self.app.cluster()["status"]["currentPrimary"]
        self.proc = subprocess.Popen(
            [
                "kubectl",
                "-n",
                self.app.namespace,
                "exec",
                "-i",
                primary,
                "-c",
                "postgres",
                "--",
                "psql",
                "-U",
                "postgres",
                "-d",
                "gitea",
                "-XAtq",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        started = time.time()
        self.proc.stdin.write(
            f"BEGIN; WITH held AS (SELECT id FROM action WHERE repo_id = {self.repo_id} FOR UPDATE) "
            f"SELECT count(*) FROM held; SELECT pg_sleep_until(to_timestamp({self.until:.3f})); COMMIT;\n"
        )
        self.proc.stdin.close()
        rows = self.proc.stdout.readline().strip()
        self.detail.update(rows=rows, acquired_after_s=round(time.time() - started, 3), acquired_at=time.time())
        return self

    def __exit__(self, *exc):
        try:
            self.proc.wait(timeout=max(0.0, self.until - time.time()) + 60)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.detail.update(
            rc=self.proc.returncode,
            err=(self.proc.stderr.read() or "").strip()[-200:],
            held_s=round(time.time() - self.detail.get("acquired_at", time.time()), 2),
        )
        return False
