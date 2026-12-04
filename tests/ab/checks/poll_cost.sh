#!/bin/bash
# Issue #42: unchanged polls reuse one /proc pass and still see a grok start
# and quit, on each side's port again (its server has stopped).  Run by
# run_checks.sh; rows on stdout, exit 1 when a side could not run or B fails.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
for side in A B; do
  dir=AB_${side}_DIR port=AB_PORT_${side}
  rm -rf "$AB_OUT/poll-$side"; mkdir -p "$AB_OUT/poll-$side"
  printf '%s poll_cost.sh: %s: poll cost check on %s\n' "$(date +%T)" "$side" "${!port}" >&2
  python3 -B "$HERE/poll_cost.py" run "${!dir}" "${!port}" "$AB_OUT/poll-$side" >"$AB_OUT/poll-$side.json" 2>"$AB_OUT/poll-$side.err"
done
python3 -B "$HERE/poll_cost.py" summary "$AB_OUT/poll-A.json" "$AB_OUT/poll-B.json"
