#!/bin/bash
# A/B section for issue #139: install.sh --check must refuse a run that would
# fail half-way (a read-only config folder, a read-only vendor/ on upgrade, a
# full disk) and still pass on a host without stat.  Each side's install.sh,
# on that side's port, with a throwaway HOME and the B tree's files as the
# package.  --check only: no server is started on either side.
# Prints the section for summary.txt; exit 1 when any check fails on B.
# Needs AB_A_DIR, AB_B_DIR, AB_PORT_A, AB_PORT_B, AB_OUT (see run.sh).
set -u
w="$AB_OUT/install-writable"
rm -rf "$w"; mkdir -p "$w/www" "$w/pkg/ergosphere-ab" "$w/bin" "$w/full" "$w/nostat" || exit 2
log() { printf '%s install_writable.sh: %s\n' "$(date +%T)" "$*" >&2; }
pids=()
# shellcheck disable=SC2317  # run by the EXIT trap
cleanup() { local p; for p in ${pids[@]+"${pids[@]}"}; do kill "$p" 2>/dev/null; done; chmod -R u+w -- "$w" 2>/dev/null; }
trap cleanup EXIT

cp -p "$AB_B_DIR/ergosphere.py" "$AB_B_DIR/LICENSE" "$w/pkg/ergosphere-ab/" || exit 2
cp -rp "$AB_B_DIR/vendor" "$w/pkg/ergosphere-ab/" || exit 2
tar -czf "$w/www/src.tar.gz" -C "$w/pkg" ergosphere-ab || exit 2
printf '#!/bin/sh\necho "grok 0.0.0-test"\n' >"$w/bin/grok"; chmod +x "$w/bin/grok"
python3 -I -c '
import functools, http.server, sys
h = functools.partial(http.server.SimpleHTTPRequestHandler, directory=sys.argv[1])
h.log_message = lambda *a: None
s = http.server.HTTPServer(("127.0.0.1", 0), h)
open(sys.argv[2], "w").write(str(s.server_address[1]))
s.serve_forever()' "$w/www" "$w/www.port" </dev/null >/dev/null 2>&1 &
pids+=($!)
for _ in $(seq 100); do [ -s "$w/www.port" ] && break; sleep 0.1; done
url="http://127.0.0.1:$(cat "$w/www.port")/src.tar.gz"

# A full disk: python3 answers B's free-space question (free_kib, the call that
# names f_bavail) with 1 KiB; every other call runs the real python3.
# shellcheck disable=SC2016  # $* is expanded by the stub
printf '#!/bin/sh\ncase "$*" in *f_bavail*) echo 1; exit 0 ;; esac\nexec %s "$@"\n' "$(command -v python3)" >"$w/full/python3"
chmod +x "$w/full/python3"
# A host without stat: links to every command on PATH except stat.
IFS=: read -r -a path_dirs <<<"$PATH"
for p in "${path_dirs[@]}"; do
  for f in "$p"/*; do
    n=${f##*/}
    if [[ "$n" != stat && -x "$f" && ! -e "$w/nostat/$n" ]]; then ln -s -- "$f" "$w/nostat/$n"; fi
  done
done

declare -A res
# chk side code port tag path config: one --check run; prints its rc and output.
chk() {
  local h="$w/$1/$4"
  mkdir -p "$h"
  env -u ERGOSPHERE_PORT HOME="$h" PATH="$5" TMPDIR="$w" ERGOSPHERE_CONFIG="$6" \
    ERGOSPHERE_INSTALL_SOURCE_URL="$url" bash "$2/install.sh" --check --dir "$h/app" --port "$3" </dev/null >"$h/install.log" 2>&1
}
# blocked side tag want: PASS when the run was refused at the gate naming want.
blocked() {
  local log="$w/$1/$2/install.log"
  if [ "$3" -ne 0 ] && grep -q 'nothing was changed' "$log" && grep -qF -- "$4" "$log"; then
    res[$1.$2]="PASS refused: $4"
  else
    res[$1.$2]="FAIL rc $3, $(grep -o '^ready: checks passed' "$log" || echo 'not refused')"
  fi
}

for side in A B; do
  dir=AB_${side}_DIR port=AB_PORT_$side
  code=${!dir} p=${!port}
  log "$side: read-only config folder"
  mkdir -p "$w/$side/rocfg/ro"; chmod 555 "$w/$side/rocfg/ro"
  rc=0; chk "$side" "$code" "$p" rocfg "$w/bin:$PATH" "$w/$side/rocfg/ro/state/ergosphere.json" || rc=$?
  blocked "$side" rocfg "$rc" "not writable"

  log "$side: upgrade with a read-only vendor/"
  h="$w/$side/rovendor"
  mkdir -p "$h/app" "$h/state"
  cp -rp "$w/pkg/ergosphere-ab/." "$h/app/"
  echo "/* older release */" >>"$h/app/vendor/xterm.js"
  chmod 555 "$h/app/vendor"
  rc=0; chk "$side" "$code" "$p" rovendor "$w/bin:$PATH" "$h/state/ergosphere.json" || rc=$?
  blocked "$side" rovendor "$rc" "not writable: $h/app/vendor"

  log "$side: full disk"
  rc=0; chk "$side" "$code" "$p" full "$w/full:$w/bin:$PATH" "$w/$side/full/state/ergosphere.json" || rc=$?
  blocked "$side" full "$rc" "has 1 KiB free"

  log "$side: no stat on PATH"
  rc=0; chk "$side" "$code" "$p" nostat "$w/bin:$w/nostat" "$w/$side/nostat/state/ergosphere.json" || rc=$?
  if [ "$rc" -eq 0 ] && grep -q '^ready: checks passed' "$w/$side/nostat/install.log"; then res[$side.nostat]="PASS checks passed"
  else res[$side.nostat]="FAIL rc $rc"; fi
done

echo
echo "Issue #139: install.sh --check before a run that would fail half-way (read-only folders, full disk), and on a host without stat"
printf '%-10s %-36s %-36s %s\n' check A B same
regress=() bfail=()
for c in rocfg rovendor full nostat; do
  a=${res[A.$c]:-"FAIL not run"} b=${res[B.$c]:-"FAIL not run"}
  same=NO; [ "$a" = "$b" ] && same=yes
  printf '%-10s %-36s %-36s %s\n' "$c" "${a:0:36}" "${b:0:36}" "$same"
  if [[ "$a" == PASS* && "$b" != PASS* ]]; then regress+=("$c"); fi
  if [[ "$b" != PASS* ]]; then bfail+=("$c"); fi
done
if [ ${#regress[@]} -gt 0 ]; then echo "REGRESSION: passes on A, fails on B: ${regress[*]}"; fi
if [ ${#bfail[@]} -gt 0 ]; then echo "INSTALL FAILURE on B: ${bfail[*]}"; exit 1; fi
exit 0
