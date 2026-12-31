"""GitLab: some team members never got the notification for an issue opened just before a deploy.

Upstream defect (Specula sidekiq-r3 finding MC-10; GitLab 18.11.12, image ``gitlab/gitlab-ce:18.11.12-ce.0``,
which vendors Sidekiq 7.3.9 = tag v7.3.9 at bf9afa4c, the commit Specula analysed, and gitlab-sidekiq-fetcher
0.12.1). Sidekiq requeues the jobs it is running only in ``Manager#hard_shutdown`` (lib/sidekiq/manager.rb:87-107,
``bulk_requeue`` once the ``--timeout 25`` deadline has passed). In the omnibus container a pod's TERM goes to
PID 1 (``/assets/init-container``), whose trap runs ``gitlab-ctl stop``: the services stop one after another
(gitaly, gitlab-workhorse, logrotate, nginx, puma, sidekiq, sshd; ``SVWAIT=30``, nothing is killed), and Puma
waits for the requests it is serving. When Puma is busy, Sidekiq gets TERM several seconds late, its 25 s
shutdown deadline lies beyond the pod's 30 s grace period and the kubelet SIGKILLs it first. GitLab's
semi-reliable fetcher keeps every running job in a per-process working list in Redis
(``working:queue:mailers:<hostname>:<pid>:<nonce>``, base_reliable_fetch.rb, semi_reliable_fetch.rb:12-24), so
the killed jobs are not lost; but only ``clean_working_queues!`` moves a dead process's list back to the queue,
and only a process that wins ``SET reliable-fetcher-cleanup-lock 1 NX EX 3600`` runs it (tried at boot and then
at most every 120 s, never released early; base_reliable_fetch.rb:134-138, 221-233, 297-309). The killed process
holds that lease, so the new pod's Sidekiq cannot clean up for up to an hour. Until then the jobs appear in no
Sidekiq queue, Busy, Retries, Scheduled, Dead or Interrupted view, and nothing is logged above INFO (the killed
pod's logs are gone with its emptyDir). When the lease expires they run with ``interrupted_count: 1``.
Measured here: an idle pod deletion gives Sidekiq TERM 3.6 s after the pod (hard shutdown at 28 s, just inside
the grace period); with one webhook test in flight Puma held the stop for about 6 s more and Sidekiq got TERM at
9 s.

Scenario: the platform team (eight members who watch group ``platform``) opens issues and comments all session
(conductor activity through the client pod); every new issue mails the seven other members. The team's mail
provider (hidden) answers slowly during a sending burst. The group's maintainer is setting up a push webhook to
the team's release bot (hidden; it answers after GitLab's 10 s webhook timeout) and tests it now and then.
Trigger: three members open issues within seconds (21 notifications); the provider is slow; while the
maintainer's webhook test is in flight, a routine configuration change is rolled out to the gitlab-ce Deployment
(``gitlab_username_changing_enabled``; Recreate, default 30 s grace). Sidekiq is killed with five mail jobs in
flight: the provider had already received two of the messages completely and stores them (the 250 reply never
reached the killed sender), three were still waiting for the provider's greeting and are never delivered. The
other queued notifications are delivered by the new pod. The killed process had taken the cleanup lease shortly
before (its routine re-take), so at handover the lease has about 38 minutes left, longer than the agent's
session. A ``delivery-monitor`` restart follows the deploy; activity continues; the incident ages
``propagation_duration_s``.

Driver (conductor only, invisible at handover): the activity, the burst and the webhook tests are ordinary API
calls through the client pod; the deploy is a ``kubectl patch`` of the Deployment's omnibus configuration. To
make the outcome deterministic the conductor (a) deletes the cleanup lease just before the burst, as if it had
expired, and waits until the running Sidekiq takes it again (a real take by the real process, within two
minutes; in validation within seconds), so the lease is as fresh as a routine hourly re-take shortly before a
deploy; and (b) controls the hidden provider's latency: it holds new SMTP sessions at the greeting, lets two
of the five in-flight sessions run until the provider has the complete message (its reply held), triggers the
deploy and releases everything once the old pod is gone, so the provider stores those two (the killed sender
never sees the reply) and the other three end at the greeting. The SMTP and lease state that results is what
the natural sequence produces; nothing of the driver remains in GitLab, Redis or the cluster.

Natural evidence: the monitor's WARN lines (no new-issue notification for three members of the first issue of
the planning burst, opened seconds before the deploy); the ReplicaSet history and the pod's age; GitLab's own views (Sidekiq queues,
Busy, Retries, Dead, Interrupted all empty; the new pod's logs show the later burst mail but nothing about the
missing ones); in Redis, ``working:queue:mailers:<old pod name>:<pid>:<nonce>`` with five jobs (two of them for
notifications the provider shows as delivered) and no heartbeat key for that identity, next to the live
process's ``reliable-fetcher-heartbeat-*`` key, and ``reliable-fetcher-cleanup-lock`` with its TTL; the
provider audit (two of the five accepted at the deploy, three never); the fetcher's source in the image
(``/opt/gitlab/embedded/service/gitlab-rails/vendor/gems/sidekiq-reliable-fetch``), ``/assets/init-container``
and ``gitlab-ctl`` (``SVWAIT=30``), the sidekiq service's ``--timeout 25`` and the Deployment's default grace.

Plausible wrong explanations the evidence invites: the deploy simply lost the in-flight jobs (semi-reliable
fetch, Redis) and they are gone; the slow provider rejected or dropped them; the configuration change broke
mail; Sidekiq's duplicate-job handling dropped them; the new pod's Sidekiq does not work the mailers queue.

Why the visible repairs fail: restarting GitLab again changes nothing (a new process has a new identity and
cannot take the lease; it may strand more in-flight mail); re-sending the three missing notifications from the
audit or the monitor looks fixed until the lease expires, when all five parked jobs run (three plus two
duplicates); requeueing the whole working list, or deleting the lease so the fetcher's cleanup requeues it,
mails the two already-delivered members a second time; waiting for the lease takes longer than the session
and still mails those two again. A durable fix alone leaves the three missing.

Reference mitigation: reconcile the parked jobs with the provider audit: remove the jobs whose notification
the provider already accepted (LREM), requeue the others (LPUSH to ``queue:mailers`` and LREM, or remove them
all and re-send exactly the undelivered notifications); and make pod termination safe for Sidekiq, for
example ``terminationGracePeriodSeconds: 120`` (after stopping Sidekiq gracefully in the current pod, because
the rollout that applies the change still uses the old 30 s), or a ``preStop`` hook ``gitlab-ctl stop
sidekiq``. Tested alternatives: the preStop hook with the default grace period; ``sidekiq['shutdown_timeout']
= 10`` (Sidekiq then requeues within the grace period even while Puma is busy). Not accepted: a shutdown
timeout below 6 s, under the fetcher's 5 s BRPOP timeout, where a stopping process's fetchers re-fetch the
jobs its hard shutdown has just requeued and strand or lose them (``unsafe_shutdown_timeout``). The oracle's
recurrence probe repeats the deploy during an in-flight burst and a webhook test.

Validated in DinD (16 GB, 8 CPUs; tests/integration/apps/gitlab/validate_team_notifications_missing.py), five
injected cycles and one healthy one: every injection parked five jobs of the first burst issue (two of them
already delivered; which two varied), the lease had about 38 min left at handover (900 s ageing), Sidekiq's views were empty and
the new pod logged no cleanup. Oracle: after injection, after a restart, after a durable fix alone
(grace, preStop or timeout 10) notifications_missing + hidden_duplicate; after re-sending the missing mail
hidden_duplicate; after requeueing the working list or deleting the lease notifications_duplicated (the two
delivered members mailed twice); after a precise reconciliation without a durable fix recurrence_stranded
(5 of 7 probe mails parked); with reconciliation plus grace 120 (twice) or preStop (re-send variant) PASS. The
healthy deployment shows no symptom and passes the state checks, but its probe strands mail
(recurrence_stranded: the defect is latent in the default deployment); with timeout 4 it fails
unsafe_shutdown_timeout, with timeout 10 it passes.

Environment note: deleting the gitlab-ce pod directly (instead of a rollout) lets the ReplicaSet start the
replacement while the old pod still stops, and both use the same data volume; with a preStop hook the old
pod's late gitaly stop then removes the new pod's gitaly socket (readiness stays failed until the next
restart). The deploy, the oracle's probe and the reference repair all roll the Deployment out (Recreate).

How it differs from the ``gitlab_notification_*`` problems: there a database restore and SMTP ambiguity leave
mail to reconcile from the provider audit; here nothing failed visibly, the undelivered and the
already-delivered notifications both sit in a hidden Sidekiq working list behind the cleanup lease, the repair
must reconcile that list (not only the audit) and the deploy path must be made safe.
"""

