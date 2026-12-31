# Scenario task contracts

One directory per scenario problem. `task.py` reads them; they are never
rendered into a cluster. See [the scenario guide](../../../../../../docs/scenario-problems.md).

| File | Used by SREGym for |
|---|---|
| `instruction.md` | the incident ticket in the agent prompt |
| `task.toml` | the soak window (`metadata.soak_s`) |
| `task.values.yaml` | the load profile, pinned images, and per-task sizing |
| `ground-truth.yaml` | outcome bands (`thresholds`) and the answer key for the diagnosis judge |
| `solve.sh` | reference only: the operational repair each problem's `recover_fault` mirrors |

## Provenance

These files come unmodified from
[Incident Arena](https://github.com/abundant-ai/incident-arena) (commit
`fba011e451653c4058c2dc80a97c5d260c036872`), licensed under Apache-2.0
(`LICENSE-incident-arena`). Incident Arena names task 005
`07-writes-and-queue-oom-f1db8f42`; it is stored here as
`005--frappe--07-writes-and-queue-oom-f1db8f42` so the directories sort in order.

SREGym does not run Incident Arena's harness. It reimplements fault injection,
recovery and grading, and fixed issues in each kept task; see
[Provenance and SREGym changes](../../../../../../docs/scenario-problems.md#provenance-and-sregym-changes).
