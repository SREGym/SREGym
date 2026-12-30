<div align="center">

<h1>SREGym: A Benchmarking Platform for SRE Agents</h1>

[![Overview](https://img.shields.io/badge/%F0%9F%94%8D-Overview-blue?style=flat-square)](#overview)
[![Installation](https://img.shields.io/badge/%F0%9F%93%A6-Installation-blue?style=flat-square)](#📦installation)
[![Quick Start](https://img.shields.io/badge/%F0%9F%9A%80-Quick%20Start-blue?style=flat-square)](#🚀quickstart)
[![Usage](https://img.shields.io/badge/%E2%9A%99%EF%B8%8F-Usage-blue?style=flat-square)](#⚙️usage)
[![Contributing](https://img.shields.io/badge/%F0%9F%A4%9D-Contributing-blue?style=flat-square)](./CONTRIBUTING.md)
[![Leaderboard](https://img.shields.io/badge/%F0%9F%8F%86-Leaderboard-blue?style=flat-square)](https://sregym.com/leaderboard)
[![Slack](https://img.shields.io/badge/-Slack-4A154B?style=flat-square&logo=slack&logoColor=white)](https://join.slack.com/t/SREGym/shared_invite/zt-3gvqxpkpc-RvCUcyBEMvzvXaQS9KtS_w)
[![arXiv](https://img.shields.io/badge/arXiv-2605.07161-b31b1b?style=flat-square&logo=arxiv&logoColor=white)](https://arxiv.org/abs/2605.07161)
</div>

<h2 id="overview">🔍 Overview</h2>
SREGym is an AI-native platform to enable the design, development, and evaluation of AI agents for Site Reliability Engineering (SRE). The core idea is to create live system environments for SRE agents to solve real-world SRE problems. SREGym provides a comprehensive SRE benchmark suite with a wide variety of problems for evaluating SRE agents and also for training next-generation AI agents.
<br><br>

![SREGym Overview](/assets/overview.png)

SREGym is inspired by our prior work on AIOpsLab and ITBench. It is architectured with AI-native usability and extensibility as first-class principles. The SREGym benchmark suites contain 90 different SRE problems. It supports all the problems from AIOpsLab and ITBench, and includes new problems such as OS-level faults, metastable failures, and concurrent failures. See our [problem set](https://sregym.com/problems) for a complete list of problems.

SREGym has been used to simulate real-world cloud failures, such as:
- Cloudflare WAF regex rules exhausted CPU ([postmortem](https://blog.cloudflare.com/details-of-the-cloudflare-outage-on-july-2-2019), [simulation](https://github.com/SREGym/SREGym/pull/773))
- Admission webhook TLS mismatch ([postmortem](https://github.com/cert-manager/cert-manager/issues/6350), [simulation](https://github.com/SREGym/SREGym/pull/777))
- Exhausting conntrack table space crippled a production cluster ([postmortem](https://www.markbetz.net/2023/12/12/exhausting-conntrack-table-space-crippled-our-k8s-cluster), [simulation](https://github.com/SREGym/SREGym/pull/768))
- GKE ran out of IP addresses ([postmortem](https://deploy.live/blog/when-gke-ran-out-of-ip-addresses), [simulation](https://github.com/SREGym/SREGym/pull/774))
- Kafka poison pill ([postmortem](https://www.lydtechconsulting.com/blog/kafka-poison-pill), [simulation](https://github.com/SREGym/SREGym/pull/790))
- The Reddit Pi-Day Outage ([postmortem](https://www.reddit.com/r/RedditEng/comments/11xx5o0/you_broke_reddit_the_piday_outage/), [simulation](https://github.com/SREGym/SREGym/pull/828))

## Who uses SREGym?

SREGym is used by researchers and engineers at organizations including:

<p align="center">
  <a href="https://www.microsoft.com/research/#gh-light-mode-only"><img src="assets/who-uses/light/microsoft.png" alt="Microsoft Research" height="31"></a><a href="https://www.microsoft.com/research/#gh-dark-mode-only"><img src="assets/who-uses/dark/microsoft.png" alt="Microsoft Research" height="31"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://www.datadoghq.com/#gh-light-mode-only"><img src="assets/who-uses/light/datadog.png" alt="Datadog" height="35"></a><a href="https://www.datadoghq.com/#gh-dark-mode-only"><img src="assets/who-uses/dark/datadog.png" alt="Datadog" height="35"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://www.pagerduty.com/#gh-light-mode-only"><img src="assets/who-uses/light/pagerduty.png" alt="PagerDuty" height="31"></a><a href="https://www.pagerduty.com/#gh-dark-mode-only"><img src="assets/who-uses/dark/pagerduty.png" alt="PagerDuty" height="31"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://snorkel.ai/#gh-light-mode-only"><img src="assets/who-uses/light/snorkel.png" alt="Snorkel AI" height="38"></a><a href="https://snorkel.ai/#gh-dark-mode-only"><img src="assets/who-uses/dark/snorkel.png" alt="Snorkel AI" height="38"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://cognition.com/#gh-light-mode-only"><img src="assets/who-uses/light/cognition.png" alt="Cognition" height="31"></a><a href="https://cognition.com/#gh-dark-mode-only"><img src="assets/who-uses/dark/cognition.png" alt="Cognition" height="31"></a>
</p>

<p align="center">
  <a href="https://chironvision.ai/#gh-light-mode-only"><img src="assets/who-uses/light/chiron.png" alt="Chiron" height="34"></a><a href="https://chironvision.ai/#gh-dark-mode-only"><img src="assets/who-uses/dark/chiron.png" alt="Chiron" height="34"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://cloudthinker.io/#gh-light-mode-only"><img src="assets/who-uses/light/cloudthinker.png" alt="CloudThinker" height="28"></a><a href="https://cloudthinker.io/#gh-dark-mode-only"><img src="assets/who-uses/dark/cloudthinker.png" alt="CloudThinker" height="28"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://one2n.io/#gh-light-mode-only"><img src="assets/who-uses/light/one2n.png" alt="One2N" height="36"></a><a href="https://one2n.io/#gh-dark-mode-only"><img src="assets/who-uses/dark/one2n.png" alt="One2N" height="36"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://komodor.com/#gh-light-mode-only"><img src="assets/who-uses/light/komodor.png" alt="Komodor" height="26"></a><a href="https://komodor.com/#gh-dark-mode-only"><img src="assets/who-uses/dark/komodor.png" alt="Komodor" height="26"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://radarhq.io/#gh-light-mode-only"><img src="assets/who-uses/light/skyhook.png" alt="Skyhook, makers of Radar" height="36"></a><a href="https://radarhq.io/#gh-dark-mode-only"><img src="assets/who-uses/dark/skyhook.png" alt="Skyhook, makers of Radar" height="36"></a>
</p>

<p align="center">
  <a href="https://www.nofire.ai/#gh-light-mode-only"><img src="assets/who-uses/light/nofire.png" alt="NOFire" height="30"></a><a href="https://www.nofire.ai/#gh-dark-mode-only"><img src="assets/who-uses/dark/nofire.png" alt="NOFire" height="30"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://ciroos.ai/#gh-light-mode-only"><img src="assets/who-uses/light/ciroos.png" alt="Ciroos" height="33"></a><a href="https://ciroos.ai/#gh-dark-mode-only"><img src="assets/who-uses/dark/ciroos.png" alt="Ciroos" height="33"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://bespokelabs.ai/#gh-light-mode-only"><img src="assets/who-uses/light/bespoke.png" alt="Bespoke Labs" height="26"></a><a href="https://bespokelabs.ai/#gh-dark-mode-only"><img src="assets/who-uses/dark/bespoke.png" alt="Bespoke Labs" height="26"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://github.com/exoharness/exo#gh-light-mode-only"><img src="assets/who-uses/light/exo.png" alt="Exo" height="36"></a><a href="https://github.com/exoharness/exo#gh-dark-mode-only"><img src="assets/who-uses/dark/exo.png" alt="Exo" height="36"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://p95.ai/#gh-light-mode-only"><img src="assets/who-uses/light/p95.png" alt="P95.ai" height="30"></a><a href="https://p95.ai/#gh-dark-mode-only"><img src="assets/who-uses/dark/p95.png" alt="P95.ai" height="30"></a>
</p>

<p align="center">
  <a href="https://bluebox.ai/#gh-light-mode-only"><img src="assets/who-uses/light/bluebox.png" alt="Bluebox" height="40"></a><a href="https://bluebox.ai/#gh-dark-mode-only"><img src="assets/who-uses/dark/bluebox.png" alt="Bluebox" height="40"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://sphinx.ai/#gh-light-mode-only"><img src="assets/who-uses/light/sphinx.png" alt="Sphinx" height="40"></a><a href="https://sphinx.ai/#gh-dark-mode-only"><img src="assets/who-uses/dark/sphinx.png" alt="Sphinx" height="40"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://www.harness.io/#gh-light-mode-only"><img src="assets/who-uses/light/harness.png" alt="Harness" height="34"></a><a href="https://www.harness.io/#gh-dark-mode-only"><img src="assets/who-uses/dark/harness.png" alt="Harness" height="34"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://www.coreweave.com/#gh-light-mode-only"><img src="assets/who-uses/light/coreweave.png" alt="CoreWeave" height="28"></a><a href="https://www.coreweave.com/#gh-dark-mode-only"><img src="assets/who-uses/dark/coreweave.png" alt="CoreWeave" height="28"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://meldhq.net/#gh-light-mode-only"><img src="assets/who-uses/light/meldhq.png" alt="MeldHQ" height="26"></a><a href="https://meldhq.net/#gh-dark-mode-only"><img src="assets/who-uses/dark/meldhq.png" alt="MeldHQ" height="26"></a>
</p>

<p align="center">
  <a href="https://www.paloaltonetworks.com/#gh-light-mode-only"><img src="assets/who-uses/light/palo-alto-networks.png" alt="Palo Alto Networks" height="29"></a><a href="https://www.paloaltonetworks.com/#gh-dark-mode-only"><img src="assets/who-uses/dark/palo-alto-networks.png" alt="Palo Alto Networks" height="29"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://stackgen.com/#gh-light-mode-only"><img src="assets/who-uses/light/stackgen.png" alt="StackGen" height="30"></a><a href="https://stackgen.com/#gh-dark-mode-only"><img src="assets/who-uses/dark/stackgen.png" alt="StackGen" height="30"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://www.redhat.com/en#gh-light-mode-only"><img src="assets/who-uses/light/redhat.png" alt="Red Hat" height="33"></a><a href="https://www.redhat.com/en#gh-dark-mode-only"><img src="assets/who-uses/dark/redhat.png" alt="Red Hat" height="33"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://talkops.ai/#gh-light-mode-only"><img src="assets/who-uses/light/talkops.png" alt="TalkOps" height="42"></a><a href="https://talkops.ai/#gh-dark-mode-only"><img src="assets/who-uses/dark/talkops.png" alt="TalkOps" height="42"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://seylo.in/#gh-light-mode-only"><img src="assets/who-uses/light/seylo.png" alt="Seylo" height="40"></a><a href="https://seylo.in/#gh-dark-mode-only"><img src="assets/who-uses/dark/seylo.png" alt="Seylo" height="40"></a>
</p>

<p align="center">
  <a href="https://efresur.cn/#gh-light-mode-only"><img src="assets/who-uses/light/enterpriseflow.png" alt="EnterpriseFlow" height="25"></a><a href="https://efresur.cn/#gh-dark-mode-only"><img src="assets/who-uses/dark/enterpriseflow.png" alt="EnterpriseFlow" height="25"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://www.splunk.com/#gh-light-mode-only"><img src="assets/who-uses/light/splunk.png" alt="Splunk" height="40"></a><a href="https://www.splunk.com/#gh-dark-mode-only"><img src="assets/who-uses/dark/splunk.png" alt="Splunk" height="40"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://clickhouse.com/#gh-light-mode-only"><img src="assets/who-uses/light/clickhouse.png" alt="ClickHouse" height="34"></a><a href="https://clickhouse.com/#gh-dark-mode-only"><img src="assets/who-uses/dark/clickhouse.png" alt="ClickHouse" height="34"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://www.cncf.io/projects/holmesgpt/#gh-light-mode-only"><img src="assets/who-uses/light/holmesgpt.png" alt="HolmesGPT" height="33"></a><a href="https://www.cncf.io/projects/holmesgpt/#gh-dark-mode-only"><img src="assets/who-uses/dark/holmesgpt.png" alt="HolmesGPT" height="33"></a>
</p>

<p align="center">
  <a href="https://illinois.edu/#gh-light-mode-only"><img src="assets/who-uses/light/illinois.png" alt="University of Illinois Urbana-Champaign" height="38"></a><a href="https://illinois.edu/#gh-dark-mode-only"><img src="assets/who-uses/dark/illinois.png" alt="University of Illinois Urbana-Champaign" height="38"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://www.washington.edu/#gh-light-mode-only"><img src="assets/who-uses/light/washington_light.png" alt="University of Washington" height="52"></a><a href="https://www.washington.edu/#gh-dark-mode-only"><img src="assets/who-uses/dark/washington_dark.png" alt="University of Washington" height="52"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://www.utoronto.ca/#gh-light-mode-only"><img src="assets/who-uses/light/toronto.png" alt="University of Toronto" height="45"></a><a href="https://www.utoronto.ca/#gh-dark-mode-only"><img src="assets/who-uses/dark/toronto.png" alt="University of Toronto" height="45"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://www.berkeley.edu/#gh-light-mode-only"><img src="assets/who-uses/light/berkeley.png" alt="University of California, Berkeley" height="38"></a><a href="https://www.berkeley.edu/#gh-dark-mode-only"><img src="assets/who-uses/dark/berkeley.png" alt="University of California, Berkeley" height="38"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://www.asu.edu/#gh-light-mode-only"><img src="assets/who-uses/light/asu.png" alt="Arizona State University" height="31"></a><a href="https://www.asu.edu/#gh-dark-mode-only"><img src="assets/who-uses/dark/asu.png" alt="Arizona State University" height="31"></a>
</p>

<p align="center">
  <a href="https://www.wisc.edu/#gh-light-mode-only"><img src="assets/who-uses/light/wisconsin.png" alt="University of Wisconsin–Madison" height="40"></a><a href="https://www.wisc.edu/#gh-dark-mode-only"><img src="assets/who-uses/dark/wisconsin.png" alt="University of Wisconsin–Madison" height="40"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://www.buet.ac.bd/#gh-light-mode-only"><img src="assets/who-uses/light/buet.png" alt="Bangladesh University of Engineering and Technology (BUET)" height="40"></a><a href="https://www.buet.ac.bd/#gh-dark-mode-only"><img src="assets/who-uses/dark/buet.png" alt="Bangladesh University of Engineering and Technology (BUET)" height="40"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://www.bracu.ac.bd/#gh-light-mode-only"><img src="assets/who-uses/light/brac.png" alt="BRAC University" height="50"></a><a href="https://www.bracu.ac.bd/#gh-dark-mode-only"><img src="assets/who-uses/dark/brac.png" alt="BRAC University" height="50"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://lums.edu.pk/#gh-light-mode-only"><img src="assets/who-uses/light/lums.png" alt="LUMS" height="56"></a><a href="https://lums.edu.pk/#gh-dark-mode-only"><img src="assets/who-uses/dark/lums.png" alt="LUMS" height="56"></a>&nbsp;&nbsp;&nbsp;&nbsp;
  <a href="https://ssu.ac.kr/#gh-light-mode-only"><img src="assets/who-uses/light/soongsil.png" alt="Soongsil University" height="34"></a><a href="https://ssu.ac.kr/#gh-dark-mode-only"><img src="assets/who-uses/dark/soongsil.png" alt="Soongsil University" height="34"></a>
</p>

<h2 id="🚀SREGym-Lite">🚀🚀🚀 Start with SREGym-Lite</h2>

[SREGym-Lite](./docs/SREGym-Lite.md) is a curated set of 17 representative problems with varied difficulty levels that are friendly to run. It is the recommended starting point for new users and can run easily on a [Kind](https://kind.sigs.k8s.io/) setup with 8 vCPU and 16 GB of memory.

<h2 id="📦installation">📦 Installation</h2>

### Requirements
- Python >= 3.12
- [Docker](https://docs.docker.com/get-docker/)
- [Helm](https://helm.sh/docs/intro/install/) >= 4.0
- [kubectl](https://kubernetes.io/docs/tasks/tools/)
- [uv](https://github.com/astral-sh/uv) >= 0.11.8
- [kind](https://kind.sigs.k8s.io/) (if running locally)

### Recommendations
- [MCP Inspector](https://modelcontextprotocol.io/docs/tools/inspector) to test MCP tools.
- [k9s](https://k9scli.io/) to observe the cluster.

```bash
git clone --recurse-submodules https://github.com/SREGym/SREGym
cd SREGym
uv sync
uv run prek install
```

When resolving dependencies, uv excludes packages uploaded in the last seven days. The agent image applies the same delay to pip dependencies and npm-based agent installers. The existing lockfile keeps its pinned versions. A new package version, including a security fix, can be unavailable until the delay ends.

The delay requires upload-time metadata from the package registry. It does not cover existing installed packages, container images, OS packages, Git dependencies, or direct downloads. The DinD image uses an older uv for frozen installs. Resolve dependencies outside that image with uv 0.11.8 or later.

<h2 id="🚀quickstart">🚀 Quickstart</h2>

## Setup your cluster
Choose either a) or b) to set up your cluster and then proceed to the next steps.

### a) Kubernetes Cluster (Recommended)
SREGym runs on a self-managed Kubernetes cluster that you provision on Linux hosts you have SSH and root access to (e.g. [CloudLab](https://www.cloudlab.us/), bare-metal machines, or cloud VMs/VPS instances). We provide an Ansible playbook that builds the cluster for you. Follow this [README](./scripts/ansible/README.md) to set it up.

> [!NOTE]
> A managed Kubernetes service won't work out of the box, since SREGym's setup needs SSH and root access to the nodes for OS-level cluster configuration. Instead, spin up a few plain VMs/VPS instances and add them to `inventory.yml`.

### b) Emulated cluster
SREGym can be run on an emulated cluster using [kind](https://kind.sigs.k8s.io/) on your local machine. However, not all problems are supported.

For an experimental Docker-in-Docker environment with a private cluster per run,
including parallel problem execution, see the [DinD guide](./docker/dind/README.md).
To run SREGym problems as [Harbor](https://harborframework.com) tasks on top of it,
see [Running SREGym on Harbor](./docs/harbor.md).

**Note:** If you run into pod crashes or "too many open files" errors, see the [kind README](./kind/README.md) for required host kernel settings and troubleshooting.

```bash
bash kind/setup_kind_cluster.sh
```

For existing clusters, see the [upgrade and baseline instructions](./docs/network-access.md#cluster-maintenance).

<h2 id="⚙️usage">⚙️ Usage</h2>

### Running an Agent

#### Check your setup first

Add `--check-setup` to the command you plan to run. Instead of starting the benchmark, it checks that the machine is ready for that configuration (Docker, the cluster, network, credentials, and the hosts the run downloads from) and prints a fix for each problem. It exits non-zero when a run would fail.

```bash
uv run main.py --agent codex --model gpt-5 --profile svelte --check-setup
```

Add `--check-setup-offline` to skip the test request it sends to the judge.

#### Quick Start

To get started with the included Stratus agent:

1. Set your LLM API keys in the environment (required for your chosen model provider):
```bash
# OpenAI
export OPENAI_API_KEY="sk-proj-..."

# Anthropic
export ANTHROPIC_API_KEY="sk-ant-..."

# Google
export GEMINI_API_KEY="..."

# AWS Bedrock
export AWS_PROFILE="bedrock"
export AWS_DEFAULT_REGION="us-east-2"
```

2. Run all **20 problems in SREGym 2.0**. This is the default when you omit
   both `--suite` and `--problem`.
```bash
uv run main.py --agent stratus --model gpt-5
```

Or start with SREGym-Lite:
```bash
uv run main.py --suite sregym-lite --agent stratus --model gpt-5
```

Use `--suite 2.0` to select the default explicitly, or `--suite 2.0-harbor`
to run the 16 [Harbor-compatible problems](docs/harbor.md#generate-tasks).
Both include Airport Meal Clearing, Metering Corrections Handoff and Shuffle
Scale-Out. The other four require native SREGym. Use `--problem <id>` to run
one registered problem, including problems outside the default suite.
The seven postmortem recreations previously labeled 2.0 now use `--suite 3.0`.

<details>
<summary>Prepare the native 2.0 suite</summary>

On a Linux x86-64 host, run the following from the repository root after
creating the benchmark cluster. The Airport build downloads and verifies
the JDK, Flink and Kafka dependencies and builds the four JARs outside the
agent's time limit. See the [airport operations guide](docs/airport-meal-clearing.md).

```bash
MEAL_BUILD_DISPATCH=1 bash sregym/conductor/problems/assets/airport_meal_clearing/stream/build.sh
```

Shuffle uses two workload images built from this checkout. For Kind, build
and load them once per cluster. Set `KIND_CLUSTER_NAME` for a named cluster.

```bash
orders=ghcr.io/sregym/shuffle-orders:20261013.1
helper=ghcr.io/sregym/shuffle-helper:20261013.1
docker build --target runtime -t "$orders" docker/apps/shuffle
docker build --target helper -t "$helper" docker/apps/shuffle
kind load docker-image "$orders" "$helper" --name "${KIND_CLUSTER_NAME:-kind}"
```

For other clusters, make the same images available to the workers and set
`SHUFFLE_IMAGE` and `SHUFFLE_HELPER_IMAGE` if their tags differ. The Harbor
tasks build these dependencies automatically.

</details>

Or run the SREGym-Lite faults on Frappe, Saleor and Slack Spine (see [the ported suite](./docs/SREGym-Lite-Ported.md)):
```bash
uv run main.py --suite sregym-lite-ported --agent stratus --model gpt-5
```

Use `--judge-model` to override the judge model separately (defaults to `--model`):
```bash
uv run main.py --agent stratus --model gpt-5 --judge-model anthropic/claude-sonnet-4-6-20250627
```

#### Stage Selection

Each problem runs up to two agent stages, `diagnosis` then `mitigation`. By default a
run attempts every stage the problem supports. `--stages` narrows that:

```bash
# Diagnose only; never enter the mitigation stage
uv run main.py --problem network_policy_block --stages diagnosis

# Both, stated explicitly (the default)
uv run main.py --suite sregym-lite --stages diagnosis mitigation
```

`--stages` is independent of `--problem` and `--suite`: the stages decide what an
attempt does, the problem selection decides which problems it does it to. Stages must
be given in the order above.

Useful mainly when iterating on a problem's diagnosis oracle, where a mitigation
attempt is wasted time — note that `--agent-timeout` is a budget for the whole agent
phase, so a slow diagnosis otherwise eats into mitigation's share.

> [!NOTE]
> A single-stage run is reported as `complete`, since completeness is measured against
> the stages that were configured. It is not, however, useful input to
> `sregym/results/report.py`'s difficulty tables, which treat a missing mitigation
> result as inconclusive.

Naming a stage the problem has no oracle for is an error rather than a silent skip, so
a typo cannot produce a run that reports success having measured nothing.

#### Container Isolation

Agents always run in isolated Docker containers, preventing access to SREGym internals like problem definitions and grading logic. The image is built automatically on first run.

Use `--force-build` to rebuild the container image after updating dependencies or agent code:

```bash
uv run main.py --agent codex --model gpt-5 --force-build
```

#### Network access

Filtered access is the default. Agents can reach the selected model provider and internal services, but not other internet destinations.
Application pods also have outbound restrictions.

Use `--internet-access open` for unrestricted internet access.
To allow an extra destination in filtered mode, add `--allow-agent-endpoint`:

```bash
uv run main.py --agent codex --model gpt-5.6-sol \
  --allow-agent-endpoint https://telemetry.example.com/v1
```

Repeat the option for more destinations.

Agent containers are hardened by default: every Linux capability is dropped except `DAC_OVERRIDE`, which container
root needs to write to the host-owned `/logs` and `/workspace` bind mounts, and `no-new-privileges` is set. This
blocks `apt-get`, which cannot drop to the `_apt` user without `setuid`/`setgid`. If your agent installs tooling
during a run, turn it off:

```bash
uv run main.py --agent codex --model gpt-5 --container-hardening off
```

#### Optional Jev decision support

Jev is disabled by default. To enable it for Codex, set `TYPESAFE_API_KEY` and run:

```bash
uv run main.py --agent codex --model gpt-5.6-luna --reasoning-effort medium \
  --problem <problem-id> --jev-model jev-latest --force-build
```

Jev reviews diagnostic tests and submissions using evidence sent to TypeSafe.

### Deployment Profiles

`--profile` controls how much infrastructure SREGym stands up. It is independent of
`--suite` — the profile selects *what gets deployed*, the suite selects *which problems run*.

| Profile | Behaviour |
|---------|-----------|
| `full` (default) | The standard stack. Use this for results you intend to compare against the leaderboard. |
| `svelte` | Additionally drops components that nothing in SREGym reads, and shortens metric retention. |

```bash
uv run main.py --suite sregym-lite --agent stratus --model gpt-5 --profile svelte
```

`svelte` removes:

- astronomy-shop's bundled **OpenSearch**, **Grafana** and **Jaeger**. Nothing in `sregym/`,
  `mcp_server/` or `clients/` queries OpenSearch or Grafana; the bundled Jaeger is deleted
  moments after deployment anyway, by `Jaeger.create_external_name_service()`.
- Prometheus **Alertmanager** and **Pushgateway** (no alert rules are configured and nothing
  pushes), and TSDB retention cut from 15d to 2h.
- The OpenEBS **node-disk-manager** stack, which backs the `openebs-device` StorageClass.
  SREGym only provisions through `openebs-hostpath`.

Measured on one astronomy-shop problem (peak RSS / peak CPU, sampled over the run):

| | `full` | `svelte` |
|---|---|---|
| OpenSearch | 1096 MiB / 1709m | — |
| Grafana | 475 MiB / 303m | — |
| OpenEBS NDM (7 pods) | ~190 MiB / 582m | — |

> [!WARNING]
> `svelte` changes what an agent can observe in the cluster, so its scores are **not**
> comparable with `full`. It is intended for local iteration on memory-constrained hosts,
> not for [leaderboard submissions](#submit-results-to-the-leaderboard). Note that
> `--profile svelte` and `--suite sregym-lite` are unrelated: you can run either without the other.

### Model Selection

SREGym uses [LiteLLM](https://docs.litellm.ai/docs/providers) model strings directly (no config file needed). Just pass any supported model string via `--model`:

| CLI Flag | Default | Purpose |
|----------|---------|---------|
| `--model` | `gpt-5` | Sets both agent and judge model |
| `--judge-model` | (same as `--model`) | Override just the judge evaluator model |
| `--judge-backend` | `api` | Judge access through the existing API endpoint, or `codex`, `claudecode`, `copilot`, or `cursor` |

Set the required environment variable for your provider before running:

| Provider | Model String Examples | Required Environment Variables |
|----------|----------------------|-------------------------------|
| OpenAI | `gpt-5`, `gpt-4o` | `OPENAI_API_KEY` |
| Anthropic | `anthropic/claude-sonnet-4-6-20250627` | `ANTHROPIC_API_KEY` |
| Google | `gemini/gemini-2.5-pro` | `GEMINI_API_KEY` |
| AWS Bedrock | `bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0` | `AWS_PROFILE`, `AWS_DEFAULT_REGION` |
| Azure | `azure/gpt-4o` | `AZURE_API_KEY`, `AZURE_API_BASE`, `AZURE_API_VERSION` |

SREGym selects host credentials for the agent's provider. For example, a Claude Code agent using OAuth does not receive the host's Anthropic API key. Only a native Codex agent gets a read-only copy of the Codex login; custom endpoints and Bedrock do not. An unknown provider does not get other providers' keys. Explicit `kickoff_env` values are passed to the agent, so do not put secrets in a checked-in `agents.yaml`.

#### Hosted models and custom APIs

For an OpenAI-compatible chat API, use `openai/<served-model>` with Stratus or mini-sre. The prefix selects the API format, **not** the vendor. The served model does not need to be listed in SREGym.

```bash
export AGENT_API_BASE="https://inference.example.com/tenant/v1"
export AGENT_API_KEY="$MY_HOSTED_MODEL_KEY"
uv run main.py --agent mini-sre --model openai/lab/experimental-v42
```

This sends `lab/experimental-v42` to the configured server. Filtered mode allows that host and port automatically. A custom base does not borrow `OPENAI_API_KEY` or another provider's key. Set `AGENT_API_KEY` explicitly if the server requires authentication.

Use the matching adapter for other protocols: for example, `anthropic/<served-model>` for an Anthropic Messages API, or `local/<served-model>` with OpenCode for an OpenAI-compatible server. Codex requires the Responses API. A proprietary protocol needs a compatible adapter or gateway. By default the API judge reuses the agent model and endpoint; use `--judge-model` and separate judge credentials to evaluate with a different model.

#### Local LLMs

SREGym supports local models through Ollama and OpenAI-compatible servers such as vLLM and LM Studio. The examples below use Ollama.

Set `AGENT_API_KEY` as well if the endpoint requires authentication.

> [!CAUTION]
> When you use `--internet-access filtered`, the agent runs on an isolated Docker network. It cannot reach a local model server that listens only on `127.0.0.1` or `localhost`. Configure the server to listen on a host-reachable interface, such as `0.0.0.0`, and use `http://host.docker.internal:<port>` as the API base. Protect the exposed port with authentication or a firewall. This requirement is the same for Kind and external Kubernetes clusters because the connection is between the agent container and the machine running SREGym.

**Stratus with Ollama:**

```bash
ollama pull qwen3-coder:30b

export AGENT_API_BASE="http://127.0.0.1:11434"
uv run main.py --agent stratus --model ollama_chat/qwen3-coder:30b
```

**OpenCode with Ollama:**

OpenCode uses the endpoint's OpenAI-compatible `/v1` API.

```bash
export AGENT_API_BASE="http://127.0.0.1:11434/v1"
uv run main.py --agent opencode --model local/qwen3-coder:30b
```

When `--judge-model` is not set, SREGym reuses the agent model and endpoint for the judge. This works directly for Stratus because its model identifier is LiteLLM-compatible. For OpenCode, SREGym normalizes `local/<served-model>` to `openai/<served-model>` for the judge, because OpenCode's `local/` provider uses an OpenAI-compatible endpoint.

For vLLM, LM Studio, or another OpenAI-compatible server, point `AGENT_API_BASE` to its `/v1` endpoint and use `openai/<served-model>` with Stratus or `local/<served-model>` with OpenCode.

To use a different LiteLLM judge provider, pass `--judge-model` explicitly:

```bash
export JUDGE_API_BASE="http://127.0.0.1:11434"
uv run main.py --agent opencode --model local/qwen3-coder:30b --judge-model ollama_chat/qwen3-coder:30b
```

**Separate judge endpoint:**

Set `JUDGE_API_BASE` and `JUDGE_API_KEY` when the judge uses a different endpoint or credential:

```bash
export JUDGE_API_BASE="https://example.test/v1"
export JUDGE_API_KEY="..."
uv run main.py --agent stratus --model ollama_chat/qwen3-coder:30b --judge-model gpt-5
```

### Subscription-backed judges

Choose a subscription judge independently of the agent with `--judge-backend` (default `api`).

```bash
uv run main.py --agent cursor --model auto --judge-backend codex --judge-model gpt-5.5
```

| Judge backend | Credentials |
| --- | --- |
| `codex` | Subscription login in `$CODEX_HOME/auth.json`; defaults to `~/.codex/auth.json` only when `CODEX_HOME` is unset |
| `claudecode` | `CLAUDE_CODE_OAUTH_TOKEN` |
| `copilot` | `COPILOT_GITHUB_TOKEN` |
| `cursor` | `CURSOR_API_KEY` |

Set `--judge-model` to a model supported by the selected CLI.

The Codex agent and judge use the same host profile. A blank `CODEX_HOME` or an empty profile directory disables the saved login. The agent can then use `OPENAI_API_KEY`, but `--judge-backend codex` still requires a subscription login.

For Copilot, use `export COPILOT_GITHUB_TOKEN="$(gh auth token)"` to reuse an existing GitHub CLI OAuth login.

<details>
<summary><strong>Provider Examples</strong></summary>

**OpenAI:**
```bash
uv run main.py --agent stratus --model gpt-5
```

**Anthropic:**
```bash
uv run main.py --agent stratus --model anthropic/claude-sonnet-4-6
```

**Google:**
```bash
uv run main.py --agent stratus --model gemini/gemini-2.5-pro
```

**AWS Bedrock:**
```bash
uv run main.py --agent stratus --model bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0
```

**Note:** For AWS Bedrock, ensure your AWS credentials are configured via `~/.aws/credentials` and your profile has permissions to access Bedrock.

See the full list of supported providers and model strings in the [LiteLLM docs](https://docs.litellm.ai/docs/providers).

</details>

## Submit results to the leaderboard

To submit results, [open a submission issue](https://github.com/SREGym/SREGym/issues/new?labels=submission&title=%5BSubmission%5D%20) or [join our Slack](https://join.slack.com/t/SREGym/shared_invite/zt-3gvqxpkpc-RvCUcyBEMvzvXaQS9KtS_w) to message the SREGym team.
We only require the agent trajectories for the submitted runs.

We recommend:

- At least three attempts for each fault you evaluate.
- The strongest available model as the diagnosis judge (such as Astra, Opus, or Fable) at high reasoning effort or higher.

## Cite Our Work
If our work is useful for you, please cite it:

```bibtex
@article{sregym2026,
  author = {Jackson Clark and Yiming Su and Saad Mohammad Rafid Pial and Yifang Tian and Lily Gniedziejko and Hans-Arno Jacobsen and Yinfang Chen and Tianyin Xu},
  title = "{SREGym: A Live Benchmark for AI SRE Agents with High-Fidelity Failure Scenarios}",
  journal = {arXiv:2605.07161},
  year = 2026,
  month = MAY,
}
```

## Acknowledgements

We are grateful to the generous support from
* [Laude Institute](https://www.laude.org) ([Slingshots // TWO](https://www.laude.org/updates/slingshots-two))
* OpenAI
* [E2B for Research](https://e2b.dev/research)
* Anthropic ([AI for Science Program](https://www.anthropic.com/news/ai-for-science-program))
* [Cohere Labs Catalyst Grant](https://cohere.com/research/grants)

The Frappe, Saleor and Slack Spine applications and five of their problems are
adapted from [Incident Arena](https://github.com/abundant-ai/incident-arena)
(Apache-2.0), with SREGym fixes; see [the scenario guide](docs/scenario-problems.md).

## License
Licensed under the [MIT](LICENSE.txt) license. Third-party components keep their
own licenses (see the `LICENSE-*` and `NOTICE` files next to them).
