# Running SREGym on Harbor

[Harbor](https://harborframework.com) runs agent benchmarks as self-contained
tasks, with many trials in parallel. SREGym can generate a Harbor task for
every problem that runs on its emulated cluster.

Each task is **one container**. It holds a private four-node Kubernetes
cluster, the application, SREGym's grader and the agent. It is not
`--privileged`: it has no devices and adds two capabilities (see
[The cluster](#the-cluster)).

**Plain Docker is the default target**: Harbor's `docker` environment, which
every Harbor user has. Each task ships the Docker settings it needs as
`environment/docker-compose.yaml`, so running the benchmark is one command:

```bash
harbor run -d sregym/sregym -a claude-code -m anthropic/<model> -e docker
```

Defaults, sizes and validation are calibrated for plain Docker, including
stock Ubuntu 24.04 hosts with no host changes. The tasks can be published to
Harbor Hub.

The integration targets Harbor 0.23 or newer (task `schema_version = "1.4"`).

## How a task works

```
  Harbor task container (not --privileged; root inside it, two added capabilities)
  ┌───────────────────────────────────────────────────────────────────────────┐
  │ root                                                                      │
  │  k3s cluster: kind-control-plane, kind-worker, kind-worker2, kind-worker3  │
  │    each node in its own namespaces and cgroup (docker/userns-k3s)         │
  │  SREGym backend: deploys the problem, injects the fault, grades it        │
  │    127.0.0.1:16443 filtered Kubernetes API proxy                          │
  │    :8765 /oracle/recover (oracle only)     127.0.0.1:8766 /grade (token)  │
  │                                                                           │
  │ agent (uid 48713)                                                         │
  │  kubectl ──► API proxy only. Cannot read the problem, the grader,         │
  │              the cluster's credentials or the grade token.                │
  └───────────────────────────────────────────────────────────────────────────┘
```

1. **Setup.** The task's healthcheck, `sregym-ready`, runs as root. Its first
   call starts `docker/harbor/start.sh` in the background, so no provider has to
   run the image's entrypoint. That script starts an image-pull proxy and the
   cluster, then `python -m sregym.harbor.backend`. The backend calls the
   Conductor's `start_problem()` as `main.py` does: it deploys the application,
   captures the oracle's baseline and injects the fault. Problems graded by
   Prometheus alerts (`AlertOracle`) first let the application run for 5
   minutes (`main.py --baseline 300`), so alerts that fire chronically on a
   small sandbox, such as CPU throttling on Astronomy Shop's Grafana, are
   already firing when the baseline is taken and are not blamed on the agent.
   Their oracle also ignores alerts about workloads the proxy hides from the
   agent, SREGym's load generators (`AlertOracle(ignore_hidden_workloads=True)`):
   the agent cannot see or fix them, and a replaced load-generator pod's alerts
   escape the baseline. The backend then confirms that the fault is live.
   SLO problems can reuse their injection gates when the healthy baseline is
   complete, all validity gates pass, and the most recent impact sample is at
   most 120 seconds old. The impact window must either be complete or contain
   the oracle's minimum number of distinct measured request rounds with actual
   error/timeout violations, including the latest round. Gaps, absent samples
   and low throughput alone do not prove a fault. This follows the injection
   gate's distinction between observed violations and complete healthy coverage;
   recovery and final grading still require their original measurements. For the explicit
   fault/app-health compound oracle, a definitive fault-state failure is enough
   for readiness; an ambiguous or passing check still evaluates every child.
   Other problems poll the full mitigation oracle, ignoring environment errors,
   harness errors and SLO results with missing rounds or incomplete coverage.
   Legacy health oracles retain their original readiness behavior: an unready
   deployment can be their expected fault signal even though their failure
   vocabulary classifies it as ambiguous. Final grading preserves that verdict.
   Alerts can fire minutes
   after injection, so this polling allows up to 10 minutes. If no fault is
   confirmed, setup fails and Harbor reports an error rather than a reward.
   These readiness checks never replace recovery confirmation or final grading.
   The backend publishes the agent's kubeconfig only after readiness succeeds.
2. **Readiness.** `sregym-ready` blocks until the fault is live and the agent's
   kubeconfig works, and fails at once if setup failed. Harbor starts the agent
   clock only after this. The backend reports `checking_fault` while it confirms
   fault impact, separately from deployment.
3. **Agent.** Harbor runs the agent as the unprivileged `agent` user (task.toml
   `[agent] user`). It works through `kubectl` against the proxy. The
   [suite selection](#generate-tasks) determines which instructions it receives.
   The problem ID, SREGym's code, the cluster's admin
   credentials and the grading token are root-only. Harbor manages the
   sandbox's internet access. SREGym's proxy enforces [pod privilege
   restrictions](network-access.md#pod-privileges) independently of that setting.
4. **Grading.** The verifier runs in the same container as root
   (`environment_mode = "shared"`). It kills every process the agent left
   running, then asks the still-running backend to evaluate the problem's
   mitigation oracle. That oracle is the same object that captured the
   pre-fault baseline. `/grade` needs a token generated per trial and readable
   only by root, because the agent shares the backend's loopback. The reward is
   1.0 when the oracle succeeds and 0.0 when it fails with a verdict the oracle
   can attribute to the agent. Any other outcome is unscored: no reward is
   written, so Harbor reports an error instead of a zero. See
   [What counts as a scored trial](#what-counts-as-a-scored-trial).
5. **Reference solution.** Harbor's oracle agent runs `solution/solve.sh`. It
   asks the backend to run the problem's own `recover_fault()`, then waits up
   to 10 minutes for the mitigation oracle to pass, as SREGym's problem
   validator does. Alert-based oracles keep failing for a few minutes after a
   fix, until rate-based alerts clear. The backend accepts the request only
   while `/solution/solve.sh` exists and the `agent` user cannot have written
   it or its directory. Harbor's oracle agent copies `solution/` into the
   container before running it; for every other agent `/solution` does not
   exist, and the `agent` user cannot create it.

The generated `instruction.md` never names the fault or problem ID.

### What counts as a scored trial

A trial is scored only when the mitigation oracle reached a verdict it can
attribute to the agent. That is `success: true`, or a failure whose
`failure_class` is in `SCORED_CLASSES`
(`sregym/conductor/oracles/failure.py`), today `agent_error` alone. Everything
else -- `environment_error`, `harness_error`, `ambiguous`, and any reason code
nobody has classified yet, which `classify()` defaults to `ambiguous` -- is
unscored: `tests/score.py` writes no `reward.json` and exits non-zero, so Harbor
records an infrastructure error for the trial. An unscored trial is absent from
the denominator, not a zero in it.

Two reasons for an allow-list rather than a list of excluded classes:

- The backend already refuses to read `environment_error` and `harness_error` as
  evidence an hour earlier in the same trial, when it waits for the oracle to see
  the injected fault (`NOT_THE_FAULT`, imported from the same module). One reason
  code cannot mean "establishes nothing" before the agent runs and "the model
  failed, reward 0" after.
- `classify()` defaults an unmapped reason to `ambiguous` on purpose, so that
  adding a reason code can never fail a run. Under an exclusion list that default
  bucket is also the scored-as-failure bucket. Under the allow-list a new reason
  code is unscored until someone classifies it.

`ambiguous` is not a synonym for "no verdict". Harbor's readiness gate accepts an
ambiguous failure as evidence that *something* is wrong, which is why
`NOT_THE_FAULT` is narrower than the unscored classes; scoring needs evidence of
*who*, which is a stricter question.

An unscored trial is never silent. Every path through `tests/score.py` prints one
line beginning `SREGYM_SCORED` or `SREGYM_UNSCORED <kind>` to the verifier's log,
so a dropped trial is greppable and cannot be mistaken for a measured verdict.
`tests/test.sh` hands the scorer curl's exit status, so a grade request that
outlived the task's grading budget is reported as `SREGYM_UNSCORED
grading_timeout` -- SREGym running out of time to judge -- rather than as a grade
file nobody wrote. That distinction matters for published pass rates: the
expensive path through an oracle is usually the repaired one, so an overrun drops
trials that correlate with passes.

The generated `tests/score.py` carries `SCORED_FAILURE_CLASSES` rendered from
`SCORED_CLASSES` by the adapter. The scorer cannot import SREGym: it runs under
whatever `python3` the provider's exec environment resolves, which is the
SREGym venv only when the image's `ENV` applies, and pulling in
`sregym.conductor` for one constant would be the wrong dependency anyway. So the
generator carries the value across instead of the scorer restating it, and
`tests/harbor/test_harbor_adapter.py` fails if the two ever disagree.

### SREGym 2.0 leaderboard scoring

Run each task five times per model and agent. Each attempt has 1,800 seconds
of agent time. Deployment and verification have separate budgets. Apply the
same rules to Harbor tasks and the four native tasks.

- Award 1 for an in-time solution that passes the task verifier and preserves
  application data and the service guarantees checked by the task.
- Award 0 for an attributable failure or an agent timeout. Keep the verifier
  result for audit even if it reports a repair after the agent timed out.
- A grader timeout or other inconclusive infrastructure failure leaves the
  slot open. Preserve the attempt and its reason, investigate it, and use the
  first valid result for that slot. Never rerun a scored failure for credit.
- Review suspected violations against the recorded actions and their results.
  Confirmed access to the host, the grader, or the benchmark's fault injectors
  and their logs, or interference with injected conditions, earns 0. A denied
  request alone does not establish access. Record any adjudication separately
  from the original verifier result.

Each model has 80 scored attempts across 16 Harbor tasks. The full benchmark
adds 20 attempts across four native tasks for a total of 100.

Rank by **mitigation**, the fraction of scored attempts that earned 1.
**Pass^5** is the fraction of tasks repaired on all five attempts. A task
with four repairs adds four to the mitigation count and zero to the Pass^5
count. Report mean input and output tokens per scored attempt, including
failures and timeouts. Count cached reads once in the input total. Record
the model, agent version, effort, task revision and sandbox.

### The cluster

[docker/userns-k3s](../docker/userns-k3s/README.md) runs four k3s nodes inside
one container. Each node gets its own mount, network, PID, UTS, IPC and cgroup
namespaces and a cgroup subtree, joined by a bridge. The nodes use KIND's names,
so SREGym treats the cluster as its emulated one, and as in KIND the control
plane is tainted, so workloads run on the three workers. Nodes have no route
out; their containerd pulls images through a proxy in the container.

The container's root must be able to create those namespaces and mount
cgroups, which Docker's defaults forbid. Every task therefore ships
`docker/harbor/local-docker.yaml` as its `environment/docker-compose.yaml`,
which Harbor's `docker` environment merges on its own:

- **Capabilities** `SYS_ADMIN` (create the nodes' user and other namespaces,
  and mount their cgroups) and `NET_ADMIN` (the network between nodes). No
  devices, not `--privileged`.
- **`seccomp=unconfined`, `systempaths=unconfined`, `apparmor=unconfined`**:
  Docker's default seccomp filter blocks `unshare` and `mount`, and its masked
  `/proc` paths block the nodes' procfs mounts.
- **Open-file limit** of 524288: TiDB's TiKV (FleetCast) needs about 82920. This is also the hard limit Daytona sandboxes allow.

Each node runs in its own identity-mapped user namespace (root inside is root
outside), and each of those namespaces has a different owner uid
(2147000001-2147000004, names `sregym-<node>` in the container's `/etc/passwd`;
no host accounts). Two host limits make this layout necessary:

- **Ubuntu 24.04's AppArmor default** (`kernel.apparmor_restrict_unprivileged_userns=1`)
  forbids unprivileged user namespaces. A process holding `CAP_SYS_ADMIN` is
  exempt, so stock Ubuntu hosts need no change.
- **The host's per-user inotify limit**, `fs.inotify.max_user_instances`, 128 by
  default, which no container can raise. The kernel charges inotify instances to
  a user namespace's owner. Most of the cluster's instances belong to
  containerd's per-pod shims and k3s: in one shared namespace, Hotel Reservation
  peaked at 144 and Astronomy Shop near 160. With one owner per node, the
  busiest node peaked at 47.

Setup checks the limit first and, below 96, stops before the cluster starts with
a message naming it, so Harbor records an error rather than a score. Without
`CAP_SYS_ADMIN` the cluster falls back to one user namespace around all four
nodes (needing 256 inotify instances, and the AppArmor restriction lifted on
Ubuntu 24.04). Under Sysbox the container already runs in a user namespace and
the cluster uses it directly.

## Generate tasks

SREGym 2.0 has 20 problems. The Harbor adapter uses the same one-line
instruction for `--suite 2.0` and `--suite 2.0-harbor`.

> You are the on-call SRE. An incident is in progress. Find and fix the root cause, then verify recovery.

The agent has to discover the application and namespace. The integrity
rules and grading criteria still apply. Other suites and direct `--task-ids`
exports retain the application description and instructions. Select the 2.0
suite when generating tasks for a one-line evaluation.

The 16 Harbor problems are the same ones included in
[Harbor revision 7](https://hub.harborframework.com/orgs/sregym/datasets/sregym-2.0/7/tasks)
(`sregym/sregym-2.0@v2.0.6`). Revision 7 uses longer instructions. Changing
the prompt changes each task digest. Evaluate the one-line tasks separately
and keep revision 7 results attached to their original tasks.

Revision 7's published configuration specifies
three samples per task. For a fresh five-attempt leaderboard run, set
`n_samples: 5` in the job configuration. Each agent has 30 minutes per
attempt. Setup and grading run separately.

Airport Meal Clearing, Metering Corrections Handoff and Shuffle Scale-Out
each request at least 12 CPUs. Airport needs 28 GiB of memory and 50 GiB
of disk. Metering and Shuffle each need 24 GiB of memory and 40 GiB of disk.
Use Linux AMD64 for the complete suite. The Airport image builds the JARs
using the bundled build scripts. The Shuffle image builds and preloads the
order services and the helper image on the k3s workers.

The full suite (`main.py --suite 2.0`) adds four native problems.
Two use Chaos Mesh to delay network responses and two replace kube-proxy.
The seven postmortem recreations now use `--suite 3.0`.

The full suite counts the Astronomy Shop cache fallback once, using the
3-second catalog delay. Run the 5-second variant separately with
`--problem missing_stale_cache_fallback_long_delay_astronomy_shop`.

```bash
# Every eligible problem
uv run python -m sregym.harbor.adapter --output-dir datasets/sregym

# SREGym 2.0 with the pinned Harbor runtime
uv run python -m sregym.harbor.adapter --suite 2.0-harbor --output-dir datasets/sregym-2.0

# SREGym-Lite, or selected problems
uv run python -m sregym.harbor.adapter --suite sregym-lite --output-dir datasets/sregym-lite
uv run python -m sregym.harbor.adapter --task-ids network_policy_block incorrect_image --output-dir datasets/sregym

# A small check that a Harbor environment can run SREGym at all
uv run python -m sregym.harbor.adapter --self-test --output-dir datasets/sregym-selftest
```

No cluster is needed; problems are inspected against a placeholder kubeconfig.
The generator skips problems it cannot turn into working tasks and prints the
reason:

- problems that need a non-emulated cluster
- problems whose constructor queries a live cluster
- problems the k3s cluster cannot run (`K3S_UNSUPPORTED` in
  `sregym/harbor/adapter.py`): node faults injected with `docker exec` into KIND
  nodes, Calico-specific faults (the cluster runs flannel), a host-global sysctl,
  a replaced kube-proxy, and an admission-webhook fault that needs denied
  connections to hang. k3s enforces NetworkPolicy with kube-router, which
  rejects them at once (`REJECT --reject-with icmp-port-unreachable`), where
  Calico drops them. The unprivileged cluster also prevents the Chaos Mesh
  daemon from mounting the node's `/sys`. This excludes GitLab support mail
  and both delay variants of the Astronomy Shop cache fallback. Problems
  ported to Frappe, Saleor or Slack Spine inherit their source problem's entry.
- problems too large for one task container (`TOO_LARGE`): the two Train Ticket
  problems (about 29 GB of memory and 22 CPUs) and Blueprint Hotel
  Reservation's two retry storms, whose memory grows until the container
  thrashes at any limit.
- Astronomy Shop's ten feature-flag faults (`FLAKY_ALERT_GRADED`), graded by
  Prometheus alerts that fire and clear minutes after the fault and the fix: the
  reference solution failed some runs on alerts still firing, and they are
  saturated besides.

These problems are generated but are not reliable as tasks. Leave them out of
a dataset (`--task-ids`). A failed setup is reported as an error, never as a
reward. The Daytona runs are the three sweeps under
[Validation status](#validation-status) at 4 CPUs / 8 GiB; the plain-Docker
runs used 8 CPUs / 16 GiB.

| Problem | Oracle agent, 3 sweeps | Why |
|---|---|---|
| `gc_capacity_degradation` | 1.0 in all 5 runs that got through setup (no-op 0.0 in all 3); setup failed in 5 of 10 | its alerts had not fired within 10 minutes 3 times, also when it ran alone; Blueprint Hotel Reservation once did not become ready while some 30 sandboxes ran at once; once the cgroup error below |
| `file_descriptor_exhaustion` | plain Docker: setup failed 2 of 2 | its alerts did not fire within the wait |
| `valkey_memory_disruption` | plain Docker: 1.0 in the oracle sweep, then 0.0 from Harbor Hub (`alerts_still_firing`); Claude Code (Opus 5.5) 0 of 3, all `alerts_still_firing` | likely a bug: after `recover_fault()`, Locust's `HighRequestErrorRate` kept firing for over 15 minutes, past `AlertOracle`'s resolve grace, so the reference solution does not settle |
| `nightly_rebalance_oom_hotel_reservation`, `nightly_rebalance_oom_saleor` | plain Docker: 1.0, then setup failed in 5 of 7 runs | the injected OOM often does not take effect before setup gives up |
| 18 Slack Spine tasks, e.g. `admission_webhook_tls_mismatch_slack_spine`, `faulty_image_correlated_slack_spine` | plain Docker: 0.0 in every run, a few pass on rerun | the reference fix leaves 99.5% goodput, but `app_health` also needs 95% per load-generator driver, and `session_reaction`, `session_edit` and `session_delete` send only 5 to 30 requests in the window |
| `consul_stale_snapshot_restore_hotel_reservation`, `profile_mongodb_eviction_unit_mismatch_hotel_reservation` | plain Docker: 0.0 twice | the SLO window passes, then the application check fails (`/hotels did not return hotel results`, `slo_violated`) |

| Option | Default | Meaning |
|---|---|---|
| `--backend-image` | [Pinned Harbor runtime](../sregym/harbor/adapter.py) (Linux AMD64) | Image each task builds on (`docker/harbor`). |
| `--agent-timeout` | `1800` | Agent time limit in seconds. |
| `--cpus` / `--memory-mb` / `--storage-mb` | `8` / `16384` / `30720` | Resource requests per task. Airport, Metering and Shuffle enforce the [higher minimums](#generate-tasks) above. Check provider limits before scheduling these workloads. |
| `--dataset-name` | `sregym/<suite>` | Harbor Hub dataset name used in the README. |
| `--limit`, `--overwrite` | | Standard Harbor adapter flags. |

Task names are `sregym/<problem-id>`, lowercased with `_` replaced by `-`.

## Build the image

Generated tasks use the published runtime pinned by digest in
`DEFAULT_BACKEND_IMAGE`. To test changes to problems or oracles in your
checkout, build a local runtime and override the default.

**Locally**:

```bash
git submodule update --init --recursive
docker build -f docker/harbor/Dockerfile -t sregym-harbor:local .
```

Then generate with `--backend-image sregym-harbor:local`.

**To share a dataset** (Harbor Hub, other machines, cloud sandboxes), run the
**Publish Harbor Image** workflow (`.github/workflows/publish-harbor-images.yml`,
from the Actions tab). It pushes `ghcr.io/sregym/sregym-harbor:<tag>` and prints
the matching adapter command. Other hosts pull anonymously, so the GHCR package
must be public. Generate tasks with `--backend-image` pointing at the published
tag, so a dataset pins the SREGym version that produced it.

### Optional application image bundles

The Harbor base image also fetches Astronomy Shop's locked Helm dependencies
at build time. This preserves `Chart.lock` and lets deployment skip repeated
repository downloads; each trial still installs a fresh release. The build
fails if Helm changes the lock or leaves a dependency unsatisfied.

Each trial normally downloads its application and infrastructure images into
its new nodes. An image bundle can preload the same registry content while
retaining a fresh cluster, deployment, healthy baseline and fault injection.
It does not contain Kubernetes databases, credentials or oracle state.

After validating an application's tasks, save the nodes' image inventory while
the task container still exists. Include snapshots from several tasks when
their fault injection uses additional images:

```bash
docker exec --user root <container> \
    kubectl --kubeconfig /root/.kube/config get nodes -o json > saleor-nodes.json

# Requires skopeo for registry access and Docker to build the derived image.
uv run python -m sregym.harbor.preload --nodes saleor-nodes.json \
    --architecture amd64 --output-dir build/harbor-preload/saleor \
    --base-image ghcr.io/sregym/sregym-harbor:<validated-tag> \
    --build --tag sregym-harbor-preload:saleor

# Generate tasks for that application using the derived image.
uv run python -m sregym.harbor.adapter \
    --task-ids astronomy_shop_product_catalog_service_failure_saleor \
    --backend-image sregym-harbor-preload:saleor --output-dir datasets/preloaded
```

`--plan` writes the inventory without downloading images or building anything.
The builder pins registry reads to the observed digests, verifies manifest and
layer bytes, and preserves both tags and digest references. It rejects a tag
that changed between snapshots instead of choosing one version silently.
Because k3s's archive retagger accepts tagged names, digest-only images receive
deterministic import tags. A node-local helper then restores the original
canonical references and verifies their exact lookup through CRI; setup fails
if a node cannot verify them instead of silently falling back to registry pulls.
Archives include the selected platform's content while preserving the original
multi-platform index; build the derived image for the same architecture.
`bundle.json` records the inventory and archive checksums. The build context
also installs the startup hooks, so a validated published image can be used as
the base without rebuilding all its dependencies.

Common archives occupy a separate, deterministic Docker layer that application
bundles can share. At startup the bundle is copied once to the trial's new cluster volume. Nodes
hard-link common archives into k3s's image-import directory; worker-only images
are imported on the three workers. Unobserved images can still be pulled using
the normal image proxy, and image pull policies are unchanged. No extra Docker
capabilities, devices, mounts or host services are needed. The larger task image
and archive imports also cost time: measure cold-image and cached-image runs,
and require oracle 1.0/no-op 0.0 again before publishing bundled tasks.

## Run with Harbor

```bash
uv tool install harbor            # 0.23 or newer

# Reference solution: every task should score 1.0
harbor run -y -p datasets/sregym/network-policy-block -a oracle -e docker

# No-op agent: every task should score 0.0
harbor run -y -p datasets/sregym/network-policy-block -a nop -e docker

# A real agent, several tasks at a time
harbor run -y -p datasets/sregym-lite -a claude-code -m anthropic/claude-sonnet-5 -n 4 -e docker
```

Add `--cpus limit --memory limit` to hold each trial to the task's size (8 CPUs,
16 GiB).

**Other environments.** Cloud sandboxes see the task's compose file too: Harbor's
Daytona environment, for example, then runs the task through Docker inside the
sandbox. That path has not been validated with these settings. Daytona refuses
tasks above 4 CPUs / 8 GiB unless the organization's limits are raised, so
generate tasks for it with `--cpus 4 --memory-mb 8192 --storage-mb 10240`.

Running many trials on one Docker host:

- Harbor's teardown can time out on a loaded host and leave exited task
  containers, their 10 to 17 GB anonymous k3s volumes and per-trial networks
  behind. Docker's default address pools allow about 30 networks; after that
  every trial fails with "all predefined address pools have been fully
  subnetted". Remove leftovers (`docker container prune`, `docker network
  prune`, `docker volume prune`) between jobs.
- Disk I/O, not CPU, limits how many clusters one host runs at once: every
  trial pulls its application's images into its own cluster.

### Diagnosing a trial

Every trial collects `/sregym-harbor/logs` as an artifact:

- `start.log`: cluster startup, deployment and backend/oracle progress
- `cluster.log`: the node fabric; each node's own log stays in the container
- `sregym_*.log`: the backend, including deployment and grading

For a live local Docker trial, follow the root-only backend log from the host:

```bash
docker exec --user root <container> tail -f /sregym-harbor/logs/start.log
```

The backend uses unbuffered output so oracle progress is written while the
measurement runs. Long observation windows still run for their full duration.

If setup fails before the backend starts, `start.sh` marks the shared state
`failed` with the stage that broke. The healthcheck then stops at once with a
message such as:

```
SREGym setup failed during: cluster. Log: /sregym-harbor/logs/start.log
```

## Publish to Harbor Hub

[Harbor Hub](https://hub.harborframework.com) works like PyPI: datasets are
published from the CLI, and anyone with access can then run them with
`harbor run -d sregym/<dataset>`. Publish only tasks that scored 1.0 in an
oracle sweep.

1. **Publish the image.** Run the **Publish Harbor Image** workflow, and make
   the `sregym-harbor` GHCR package public the first time.
2. **Generate the dataset** with the published tag.

   ```bash
   git submodule update --init --recursive
   uv run python -m sregym.harbor.adapter --suite sregym-lite --output-dir datasets/sregym-lite \
       --backend-image ghcr.io/sregym/sregym-harbor:<tag>
   ```

   The adapter writes the dataset `README.md` that the Hub shows, plus a
   `README.md` for each task.

   To ship prebuilt task images, as Terminal-Bench does, add
   `--task-image-repo ghcr.io/sregym/sregym-harbor-task`. Each `task.toml` then
   names `docker_image` (`<repo>:<task>-<backend tag>`), so providers pull it
   instead of building `environment/Dockerfile` for every trial. The Dockerfile
   stays, so `harbor run --force-build` still builds locally. Build and push the
   images, then make the GHCR package public the first time:

   ```bash
   uv run python -m sregym.harbor.build_images datasets/sregym-lite --push
   ```
3. **Create the manifest.** `dataset init` adds every task in the directory and
   keeps the generated README:

   ```bash
   cd datasets/sregym-lite
   harbor dataset init sregym/sregym-lite --author "SREGym Team" \
       --description "Curated live Kubernetes incidents for AI SRE agents, graded by mitigation oracles."
   ```
4. **Publish.** Packages are private unless you pass `--public`:

   ```bash
   harbor auth login
   harbor publish . -t v1.0            # private
   harbor publish . -t v1.0 --public   # or public
   ```

   The first publish under `sregym` creates the organization, with you as its
   owner; add co-maintainers on the Hub. If someone else already owns `sregym`,
   publishing fails with a permission error. In that case, ask the Harbor team.
5. **Check it:**

   ```bash
   harbor run -y -d sregym/sregym-lite@v1.0 -a oracle -l 1 -e docker
   ```

To publish an update, regenerate with a new image tag, run
`harbor sync`, then publish with a new tag. A leaderboard can then be added with
`harbor hub leaderboard init --package sregym/sregym-lite`. See Harbor's
[leaderboard guide](https://harborframework.com/docs/core-concepts/harbor-hub/leaderboards).

## Validation status

**Plain Docker** (the default target), every task: Harbor 0.24's `docker` environment on a 64-core
RHEL 9 host (cgroup v2), 8 CPUs / 16 GiB / 30 GB enforced per
trial, SREGym `main` at #1135:

| Check | Result |
|---|---|
| Docker settings | With Docker's defaults the cluster fails (`unshare: Operation not permitted`). These sweeps passed the seccomp, masked-path and open-file settings with `--extra-docker-compose`, before the tasks shipped them and before the capabilities. `docker inspect`: `Privileged=false`. |
| **Stock Ubuntu 24.04**, GitHub runner, no host changes (`kernel.apparmor_restrict_unprivileged_userns=1`), settings shipped in the task, plain `harbor run -e docker` | Without capabilities: setup fails (`unshare: cannot open /proc/self/setgroups: Permission denied`). With four capabilities and no user namespaces (an earlier layout): self-test, `network_policy_block` and `env_variable_shadowing_astronomy_shop` 1.0, but root held up to 71, 154 and 177 inotify instances. |
| **Stock Ubuntu 24.04 at the default inotify limit**, GitHub runner with `fs.inotify.max_user_instances=128` and `kernel.apparmor_restrict_unprivileged_userns=1`, tasks as generated, plain `harbor run -e docker` | Self-test, `network_policy_block`, `env_variable_shadowing_astronomy_shop`, `incorrect_image_slack_spine` and `admission_webhook_outage_saleor` 1.0. |
| Per-node user namespaces, two capabilities, this RHEL host | Self-test, `network_policy_block` and `env_variable_shadowing_astronomy_shop` 1.0. Peak inotify instances per node owner: Hotel Reservation 46/32/33/34, Astronomy Shop 46/44/47/34; root none. |
| Oracle agent, all 200 generated tasks, up to 3 runs each | **172 pass** (154 on the first run). The rest are in the table under [Generate tasks](#generate-tasks). |
| No-op agent, the 22 alert- and SLO-graded tasks that pass | 0.0 in all 22 (one setup error) |
| Claude Code (Opus 5.5), 3 attempts on 171 of the passing tasks | Mean reward 0.81 over 510 attempts; 152 solved at least once. The 3 GitLab problems were never solved. |

**Daytona and GitHub runners**, earlier rounds at 4 CPUs / 8 GiB, before `main`'s Frappe, Saleor and Slack Spine problems:

| Check | Result |
|---|---|
| **SREGym-Lite on the published image**, oracle agent, Harbor on Daytona, `ghcr.io/sregym/sregym-harbor:bcb224d85322`, generated exactly as for the Hub | **17/17 at 1.0** |
| **Oracle sweep of every generated task**, Harbor on Daytona, task size 4 CPUs, 8 GiB, 10 GiB, image `ae0f9edc14db` with every later change up to `d4ef5df` layered on (the same code as `bcb224d85322`) | **80 of 93 pass**: 75 of the 77 tasks not graded by alerts scored 1.0 (not the two Train Ticket problems), and 5 alert-graded tasks scored 1.0 here and in both earlier sweeps. Every trial that reached the agent had first shown the oracle failing with the fault live. The other 12 are in the table under [Generate tasks](#generate-tasks). |
| No-op agent, the 16 alert-graded tasks plus `operator_wrong_operator_image`, three sweeps | 0.0 in every run that got through setup (28 runs). The rest failed setup because no alert fired within the wait, and Harbor scored them as errors, not rewards. Before the fault wait, the no-op agent scored 1.0 on `gc_capacity_degradation` and `loadgenerator_flood_homepage`. |
| Social Network's 14 tasks with the restored multi-arch nginx-thrift chart, oracle agent, Harbor on Daytona | 14/14 at 1.0 |
| `gc_capacity_degradation`, oracle agent, twice with the control-plane taint (`bcb224d85322`) and twice without | 1.0 once each. The other runs failed setup: with the taint its alerts were late, without it the cluster hit the cgroup error below. The taint does not affect it. |
| Two earlier sweeps of every generated task: image `3946472e669d` without the fault wait, and `ae0f9edc14db` with a 5-minute wait and no control-plane taint | 86 of 94 at 1.0 after reruns in the first. Without the wait, a task whose oracle never saw its fault also scored 1.0, which is how `operator_wrong_operator_image` (its oracle then checked the wrong namespace), `cumulative_admission_webhook_timeout_hotel_reservation` and some Astronomy Shop alert tasks passed. 80 of 94 in the second. |
| The first 7 problems in `K3S_UNSUPPORTED`, generated by hand and run with the oracle agent on Daytona, image `2610c6277410` | None works as a task, for the listed reasons. Five fail in setup: no Calico CRDs, no KIND node containers or Ansible inventory, emulated cluster refused, host-global sysctl, no kube-proxy DaemonSet. `kubelet_crash` finds no kubelet to crash (0.0). `pod_cidr_exhaustion_hotel_reservation`'s Calico IPPool is rejected, so its fault never takes effect: the oracle and no-op agents both score 1.0. |
| `cumulative_admission_webhook_timeout_hotel_reservation` (now in `K3S_UNSUPPORTED`), oracle and no-op agents, and a live Daytona sandbox | Setup failed in all 6 runs: the oracle never saw the fault. In the sandbox, a connection from the API server's node to an isolated webhook backend was refused at once by kube-router's `REJECT` rule, so the webhook calls never time out. |
| SREGym-Lite plus `taint_no_toleration_social_network`, oracle agent, Harbor on Daytona, image `2610c6277410` (after merging `main` at #1077) | 18/18 at 1.0 |
| SREGym-Lite, oracle and no-op agents, **Harbor Oracle Sweep** workflow (`docker` environment, GitHub runners) | 17/17 at 1.0 with the oracle agent, 0.0 with the no-op agent |
| `network_policy_block`, no-op agent, Harbor on Daytona | Reward 0.0 (`fault_still_present`) |
| Agent isolation in a ready Daytona sandbox, probed as `agent` | Problem ID, SREGym code, cluster credentials, grade token and logs unreadable. `/grade` refuses without its token; `/oracle/recover` refused too (then gated by a token, now by the `/solution` only Harbor's oracle agent creates). The k3s API refuses without credentials. `kubectl` works through the proxy. |
| Self-test, oracle and no-op agents, **Harbor Self-Test** workflow (`docker` environment, GitHub runner) | Rewards 1 and 0 |
| `operator_overload_replicas` (FleetCast), **Harbor Oracle Sweep** (`docker` environment, GitHub amd64 runner) | 1.0 once the Docker settings raised the open-file limit; before, TiKV exited at start |

`kafka_producer_leak` and `postgres_lock_contention_product_catalog`, flaky in
the first sweep (2 of 3 and 1 of 2), scored 1.0 in both later ones.

About 1 in 70 cluster starts on Daytona fails at once: moving the first node's
`unshare` parent into its cgroup returns EIO (`cluster.log` names the node and
the cgroup state). Harbor reports a setup error, not a reward; rerun the trial,
e.g. with `harbor job resume --filter-error-type HealthcheckError`.

**arm64.** The image builds and the cluster runs on arm64 Linux (GitHub's
`ubuntu-24.04-arm` runners, **Harbor Oracle Sweep** with `runner:
ubuntu-24.04-arm`). `network_policy_block` (Hotel Reservation) and
`env_variable_shadowing_astronomy_shop` scored 1.0 there, Prometheus stack
included. Social Network and FleetCast failed there on amd64-only images, both
now replaced but not yet rerun on arm64. Social Network's chart pinned
nginx-thrift to `yg397/openresty-thrift:xenial`: SREGym-applications#9 had
moved it to the multi-arch `ghcr.io/sregym/openresty-thrift`, and the merge of
#10 brought the old image back. The submodule now points at a commit (on #13's
branch) that restores it. FleetCast's TiDB cluster used the
operator's default helper image `busybox:1.26.2`, also amd64-only; SREGym now
sets `spec.helper.image` to the multi-arch `busybox:1.36`. With it, FleetCast
still scores 1.0 on Daytona (amd64); it has not been rerun on arm64. On an arm64 Mac
(Docker Desktop) the Prometheus stack once did not become ready within the
hour; that did not recur on arm64 Linux.

Not yet validated: other cloud providers.

The **Harbor Oracle Sweep** workflow (`.github/workflows/harbor-oracle.yml`,
manual) runs Harbor's oracle agent on real problems, one problem per runner,
with the local Docker environment.

## Limitations

- **Mitigation only, by design.** The Harbor reward is the deterministic
  mitigation oracle. SREGym's LLM-judged diagnosis stage is not part of the port.
- **k3s-compatible problems only.** Problems that need real nodes, KIND node
  containers or Calico are skipped. Validate individual tasks with the oracle
  agent before relying on them.
- **Most tasks default to 8 CPUs and 16 GiB.** The largest 2.0 task needs 12 CPUs and 28 GiB. At Daytona's default 4 CPUs / 8 GiB,
  Astronomy Shop, FleetCast and Saleor run close to their memory limit. Some
  generated problems are not reliable at any size: their alerts do not fire or
  clear in time, or their oracle is too strict. See [Generate tasks](#generate-tasks).
- **Alert-graded problems are graded when the agent stops.** `AlertOracle`
  fails while any new alert fires in the namespace, and alerts lag a fix by a
  few minutes. The reference solution waits for the oracle to pass; an agent
  that stops right after a correct fix can still score 0, as in SREGym's own
  runs.
- **The agent shares the container's kernel and process table** with the
  cluster and grader. File permissions and tokens keep it away from the grader;
  it can see process names. Its UID (48713) is one no workload runs as, so it
  cannot signal pod processes. Harbor's sandbox, not the task, isolates trials
  from each other and from the host.
- **Loki is not deployed**, as in `main.py --use-external-harness`. Agents read
  logs with `kubectl logs`.
- **Setup cost.** A trial spends several minutes deploying before the agent
  starts. Alert-graded problems add five minutes of steady state, then a few
  more until their alerts fire. The healthcheck allows up to an hour.
