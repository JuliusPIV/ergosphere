#!/bin/bash
# Issue #254: a tab attached when the server stops gets the ended frame
# (in process plus one real serve() child; forced orders; one port per side).
# Run by run_checks.sh; rows on stdout, exit 1 when a check fails on B.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
for side in A B; do
  dir=AB_${side}_DIR
  port=AB_PORT_${side}
  printf '%s stop_ended.sh: %s: server stop ended check\n' "$(date +%T)" "$side" >&2
  python3 -B "$HERE/stop_ended.py" run "${!dir}" "${!port}" >"$AB_OUT/stopend-$side.json" 2>"$AB_OUT/stopend-$side.err"
done
python3 -B "$HERE/stop_ended.py" summary "$AB_OUT/stopend-A.json" "$AB_OUT/stopend-B.json"
