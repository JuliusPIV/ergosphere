#!/bin/bash
# Issue #106: a Settings restart with the config file deleted must report the
# port the restarted server listens on, on each side's port again (its server
# has stopped).  Run by run_checks.sh; rows on stdout, exit 1 when B fails.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
for side in A B; do
  dir=AB_${side}_DIR port=AB_PORT_${side}
  printf '%s restart_missing_config.sh: %s: restart with no config file on %s\n' "$(date +%T)" "$side" "${!port}" >&2
  rm -rf "$AB_OUT/rmconf-$side"
  mkdir -p "$AB_OUT/rmconf-$side"
  python3 -B "$HERE/restart_missing_config.py" run "${!dir}" "${!port}" "$AB_OUT/rmconf-$side" \
    >"$AB_OUT/rmconf-$side.json" 2>"$AB_OUT/rmconf-$side.err"
done
python3 -B "$HERE/restart_missing_config.py" summary "$AB_OUT/rmconf-A.json" "$AB_OUT/rmconf-B.json"
