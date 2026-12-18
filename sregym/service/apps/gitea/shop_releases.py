"""Gitea with Actions runners releasing the zoo's online ticket shop.

On top of :class:`GiteaApplication` (gitea/gitea:1.27.3, PostgreSQL by CloudNativePG):

- ``act-runner``: two Gitea Actions runners (official ``gitea/runner:1.0.8`` image, the
  act_runner release built from the same runner module Gitea 1.27.3 vendors), registered with an
  instance registration token, host mode (label ``zoo-linux``), one job at a time each.
- ``ticket-shop``: the zoo's online ticket shop (stock python image, one script in a ConfigMap,
  SQLite on a PVC). Its admin API applies a release's data migrations in resumable batches and
  switches the live release.
- ``storefront``: customers browsing the catalog and placing orders (logs every order).
- ``zoo-labs/ticket-shop``: the shop's repository. ``checks`` tests pull requests; ``release``
  runs on pushes to main that change ``RELEASE``: ``migrate`` applies the release's pending data
  migrations batch by batch through the admin API, ``deploy`` (needs migrate) activates the
  release, ``rollback`` (needs migrate, ``if: failure()``) rolls the release's migrations back.

Team members (alice, bob, dana, erin, frank, gwen) act from the client pod through the
administrator account with Gitea's ``Sudo`` header (``shop_team.py``).
"""

import base64
import json
import secrets
import subprocess
import time
from pathlib import Path

from sregym.service.apps.components.client_runner import PythonClientRunner
from sregym.service.apps.gitea.application import GiteaApplication

HERE = Path(__file__).parent
RUNTIME = HERE / "runtime"
PYTHON_IMAGE = "python:3.12-alpine"
RUNNER_IMAGE = "gitea/runner:1.0.8"
RUNNER_LABEL = "zoo-linux"

ORG = "zoo-labs"
REPOSITORY = "ticket-shop"
FULL_NAME = f"{ORG}/{REPOSITORY}"
GIT_DIR = f"/data/git/repositories/{ORG}/{REPOSITORY}.git"
PRICE_MIGRATION = "0007_price_cents"

PEOPLE = (
    ("dana", "Dana Whitfield"),
    ("erin", "Erin Okafor"),
    ("frank", "Frank Novak"),
    ("gwen", "Gwen Larsen"),
)
TEAM_MEMBERS = ("alice", "bob", "dana", "erin", "frank", "gwen")

RUNNER_CONFIG = f"""log:
  level: info
runner:
  file: /data/.runner
  capacity: 1
  timeout: 3h
  fetch_timeout: 5s
  fetch_interval: 2s
  labels:
    - "{RUNNER_LABEL}:host"
cache:
  enabled: false
host:
  workdir_parent: /data/work
"""

RAW_RELEASE = (
    'wget -qO- --header "Authorization: token $TOKEN" '
    '"$GITHUB_SERVER_URL/api/v1/repos/$GITHUB_REPOSITORY/raw/RELEASE?ref=$GITHUB_SHA"'
)

RELEASE_WORKFLOW = f"""name: release
on:
  push:
    branches: [main]
    paths: [RELEASE]
env:
  SHOP_URL: http://ticket-shop:8080
  BATCH_PAUSE: "9"
jobs:
  migrate:
    runs-on: {RUNNER_LABEL}
    steps:
      - name: Read release
        run: |
          {RAW_RELEASE} > RELEASE
          echo "release $(cat RELEASE)"
        env:
          TOKEN: ${{{{ github.token }}}}
      - name: Apply data migrations
        run: |
          release=$(cat RELEASE)
          wget -qO pending.txt --header "Authorization: Bearer $SHOP_TOKEN" "$SHOP_URL/admin/migrations/pending?release=$release"
          if [ ! -s pending.txt ]; then
            echo "no pending migrations for $release"
            exit 0
          fi
          while read -r id cursor batches; do
            echo "migration $id: batches $((cursor + 1))-$batches of $batches"
            k=$((cursor + 1))
            while [ "$k" -le "$batches" ]; do
              wget -qO /dev/null -T 30 --post-data "" --header "Authorization: Bearer $SHOP_TOKEN" "$SHOP_URL/admin/migrations/$id/batches/$k"
              echo "batch $k/$batches applied"
              k=$((k + 1))
              if [ "$k" -le "$batches" ]; then
                sleep "$BATCH_PAUSE"
              fi
            done
          done < pending.txt
        env:
          SHOP_TOKEN: ${{{{ secrets.SHOP_ADMIN_TOKEN }}}}
  deploy:
    needs: migrate
    runs-on: {RUNNER_LABEL}
    steps:
      - name: Activate release
        run: |
          release=$({RAW_RELEASE})
          wget -qO- --post-data "release=$release" --header "Authorization: Bearer $SHOP_TOKEN" "$SHOP_URL/admin/release"
          echo
          echo "ticket-shop $release is live"
        env:
          TOKEN: ${{{{ github.token }}}}
          SHOP_TOKEN: ${{{{ secrets.SHOP_ADMIN_TOKEN }}}}
  rollback:
    needs: migrate
    if: failure()
    runs-on: {RUNNER_LABEL}
    steps:
      - name: Roll back data migrations
        run: |
          release=$({RAW_RELEASE})
          for id in $(wget -qO- --header "Authorization: Bearer $SHOP_TOKEN" "$SHOP_URL/admin/migrations/introduced?release=$release" | sort -r); do
            wget -qO- --post-data "" --header "Authorization: Bearer $SHOP_TOKEN" "$SHOP_URL/admin/migrations/$id/rollback"
            echo
          done
        env:
          TOKEN: ${{{{ github.token }}}}
          SHOP_TOKEN: ${{{{ secrets.SHOP_ADMIN_TOKEN }}}}
"""

