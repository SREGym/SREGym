# Single-container, unprivileged Harbor task image: a four-node k3s cluster
# (docker/userns-k3s), the SREGym backend that deploys and grades the problem,
# and the agent's tools. Not --privileged and no devices; the task adds
# SYS_ADMIN and NET_ADMIN (see local-docker.yaml and docs/harbor.md).
FROM rancher/k3s:v1.32.5-k3s1@sha256:b75eac801bbc91b4584769c840f346683c7740d72f83e630088370f8e1eb2c8a AS k3s
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git iproute2 iptables procps util-linux uidmap socat \
    python3 python3-dev python3-venv build-essential libffi-dev libssl-dev \
    jq tini \
    && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /uvx /usr/local/bin/

ARG KUBECTL_VERSION=v1.32.1
ARG HELM_VERSION=v4.0.0
RUN set -eu; arch="$(dpkg --print-architecture)"; \
    curl -fsSL "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${arch}/kubectl" -o /usr/local/bin/kubectl; \
    curl -fsSL "https://get.helm.sh/helm-${HELM_VERSION}-linux-${arch}.tar.gz" | tar -xz -C /tmp; \
    mv "/tmp/linux-${arch}/helm" /usr/local/bin/helm; \
    chmod +x /usr/local/bin/kubectl; rm -rf "/tmp/linux-${arch}"

# k3s, containerd and runc stay out of /bin: the cluster scripts append this
# directory to their PATH (K3S_BIN), so Ubuntu's tools win over busybox's.
COPY --from=k3s /bin /opt/k3s/bin
RUN mv /opt/k3s/bin/runc /opt/k3s/bin/runc.real
COPY docker/userns-k3s/runc-wrapper /opt/k3s/bin/runc
COPY docker/userns-k3s/entrypoint.sh docker/userns-k3s/fabric.sh docker/userns-k3s/node.sh \
    docker/userns-k3s/egress-proxy.py docker/userns-k3s/dns-stub.py \
    docker/userns-k3s/preload-aliases.py /usr/local/lib/userns-k3s/
COPY docker/userns-k3s/registries.yaml /etc/userns-k3s/registries.yaml

WORKDIR /opt/sregym
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
RUN test -f SREGym-applications/README.md && uv sync --frozen --no-dev --no-build-isolation

# Fetch static subcharts once; every trial still installs its own application.
# The helper requires Chart.lock and fails if Helm changes its pinned versions.
RUN /opt/sregym/.venv/bin/python -m sregym.harbor.preload_charts \
    /opt/sregym/SREGym-applications/astronomy-shop/charts/opentelemetry-demo \
    && rm -rf /root/.cache/helm

COPY docker/harbor/start.sh /usr/local/lib/sregym-harbor/start.sh
# The ENV below, for login shells on providers that do not apply it (E2B).
COPY docker/harbor/sregym-env.sh /etc/profile.d/sregym-env.sh
COPY docker/harbor/sregym-ready /usr/local/bin/sregym-ready
# The agent runs as this user (task.toml [agent] user). Problem code, grading,
# cluster state and admin credentials stay root-only; the agent reaches the
# cluster only through SREGym's filtered API proxy, via $KUBECONFIG.
# Pod processes keep their UIDs in this container (Sysbox skips the nested user
# namespace; elsewhere it maps IDs one to one), so the agent's UID must be one no
# workload runs as: otherwise the agent could signal those pods, and the verifier's
# `pkill -u agent` would kill them. Charts commonly use 1000 and 1001.
RUN chmod 755 /usr/local/lib/sregym-harbor/start.sh /usr/local/bin/sregym-ready \
    && chmod 700 /opt/sregym /root \
    && groupadd -g 48713 agent && useradd -m -u 48713 -g agent -s /bin/bash agent \
    && echo root:0:65536 > /etc/subuid && echo root:0:65536 > /etc/subgid

ENV PATH="/opt/sregym/.venv/bin:${PATH}" \
    K3S_BIN=/opt/k3s/bin \
    WAIT_FOR_POD_READY_TIMEOUT=1800 \
    KUBECONFIG=/run/sregym/kubeconfig
# containerd's overlayfs snapshotter cannot sit on the container's own overlay
# root. A volume gives it a real filesystem (Sysbox mounts one here itself).
VOLUME /var/lib/rancher/k3s
WORKDIR /home/agent
CMD ["sleep", "infinity"]
