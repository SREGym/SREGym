"""Behavior and durable-data checks that complement traffic measurements."""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import re
import subprocess
import time
import urllib.parse
from abc import ABC, abstractmethod
from collections import Counter
from dataclasses import dataclass, field

# The shell hashes each record, so kubectl exec returns ~33 bytes per record instead of the record.
_FINGERPRINT_SCRIPT = """
function sorted(key, value) {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return value;
  var out = {};
  Object.keys(value).sort().forEach(function (k) { out[k] = value[k]; });
  return out;
}
var hashes = [];
db.getCollection(COLLECTION).find({}, {_id: 0, password: 0, salt: 0}).forEach(function (doc) {
  hashes.push(hex_md5(JSON.stringify(doc, sorted)));
});
print(hashes.join("\\n"));
print(hashes.length);
"""

# One round trip per store: every sorted set's cardinality, then their count so
# a cut-off exec cannot read as an empty keyspace.
_KEYSPACE_SCRIPT = """
local out = {}
for _, key in ipairs(redis.call('KEYS', '*')) do
  if redis.call('TYPE', key)['ok'] == 'zset' then
    out[#out + 1] = redis.call('ZCARD', key) .. ' ' .. key
  end
end
out[#out + 1] = #out
return table.concat(out, '\\n')
"""


class KubectlError(subprocess.CalledProcessError):
    def __str__(self) -> str:
        stderr = self.stderr.decode(errors="replace") if isinstance(self.stderr, bytes) else self.stderr or ""
        return f"{super().__str__()} stderr: {stderr.strip()[-1000:]}"


@dataclass(frozen=True)
class RecoveryCheckResult:
    reason: str | None = None
    detail: dict = field(default_factory=dict)

    @property
    def success(self) -> bool:
        return self.reason is None


class _HttpResponseBuffer:
    def __init__(self, response: str):
        self.response = response.encode()

    def makefile(self, mode: str):
        return io.BytesIO(self.response)