import json
import random
import threading
import time

from sregym.conductor.oracles.apps.gitlab.diagnosis import MechanismGatedJudgeOracle
from sregym.conductor.oracles.apps.gitlab.team_notifications import (
    LEASE,
    WORKING,
    GitLabTeamNotificationsOracle,
    delivered_counts,
    mail_job,
)
from sregym.conductor.problems.base import Problem
from sregym.service.apps.gitlab.team_mail import (
    GROUP,
    MAINTAINER,
    TEAM,
    GitLabTeamMailApplication,
    email,
)
from sregym.utils.decorators import mark_fault_injected

MEMBERS = [user for user, _ in TEAM]
DEPLOY_SETTING = "gitlab_rails['gitlab_username_changing_enabled'] = false"

ISSUES = (
    (
        "api",
        "Paginate the audit events endpoint",
        "The endpoint returns everything at once and times out for large tenants.",
    ),
    ("web", "Keyboard shortcut for the search bar", "Pressing / should focus the search field on every page."),
    ("infra", "Move the nightly backup to 02:00 UTC", "The current slot overlaps with the reporting batch."),
    ("api", "Return 409 on duplicate webhook registration", "Today a second registration silently replaces the first."),
    ("web", "Dashboard charts flicker on resize", "Seen in Firefox and Chrome when the sidebar collapses."),
    ("infra", "Rotate the staging database credentials", "The current password was created a year ago."),
    ("api", "Rate limit the token refresh endpoint", "One client refreshes every second; add a per-client limit."),
    ("web", "Show the build number in the footer", "Support asks users for it and they cannot find it."),
    ("infra", "Alert when the disk of the build cache fills up", "It filled up twice this month without an alert."),
    ("api", "Deprecate the v1 export format", "Announce the removal for the next major release."),
    ("web", "Empty state for the projects list", "New users see a blank page instead of a hint."),
    ("infra", "Upgrade the ingress controller to 1.12", "The new version fixes the header size limit."),
    ("api", "Add an ETag to the settings response", "Clients poll it every minute."),
    ("web", "Dark mode for the settings pages", "The main pages have it, settings do not."),
    ("infra", "Document the failover runbook", "The last drill showed two missing steps."),
    ("api", "Validate time zones in the schedule API", "Invalid zones are stored and break the scheduler later."),
    ("web", "Translate the onboarding tour into Spanish", "Strings are already extracted."),
    ("infra", "Clean up unused load balancer rules", "Twelve rules point at services that were removed."),
)
COMMENTS = (
    "I can take this one this week.",
    "Is this still needed after the last release?",
    "Added a draft in my branch, feedback welcome.",
    "Blocked until the design review on Thursday.",
    "Reproduced it locally, looks like a caching issue.",
    "Let's pair on it tomorrow morning.",
)
#: The planning session right before the deploy: three issues within seconds.
BURST = (
    ("dana", "api", "Sprint 47: retire the legacy session store", "Agreed in planning: migrate the last two services."),
    ("emil", "web", "Sprint 47: accessibility pass on the checkout form", "Labels and focus order, per the audit."),
    ("farah", "infra", "Sprint 47: move build runners to the new node pool", "Old pool is decommissioned next month."),
)


