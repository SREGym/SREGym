# {{dataset_title}}

[SREGym](https://github.com/SREGym/SREGym) is a live benchmark for AI site
reliability engineering (SRE) agents. Each task deploys a real microservice
application on a Kubernetes cluster and injects a failure modeled on
production incidents.

{{dataset_summary}}

## Run

```bash
harbor run -d {{dataset_name}} -a claude-code -m anthropic/<model> -e docker
```

Each task runs a four-node Kubernetes cluster in one container. Setup takes
several minutes before the agent starts.

## Sandbox size

Each task needs at least **{{cpus}} CPUs, {{memory_mb}} MiB of memory and
{{storage_mb}} MiB of disk**, and an open-file limit of 524288. On local Docker,
set `fs.inotify.max_user_instances` to at least 1024 when running tasks
concurrently.

### Tested providers

Suggested sandbox sizes, from oracle (reference fix) and no-op runs of a task
on each provider:

| Provider | Resources tested | Mode / extra flags | Result | Duration |
| --- | --- | --- | --- | --- |
| E2B (`-e e2b`) | 8 vCPU / 16 GiB | Unmodified compose task | oracle: 1.0, no-op: 0.0 | 4m 55s / 3m 58s |
| Modal (`-e modal`) | 8 vCPU / 16 GiB | Unmodified compose task, plus `--environment-kwarg dind_image=docker:27-dind` (avoids a `docker:28.3.3-dind` bake error) | oracle: 1.0 | 4m 54s |
| Daytona (`-e daytona`) | 4 vCPU / 8 GiB / 10 GiB (account cap) | Unmodified compose task (DinD with `SYS_PTRACE`) | oracle: 1.0 | 7m 40s |

For example, on Modal:

```bash
harbor run -d {{dataset_name}} -a claude-code -m anthropic/<model> -e modal \
    --environment-kwarg dind_image=docker:27-dind
```

Daytona's 4 vCPU / 8 GiB cap is an account limit: generate tasks for it with
`--cpus 4 --memory-mb 8192 --storage-mb 10240`. Larger applications may not
fit in that size.

## Grading

The reward is 1.0 if the application is healthy after the agent stops, and 0.0
otherwise.

## Citation

```bibtex
@article{sregym:26,
  author  = {Jackson Clark and Yiming Su and Saad Mohammad Rafid Pial and Yifang Tian and Lily Gniedziejko and Hans-Arno Jacobsen and Yinfang Chen and Tianyin Xu},
  title   = {{SREGym: A Live Benchmark for AI SRE Agents with High-Fidelity Failure Scenarios}},
  journal = {arXiv:2605.07161},
  year    = {2026},
  month   = may,
  eprint  = {2605.07161},
  archivePrefix = {arXiv}
}
```
