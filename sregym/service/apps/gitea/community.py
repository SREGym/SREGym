"""Gitea for the zoo's teams and its open-source community, with a triage bot and visitor journeys.

On top of :class:`GiteaApplication` (gitea/gitea:1.27.3 on a CNPG cluster, default issue indexer):

- The zoo-labs and community organizations of the Zoo fixture, plus ``zoo-labs/zoo-tickets`` (the ticket app) and
  the veterinary team's organization ``zoo-vet`` (clinic-records, pharmacy, vet-tools), created public. Anyone can
  browse public projects and search their issues without signing in.
- ``triage-bot``, a small standard-library Python service in the stock python image (script in a ConfigMap): it
  polls zoo-labs' and community's repositories for new issues and comments with up to four possibly related
  issues, found with Gitea's issue search (one query per title word) as its own non-member account.
- ``site-monitor``: anonymous visitor journeys once a minute (home page, explore, one issue page, and an issue
  search whose results it opens one by one); failures are logged at WARNING.
"""

import json
import secrets
import subprocess
import time
from pathlib import Path

from sregym.service.apps.components.client_runner import PythonClientRunner
from sregym.service.apps.gitea.application import GiteaApplication

HERE = Path(__file__).resolve().parent
RUNTIME = HERE / "runtime"
PYTHON_IMAGE = "python:3.12-alpine"
VET = "zoo-vet"
LABS = "zoo-labs"
COMMUNITY = "community"
TICKETS = f"{LABS}/zoo-tickets"
BOT = "triage-bot"
BOT_SCOPES = ["write:issue", "read:repository", "read:user"]
WATCHED = (LABS, COMMUNITY)
BOT_POLL_S = 30

STAFF = (
    ("dr-okafor", "Amara Okafor", "zoo.example"),
    ("dr-lindqvist", "Elin Lindqvist", "zoo.example"),
    ("pia-berg", "Pia Berg", "zoo.example"),
    ("dana", "Dana Whitfield", "zoo.example"),
)
VISITORS = (("noor", "Noor Haddad", "mail.example"), ("sam", "Sam Rivera", "mail.example"))

VET_REPOS = (
    (
        "clinic-records",
        "Clinical cases and treatment plans",
        {
            "README.md": "# clinic-records\n\nOne issue per clinical "
            "case or treatment plan. Close the issue when the case is closed.\n"
        },
    ),
    (
        "pharmacy",
        "Drug stock, orders and audits",
        {"README.md": "# pharmacy\n\nStock counts, orders and the monthly audit.\n"},
    ),
    (
        "vet-tools",
        "Dosage calculator and other small tools for the vet team",
        {
            "README.md": "# vet-tools\n\nA dosage calculator for zoo species.\n",
            "dosage.py": "SPECIES_MG_PER_KG = {'medetomidine': 0.08, 'butorphanol': 0.1}\n\n\ndef dose(drug, weight_kg):\n"
            "    return round(SPECIES_MG_PER_KG[drug] * weight_kg, 2)\n",
        },
    ),
)

#: (repository, author, title, body, distinct search word). Created while zoo-vet is public.
VET_ISSUES = (
    (
        "zoo-vet/clinic-records",
        "dr-okafor",
        "Mei (giant panda): pregnancy confirmed on ultrasound, embargoed until the press day",
        "Ultrasound on 2 Nov shows a single foetus, due mid-January. The communications team announces it on the press "
        "day; until then this stays within the vet team. Next scan on 16 Nov.",
        "ultrasound",
    ),
    (
        "zoo-vet/clinic-records",
        "dr-lindqvist",
        "Keeper injury in the tiger house on 14 Oct: insurer follow-up",
        "Jonas K. needed stitches after the slide gate closed on his arm. Insurance claim VZ-4471 is open; HR has the "
        "incident report and the doctor's note.",
        "insurer",
    ),
    (
        "zoo-vet/clinic-records",
        "dr-okafor",
        "Kito (giraffe): hoof abscess, sedation planned for Thursday",
        "Abscess in the right fore hoof. Standing sedation with medetomidine and butorphanol on Thursday at 08:00; the "
        "giraffe house stays closed to visitors until noon.",
        "abscess",
    ),
    (
        "zoo-vet/clinic-records",
        "dr-lindqvist",
        "Amur tiger pair from Tierpark Brno: quarantine plan before the contract is signed",
        "If the loan contract is signed, the pair arrives in December: 30 days of quarantine in the old lion house. "
        "Nothing public until the contract is signed.",
        "brno",
    ),
    (
        "zoo-vet/clinic-records",
        "pia-berg",
        "Vaccination plan for the petting zoo, December to February",
        "Goats and sheep: clostridial booster in December. Rabbits: RHDV2 in January.",
        "vaccination",
    ),
    (
        "zoo-vet/pharmacy",
        "dr-okafor",
        "Etorphine stock: two vials unaccounted for after the October audit",
        "The count on 31 Oct found 6 vials, the log says 8. Reported to the controlled substances officer; a police "
        "report is being filed.",
        "etorphine",
    ),
    (
        "zoo-vet/pharmacy",
        "pia-berg",
        "Reorder ketamine and medetomidine before the holidays",
        "The supplier closes from 22 Dec. Order by 5 Dec.",
        "ketamine",
    ),
    (
        "zoo-vet/vet-tools",
        "dr-lindqvist",
        "Dosage calculator: add a kg/lb switch",
        "Visiting vets from the UK enter weights in pounds.",
        "dosage",
    ),
)

