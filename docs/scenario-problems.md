# Scenario problems on Frappe, Saleor and Slack Spine

SREGym includes the Frappe, Saleor and Slack Spine applications and five
scenario problems built on them, adapted from
[Incident Arena](https://github.com/abundant-ai/incident-arena) (see
[Provenance and SREGym changes](#provenance-and-sregym-changes)). Each one is graded by its load generator's
client-side outcome bands. They are ordinary SREGym problems, selected through `--problem`:

```bash
uv run main.py --problem slack_split_sequencer --agent codex --model gpt-5.6-sol
```

The [Problem List](../Problem%20List.md) lists the problem IDs and failure mechanisms.
They cover database limits, revoked privileges, queue failures, statement
timeouts and sequencer failures:

| Problem | Task contract |
| --- | --- |
| `frappe_desk_and_queue_outage` | `002--frappe--07-desk-and-queue-outage-64526986` |
| `frappe_writes_and_queue_oom` | `005--frappe--07-writes-and-queue-oom-f1db8f42` |
| `saleor_checkout_statement_timeout_canary` | `006--saleor-spine--10-T1-statement-timeout-canary-c7dcd6d4` |
| `slack_split_sequencer` | `007--slack-spine--06-F3-split-sequencer-eef5b438` |
| `slack_distractor_volume_seq_lock` | `019--slack-spine--13-P1-distractor-volume-shell-f73987d7` |

## Applications

| Application | System | Workload |
| --- | --- | --- |
| Frappe | Desk API, MariaDB, Redis cache, and Redis queue workers | Desk operations, prepared reports, and background jobs |
| Saleor | GraphQL API, Celery, PostgreSQL, Valkey, and RabbitMQ | Storefront requests and checkouts |
| Slack Spine | TypeScript services, Go services, Python workers, and shared data stores | Messages, readback, sessions, and real-time delivery |

The charts are in [SREGym-applications](https://github.com/SREGym/SREGym-applications).
Each application has its own metadata, configuration, and deployment code under
`sregym/service/apps/`. Native problems and app-specific oracle checks remain under
`sregym/conductor/problems/apps/` and `sregym/conductor/oracles/apps/`.

SREGym disables the original agent harness and in-chart observability stack.
Its normal agent container, Kubernetes proxy, Prometheus, Loki, and MCP servers replace those components.
An `ops-toolbox` pod provides the original database and application repair tools.

The chart-owned load generator uses the selected task's traffic profile throughout the run.
SREGym starts its episode after application initialization completes.
For Saleor, database migration and seeding finish before the API and worker start.
The agent visibility policy hides load-generator resources.

## Evaluation

The agent receives the original incident ticket and the permitted repair scope.
Each task requires an operational repair that preserves data and required functionality.
The constraints differ by task, including limits on restarts, scaling, and configuration changes.

Diagnosis grading evaluates each independent cause separately.
A complete diagnosis must pass for every cause.
Single-cause problems use the ordinary judge path.

Mitigation grading checks the repaired state, permitted scope, and durability under the task's restart or event challenge.
It then observes client traffic for the task's recovery window.
Error rate, correct goodput, driver-specific results, and required latency measurements must meet the task's limits.
Correct goodput includes dropped arrivals in its denominator.

The oracle selects a fixed arrival window and waits for its requests to finish before it reads their results.
A replaced workload episode or missing required latency samples cannot establish recovery.
The healthy latency baseline follows the same measurement rules.

The outcome limits use a 20% tolerance.
For latency, each limit is at least twice the healthy latency measured on the same cluster before injection.
Tasks that deploy a faulty image from startup retain their original latency limits because no healthy baseline exists.
Error-rate and goodput limits do not change with the measured baseline.

## Requirements

The pinned images provide Linux/AMD64 and Linux/ARM64 builds.
Native ARM execution testing is still pending.
The cluster needs capacity for the application and SREGym's observability stack.
Slack Spine contains about 40 pods.
Frappe's first site creation and Saleor's database initialization can take several minutes.

The charts use shared ReadWriteOnce volumes.
The supported local provisioners, `openebs-hostpath` and KIND's `local-path`, keep consumers on the volume's node.
SREGym supplies the initial application capacity through each app's `values.yaml`.
The task's oracle captures that baseline before fault injection.

## Provenance and SREGym changes

The applications and their charts, and these five tasks, come from
[Incident Arena](https://github.com/abundant-ai/incident-arena) by Abundant AI;
SREGym's application images are built on Abundant AI's published `sre-world` images
(commit `fba011e451653c4058c2dc80a97c5d260c036872`), licensed under Apache-2.0.
The license is included as `LICENSE-incident-arena` next to the task contracts
and in `sregym/service/apps/components/`. We thank the Incident Arena authors for
building them.

The task contracts (ticket, task config, load profile, ground truth and reference
repair) are kept as published. SREGym reimplements everything that runs: fault
injection, recovery, the mitigation oracle and the load-generator integration.

SREGym kept only the Incident Arena tasks it fixed or reworked. A first full
validation run passed 13 of the 20 candidate tasks; these fixes made the rest pass:

| Problem | Issue found | SREGym fix |
| --- | --- | --- |
| `slack_distractor_volume_seq_lock` (task 019) | The fault check read state with a `GET` the release does not serve; it always returned 404, so injection "passed" on the error and no repair could ever grade as fixed. | Read state from the endpoint the reference repair uses, and require the persisted mode to be live (`request_mode_live`) so a write without a reload does not count. |
| `slack_split_sequencer` (task 007) | Recovery re-sequenced while the old `rmw` pod was still terminating, leaving a cursor behind its history; the in-memory search index also fell behind at its CPU limit. | Recovery waits for the old pods to be gone; search-engine gets more CPU. |
| `saleor_checkout_statement_timeout_canary` (task 006) | A checkout took about 2.5 s of API time, so even the unfaulted app timed out. | The API runs more workers with more CPU. |
| `frappe_writes_and_queue_oom` (task 005) | One long-queue worker drained jobs slower than they arrived, so the job-completion floor failed on every Frappe task by chance. | More long-queue workers. |
| `frappe_desk_and_queue_outage` (task 002) | The Frappe load generator waited 300 s for a pod-read grant it was never given and failed on every start; same queue-drain issue as task 005. | Grant pod-state access in the overlay; more long-queue workers. |

The sizing changes are in SREGym's values overlays. The scope guards compare
against the deployed baseline, so agents still cannot scale or resize those
components. Five more Incident Arena tasks (008, 009, 013, 014, 018) were
previously included without task-specific fixes and have been removed.
