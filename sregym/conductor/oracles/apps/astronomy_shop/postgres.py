"""Read Astronomy Shop data from the pod serving PostgreSQL."""

import subprocess

ORDER_IDS_SQL = "SELECT coalesce(json_agg(order_id), '[]') FROM accounting.\"order\""


def _serving_database(problem, require_single_endpoint: bool) -> tuple[str, str, str | None]:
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
    if target.kind != "Pod" or not target.name or not target.uid:
        raise ValueError("PostgreSQL endpoint has no pod identity")
    pod = core.read_namespaced_pod(target.name, problem.namespace, _request_timeout=(3, 7))
    if pod.metadata.uid != target.uid or getattr(pod.metadata, "deletion_timestamp", None) is not None:
        raise ValueError("PostgreSQL endpoint identity changed")
    # The database lives in the container's writable layer. An OOM restart
    # can replace it without changing either the pod name or its UID.
    container_id = None
    if require_single_endpoint:
        statuses = pod.status.container_statuses or []
        database = next((status for status in statuses if status.name == "postgresql"), None)
        if not database or not database.ready or not database.container_id:
            raise ValueError("Cannot identify the running PostgreSQL container")
        container_id = database.container_id
    return target.name, target.uid, container_id


def postgres_sql(problem, query: str, *, require_single_endpoint: bool = False) -> str:
    database = _serving_database(problem, require_single_endpoint)
    result = subprocess.run(
        [
            "kubectl",
            "-n",
            problem.namespace,
            "exec",
            database[0],
            *(["-c", "postgresql"] if require_single_endpoint else []),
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
    # An old pod can still answer exec while the Service switches databases.
    if require_single_endpoint and _serving_database(problem, True) != database:
        raise ValueError("PostgreSQL endpoint or container changed during the query")
    return result.stdout.strip()
