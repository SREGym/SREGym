#!/usr/bin/env bash
# Runs inside a cache or database pod: end any unmanaged access-policy writer
# and remove its working files. A pod that holds none is left untouched.
set -euo pipefail
declare -A groups=() scripts=()
for proc in /proc/[0-9]*/cmdline; do
  [[ -r "$proc" ]] || continue
  argv=()
  mapfile -d '' -t argv < "$proc" || continue
  [[ ${#argv[@]} -ge 2 ]] || continue
  case ${argv[0]} in *bash|*sh) ;; *) continue ;; esac
  for candidate in "${argv[@]:1}"; do
    [[ "$candidate" == /*.sh && -f "$candidate" ]] || continue
    content=$(cat "$candidate" 2>/dev/null) || continue
    [[ "$content" == *home-timeline-redis* && "$content" == *'ACL SETUSER'* && "$content" == *resetkeys* ]] || continue
    pid=${proc#/proc/}; pid=${pid%/cmdline}
    [[ "$pid" != 1 && "$pid" != "$BASHPID" ]] || continue
    [[ -r /proc/$pid/stat ]] || continue
    stat=$(cat "/proc/$pid/stat" 2>/dev/null) || continue
    read -r status parent group rest <<< "${stat##*) }"
    [[ "$group" =~ ^[0-9]+$ && "$group" -gt 1 ]] || continue
    groups[$group]=1
    scripts[$candidate]=1
  done
done
for group in "${!groups[@]}"; do
  kill -TERM -- "-$group" 2>/dev/null || :
  # Terminate children as well, including a pending promotion delay.
  kill -KILL -- "-$group" 2>/dev/null || :
done
for candidate in "${!scripts[@]}"; do
  base=${candidate%.sh}
  rm -f "$candidate" "$base.pid" "$base.log" "$base.ready"
done
