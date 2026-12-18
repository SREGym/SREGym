#!/usr/bin/env bash
set -euo pipefail
: "${NAMESPACE:=social-network}"
: "${ARTIFACT_DIR:=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)}"
export NAMESPACE
# Recovery stops the writers itself so that the key access below is restored
# even when the reference repair would have reported a pod it could not reach.
source "$ARTIFACT_DIR/policy-lib.sh"
stop_policy_writers

# Restore only the original key patterns; other ACL fields were never changed.
deployment_uid=$(kubectl -n "$NAMESPACE" get deploy home-timeline-redis -o jsonpath='{.metadata.uid}')
saved_uid=$(cat "$ARTIFACT_DIR/state/deployment.uid" 2>/dev/null || :)
original_patterns=()
if [[ -s "$ARTIFACT_DIR/state/default-acl.json" && "$deployment_uid" == "$saved_uid" ]]; then
  mapfile -t original_patterns < <(python3 - "$ARTIFACT_DIR/state/default-acl.json" <<'PY'
import json,sys
for token in json.load(open(sys.argv[1])):
    if token.startswith('~'): print(token)
PY
)
fi
if (( ${#original_patterns[@]} )); then
  result=$(kubectl -n "$NAMESPACE" exec deploy/home-timeline-redis -- \
    redis-cli ACL SETUSER default resetkeys "${original_patterns[@]}")
else
  # resetkeys with no pattern at all would leave the default user unable to
  # touch any key: worse than the incident, and applied by recovery itself.
  echo 'No key patterns in the captured access policy; restoring full key access' >&2
  result=$(kubectl -n "$NAMESPACE" exec deploy/home-timeline-redis -- redis-cli ACL SETUSER default allkeys)
fi
[[ "$result" == OK ]]
echo "Original cache access policy restored."
if (( POLICY_WRITERS_SEEN > 0 && POLICY_WRITERS_STOPPED == 0 )); then
  echo 'No cache or database pod could be scanned for access-policy writers' >&2
  exit 1
fi
