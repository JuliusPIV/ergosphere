#!/bin/bash
# Issue #227: no write, resize or read reaches the master's number after its
# close (in process, unrelated file planted at the old number).  Run by
# run_checks.sh; rows on stdout, exit 1 when a check fails on B.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
for side in A B; do
  dir=AB_${side}_DIR
  printf '%s master_use.sh: %s: master use check\n' "$(date +%T)" "$side" >&2
  python3 -B "$HERE/master_use.py" run "${!dir}" >"$AB_OUT/muse-$side.json" 2>"$AB_OUT/muse-$side.err"
done
python3 -B "$HERE/master_use.py" summary "$AB_OUT/muse-A.json" "$AB_OUT/muse-B.json"
