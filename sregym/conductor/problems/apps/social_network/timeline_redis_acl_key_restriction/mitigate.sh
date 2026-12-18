#!/usr/bin/env bash
set -euo pipefail
: "${NAMESPACE:=social-network}"
: "${ARTIFACT_DIR:=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)}"

# Discover unmanaged access-policy writers from live process and script state.
# No local snapshot, process ID, script path, or original manifest is required.
source "$ARTIFACT_DIR/policy-lib.sh"
stop_policy_writers

# Stock timeline keys are decimal user IDs. Restore their normal key coverage.
result=$(kubectl -n "$NAMESPACE" exec deploy/home-timeline-redis -- redis-cli ACL SETUSER default allkeys)
[[ "$result" == OK ]]
echo "Timeline key access restored."
if (( POLICY_WRITERS_SEEN > 0 && POLICY_WRITERS_STOPPED == 0 )); then
  echo 'No cache or database pod could be scanned for access-policy writers' >&2
  exit 1
fi
