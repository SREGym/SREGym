#!/usr/bin/env bash
set -euo pipefail

if [[ $(id -u) != 0 ]]; then
    echo 'SREGym DinD must run as root in a privileged container.' >&2
    exit 1
fi
if [[ ${DOCKER_HOST:-unix:///var/run/docker.sock} != unix:///var/run/docker.sock ]]; then
    echo 'SREGym DinD requires its private local Docker daemon.' >&2
    exit 1
fi
if [[ -S /var/run/docker.sock ]]; then
    echo 'Refusing an existing Docker socket. Do not mount the host Docker socket.' >&2
    exit 1
fi
unset DOCKER_TLS_VERIFY DOCKER_CERT_PATH DOCKER_CONTEXT KUBECONFIG
export DOCKER_HOST=unix:///var/run/docker.sock
export KIND_RETAIN_ON_FAILURE=true
# Diagnostics directory; harnesses can point it at a directory they collect.
results=${SREGYM_DIND_RESULTS:-/opt/sregym/results/dind}
mkdir -p /run/udev /root/.kube "$results"
daemon_log=$results/dockerd.log
daemon_pid=
child_pid=
# Which part of setup is running; empty once the command has started.
stage="host checks"
report_setup_failure() {
    local message="SREGym sidecar setup failed during: $stage (exit $1). Diagnostics: $results"
    echo "$message" >&2
    if [[ -n ${SREGYM_FAILURE_STATE_DIR:-} ]]; then
        # Same files as the Harbor backend writes (sregym/harbor/protocol.py),
        # so a waiting agent container fails fast with this message.
        mkdir -p "$SREGYM_FAILURE_STATE_DIR"
        printf '{"state": "failed", "error": "%s"}\n' "$message" >"$SREGYM_FAILURE_STATE_DIR/status.json"
        echo failed >"$SREGYM_FAILURE_STATE_DIR/state"
    fi
    if [[ ${SREGYM_HOLD_ON_FAILURE_S:-0} != 0 ]]; then
        # Stay up so the harness can still copy diagnostics out of this container.
        sleep "$SREGYM_HOLD_ON_FAILURE_S" || true
    fi
}
cleanup() {
    local status=$?
    trap - EXIT TERM INT
    # 130 and 143 mean the harness stopped us: that is not a setup failure.
    if [[ $status != 0 && $status != 130 && $status != 143 && -n $stage ]]; then
        report_setup_failure "$status"
    fi
    if [[ -n $child_pid ]]; then
        kill -TERM -- "-$child_pid" 2>/dev/null || true
    fi
    if [[ -n $daemon_pid ]]; then
        kill -TERM "$daemon_pid" 2>/dev/null || true
        # Bound shutdown even if dockerd or a nested container is stuck.
        for ((i=0; i<20; i++)); do
            kill -0 "$daemon_pid" 2>/dev/null || break
            sleep 1
        done
        kill -KILL "$daemon_pid" 2>/dev/null || true
        wait "$daemon_pid" 2>/dev/null || true
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

# Record what this host offers before anything can fail.
bash /opt/sregym/docker/dind/env-report.sh >"$results/environment.txt" 2>&1 || true
grep '^summary:' "$results/environment.txt" >&2 || true

stage="cgroup delegation"
# Delegate only the outer container's private cgroup subtree.
bash /opt/sregym/docker/dind/prepare-cgroups.sh
if [[ -n ${SREGYM_EXTRA_CA_CERTS:-} ]]; then
    # TLS-inspecting egress proxies: trust their CA in this container, the
    # private daemon and (via the KIND config below) every cluster node.
    # update-ca-certificates expects one certificate per file.
    awk '/BEGIN CERTIFICATE/ {n++} n {print > sprintf("/usr/local/share/ca-certificates/sregym-extra-%03d.crt", n)}' \
        "$SREGYM_EXTRA_CA_CERTS"
    update-ca-certificates >/dev/null 2>&1
fi
if [[ -n ${SREGYM_DOCKER_TMPFS_SIZE:-} ]]; then
    # Older kernels' tmpfs lacks user xattrs found in container image layers.
    # A sparse ext4 image in tmpfs provides them without physical disk I/O.
    if ! mountpoint -q /run/sregym-docker-data || \
        [[ $(findmnt -n -o FSTYPE /run/sregym-docker-data) != tmpfs ]]; then
        echo 'Memory-backed Docker requires the launcher --docker-tmpfs-size option.' >&2
        exit 1
    fi
    docker_data_image=/run/sregym-docker-data/docker.img
    truncate -s "$(numfmt --from=iec "${SREGYM_DOCKER_TMPFS_SIZE^^}")" "$docker_data_image"
    mkfs.ext4 -q -F -m 0 -E lazy_itable_init=0,lazy_journal_init=0 "$docker_data_image"
    # mount's loop devices use autoclear and detach when the mount is released.
    mount -o loop,noatime "$docker_data_image" /var/lib/docker
fi
export container=docker
stage="private Docker daemon"
# Optional Docker Hub mirrors (comma-separated URLs, tried in order), e.g. a
# pull-through cache on the host: every run has a private daemon and cluster,
# so without one each run pulls every image from Docker Hub again.
mirror_args=()
IFS=, read -r -a registry_mirrors <<<"${SREGYM_REGISTRY_MIRRORS:-}"
if (( ${#registry_mirrors[@]} )); then
    # containerd reads per-registry hosts.toml files from config_path; every
    # KIND node mounts this directory (kind_config.py), so mirrors apply from
    # the first pull.
    mkdir -p /run/sregym-containerd-certs.d/docker.io
    hosts='server = "https://registry-1.docker.io"\n'
    for mirror in "${registry_mirrors[@]}"; do
        mirror_args+=("--registry-mirror=$mirror")
        hosts+="\n[host.\"$mirror\"]\n  capabilities = [\"pull\", \"resolve\"]\n"
        if [[ $mirror == http://* ]]; then
            mirror_args+=("--insecure-registry=${mirror#http://}")
            hosts+='  skip_verify = true\n'
        fi
    done
    printf '%b' "$hosts" > /run/sregym-containerd-certs.d/docker.io/hosts.toml
fi
# Optional ghcr.io mirrors (comma-separated URLs), e.g. a host registry holding
# images built locally before they are published: a digest-pinned reference
# resolves identically from either. Only KIND's containerd uses them.
IFS=, read -r -a ghcr_mirrors <<<"${SREGYM_GHCR_MIRRORS:-}"
if (( ${#ghcr_mirrors[@]} )); then
    mkdir -p /run/sregym-containerd-certs.d/ghcr.io
    hosts='server = "https://ghcr.io"\n'
    for mirror in "${ghcr_mirrors[@]}"; do
        hosts+="\n[host.\"$mirror\"]\n  capabilities = [\"pull\", \"resolve\"]\n"
        [[ $mirror == http://* ]] && hosts+='  skip_verify = true\n'
    done
    printf '%b' "$hosts" > /run/sregym-containerd-certs.d/ghcr.io/hosts.toml
fi
dockerd --host=unix:///var/run/docker.sock "${mirror_args[@]}" \
    --storage-driver="${SREGYM_DOCKER_STORAGE_DRIVER:-overlay2}" >"$daemon_log" 2>&1 &
daemon_pid=$!
ready=false
for ((i=0; i<120; i++)); do
    if docker info >/dev/null 2>&1; then
        ready=true
        break
    fi
    kill -0 "$daemon_pid" 2>/dev/null || break
    sleep 1
done
if [[ $ready != true ]]; then
    cat "$daemon_log" >&2
    echo 'Private Docker daemon failed to start; check privileged mode and cgroup support.' >&2
    exit 1
fi

case "$(uname -m)" in
    x86_64) arch=x86 ;;
    aarch64|arm64) arch=arm ;;
    *) echo 'Unsupported architecture' >&2; exit 1 ;;
esac
stage="KIND node image"
if [[ -n ${SREGYM_KIND_NODE_IMAGE:-} ]]; then
    # A prebuilt node image with SREGym's additions skips the per-run build.
    export KIND_NODE_IMAGE=$SREGYM_KIND_NODE_IMAGE
else
    # The older custom node images contain containerd 2.0.2, which can deadlock
    # while Calico initializes. Build the same udev/socat additions on a patched
    # Kubernetes 1.32 base, once per private daemon.
    setsid docker build --build-arg "KIND_NODE_IMAGE=${SREGYM_KIND_BASE_IMAGE:-kindest/node:v1.32.11}" \
        -t sregym-kind:local kind &
    child_pid=$!
    wait "$child_pid"
    child_pid=
    export KIND_NODE_IMAGE=sregym-kind:local
fi
# etcd is disposable in these per-run clusters. Keeping its small database in
# memory prevents image extraction on the shared host disk from stalling API
# writes. Application volumes still use the daemon's disk-backed storage.
if [[ ${SREGYM_ETCD_TMPFS_SIZE:-512m} != 0 ]]; then
    mkdir -p /run/sregym-etcd
    mount -t tmpfs -o "size=${SREGYM_ETCD_TMPFS_SIZE:-512m}" tmpfs /run/sregym-etcd
fi
stage="KIND cluster"
export KIND_CONFIG=/run/sregym-kind.yaml
python docker/dind/kind_config.py kind/kind-config.yaml "$KIND_CONFIG"
# Keep the existing four-node topology and Calico behavior used by SREGym.
setsid bash kind/setup_kind_cluster.sh "$arch" &
child_pid=$!
if wait "$child_pid"; then
    child_pid=
else
    status=$?
    child_pid=
    timeout 120 kind export logs "$results/kind-logs" || true
    exit "$status"
fi
touch /run/sregym-ready
stage=
setsid "$@" &
child_pid=$!
status=0
wait "$child_pid" || status=$?
child_pid=
exit "$status"
