#!/bin/bash
# Issue #252: an attach to a grok that has drawn nothing yet sets the page's
# size with no one-row bump, so a grok still starting reads the page's size.
# Runs this tree's tests/attach_start_size_test.py against each side's
# ergosphere.py (order forced by a FIFO and a resize hook, no browser).  Run by
# run_checks.sh; rows on stdout, exit 1 when a case fails on B.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TEST="$HERE/attach_start_size_test.py"
for side in A B; do
  dir=AB_${side}_DIR
  printf '%s attach_start_size.sh: %s: attach size check\n' "$(date +%T)" "$side" >&2
  timeout 120 python3 -B "$TEST" "${!dir}" >"$AB_OUT/attach-size-$side.out" 2>"$AB_OUT/attach-size-$side.err"
done
rc=0
printf '%-10s %-34s %-34s\n' case A B
for name in fresh "new size" replayed; do
  row=()
  for side in A B; do
    out="$AB_OUT/attach-size-$side.out"
    read_size=$(grep "^$name: " "$out" | sed 's/.*stand-in read /read /')
    if [ -z "$read_size" ]; then v="no result"
    elif grep -q "^FAIL: $name:" "$out"; then v="fail ($read_size)"
    else v="pass ($read_size)"; fi
    row+=("$v")
    [ "$side" = B ] && [ "${v%% *}" != pass ] && rc=1
  done
  printf '%-10s %-34s %-34s\n' "$name" "${row[0]}" "${row[1]}"
done
exit $rc
