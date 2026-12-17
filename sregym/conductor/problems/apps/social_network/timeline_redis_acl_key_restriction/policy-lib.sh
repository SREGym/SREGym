#!/usr/bin/env bash

# Stop the access-policy writers in every cache or database pod that can be
# reached. The image filter spans a dozen pods, and the restore that actually
# repairs the application runs afterwards, so one pod that is mid-rollout or
# whose image carries no shell must not abort the caller.
# POLICY_WRITERS_SEEN counts the pods scanned, POLICY_WRITERS_STOPPED the pods
# that answered.
stop_policy_writers() {
  local pod pod_json stopped=0
  local -a pods=() refused=()
  # Read the pods first, so that an unreadable namespace fails here rather than
  # looking like a namespace with no cache pods in it.
  pod_json=$(kubectl -n "$NAMESPACE" get pods -o json)
  mapfile -t pods < <(printf '%s' "$pod_json" | python3 -c '
import json,sys
for p in json.load(sys.stdin)["items"]:
    if p["status"].get("phase")=="Running" and any(any(t in c["image"] for t in ("redis", "mongo")) for c in p["spec"]["containers"]):
        print(p["metadata"]["name"])
')
  for pod in "${pods[@]}"; do
    [[ -n "$pod" ]] || continue
    if kubectl -n "$NAMESPACE" exec -i "$pod" -- bash -s < "$ARTIFACT_DIR/stop_policy.sh"; then
      stopped=$((stopped + 1))
    else
      refused+=("$pod")
    fi
  done
  if (( ${#refused[@]} )); then
    printf 'Could not scan for access-policy writers in: %s\n' "${refused[*]}" >&2
  fi
  POLICY_WRITERS_SEEN=${#pods[@]}
  POLICY_WRITERS_STOPPED=$stopped
}