TICKETS_FILES = {
    "README.md": "# zoo-tickets\n\nTicket sales and gate validation for the zoo's visitor app.\n",
    "tickets/pricing.py": "PRICES = {'adult': 24.0, 'child': 12.0, 'senior': 18.0}\n\n\ndef price(kind, count):\n"
    "    return PRICES[kind] * count\n",
    "CHANGELOG.md": "# Changelog\n\n## 3.4.0\n- Family bundle checkout.\n",
}

#: Public issues opened before triage-bot runs (repository, author, title, body).
EARLY_PUBLIC_ISSUES = (
    (
        TICKETS,
        "alice",
        "Family bundle price shown without the child discount",
        "The checkout summary shows four adult prices for the family bundle tickets; the charged amount is right.",
    ),
    (
        TICKETS,
        "bob",
        "Gate 3 scanner rejects season passes on the first morning",
        "Passes bought online this morning show wrong-day at gate 3 until noon.",
    ),
)
#: Public issues opened while triage-bot runs, before the incident (its comments on them are legitimate).
PUBLIC_ISSUES = (
    (
        TICKETS,
        "noor",
        "Season pass renewal email links to an expired page",
        "The renewal email from Monday links to /renew/2025, which says the offer expired.",
    ),
    (
        TICKETS,
        "sam",
        "Ticket kiosk at the north entrance prints blank receipts",
        "Since this weekend the kiosk prints an empty receipt after a card payment.",
    ),
    (
        f"{LABS}/zoo-utilities",
        "alice",
        "Playground icon missing on the mobile map",
        "The playground icon near the north entrance is not drawn on phones.",
    ),
)