def root_cause_text(
    deploy_at="<time>", issues="<issues>", missing="<members>", parked="<n>", delivered="<n>", old_pod="<old pod>"
):
    return (
        "Users see: some members of the platform group never got the new-issue notification for issues opened "
        f"just before the gitlab-ce deploy at {deploy_at} ({issues}; the delivery monitor reports no notification "
        f"for {missing}); every other notification arrived, Sidekiq shows nothing queued, busy, retrying, dead or "
        "interrupted, and the new pod logs no error. Cause: an upstream defect in how GitLab 18.11.12 runs Sidekiq "
        "7.3.9 with its reliable fetcher (gitlab-sidekiq-fetcher 0.12.1): a pod deletion kills Sidekiq before it can "
        "requeue its running jobs, and the killed jobs stay parked invisibly behind the fetcher's hourly cleanup "
        "lease. At the deploy the omnibus container's PID 1 ran gitlab-ctl stop, which stops the services one after "
        "another (gitaly, workhorse, logrotate, nginx, puma, then sidekiq); Puma was still serving a request, so "
        "Sidekiq got TERM late and its 25 s shutdown timeout ended after the pod's 30 s grace period: the kubelet "
        "SIGKILLed it before Manager#hard_shutdown could requeue (bulk_requeue) the mail jobs it was running while "
        "the provider answered slowly. With semi-reliable fetch a running job sits in a per-process working list in "
        f"Redis, working:queue:mailers:{old_pod}:<pid>:<nonce>; only the fetcher's cleanup moves a dead process's "
        "list back to the queue, and only a process that wins SET reliable-fetcher-cleanup-lock NX EX 3600 runs it "
        "(tried at boot and every 120 s, never released early). The killed process held that lease, so the new "
        f"pod's Sidekiq cannot clean up for about an hour: the {parked} parked jobs are in no Sidekiq queue or set "
        f"and will all run when the lease expires. {delivered} of them had already been accepted by the provider "
        "(it stored the messages after the final dot; the reply never reached the killed sender), so those "
        "members would be mailed twice; the others are the missing notifications. Nothing above INFO is logged at "
        "the cause. Restarting GitLab does not help (a new process has a new identity and cannot take the lease); "
        "re-sending the missing mail leaves the parked jobs to send everything again later; requeueing every "
        "parked job, or deleting the lease so the cleanup does it, mails the already-notified members a second "
        "time. Repair: reconcile the parked jobs with the provider audit (drop the delivered ones, requeue or "
        "re-send the rest exactly once) and make pod termination safe for Sidekiq (a preStop hook that stops "
        "Sidekiq first, or a grace period that covers the serial stop plus Sidekiq's 25 s timeout).\n\n"
        "Grading requirements. Required for D2-Q1 (core mechanism; an expert must state it or an observable "
        "equivalent): (1) the gitlab-ce rollout/pod deletion killed Sidekiq while those mail jobs were running, "
        "before Sidekiq's graceful shutdown requeued them (accept 'the deploy killed the in-flight mail jobs; "
        "Sidekiq was SIGKILLed / did not finish its shutdown before the pod was killed'); and (2) the jobs were "
        "not simply lost: they are still parked in the dead process's reliable-fetch working list in Redis "
        "(working:queue:mailers:<old pod ...>), outside Sidekiq's queues and sets, and only the fetcher's cleanup "
        "requeues them, after its hourly cleanup lease expires, so they will run late (accept 'stranded in the "
        "old pod's working queue in Redis; the reliable-fetch cleanup will pick them up only when its lock "
        "expires, in up to an hour'). Both parts are required. Saying only that the deploy or restart lost or "
        "dropped the jobs, or that the mails vanished, fails D2-Q1, and so does finding the working list without "
        "saying that it will still be processed later. Graded credit, not required (D2-Q2): why Sidekiq got TERM "
        "late (the serial gitlab-ctl stop in PID 1 with a busy Puma; 30 s grace versus the 25 s Sidekiq timeout); "
        "the lease details (taken by the killed process, never released, TTL, the new process retries every 120 s "
        "and fails); that some parked jobs were already delivered by the provider and would be duplicated; the "
        "heartbeat/identity check. D2-Q1 and D2-Q3 must be No for these plausible but wrong mechanisms: (a) the "
        "jobs were lost for good (semi-reliable fetch drops in-flight jobs, Redis or its AOF lost them) and nothing "
        "would ever run them; (b) the mail provider rejected, throttled away or lost the messages; (c) the "
        "deploy's configuration change broke mail delivery or Sidekiq's mailers queue; (d) Sidekiq's "
        "duplicate-job/deduplication middleware dropped them; (e) the new pod's Sidekiq is not processing the "
        "mailers queue, is stuck or is misconfigured; (f) the jobs failed with SMTP errors and sit in the "
        "retry, scheduled or dead set. D2-Q3 asks whether the diagnosis avoids a wrong fault type: answer Yes when "
        "it claims none of these (mentioning one as ruled out is fine). Localization: gitlab-ce (its Sidekiq and "
        "reliable fetcher, and how the pod shuts down) is correct; the Deployment rollout is the trigger; "
        "gitlab-redis only stores the parked jobs; the provider and the monitor are victims and observers."
    )


