#!/bin/bash
# Issue #134: Quit on a page whose session another Ergosphere server runs.
# Each side's page server on its own port, the holder server on the other
# side's port (both are free here).  Run by run_checks.sh; rows on stdout,
# exit 1 on a B regression.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
for side in A B; do
  dir=AB_${side}_DIR port=AB_PORT_${side} other=AB_PORT_B
  [ "$side" = B ] && other=AB_PORT_A
  rm -rf "$AB_OUT/held-$side"; mkdir -p "$AB_OUT/held-$side"
  printf '%s held_quit.sh: %s: held page check on %s (holder %s)\n' "$(date +%T)" "$side" "${!port}" "${!other}" >&2
  python3 -B "$HERE/held_quit.py" run "${!dir}" "${!port}" "${!other}" "$AB_OUT/held-$side" \
    >"$AB_OUT/held-$side.json" 2>"$AB_OUT/held-$side.err"
done
python3 -B "$HERE/held_quit.py" summary "$AB_OUT/held-A.json" "$AB_OUT/held-B.json"
