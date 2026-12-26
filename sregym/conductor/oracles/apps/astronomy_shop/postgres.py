"""Read Astronomy Shop data from the pod serving PostgreSQL."""

import subprocess

ORDER_IDS_SQL = "SELECT coalesce(json_agg(order_id), '[]') FROM accounting.\"order\""


def postgres_sql(problem, query: str, *, require_single_endpoint: bool = False) -> str:
    # Resolve the current Service endpoint, not the oldest pod matching a
    # label. A stranded old database may still be listed as Running.
    core = problem.kubectl.core_v1_api
    endpoints = core.read_namespaced_endpoints("postgresql", problem.namespace, _request_timeout=(3, 7))
    addresses = [address for subset in endpoints.subsets or [] for address in subset.addresses or []]
    if not addresses or addresses[0].target_ref is None:
        raise ValueError("PostgreSQL has no pod endpoint")
    if require_single_endpoint and len(addresses) != 1:
        raise ValueError("Cannot identify a unique PostgreSQL endpoint during rollout")
    target = addresses[0].target_ref
    pod = core.read_namespaced_pod(target.name, problem.namespace, _request_timeout=(3, 7))
    if target.kind != "Pod" or pod.metadata.uid != target.uid:
        raise ValueError("PostgreSQL endpoint identity changed")
    result = subprocess.run(
        [
            "kubectl",
            "-n",
            problem.namespace,
            "exec",
            pod.metadata.name,
            "--",
            "psql",
            "-X",
            "-U",
            "root",
            "-d",
            "otel",
            "-v",
            "ON_ERROR_STOP=1",
            "-Atc",
            query,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return result.stdout.strip()
