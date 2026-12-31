# Network access

Filtered access is the default. It allows the selected model provider and internal SREGym services, but blocks other internet destinations.

## Endpoint configuration

For a custom Stratus, Codex, mini-sre, HolmesGPT, or local OpenCode endpoint, set `AGENT_API_BASE`.
See [local models](../README.md#local-llms) for examples and the host-interface requirement.

Use `--allow-agent-endpoint` for an extra destination:

```bash
uv run main.py --agent codex --model gpt-5.6-sol \
  --allow-agent-endpoint https://telemetry.example.com/v1
```

The URL permits its host, port, path, and child paths. A URL without a path permits all paths on that host and port.
The option accepts multiple occurrences. It has no effect with `--internet-access open`.

Use `--internet-access open` for unrestricted internet access.

## Pod privileges

Opening internet access leaves the agent's Kubernetes permissions unchanged
for pod creation, workload updates and interactive access to pods. The same
checks run in the native and Harbor environments, including through MCP.

Agents can read application logs, use ordinary debug containers and roll out
application changes. The proxy rejects privileged containers, host namespaces,
host filesystem mounts and the `NET_ADMIN`, `SYS_ADMIN` and `ALL` capabilities.
It also restricts changes to existing workloads with those privileges and
interactive access to their pods. A full replacement, JSON Patch or JSON
Merge Patch can remove the last restricted permission when the proxy can
verify the resulting workload. Egress policy changes still depend on the
internet mode.

Two workload imbalance tasks need to restore the original `kube-proxy` image.
Before fault injection the conductor fingerprints the DaemonSet UID and pod
template. For these tasks the proxy asks Kubernetes for a dry run of the
proposed repair, including the caller's field manager, conflict resolution
and validation options for server-side apply. It permits the privileged
update only if the resulting UID and template match the original. A failed
preview cannot authorize a repair.
The conductor clears the exception when it sets up any other task.

On a non-emulated cluster, `node_clock_drift_hotel_reservation` defaults to
diagnosis only. The mitigation grader requires the original worker's clock to
be corrected. The reference recovery needs privileged node access, so an
explicit mitigation request fails before deployment and fault injection.
The conductor can still restore the clock during cleanup.

The pinned MCP image predates these checks. On deployment the conductor
mounts the MCP entry point, proxy and policy module read-only from an immutable
ConfigMap. The container checks the file digests before startup. The conductor
verifies that the forwarded MCP endpoint reports the expected policy and
code revision before the agent starts. Reused deployments retain their image,
placement and unrelated settings. A custom image must support the same Python
module paths and startup tools as the pinned image. When building Harbor tasks
on an older backend image, regenerate the overlay with the updated adapter so
it includes the matching MCP entry point, or rebuild the backend image.

The same code and repair baseline reuse one `mcp-pod-policy-*` ConfigMap.
Older revisions remain in the `sregym` namespace for rollbacks. On long-lived
clusters, only remove obsolete revisions between runs after checking that no
Deployment, retained ReplicaSet or Pod still references them.

## Cluster maintenance

Filtered mode requires Calico 3.29 or later with policy tiers. The [kind setup script](../kind/setup_kind_cluster.sh) installs Calico 3.29.3.
Older kind clusters will need a Calico upgrade before filtered runs can start.

### Upgrade an existing kind cluster

These commands apply to the repository's kind setup, not custom Calico installations.

1. Stop all benchmark runs.
2. Verify that `kubectl config current-context` selects the intended kind cluster.
3. Run the upgrade commands:

```bash
kubectl apply --server-side --force-conflicts -f https://raw.githubusercontent.com/projectcalico/calico/v3.29.3/manifests/calico.yaml
kubectl rollout status daemonset/calico-node -n kube-system --timeout=240s
kubectl rollout status deployment/calico-kube-controllers -n kube-system --timeout=240s
kubectl get tiers.crd.projectcalico.org
```

4. Verify that the output includes the `adminnetworkpolicy` tier. `uv run main.py --check-setup` also checks for it.
5. Remove the old baseline as described in the next section.

### Remove the old baseline after an upgrade

After an upgrade, remove `~/cache_dir/cluster_baseline_state.json` from the machine that runs SREGym.
Do this only with the cluster healthy, all runs stopped, no active fault, and benchmark application namespaces removed.
SREGym captures a new baseline on the next run.

```bash
rm ~/cache_dir/cluster_baseline_state.json
```