class ApplicationRecoveryCheck(ABC):
    """Preserve baseline records without fixing pod identities or database IDs."""

    collections: dict[str, tuple[str, str, str]]
    # Collections verify_requests receives as full rows; keep them small.
    verify_collections: tuple[str, ...] = ()
    # Redis stores the application cannot rebuild, as {name: workload}. These
    # hold records that only ever grow under traffic, so losing one is data
    # loss that a fresh write would still appear to recover from.
    keyspaces: dict[str, str] = {}

    def __init__(self, app):
        self.namespace = app.namespace
        self.frontend_service = app.frontend_service
        self.frontend_port = app.frontend_port
        self.workload_job = getattr(getattr(app, "wrk", None), "job_name", "wrk2-job")
        self._probe_pod: str | None = None
        self.baseline: dict[str, Counter] | None = None
        self.keyspace_baseline: dict[str, Counter] | None = None

    def _kubectl(self, *args: str) -> str:
        result = subprocess.run(["kubectl", "-n", self.namespace, *args], capture_output=True, timeout=60)
        if result.returncode:
            raise KubectlError(result.returncode, result.args, result.stdout, result.stderr)
        return result.stdout.decode()

    def _retry_read(self, name: str, command: list[str], parse):
        """Run a read-only query, retrying failed or cut-off output since reads are idempotent."""
        for attempt in range(3):
            try:
                return parse(self._kubectl(*command))
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as error:
                if attempt == 2:
                    raise
                print(f"[SLO] reading {name} failed, retrying: {type(error).__name__}: {error}")
                time.sleep(5)

    def _read(self, name: str, script: str, parse):
        """Run a read-only mongo script in the collection's own database."""
        service, database, _ = self.collections[name]
        command = ["exec", f"service/{service}", "--", "mongo", "--quiet", database, "--eval", script]
        return self._retry_read(name, command, parse)

    def read_collection(self, name: str, query: dict | None = None) -> list[dict]:
        collection = self.collections[name][2]
        # Internal MongoDB IDs and login secrets are not public record identity.
        script = (
            f"print(JSON.stringify(db.getCollection({json.dumps(collection)}).find("
            f"{json.dumps(query or {})},{{_id:0,password:0,salt:0}}).toArray()));"
        )

        def parse(output: str) -> list[dict]:
            rows = json.loads(output)
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError(f"Invalid application records in {name}")
            return rows

        return self._read(name, script, parse)

    def read_fingerprints(self, name: str) -> Counter:
        script = f"var COLLECTION = {json.dumps(self.collections[name][2])};{_FINGERPRINT_SCRIPT}"

        def parse(output: str) -> Counter:
            *hashes, count = output.split() or [""]
            # The trailing count rejects output that stopped early. Without its newline, a cut a few
            # characters into a hash line could be read as the count.
            if (
                not output.endswith("\n")
                or count != str(len(hashes))
                or not all(re.fullmatch(r"[0-9a-f]{32}", value) for value in hashes)
            ):
                raise ValueError(f"Invalid application records in {name}")
            return Counter(hashes)

        return self._read(name, script, parse)

    def read_keyspace(self, name: str) -> Counter:
        """Every sorted set in one Redis store, with its number of entries."""
        command = ["exec", f"deploy/{self.keyspaces[name]}", "--", "redis-cli", "--raw", "EVAL", _KEYSPACE_SCRIPT, "0"]

        def parse(output: str) -> Counter:
            # The trailing count rejects output that stopped early, which would
            # otherwise read as a store that legitimately holds fewer records.
            if not output.endswith("\n"):
                raise ValueError(f"Invalid application records in {name}")
            *entries, count = output[:-1].split("\n")
            if count != str(len(entries)):
                raise ValueError(f"Invalid application records in {name}")
            sizes: Counter = Counter()
            for entry in entries:
                size, _, key = entry.partition(" ")
                if not size.isdigit() or not key:
                    raise ValueError(f"Invalid application records in {name}")
                # SCAN-free enumeration cannot repeat a key, but keep the
                # largest reading if Redis ever does report one twice.
                sizes[key] = max(sizes[key], int(size))
            return sizes

        return self._retry_read(name, command, parse)

    def lost_keyspace_records(self) -> dict[str, dict]:
        """Baseline records missing from each unrebuildable store, by store."""
        lost = {}
        for name, before in (self.keyspace_baseline or {}).items():
            current = self.read_keyspace(name)
            shrunk = {key: [size, current.get(key, 0)] for key, size in before.items() if current.get(key, 0) < size}
            if shrunk:
                lost[name] = {
                    "keys": len(shrunk),
                    "baseline_keys": len(before),
                    "examples": dict(sorted(shrunk.items())[:5]),
                }
        return lost

    @contextlib.contextmanager
    def frontend(self):
        """Use the protected workload's network path through the actual Service."""
        job = json.loads(self._kubectl("get", "job", self.workload_job, "-o", "json"))
        pods = json.loads(self._kubectl("get", "pods", "-l", f"job-name={self.workload_job}", "-o", "json"))
        for pod in pods["items"]:
            owners = pod["metadata"].get("ownerReferences", [])
            if (
                not pod["metadata"].get("deletionTimestamp")
                and pod.get("status", {}).get("phase") == "Running"
                and any(owner.get("kind") == "Job" and owner.get("uid") == job["metadata"]["uid"] for owner in owners)
            ):
                self._probe_pod = pod["metadata"]["name"]
                break
        if self._probe_pod is None:
            raise RuntimeError("No running pod belongs to the protected workload Job")
        try:
            yield f"http://{self.frontend_service}:{self.frontend_port}"
        finally:
            self._probe_pod = None

    def request(self, base: str, path: str, params: dict, *, post: bool = False) -> str:
        if self._probe_pod is None:
            raise RuntimeError("Application request requires a workload probe context")
        encoded = urllib.parse.urlencode(params)
        endpoint = urllib.parse.urlsplit(base)
        body = encoded if post else ""
        target = path + ("" if post else "?" + encoded)
        payload = (
            f"{'POST' if post else 'GET'} {target} HTTP/1.0\r\nHost: {endpoint.netloc}\r\n"
            "Connection: close\r\nAccept-Encoding: identity\r\nContent-Type: application/x-www-form-urlencoded\r\n"
            f"Content-Length: {len(body.encode())}\r\n\r\n{body}"
        )
        # The published wrk2 image already contains Bash and coreutils, but no
        # HTTP client. Tunnel bytes through its socket and use Python's parser.
        raw = self._kubectl(
            "exec",
            self._probe_pod,
            "--",
            "timeout",
            "15",
            "bash",
            "-c",
            'exec 3<>"/dev/tcp/$1/$2"; printf "%s" "$3" >&3; cat <&3',
            "application-probe",
            endpoint.hostname,
            str(endpoint.port),
            payload,
        )
        response = http.client.HTTPResponse(_HttpResponseBuffer(raw))
        response.begin()
        if response.status != 200:
            raise ValueError(f"Application request returned HTTP {response.status}")
        return response.read().decode()

    def capture_baseline(self) -> None:
        records = {name: self.read_collection(name) for name in self.verify_collections}
        with self.frontend() as url:
            self._verify_with_retry(url, records)
        # A healthy fresh app can have no posts yet. Include the probe's real
        # write in the baseline rather than rejecting an empty initial store.
        self.baseline = {name: self.read_fingerprints(name) for name in self.collections}
        self.keyspace_baseline = {name: self.read_keyspace(name) for name in self.keyspaces}

    def evaluate(self) -> RecoveryCheckResult:
        if self.baseline is None:
            raise RuntimeError("Application recovery check has no pre-fault baseline")
        current = {name: self.read_fingerprints(name) for name in self.collections}
        missing = {name: sum((before - current[name]).values()) for name, before in self.baseline.items()}
        if any(missing.values()):
            return RecoveryCheckResult("application_data_changed", {"missing_or_changed": missing})
        # Traffic keeps adding to these stores throughout the episode, so only
        # a record that was there before the fault and is gone now is loss.
        lost = self.lost_keyspace_records()
        if lost:
            return RecoveryCheckResult("application_data_changed", {"lost_records": lost})
        residue = self.verify_cluster()
        if residue is not None:
            return RecoveryCheckResult("fault_still_present", residue)
        records = {name: self.read_collection(name) for name in self.verify_collections}
        try:
            with self.frontend() as url:
                self._verify_with_retry(url, records)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            return RecoveryCheckResult("application_response_invalid", {"error": str(error)})
        return RecoveryCheckResult(
            detail={"preserved_records": {name: sum(rows.values()) for name, rows in self.baseline.items()}}
        )

    def _verify_with_retry(self, url: str, records: dict[str, list[dict]]) -> None:
        # Retry the whole transaction with fresh identities. Retrying only its
        # write can duplicate an operation whose response was lost.
        for attempt in range(3):
            try:
                self.verify_requests(url, records)
                return
            except (ValueError, TypeError, KeyError, AttributeError):
                if attempt == 2:
                    raise
                time.sleep(1)

    def verify_cluster(self) -> dict | None:
        """Positive evidence that an injected wrong state is still in the cluster.

        An SLO threshold measures how much breakage is left, not whether the
        broken state is gone, so a fault whose remaining effect falls inside
        the error budget passes on traffic alone. Return detail when a repaired
        application's own invariants are broken, or None. Applications without
        such an invariant keep the default.
        """
        return None

    @abstractmethod
    def verify_requests(self, url: str, records: dict[str, list[dict]]) -> None:
        """Require real application reads and a fresh persistent write."""