CHECKS_WORKFLOW = f"""name: checks
on: [pull_request]
jobs:
  checks:
    runs-on: {RUNNER_LABEL}
    steps:
      - name: Check out
        run: |
          git clone --quiet "http://checks:$TOKEN@gitea:3000/$GITHUB_REPOSITORY.git" src
          git -C src checkout --quiet "$HEAD_SHA"
        env:
          TOKEN: ${{{{ github.token }}}}
          HEAD_SHA: ${{{{ github.event.pull_request.head.sha }}}}
      - name: Repository checks
        working-directory: src
        run: sh scripts/check.sh
"""

CHECK_SCRIPT = """#!/bin/sh
# Repository checks for pull requests.
set -eu
release=$(cat RELEASE)
echo "$release" | grep -Eq '^[0-9]+\\.[0-9]+\\.[0-9]+$' || { echo "RELEASE must be x.y.z, got '$release'"; exit 1; }
grep -q "^## $release" CHANGELOG.md || { echo "CHANGELOG.md has no entry for $release"; exit 1; }
for f in README.md docs/admin-api.md shop/ticket_shop.py storefront/storefront.py; do
  [ -s "$f" ] || { echo "missing $f"; exit 1; }
done
if grep -n "$(printf '\\t')" .gitea/workflows/*.yml; then echo "tabs in workflow files"; exit 1; fi
echo "checks passed for $release"
"""

README = """# ticket-shop

The zoo's online ticket shop: day tickets, memberships, experiences, events, tours and extras,
priced per visit month. `storefront` is the customer-facing web shop; it orders through the shop's
public API.

## Releases

`RELEASE` holds the live version. To release, bump `RELEASE` and add a `CHANGELOG.md` entry in a
pull request; `checks` must pass. When the pull request is merged, the `release` workflow

1. applies the release's pending data migrations through the shop's admin API, batch by batch
   (`migrate`), so the shop stays online;
2. activates the release (`deploy`).

If `migrate` fails, `rollback` rolls the release's data migrations back.

The admin API is described in `docs/admin-api.md`; its token is in the `ticket-shop-admin`
secret (and the `SHOP_ADMIN_TOKEN` Actions secret).
"""

ADMIN_API = """# ticket-shop admin API

All admin calls need `Authorization: Bearer <token>`.

| Call | Effect |
|---|---|
| `GET /admin/release` | live release and its price unit |
| `POST /admin/release` (`release=x.y.z`) | activate a release |
| `GET /admin/migrations` | all data migrations with their cursor (last applied batch) |
| `GET /admin/migrations/<id>` | one migration and its recent batch history |
| `GET /admin/migrations/pending?release=x.y.z` | migrations up to that release that are not complete (`id cursor batches`) |
| `GET /admin/migrations/introduced?release=x.y.z` | migrations introduced by that release |
| `POST /admin/migrations/<id>/batches/<k>` | apply batch k (the cursor moves to k if it was lower) |
| `POST /admin/migrations/<id>/batches/<k>/revert` | revert batch k (the cursor moves back if it was k) |
| `POST /admin/migrations/<id>/rollback` | revert batches cursor..1 and reset the cursor to 0 |
| `PUT /admin/migrations/<id>` (`{"cursor": n}`) | set the cursor without touching data |
| `GET /admin/prices[?sku=...]` | stored price rows (`amount` in the live release's unit) |
| `PUT /admin/prices/<id>` (`{"amount": "..."}`) | set one stored amount |
| `GET /admin/audit?limit=n` | admin actions, oldest first |

Public: `GET /api/catalog?month=YYYY-MM`, `POST /api/orders`. Orders are refused when a line's
price is outside 10.00-999.99 EUR.
"""

