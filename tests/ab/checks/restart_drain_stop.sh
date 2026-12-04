#!/bin/bash
# Issue #96: SIGTERM while a Settings restart waits on a blocked log must stop
# the server, on each side's port again (its server has stopped).  Run by
# run_checks.sh; rows on stdout, exit 1 when a check fails on B.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
for side in A B; do
  dir=AB_${side}_DIR port=AB_PORT_${side}
  printf '%s restart_drain_stop.sh: %s: stop during restart drain on %s\n' "$(date +%T)" "$side" "${!port}" >&2
  rm -rf "$AB_OUT/rdstop-$side"
  python3 -B "$HERE/restart_drain_stop.py" run "${!dir}" "${!port}" "$AB_OUT/rdstop-$side" \
    >"$AB_OUT/rdstop-$side.json" 2>"$AB_OUT/rdstop-$side.err"
done
python3 -B "$HERE/restart_drain_stop.py" summary "$AB_OUT/rdstop-A.json" "$AB_OUT/rdstop-B.json"
