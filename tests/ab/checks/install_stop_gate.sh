#!/bin/bash
# A/B check for issue #246: the installer stops an idle server and it must
# exit, never re-exec: (late) the installer held after the server agreed, then
# a launch; (legacy) an older server without stop that re-execs after SIGTERM.
# Runs the B tree's tests/install_stop_gate_test.sh once per side, with that
# side's install.sh and that side's ergosphere.py as the packages, on that
# side's port.  Rows on stdout; exit 1 when a case fails on B.
# Needs AB_A_DIR, AB_B_DIR, AB_PORT_A, AB_PORT_B, AB_OUT (see run.sh).
set -u
w="$AB_OUT/stop-gate"
rm -rf "$w"; mkdir -p "$w" || exit 2
log() { printf '%s install_stop_gate.sh: %s\n' "$(date +%T)" "$*" >&2; }
declare -A res
for side in A B; do
  dir=AB_${side}_DIR port=AB_PORT_${side}
  log "$side: ${!dir} on port ${!port}"
  ERGOSPHERE_TEST_PORT=${!port} ERGOSPHERE_TEST_INSTALLER="${!dir}/install.sh" ERGOSPHERE_TEST_CODE="${!dir}" TMPDIR="$w" \
    bash "$AB_B_DIR/tests/install_stop_gate_test.sh" >"$w/$side.log" 2>&1
  for c in late legacy; do
    line=$(grep -m1 -E "^(ok|FAIL): +$c:" "$w/$side.log")
    case "$line" in
      ok*) res[$side.$c]="PASS" ;;
      FAIL*) res[$side.$c]="FAIL ${line#*: }" ;;
      *) res[$side.$c]="FAIL not run" ;;
    esac
  done
done

echo "Issue #246: installer stop of an idle server (each side's install.sh and ergosphere.py; logs in stop-gate/)"
printf '%-8s %-60s %-60s\n' case A B
bfail=()
for c in late legacy; do
  a=${res[A.$c]} b=${res[B.$c]}
  printf '%-8s %-60s %-60s\n' "$c" "${a:0:60}" "${b:0:60}"
  [[ "$b" == PASS* ]] || bfail+=("$c")
done
if [ ${#bfail[@]} -gt 0 ]; then echo "STOP GATE FAILURE on B: ${bfail[*]}"; exit 1; fi
exit 0
