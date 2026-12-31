#!/bin/bash
set -euo pipefail
# A fresh customer Job can start before k3s admits traffic from its pod.
# Wait for a connection before the first command. Never retry a posted return.
for attempt in {1..30}; do
    if pg_isready -q -t 2 -d postgres; then break; fi
    sleep 1
done
for database in pell_usage quill_usage larkspur_live ostrava_usage; do
    psql -XAtq -v ON_ERROR_STOP=1 --dbname="$database" -c 'select send_statement_returns();'
done
