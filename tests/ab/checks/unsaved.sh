#!/bin/bash
# Issue #44: a new session whose grok exits before it saved, on each side's
# port again (its server has stopped).  Run by run_checks.sh; rows on stdout,
# exit 1 when a check fails on B or the browser checks broke on B.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
for side in A B; do
  dir=AB_${side}_DIR port=AB_PORT_${side}
  rm -rf "$AB_OUT/unsaved-$side"; mkdir -p "$AB_OUT/unsaved-$side"
  printf '%s unsaved.sh: %s: unsaved session check on %s\n' "$(date +%T)" "$side" "${!port}" >&2
  python3 -B "$HERE/unsaved.py" run "${!dir}" "${!port}" "$AB_OUT/unsaved-$side" >"$AB_OUT/unsaved-$side.json" 2>"$AB_OUT/unsaved-$side.err"
done
python3 -B "$HERE/unsaved.py" summary "$AB_OUT/unsaved-A.json" "$AB_OUT/unsaved-B.json"
