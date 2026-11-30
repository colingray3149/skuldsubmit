#!/usr/bin/env bash
# Source: skuld2 (private repo) tools/nozzle/run_queue.sh at 6b7e8b9, verbatim.
# Shows: one queue worker for the plume sweep (several started with systemd-run).
# run_queue.sh <queue.tsv> <outdir> <ranks>: one worker; claims the next unclaimed line (flock) and runs it, until empty
set -euo pipefail
q=$(realpath "$1") out=$(realpath -m "$2") ranks=$3
here=$(dirname "$(realpath "$0")")
while true; do
  line=$(flock "$q.lock" bash -c "awk -F'\t' 'NR==FNR{d[\$1];next} !(\$1 in d){print; exit}' '$q.claimed' '$q' | tee -a '$q.claimed'" 2>/dev/null || true)
  [ -z "$line" ] && break
  rid=${line%%$'\t'*}; params=${line#*$'\t'}
  echo "$(date +%T) $(hostname) start $rid $params"
  # shellcheck disable=SC2086
  "$here/run_case.sh" "$out" "$rid" "$ranks" $params 2>&1 | sed "s/^/$(date +%T) $rid /" || true
done