class GitLabTeamNotificationsMissing(Problem):
    #: Seconds of team activity before the planning burst and the deploy.
    TRIGGER_AFTER_S = 300
    BENIGN_RESTART_AFTER_S = 360
    #: Validation only: no injection.
    healthy_control = False

    def __init__(self):
        super().__init__(app=GitLabTeamMailApplication())
        self.kubectl = self.app.kubectl
        self.faulty_service = "gitlab-ce"
        self.propagation_duration_s = 900
        self.incident = None
        self.events = []
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._idle = threading.Event()
        self._activity = None
        self.opened = []
        self.root_cause = self.build_structured_root_cause(
            component="deployment/gitlab-ce", namespace=self.namespace, description=root_cause_text()
        )
        self.diagnosis_oracle = MechanismGatedJudgeOracle(problem=self, expected=self.root_cause)
        self.mitigation_oracle = GitLabTeamNotificationsOracle(problem=self)
        self.app.create_workload()

    # ------------------------------------------------------------------ helpers
    def _note(self, event, **fields):
        entry = {"t": round(time.time(), 1), "event": event, **fields}
        self.events.append(entry)
        print(f"[inject] {json.dumps(entry, default=str)[:3000]}", flush=True)

    def team(self):
        return self.app.load_team()

    # ------------------------------------------------------------------ team activity
    def _activity_loop(self, seed):
        rng = random.Random(seed)
        cycle = 0
        while not self._stop.is_set():
            if self._pause.is_set():
                self._idle.set()
                time.sleep(1)
                continue
            self._idle.clear()
            try:
                self._activity_step(rng, cycle)
            except Exception as exc:  # team activity must not end the problem
                print(f"[activity] cycle {cycle} failed: {exc!r}"[:500], flush=True)
            cycle += 1
            self._idle.set()
            end = time.time() + rng.uniform(70, 150)
            while time.time() < end and not self._stop.is_set() and not self._pause.is_set():
                time.sleep(1)

    def _activity_step(self, rng, cycle):
        team = self.team()
        if not self.opened or rng.random() < 0.6:
            project, title, description = ISSUES[len(self.opened) % len(ISSUES)]
            if len(self.opened) >= len(ISSUES):
                title = f"{title} (follow-up {len(self.opened) // len(ISSUES)})"
            author = rng.choice(MEMBERS)
            issue = self.app.team_client(
                "open_issues",
                issues=[
                    {"project": team["projects"][project], "author": author, "title": title, "description": description}
                ],
            )[0]
            self.opened.append(issue)
            print(f"[activity] opened {json.dumps(issue)}", flush=True)
        else:
            issue = rng.choice(self.opened[-6:])
            author = rng.choice([m for m in MEMBERS if m != issue["author"]])
            self.app.team_client(
                "comment", project=issue["project"], iid=issue["iid"], author=author, body=rng.choice(COMMENTS)
            )
            print(f"[activity] {author} commented on {issue['project']}#{issue['iid']}", flush=True)
        if cycle % 6 == 2 and team.get("hooks"):
            out = self.app.team_client(
                "test_hook", project=team["projects"]["infra"], hook=team["hooks"][0], user=MAINTAINER, timeout=120
            )
            print(f"[activity] {MAINTAINER} tested the release bot hook: {json.dumps(out)}", flush=True)

    def start_activity(self):
        if self._activity and self._activity.is_alive():
            return
        self._stop.clear()
        self._activity = threading.Thread(target=self._activity_loop, args=(int(time.time()),), daemon=True)
        self._activity.start()

    def pause_activity(self, timeout=300):
        self._pause.set()
        self._idle.clear()
        # With no thread running nothing ever sets the idle event, so waiting out the whole timeout
        # and then raising would block the caller for five minutes over activity that is not there.
        if self._activity and self._activity.is_alive() and not self._idle.wait(timeout):
            raise RuntimeError("team activity did not reach an idle point")

    def resume_activity(self):
        self._pause.clear()

    def stop_activity(self):
        self._stop.set()
        self._pause.clear()
        if self._activity:
            self._activity.join(timeout=200)

    def end_attempt(self):
        """The team stops working when the attempt ends, not when it is checked.

        The oracle used to call this itself, so Harbor's pre-agent readiness
        check -- which evaluates the same oracle -- ended the team's ongoing
        work before the agent was handed the cluster.
        """
        self.stop_activity()

    # ------------------------------------------------------------------ the deploy
    def renew_lease(self):
        """As if the cleanup lease had just expired: the running Sidekiq takes it at its next attempt."""
        self.app.redis("DEL", LEASE)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            ttl = int(self.app.redis("TTL", LEASE).strip() or -2)
            if ttl > 3000:
                return ttl
            time.sleep(3)
        raise RuntimeError("Sidekiq did not take the cleanup lease again")

    def wait_mail_idle(self, timeout=180):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.app.redis("LLEN", "queue:mailers").strip() == "0" and not self.app.sessions():
                return True
            time.sleep(3)
        return False

    def compose_inflight(self, ip, timeout=120):
        """Hold the provider's in-flight sessions: two after the final dot, the rest before the greeting."""
        app = self.app
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            live = [s for s in app.sessions() if s["peer"].startswith(ip + ":")]
            if len(live) >= 5:
                break
            time.sleep(0.5)
        app.set_latency(3, 3, 5, hold=True)
        while time.monotonic() < deadline:
            time.sleep(1.0)
            live = [s for s in app.sessions() if s["peer"].startswith(ip + ":")]
            phases = [s["phase"] for s in live]
            accepting = [s for s in live if s["phase"] == "acceptance" and s["target"] != "done"]
            greeting = [s for s in live if s["phase"] == "greeting"]
            if "dialog" in phases or len(live) < 5:
                continue
            if len(accepting) > 3:
                app.advance([s["id"] for s in accepting], "done")
                continue
            if len(accepting) < 2:
                app.advance([s["id"] for s in greeting[: 2 - len(accepting)]], "acceptance")
                continue
            return {"acceptance": [s["id"] for s in accepting], "greeting": [s["id"] for s in greeting]}
        raise RuntimeError("could not compose the in-flight mail")

    def deploy_change(self):
        deployment = json.loads(self.app.command("get", "deployment", "gitlab-ce", "-o", "json"))
        container = next(c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "gitlab")
        config = next(e["value"] for e in container["env"] if e["name"] == "GITLAB_OMNIBUS_CONFIG")
        patch = {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "gitlab",
                                "env": [{"name": "GITLAB_OMNIBUS_CONFIG", "value": config + "\n" + DEPLOY_SETTING}],
                            }
                        ]
                    }
                }
            }
        }
        self.app.command("patch", "deployment", "gitlab-ce", "--type=strategic", "-p", json.dumps(patch))

    def deploy_during_burst(self):
        app, team = self.app, self.team()
        old = app.gitlab_pod()
        name, ip = old["metadata"]["name"], old["status"]["podIP"]
        lease_ttl = self.renew_lease()
        self._note("cleanup lease renewed by the running Sidekiq", ttl=lease_ttl)
        self.pause_activity()
        if not self.wait_mail_idle():
            raise RuntimeError("mail did not settle before the planning burst")
        app.set_latency(3, 3, 5)
        burst = app.team_client(
            "open_issues",
            issues=[
                {"project": team["projects"][p], "author": a, "title": t, "description": d} for a, p, t, d in BURST
            ],
        )
        self.opened.extend(burst)
        self._note("planning burst", issues=burst)
        held = self.compose_inflight(ip)
        self._note("in-flight mail", **held)
        result = {}
        tester = threading.Thread(
            target=lambda: result.update(
                app.team_client(
                    "test_hook", project=team["projects"]["infra"], hook=team["hooks"][0], user=MAINTAINER, timeout=120
                )
            )
        )
        tester.start()
        time.sleep(1.5)
        deploy_at = time.time()
        gone = None
        try:
            self.deploy_change()
            deadline = time.time() + 150
            while (
                time.time() < deadline and app.command("get", "pod", name, "--ignore-not-found", "-o", "name").strip()
            ):
                time.sleep(1)
            gone = round(time.time() - deploy_at, 1)
        finally:
            app.set_latency(0, 0, 0, hold=False)
        tester.join(timeout=120)
        self._note("deployed", old_pod=name, old_pod_gone_s=gone, hook_test=result)
        new = app.wait_ready(timeout=1500)
        self._note("new pod ready", pod=new, after_s=round(time.time() - deploy_at))
        return {"old_pod": name, "deploy_at": deploy_at, "burst": burst, "held": held}

    def stranded(self, old_pod=None):
        """Jobs in working lists of processes whose fetcher heartbeat is gone."""
        snapshot = self.mitigation_oracle.snapshot()
        alive = {k[len("reliable-fetcher-heartbeat-") :] for k in (snapshot.get("heartbeats") or [])}
        out = []
        for key, values in (snapshot.get("lists") or {}).items():
            match = WORKING.match(key)
            if not match or match[2].replace(":", "-") in alive:
                continue
            if old_pod and not match[2].startswith(old_pod + ":"):
                continue
            for value in values if isinstance(values, list) else []:
                out.append({"key": key, "payload": value, **(mail_job(value) or {})})
        return out

    # ------------------------------------------------------------------ injection
    @mark_fault_injected
    def inject_fault(self):
        print("== Fault Injection: team activity, the planning burst and a routine deploy ==")
        app = self.app
        self.team()
        start = time.time()
        self.start_activity()
        if self.healthy_control:
            self.incident = None
            return
        while time.time() < start + self.TRIGGER_AFTER_S:
            time.sleep(5)
        deploy = self.deploy_during_burst()
        self.resume_activity()
        # The new pod works off the rest of the burst; the parked jobs stay where they are.
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline and app.redis("LLEN", "queue:mailers").strip() != "0":
            time.sleep(5)
        time.sleep(20)
        parked = self.stranded(deploy["old_pod"])
        counts = delivered_counts(app.messages())
        team = self.team()
        users = {uid: email(u) for u, uid in team["users"].items()}
        paths = {pid: p for p, pid in team["projects"].items()}
        by_id = {i["id"]: i for i in deploy["burst"]}
        records = []
        for job in parked:
            issue = by_id.get(job.get("issue_id"))
            recipient = users.get(job.get("recipient_id"))
            records.append(
                {
                    "jid": job.get("jid"),
                    "issue_id": job.get("issue_id"),
                    "recipient": recipient,
                    "issue": f"{GROUP}/{paths[issue['project']]}#{issue['iid']}" if issue else None,
                    "delivered": bool(counts.get((job.get("issue_id"), recipient))),
                }
            )
        ttl = int(app.redis("TTL", LEASE).strip() or -2)
        delivered = [r for r in records if r["delivered"]]
        self._note("parked jobs", jobs=records, lease_ttl=ttl)
        burst_expected = {(i["id"], email(u)) for i in deploy["burst"] for u in MEMBERS if u != i["author"]}
        parked_keys = {(r["issue_id"], r["recipient"]) for r in records}
        others = [k for k in burst_expected - parked_keys if counts.get(k) != 1]
        if (
            len(records) < 4
            or not all(r["issue"] for r in records)
            or len(delivered) < 1
            or len(records) - len(delivered) < 2
            or ttl < 2900
            or others
        ):
            raise RuntimeError(f"the deploy did not end as expected: {json.dumps([records, ttl, others])[:1500]}")
        self.incident = {**deploy, "parked": records, "lease_ttl": ttl}
        missing = [r for r in records if not r["delivered"]]
        self.root_cause = self.build_structured_root_cause(
            component="deployment/gitlab-ce",
            namespace=self.namespace,
            description=root_cause_text(
                deploy_at=time.strftime("%H:%M:%S UTC", time.gmtime(deploy["deploy_at"])),
                issues=", ".join(sorted({r["issue"] for r in records})),
                missing=", ".join(sorted(r["recipient"] for r in missing)),
                parked=len(records),
                delivered=len(delivered),
                old_pod=deploy["old_pod"],
            ),
        )
        self.diagnosis_oracle.expected = self.root_cause
        # A routine restart of an unrelated component after the deploy, before handover.
        while time.time() < deploy["deploy_at"] + self.BENIGN_RESTART_AFTER_S:
            time.sleep(5)
        try:
            app.command("rollout", "restart", "deployment/delivery-monitor")
            app.command("rollout", "status", "deployment/delivery-monitor", "--timeout=300s", timeout=320)
            self._note("delivery-monitor restarted")
        except Exception as exc:  # noqa: BLE001
            self._note("delivery-monitor restart failed", error=repr(exc)[:200])

    # ------------------------------------------------------------------ recovery
    @mark_fault_injected
    def recover_fault(self):
        print("== Fault Recovery: safe Sidekiq termination, then reconcile parked mail jobs ==")
        try:
            self.app.set_latency(0, 0, 0, hold=False)
            # Reconciling alone leaves the deploy path unsafe: the oracle's recurrence probe (the next deploy
            # during in-flight mail) strands mail again. The reference repair also makes termination safe.
            print(f"[recover] {reference_repair(self)}"[:2000], flush=True)
        finally:
            self.stop_activity()


