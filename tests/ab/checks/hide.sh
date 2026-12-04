#!/bin/bash
# Issue #208: Hide and Unhide a session whose folder was deleted, on each
# side's port again (its server has stopped).  Run by run_checks.sh; rows on
# stdout, exit 1 when a check fails on B or did not run.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
for side in A B; do
  dir=AB_${side}_DIR port=AB_PORT_${side}
  rm -rf "$AB_OUT/hide-$side"; mkdir -p "$AB_OUT/hide-$side"
  printf '%s hide.sh: %s: hide check on %s\n' "$(date +%T)" "$side" "${!port}" >&2
  python3 -B "$HERE/hide.py" run "${!dir}" "${!port}" "$AB_OUT/hide-$side" >"$AB_OUT/hide-$side.json" 2>"$AB_OUT/hide-$side.err"
done
python3 -B "$HERE/hide.py" summary "$AB_OUT/hide-A.json" "$AB_OUT/hide-B.json"