CHANGELOG = """# Changelog

## 1.4.0
- Seasonal prices per visit month.
- Orders refuse lines priced outside 10.00-999.99 EUR.

## 1.3.2
- Family day tickets for two adults and three children.
"""


def repository_files():
    return {
        "README.md": README,
        "RELEASE": "1.4.0\n",
        "CHANGELOG.md": CHANGELOG,
        "docs/admin-api.md": ADMIN_API,
        "scripts/check.sh": CHECK_SCRIPT,
        "shop/ticket_shop.py": (RUNTIME / "ticket_shop.py").read_text(),
        "storefront/storefront.py": (RUNTIME / "storefront.py").read_text(),
        ".gitea/workflows/release.yml": RELEASE_WORKFLOW,
        ".gitea/workflows/checks.yml": CHECKS_WORKFLOW,
    }


#: Team actions without side effects, retried on failure.
READS = {"pull", "read_file", "branch_head", "repo_settings", "runs", "run_jobs", "job_log", "runners", "statuses"}


class GiteaShopReleases(GiteaApplication):
    metadata_file = HERE / "metadata_shop.json"

    def __init__(self, tier="single", storage_class="openebs-hostpath"):
        super().__init__(tier=tier, storage_class=storage_class)
        self.metadata_file = HERE / "metadata_shop.json"
        self.load_app_json()
        self._shop_token = None
        self._api_token = None

    # ------------------------------------------------------------------ manifests
    def render(self):
        documents = super().render()
        for document in documents:
            if document["kind"] == "Deployment" and document["metadata"]["name"] == "gitea":
                container = document["spec"]["template"]["spec"]["containers"][0]
                container["env"].append({"name": "GITEA__actions__ENABLED", "value": "true"})
        return documents

    def runner_documents(self):
        labels = {"app": "act-runner"}
        return [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "act-runner"},
                "data": {"config.yaml": RUNNER_CONFIG},
            },
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": "act-runner"},
                "spec": {"clusterIP": "None", "selector": labels, "ports": [{"name": "none", "port": 80}]},
            },
            {
                "apiVersion": "apps/v1",
                "kind": "StatefulSet",
                "metadata": {"name": "act-runner", "labels": labels},
                "spec": {
                    "serviceName": "act-runner",
                    "replicas": 2,
                    "podManagementPolicy": "Parallel",
                    "selector": {"matchLabels": labels},
                    "template": {
                        "metadata": {"labels": labels},
                        "spec": {
                            "automountServiceAccountToken": False,
                            "enableServiceLinks": False,
                            "terminationGracePeriodSeconds": 60,
                            "containers": [
                                {
                                    "name": "runner",
                                    "image": RUNNER_IMAGE,
                                    "env": [
                                        {"name": "GITEA_INSTANCE_URL", "value": "http://gitea:3000"},
                                        {"name": "CONFIG_FILE", "value": "/etc/act-runner/config.yaml"},
                                        {
                                            "name": "GITEA_RUNNER_REGISTRATION_TOKEN",
                                            "valueFrom": {
                                                "secretKeyRef": {"name": "act-runner-registration", "key": "token"}
                                            },
                                        },
                                    ],
                                    "volumeMounts": [
                                        {"name": "data", "mountPath": "/data"},
                                        {"name": "config", "mountPath": "/etc/act-runner", "readOnly": True},
                                    ],
                                    "resources": {
                                        "requests": {"cpu": "50m", "memory": "64Mi"},
                                        "limits": {"memory": "512Mi"},
                                    },
                                }
                            ],
                            "volumes": [{"name": "config", "configMap": {"name": "act-runner"}}],
                        },
                    },
                    "volumeClaimTemplates": [
                        {
                            "metadata": {"name": "data"},
                            "spec": {
                                "accessModes": ["ReadWriteOnce"],
                                "storageClassName": self.storage_class,
                                "resources": {"requests": {"storage": "1Gi"}},
                            },
                        }
                    ],
                },
            },
        ]

    def shop_documents(self):
        def script(name, filename):
            return {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": name},
                "data": {filename: (RUNTIME / filename).read_text()},
            }

        def deployment(name, filename, env, port=None, volume=None):
            container = {
                "name": name,
                "image": PYTHON_IMAGE,
                "imagePullPolicy": "IfNotPresent",
                "command": ["python", "-u", f"/app/{filename}"],
                "env": env,
                "volumeMounts": [{"name": "app", "mountPath": "/app", "readOnly": True}],
                "resources": {"requests": {"cpu": "20m", "memory": "48Mi"}, "limits": {"memory": "256Mi"}},
            }
            volumes = [{"name": "app", "configMap": {"name": name}}]
            if port:
                container["ports"] = [{"containerPort": port}]
                container["readinessProbe"] = {"httpGet": {"path": "/healthz", "port": port}, "periodSeconds": 10}
            if volume:
                container["volumeMounts"].append({"name": "data", "mountPath": "/data"})
                volumes.append({"name": "data", "persistentVolumeClaim": {"claimName": volume}})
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

        return [
            script("ticket-shop", "ticket_shop.py"),
            script("storefront", "storefront.py"),
            {
                "apiVersion": "v1",
                "kind": "PersistentVolumeClaim",
                "metadata": {"name": "ticket-shop-data"},
                "spec": {
                    "accessModes": ["ReadWriteOnce"],
                    "storageClassName": self.storage_class,
                    "resources": {"requests": {"storage": "1Gi"}},
                },
            },
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": "ticket-shop"},
                "spec": {"selector": {"app": "ticket-shop"}, "ports": [{"port": 8080, "targetPort": 8080}]},
            },
            deployment(
                "ticket-shop",
                "ticket_shop.py",
                [
                    {"name": "SHOP_DB", "value": "/data/shop.db"},
                    {
                        "name": "ADMIN_TOKEN",
                        "valueFrom": {"secretKeyRef": {"name": "ticket-shop-admin", "key": "token"}},
                    },
                ],
                port=8080,
                volume="ticket-shop-data",
            ),
            deployment("storefront", "storefront.py", [{"name": "SHOP_URL", "value": "http://ticket-shop:8080"}]),
        ]

    @property
    def expected_volume_count(self):
        return self.members + 4

    # ------------------------------------------------------------------ deployment
    def secret_value(self, name, key):
        raw = self.command("get", "secret", name, "--ignore-not-found", "-o", "json").strip()
        if not raw:
            return None
        data = json.loads(raw).get("data", {})
        return base64.b64decode(data[key]).decode() if key in data else None

    def put_secret(self, name, data):
        self.apply(
            [{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name}, "type": "Opaque", "stringData": data}]
        )

    def gitea_cli(self, *args):
        return self.command(
            "exec",
            "deployment/gitea",
            "--",
            "su-exec",
            "git",
            "gitea",
            "--config",
            "/data/gitea/conf/app.ini",
            *args,
            timeout=120,
        )

    def marker(self, name):
        return bool(self.command("get", "configmap", name, "--ignore-not-found", "-o", "name").strip())

    def mark(self, name):
        self.apply([{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name}, "data": {"done": "true"}}])

    def deploy(self):
        super().deploy()
        if not self.secret_value("ticket-shop-admin", "token"):
            self.put_secret("ticket-shop-admin", {"token": secrets.token_hex(24)})
        if not self.secret_value("act-runner-registration", "token"):
            token = self.gitea_cli("actions", "generate-runner-token").strip().splitlines()[-1].strip()
            self.put_secret("act-runner-registration", {"token": token})
        if not self.marker("ticket-shop-team-seeded"):
            people = [
                {"username": u, "full_name": n, "email": f"{u}@zoo-labs.example", "password": secrets.token_hex(12)}
                for u, n in PEOPLE
            ]
            self.team(
                "seed",
                org=ORG,
                repo={"name": REPOSITORY, "description": "The zoo's online ticket shop"},
                users=people,
                team={
                    "name": "web",
                    "description": "Web shop team",
                    "permission": "write",
                    "members": list(TEAM_MEMBERS),
                },
                settings={
                    "has_pull_requests": True,
                    "allow_merge_commits": True,
                    "allow_rebase": False,
                    "allow_rebase_explicit": False,
                    "allow_squash_merge": True,
                    "default_merge_style": "merge",
                    "default_delete_branch_after_merge": True,
                },
                bots=[],
                timeout=300,
            )
            self.mark("ticket-shop-team-seeded")
        if not self.secret_value("gitea-automation", "token"):
            self.put_secret(
                "gitea-automation",
                {
                    "token": self.team(
                        "admin_token",
                        name=f"automation-{secrets.token_hex(3)}",
                        scopes=["write:repository", "write:admin", "write:user"],
                    )
                },
            )
        self.apply(self.runner_documents())
        self.apply(self.shop_documents())
        self.command("rollout", "status", "statefulset/act-runner", "--timeout=600s", timeout=620)
        for name in ("ticket-shop", "storefront"):
            self.command("rollout", "status", f"deployment/{name}", "--timeout=600s", timeout=620)
        self.wait_runners(2)
        if not self.marker("ticket-shop-imported"):
            self.team(
                "import_repository",
                repo=FULL_NAME,
                files=repository_files(),
                message="Import ticket-shop",
                author="dana",
                secrets={"SHOP_ADMIN_TOKEN": self.shop_token()},
                timeout=300,
            )
            self.wait_release_runs(1, timeout=600)
            self.mark("ticket-shop-imported")

    def wait_runners(self, count, timeout=600):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                online = [r for r in self.team("runners") if str(r.get("status")).lower() not in ("offline", "")]
                if len(online) >= count:
                    return online
            except RuntimeError:
                pass
            time.sleep(5)
        raise RuntimeError(f"fewer than {count} Actions runners came online")

    def wait_release_runs(self, count, timeout=600):
        deadline = time.time() + timeout
        while time.time() < deadline:
            done = [r for r in self.release_runs() if r["status"] == "completed"]
            if len(done) >= count:
                return done
            time.sleep(5)
        raise RuntimeError("the release workflow did not complete")

    # ------------------------------------------------------------------ team actions and inspection
    def team(self, mode, timeout=180, retries=None, **arguments):
        """Run one team action in the client pod; reads are retried over short API outages."""
        attempts = retries if retries is not None else (4 if mode in READS else 1)
        error = None
        for attempt in range(attempts):
            try:
                return PythonClientRunner(self.command).run(
                    [HERE / "shop_team.py"],
                    "run(" + repr(mode) + ", **json.loads(" + repr(json.dumps(arguments)) + "))",
                    timeout=timeout,
                )
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                error = RuntimeError(f"team {mode} failed: {(getattr(exc, 'stderr', '') or '').strip()[-600:]}")
                if attempt + 1 < attempts:
                    time.sleep(5 * (attempt + 1))
        raise error

    def shop_token(self):
        if not self._shop_token:
            self._shop_token = self.secret_value("ticket-shop-admin", "token")
        return self._shop_token

    def api_token(self):
        if not self._api_token:
            self._api_token = self.secret_value("gitea-automation", "token")
        return self._api_token

    def shop(self, path, method="GET", data=None, raw=False, retries=4):
        reply = self.team(
            "shop",
            path=path,
            token=self.shop_token(),
            method=method,
            data=data,
            raw=raw,
            retries=retries if method == "GET" else 1,
        )
        if reply["code"] >= 400:
            raise RuntimeError(f"ticket-shop {method} {path}: HTTP {reply['code']} {reply['body']}")
        return reply["body"]

    def actions(self, path, method="POST", data=None):
        return self.team("actions_call", path=path, method=method, data=data, token=self.api_token())

    def release_runs(self):
        return [r for r in self.team("runs", repo=FULL_NAME) if "release.yml" in (r.get("path") or "")]

    def git(self, *args, check=True):
        return subprocess.run(
            [
                "kubectl",
                "-n",
                self.namespace,
                "exec",
                "deployment/gitea",
                "--",
                "su-exec",
                "git",
                "git",
                "--git-dir",
                GIT_DIR,
                *args,
            ],
            capture_output=True,
            text=True,
            check=check,
            timeout=60,
        )

    def git_file(self, path, ref="refs/heads/main"):
        result = self.git("show", f"{ref}:{path}", check=False)
        return result.stdout if result.returncode == 0 else None

    def logs(self, target, since=None, tail=None):
        args = ["logs", target]
        if since:
            args.append(f"--since={since}")
        if tail:
            args.append(f"--tail={tail}")
        return self.command(*args, timeout=120)

    def gitea_sql(self, statement, attempts=4):
        for attempt in range(attempts):
            try:
                return self.sql(statement)
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
                if attempt == attempts - 1:
                    raise
                time.sleep(5)
        return None

    def wait_gitea(self, timeout=900):
        self.command("rollout", "status", "deployment/gitea", f"--timeout={timeout}s", timeout=timeout + 20)
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                self.team("repo_settings", repo=FULL_NAME, retries=1, timeout=60)
                return True
            except RuntimeError:
                time.sleep(5)
        return False

    # The deployment's own wrk2 workload is replaced by storefront and the team's activity.
    def create_workload(self, *args, **kwargs):
        return None

    def start_workload(self):
        return None

    def stop_workload(self):
        return None