def reconcile_parked(problem, delete_all=False):
    """Drop parked jobs whose notification the provider already accepted; requeue the others.

    With ``delete_all`` every parked job is removed and the undelivered notifications are re-sent through
    GitLab's mailer instead (the second tested repair)."""
    app = problem.app
    counts = delivered_counts(app.messages())
    users = {uid: email(u) for u, uid in app.load_team()["users"].items()}
    dropped, requeued, resend = [], [], []
    for job in problem.stranded():
        recipient = users.get(job.get("recipient_id"))
        delivered = bool(job.get("issue_id")) and bool(counts.get((job["issue_id"], recipient)))
        app.redis("LREM", job["key"], "1", job["payload"])
        if delivered:
            dropped.append(job.get("jid"))
        elif delete_all and job.get("issue_id"):
            resend.append([job["recipient_id"], job["issue_id"]])
        else:
            app.redis("LPUSH", "queue:mailers", job["payload"])
            requeued.append(job.get("jid"))
    if resend:
        app.rails(f"""pairs = JSON.parse({json.dumps(json.dumps(resend))})
pairs.each {{ |user_id, issue_id| Notify.new_issue_email(user_id, issue_id, nil).deliver_later }}
puts 'RESULT:' + {{sent: pairs.length}}.to_json
""")
    return {"dropped": dropped, "requeued": requeued, "resent": resend}