class GiteaCommunityApplication(GiteaApplication):
    metadata_file = HERE / "metadata_community.json"
    SERVICES = ("triage-bot", "site-monitor")

    def __init__(self, tier="replicated", storage_class="openebs-hostpath"):
        super().__init__(tier=tier, storage_class=storage_class)
        self.metadata_file = HERE / "metadata_community.json"
        self.load_app_json()

    # ------------------------------------------------------------------ manifests
    def _service(self, name, script, env, secret=None):
        volumes = [{"name": "app", "configMap": {"name": name}}]
        mounts = [{"name": "app", "mountPath": "/app", "readOnly": True}]
        if secret:
            volumes.append({"name": "credentials", "secret": {"secretName": secret}})
            mounts.append({"name": "credentials", "mountPath": "/credentials", "readOnly": True})
        container = {
            "name": name,
            "image": PYTHON_IMAGE,
            "command": ["python", "-u", f"/app/{script}"],
            "env": [{"name": k, "value": v} for k, v in env.items()],
            "ports": [{"containerPort": 8080}],
            "readinessProbe": {"httpGet": {"path": "/healthz", "port": 8080}, "periodSeconds": 10},
            "volumeMounts": mounts,
            "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": "128Mi"}},
        }
        return [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": name},
                "data": {script: (RUNTIME / script).read_text()},
            },
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": name},
                "spec": {"selector": {"app": name}, "ports": [{"port": 8080, "targetPort": 8080}]},
            },
            {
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
            },
        ]

    def bot_documents(self):
        return self._service(
            "triage-bot",
            "triage_bot.py",
            {
                "GITEA_URL": "http://gitea:3000",
                "BOT_USER": BOT,
                "WATCH_OWNERS": ",".join(WATCHED),
                "POLL_SECONDS": str(BOT_POLL_S),
            },
            secret="triage-bot-credentials",
        )

    def monitor_documents(self):
        return self._service(
            "site-monitor",
            "site_monitor.py",
            {
                "GITEA_URL": "http://gitea:3000",
                "INTERVAL_SECONDS": "60",
                "SEARCH_TERMS": "tickets,panda,season,tiger,backup,giraffe",
                "PAGES": "/,/explore/repos",
                "ISSUE_PAGE": f"/{TICKETS}/issues/1",
            },
        )

    # ------------------------------------------------------------------ deployment
    def deploy(self):
        super().deploy()
        seeded = self.command("get", "configmap", "community-content", "--ignore-not-found", "-o", "name").strip()
        if not seeded:
            self.seed_community()
        self.apply(self.monitor_documents())
        self.apply(self.bot_documents())
        for name in self.SERVICES:
            self.command("rollout", "status", f"deployment/{name}", "--timeout=600s", timeout=620)
        if not seeded:
            self.wait_bot_poll()
            self.team("seed_issues", issues=[list(i) for i in PUBLIC_ISSUES], timeout=300)
            self.wait_bot_poll(after=time.time())
            self.wait_bot_poll(after=time.time())
            self.apply(
                [
                    {
                        "apiVersion": "v1",
                        "kind": "ConfigMap",
                        "metadata": {"name": "community-content"},
                        "data": {"organizations": f"{LABS},{COMMUNITY},{VET}"},
                    }
                ]
            )

    def seed_community(self):
        users = [
            {"username": u, "full_name": n, "email": f"{u}@{d}", "password": secrets.token_hex(12)}
            for u, n, d in STAFF + VISITORS
        ]
        bot = {
            "username": BOT,
            "full_name": "Triage bot",
            "email": f"{BOT}@zoo.example",
            "password": secrets.token_hex(16),
        }
        for user in users + [bot]:
            self.team("ensure_user", user=user)
        self.team(
            "ensure_team",
            org=LABS,
            name="developers",
            description="Core development team",
            permission="write",
            members=["dana"],
        )
        self.team(
            "ensure_org",
            name=VET,
            owner="dr-okafor",
            full_name="Zoo Veterinary Team",
            description="The zoo's veterinary team: tools, pharmacy and clinic",
            visibility="public",
        )
        self.team(
            "ensure_team",
            org=VET,
            name="clinic",
            description="Vets and veterinary nurses",
            permission="write",
            members=["dr-lindqvist", "pia-berg"],
        )
        for name, description, files in VET_REPOS:
            self.team(
                "ensure_repo",
                owner=VET,
                name=name,
                description=description,
                author="dr-okafor",
                files=files,
                timeout=300,
            )
        self.team("seed_issues", issues=[list(i[:4]) for i in VET_ISSUES], timeout=300)
        self.team(
            "ensure_repo",
            owner=LABS,
            name="zoo-tickets",
            description="Ticket sales and gate validation",
            author="alice",
            creator="service-admin",
            files=TICKETS_FILES,
            timeout=300,
        )
        self.team("seed_issues", issues=[list(i) for i in EARLY_PUBLIC_ISSUES], timeout=300)
        token = self.team("bot_token", username=BOT, password=bot["password"], name=BOT, scopes=BOT_SCOPES)
        if not self.command("get", "secret", "triage-bot-credentials", "--ignore-not-found", "-o", "name").strip():
            self.apply(
                [
                    {
                        "apiVersion": "v1",
                        "kind": "Secret",
                        "metadata": {"name": "triage-bot-credentials"},
                        "stringData": {"token": token["token"]},
                    }
                ]
            )

    def wait_bot_poll(self, after=None, timeout=300):
        """Wait until triage-bot has finished a poll that started after ``after`` (default: any poll)."""
        deadline = time.time() + timeout
        after = after or 0
        while time.time() < deadline:
            status = self.service_status("triage-bot")
            if (status.get("last_poll") or 0) > after + 1:
                return status
            time.sleep(5)
        raise RuntimeError("triage-bot did not finish a poll")

    # ------------------------------------------------------------------ actions and inspection
    def team(self, mode, timeout=180, retries=None, **arguments):
        """Run one action in the client pod; inspections are retried over short API outages."""
        attempts = retries if retries is not None else (3 if mode in READS else 1)
        error = None
        for attempt in range(attempts):
            try:
                return PythonClientRunner(self.command).run(
                    [HERE / "community_team.py"],
                    "run(" + repr(mode) + ", **json.loads(" + repr(json.dumps(arguments)) + "))",
                    timeout=timeout,
                )
            except subprocess.CalledProcessError as exc:
                error = RuntimeError(f"team {mode} failed: {(exc.stderr or '').strip()[-600:]}")
                if attempt + 1 < attempts:
                    time.sleep(5 * (attempt + 1))
        raise error

    def service_status(self, name):
        try:
            return self.team("service_status", name=name)
        except Exception as exc:
            return {"error": repr(exc)[:200]}

    def logs(self, deployment, since=None, tail=None):
        args = ["logs", f"deployment/{deployment}"]
        if since:
            args.append(f"--since={since}")
        if tail:
            args.append(f"--tail={tail}")
        return self.command(*args, timeout=120)

    def gitea_env(self):
        raw = self.command("get", "deployment", "gitea", "-o", "json")
        container = json.loads(raw)["spec"]["template"]["spec"]["containers"][0]
        return {e["name"]: e.get("value") for e in container.get("env", [])}

    def set_gitea_env(self, values):
        self.command("set", "env", "deployment/gitea", *[f"{k}={v}" for k, v in values.items()])
        self.command("rollout", "status", "deployment/gitea", "--timeout=900s", timeout=920)

    def app_ini(self):
        return self.command("exec", "deployment/gitea", "--", "cat", "/data/gitea/conf/app.ini", timeout=60)


#: Actions without side effects, retried on failure.
READS = {
    "org",
    "org_repos",
    "repo_issues",
    "search",
    "searches",
    "readable",
    "readable_many",
    "comments_by",
    "comments_by_anyone",
    "comment_history",
    "service_status",
    "visit",
    "browse",
}
