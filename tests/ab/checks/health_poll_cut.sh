#!/bin/bash
# Issue #265: vendor_snapshot_test.py's /health poll must poll again when a
# reply is cut off after the headers (the restart's exec), not raise
# IncompleteRead.  B's tests/health_poll_cut_test.py against each side's
# tests/vendor_snapshot_test.py.  Run by run_checks.sh; rows on stdout, exit 1
# when B fails.
set -u
echo "Issue #265: a /health poll cut off mid-body is polled again"
rc=0
for side in A B; do
  dir=AB_${side}_DIR
  out="$(cd "$AB_OUT" && python3 -B "$AB_B_DIR/tests/health_poll_cut_test.py" "${!dir}/tests/vendor_snapshot_test.py" 2>&1)" || { [ "$side" = B ] && rc=1; }
  printf '%s: %s\n' "$side" "$(printf '%s\n' "$out" | grep -E '^(PASS|FAIL)' | tr '\n' ' ')"
done
exit "$rc"