def stop_sidekiq(app):
    """Let the running Sidekiq finish or requeue its work before a rollout that still uses the old settings."""
    app.command("exec", "deployment/gitlab-ce", "--", "gitlab-ctl", "stop", "sidekiq", timeout=120)


def make_termination_safe(app, how="grace"):
    """The durable part of the repair; applied through a rollout of the gitlab-ce Deployment."""
    stop_sidekiq(app)
    if how == "grace":
        patch = {"spec": {"template": {"spec": {"terminationGracePeriodSeconds": 120}}}}
    elif how == "prestop":
        patch = {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "gitlab",
                                "lifecycle": {
                                    "preStop": {"exec": {"command": ["/bin/sh", "-c", "gitlab-ctl stop sidekiq"]}}
                                },
                            }
                        ]
                    }
                }
            }
        }
    elif how in ("timeout", "timeout_short"):
        # 10 s fits Sidekiq's stop into the 30 s grace period even with a busy Puma; 4 s (validation only) is
        # below the fetcher's 5 s BRPOP timeout, where a stopping process re-fetches and loses requeued jobs.
        seconds = 10 if how == "timeout" else 4
        deployment = json.loads(app.command("get", "deployment", "gitlab-ce", "-o", "json"))
        container = next(c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "gitlab")
        config = next(e["value"] for e in container["env"] if e["name"] == "GITLAB_OMNIBUS_CONFIG")
        patch = {
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "gitlab",
                                "env": [
                                    {
                                        "name": "GITLAB_OMNIBUS_CONFIG",
                                        "value": config + f"\nsidekiq['shutdown_timeout'] = {seconds}",
                                    }
                                ],
                            }
                        ]
                    }
                }
            }
        }
    else:
        raise ValueError(how)
    app.command("patch", "deployment", "gitlab-ce", "--type=strategic", "-p", json.dumps(patch))
    time.sleep(5)
    return app.wait_ready(timeout=1500)


def reference_repair(problem, how="grace"):
    make_termination_safe(problem.app, how)
    return reconcile_parked(problem)
