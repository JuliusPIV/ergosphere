#!/bin/bash
# Issue #251: ab.py summary on side folders where a check is reported as
# {"ok": true} (no "value") must print its table and fail naming the check,
# not crash with a traceback.  Runs each tree's own ab.py on the same folders
# (no server, no browser); B passes when it exits 1 with a BROKEN CHECK line
# and no traceback.  Run by run_checks.sh.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
work="$AB_OUT/summary_malformed"
mkdir -p "$work" || exit 2
python3 -B - "$HERE" "$work" <<'EOF' || exit 2
import json, os, sys
sys.path.insert(0, sys.argv[1])
import ab

checks = {n: {"ok": True, "value": "ok"} for n in ab.all_checks()}
checks["wheel_scroll"] = {"ok": True}
for label in ("A", "B"):
    d = os.path.join(sys.argv[2], label)
    os.makedirs(d, exist_ok=True)
    page = {n: v for n, v in checks.items() if n not in ab.HTTP_CHECKS}
    http = {n: v for n, v in checks.items() if n in ab.HTTP_CHECKS and n != "vendor_listed"}
    json.dump({"checks": {"vendor_listed": checks["vendor_listed"]}}, open(os.path.join(d, "vendor.json"), "w"))
    json.dump({"checks": http, "info": {}}, open(os.path.join(d, "http.json"), "w"))
    json.dump({"browser": "x", "checks": page}, open(os.path.join(d, "browser.json"), "w"))
EOF
echo 'Issue #251: ab.py summary with wheel_scroll reported as {"ok": true}'
brc=1
for side in A B; do
  dir="AB_${side}_DIR"
  rc=0
  python3 -B "${!dir}/tests/ab/ab.py" summary "$work/A" "$work/B" >"$work/$side.out" 2>&1 || rc=$?
  if grep -q '^Traceback' "$work/$side.out"; then
    what="traceback: $(grep -E '^[A-Za-z]+Error' "$work/$side.out" | tail -1)"
  elif grep -q '^BROKEN CHECK:.*wheel_scroll' "$work/$side.out"; then
    what="table printed, BROKEN CHECK names wheel_scroll"
    [ "$side" = B ] && [ "$rc" -eq 1 ] && brc=0
  else
    what="no traceback, no line naming wheel_scroll"
  fi
  echo "$side: exit $rc, $what"
done
[ "$brc" -eq 0 ] && echo "B: PASS" || echo "B: FAIL"
exit "$brc"
