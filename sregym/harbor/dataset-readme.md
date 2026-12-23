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

For one task at a time, allow up to **{{cpus}} CPUs, {{memory_mb}} MiB of memory and
{{storage_mb}} MiB of disk**. See each task's `task.toml` for its request.
Set the open-file limit to 524288. On local Docker,
set `fs.inotify.max_user_instances` to at least 1024 when running tasks
concurrently.

### Tested sandbox sizes

Sandbox sizes verified with oracle (reference fix) and no-op runs of a task:

| Provider | Resources tested | Mode / extra flags | Result | Duration |
| --- | --- | --- | --- | --- |
| E2B (`-e e2b`) | 8 vCPU / 16 GiB | Unmodified compose task | oracle: 1.0, no-op: 0.0 | 4m 55s / 3m 58s |
| Modal (`-e modal`) | 8 vCPU / 16 GiB | Unmodified compose task, plus `--environment-kwarg dind_image=docker:27-dind` (avoids a `docker:28.3.3-dind` bake error) | oracle: 1.0 | 4m 54s |

## Grading

The reward is 1.0 if the application is healthy after the agent stops, and 0.0 if
the problem's mitigation oracle found a failure it can attribute to the agent. A
trial the oracle could not judge -- a broken cluster, a bug in SREGym, or a
verdict it cannot attribute -- is unscored: no reward is written and Harbor
records an error for it.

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
