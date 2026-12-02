#!/bin/bash
# Issue #199: an upgrade over a pre-#97 install.  The old installer is each
# side's install.sh without the #97 skip line and the #199 removal step; then
# that side's install.sh reruns over it and must leave none of the developer
# files a pre-#97 release shipped.  Same package on both sides: the B tree with
# its developer files, served from 127.0.0.1, throwaway HOME, each side's port.
# Counted: files whose sha256 and path are in B's OLD_DEV_FILES (the rest of
# the B tree's developer files were never shipped by an old installer and
# stay, #199 r3-1).  install.sh is not counted: the upgrade keeps it (#199
# r2-1, a copy the user made cannot be told from an old installer's).
# Run by run_checks.sh; rows on stdout, exit 1 when any check fails on B.
set -u
w="$AB_OUT/upgrade-dev-files"
rm -rf "$w"; mkdir -p "$w/www" "$w/pkg" "$w/bin" || exit 2
log() { printf '%s install_upgrade_dev_files.sh: %s\n' "$(date +%T)" "$*" >&2; }

# A tar of the B tree, not git archive: the A/B trees need not be git checkouts.
tar -c -C "$AB_B_DIR" --exclude=.git --exclude=__pycache__ --transform 's|^\.|ergosphere-ab|' . |
  tar -x -C "$w/pkg" || exit 2
tar -czf "$w/www/src.tar.gz" -C "$w/pkg" ergosphere-ab || exit 2
printf '#!/bin/sh\necho "grok 0.0.0-test"\n' >"$w/bin/grok"; chmod +x "$w/bin/grok"
python3 -I -c '
import functools, http.server, sys
h = functools.partial(http.server.SimpleHTTPRequestHandler, directory=sys.argv[1])
h.log_message = lambda *a: None
s = http.server.HTTPServer(("127.0.0.1", 0), h)
open(sys.argv[2], "w").write(str(s.server_address[1]))
s.serve_forever()' "$w/www" "$w/www.port" </dev/null >/dev/null 2>&1 &
www_pid=$!
trap 'kill "$www_pid" 2>/dev/null' EXIT
for _ in $(seq 100); do [ -s "$w/www.port" ] && break; sleep 0.1; done
[ -s "$w/www.port" ] || { log "package server did not start"; exit 2; }
url="http://127.0.0.1:$(cat "$w/www.port")/src.tar.gz"

oldset=$(sed -n "/^OLD_DEV_FILES='/,/^'\$/p" "$AB_B_DIR/install.sh" | sed '1d;$d')
[ -n "$oldset" ] || { log "no OLD_DEV_FILES table in B's install.sh"; exit 2; }
field() { sed -n "s/^  $1: *//p" <<<"$2" | head -n 1; }
declare -A res
upgrade_side() { # side code-dir port
  local side=$1 code=$2 port=$3 h="$w/$1" out pid before left cfg
  mkdir -p "$h"
  # The skip line is is_dev_file's match (#197); without it nothing is skipped.
  # shellcheck disable=SC2016  # $1 is text to match, not to expand
  sed -e '/case "$1" in tests\/\*|docs\/\*|\.git\*|\.ghflow\*|install\.sh) return 0 ;; esac/d' \
    -e '/^  remove_dev_files$/d' "$code/install.sh" >"$h/old-install.sh"
  if grep -q 'install.sh) return 0 ;; esac' "$h/old-install.sh"; then
    res[$side.upgrade]="FAIL could not build the old installer"; return
  fi
  run() {
    env -u ERGOSPHERE_PORT -u ERGOSPHERE_CONFIG HOME="$h" PATH="$w/bin:$PATH" TMPDIR="$w" \
      ERGOSPHERE_INSTALL_SOURCE_URL="$url" setsid -w bash "$1" --auto --dir "$h/app" --port "$port" </dev/null 2>&1
  }
  devcount() {
    (cd "$h/app" && find . -type f | sed 's|^\./||' | grep -E '^(tests/|docs/|\.git|\.ghflow)' |
      while IFS= read -r f; do printf '%s %s\n' "$(sha256sum <"$f" | cut -d' ' -f1)" "$f"; done) |
      grep -cxF -f <(printf '%s\n' "$oldset")
  }
  log "$side: upgrade over a pre-#97 install on port $port"
  out=$(run "$h/old-install.sh"); printf '%s\n' "$out" >"$h/old.log"
  pid=$(field pid "$out")
  if [ -z "$pid" ] || [ ! -f "$h/app/ergosphere.json" ]; then
    res[$side.upgrade]="FAIL old installer did not finish"
    [ -n "$pid" ] && kill "$pid" 2>/dev/null
    return
  fi
  # A real pre-#97 install holds that release's .ghflow.conf; the tree's own
  # changes with main (#197), so put v0.1.0's in place as the evidence.
  printf '%s\n' 'BASE=main' \
    "TEST_CMD=python3 -B -c 'import ast,sys; [ast.parse(open(f).read()) for f in sys.argv[1:]]' ergosphere.py && bash -n install.sh" \
    >"$h/app/.ghflow.conf"
  before=$(devcount)
  cfg=$(sha256sum <"$h/app/ergosphere.json")
  out=$(run "$code/install.sh"); printf '%s\n' "$out" >"$h/upgrade.log"
  left=$(devcount)
  if [ "$before" -eq 0 ]; then res[$side.upgrade]="FAIL old installer copied none"
  elif [ "$left" -eq 0 ]; then res[$side.upgrade]="PASS $before old dev files -> 0"
  else res[$side.upgrade]="FAIL $before old dev files -> $left"; fi
  if [ "$(sha256sum <"$h/app/ergosphere.json")" = "$cfg" ] && [ -f "$h/app/ergosphere.log" ] &&
      [ "$(field pid "$out")" = "$pid" ]; then res[$side.upg_kept]="PASS config, log, pid kept"
  else res[$side.upg_kept]="FAIL config, log or pid changed"; fi
  out=$(run "$code/install.sh"); printf '%s\n' "$out" >"$h/rerun.log"
  if [[ "$(field changed "$out")" == nothing* ]]; then res[$side.upg_rerun]="PASS changed nothing"
  else res[$side.upg_rerun]="FAIL changed '$(field changed "$out")'"; fi
  kill "$pid" 2>/dev/null
  for _ in $(seq 50); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done
  kill -9 "$pid" 2>/dev/null
}

upgrade_side A "$AB_A_DIR" "$AB_PORT_A"
upgrade_side B "$AB_B_DIR" "$AB_PORT_B"

echo "Issue #199: upgrade over a pre-#97 install (same package on both sides: the B tree with its developer files)"
printf '%-10s %-36s %-36s %s\n' check A B same
regress=() bfail=()
for c in upgrade upg_kept upg_rerun; do
  a=${res[A.$c]:-"FAIL not run"} b=${res[B.$c]:-"FAIL not run"}
  same=NO; [ "$a" = "$b" ] && same=yes
  printf '%-10s %-36s %-36s %s\n' "$c" "${a:0:36}" "${b:0:36}" "$same"
  if [[ "$a" == PASS* && "$b" != PASS* ]]; then regress+=("$c"); fi
  if [[ "$b" != PASS* ]]; then bfail+=("$c"); fi
done
if [ ${#regress[@]} -gt 0 ]; then echo "REGRESSION: passes on A, fails on B: ${regress[*]}"; fi
if [ ${#bfail[@]} -gt 0 ]; then echo "INSTALL FAILURE on B: ${bfail[*]}"; exit 1; fi
exit 0
