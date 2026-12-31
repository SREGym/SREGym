"""The application configuration a repair is expected to hand back unchanged.

``SLOMitigationOracle`` grades what the application's users see. On its own
that lets a repair meet the SLO by rewriting the application rather than
restoring it: widening a cache's key access past what it had, replacing a
Deployment, editing configuration the incident never touched. Users cannot
tell the difference from a repair, so neither could the oracle.

``snapshot`` records the configuration the agent can see and is therefore
accountable for. The oracle takes it before the fault, again at the handover,
and once more when it grades. Anything unlike the pre-fault state at the end
is drift; the handover mark separates damage the repair failed to undo from
damage it did itself.

Objects the API proxy hides are left out: the agent cannot read them, so it
cannot be charged for them. That is also what keeps the workload generator out,
whose ConfigMap and Job are rewritten every run and which
``sregym/chaos/protected.py`` grades separately.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Sequence

from sregym.chaos.protected import kubectl_json
from sregym.service.agent_visibility_policy import HIDDEN_LABELS, HIDDEN_NAMESPACES, is_hidden_resource


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _visible(objects: list[dict]) -> list[dict]:
    return [obj for obj in objects if not is_hidden_resource(obj, HIDDEN_NAMESPACES, HIDDEN_LABELS)]


def redis_acl(namespace: str, deployment: str) -> list[str]:
    """The cache's access policy, which lives in server memory and in no manifest.

    A fault that rewrites it leaves every Kubernetes object untouched, and so
    does a repair that rewrites it differently from how it was found.
    """
    out = subprocess.run(
        ["kubectl", "-n", namespace, "exec", f"deploy/{deployment}", "--", "redis-cli", "--raw", "ACL", "LIST"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    out.check_returncode()
    return sorted(line.strip() for line in out.stdout.splitlines() if line.strip())


def snapshot(namespace: str, redis_deployments: Sequence[str] = ()) -> dict[str, str]:
    """Return {object key: sha256 of the state a repair must restore}."""
    state: dict[str, str] = {}
    for obj in _visible(kubectl_json(["get", "configmaps", "-n", namespace]).get("items", [])):
        state[f"ConfigMap/{obj['metadata']['name']}"] = _digest(obj.get("data"))
    for obj in _visible(kubectl_json(["get", "deployments", "-n", namespace]).get("items", [])):
        # The pod template's own metadata is excluded: `kubectl rollout restart`
        # writes a timestamp there, and restarting a Deployment is not drift.
        pod_spec = ((obj.get("spec") or {}).get("template") or {}).get("spec")
        state[f"Deployment/{obj['metadata']['name']}/pod"] = _digest(pod_spec)
    for deployment in redis_deployments:
        state[f"RedisACL/{deployment}"] = _digest(redis_acl(namespace, deployment))
    return state


def drift(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Every key whose state is not what it was, including ones added or removed."""
    return sorted(key for key in set(before) | set(after) if before.get(key) != after.get(key))
