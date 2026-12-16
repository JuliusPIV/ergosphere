#!/bin/bash
# A/B section for issue #249: the "in use by pid N" warning names the program
# on the bind asked for.  Per side, on that side's port: a plain HTTP server on
# 127.0.0.1:P and another, in its own process, on 127.0.0.2:P; then that side's
# install.sh --manual --check on a pty, answered with one bind three times, for
# each bind.  The named pid must be that bind's holder.  Once both are gone, a
# third server on 0.0.0.0:P must be named for bind 127.0.0.3 (a wildcard
# covers it).  Only P itself is used, as run.sh promises nothing more.
# Nothing is installed (--check, and the run stops at the port question).
# Prints the section for summary.txt; exit 1 when any check fails on B.
# Needs AB_A_DIR, AB_B_DIR, AB_PORT_A, AB_PORT_B, AB_OUT (see run.sh).
set -u
w="$AB_OUT/port-holder"
rm -rf "$w"; mkdir -p "$w/bin" || exit 2
log() { printf '%s install_port_holder.sh: %s\n' "$(date +%T)" "$*" >&2; }
pids=()
# shellcheck disable=SC2317  # run by the EXIT trap
# Waits for each server to exit, so the next one can take the same port.
cleanup() { local p; for p in ${pids[@]+"${pids[@]}"}; do kill "$p" 2>/dev/null; wait "$p" 2>/dev/null; done; pids=(); }
trap cleanup EXIT
printf '#!/bin/sh\necho "grok 0.0.0-test"\n' >"$w/bin/grok"; chmod +x "$w/bin/grok"

# serve HOST PORT FILE: a plain HTTP server in its own process; its pid goes
# to pids, and FILE is written once the port listens.
serve() {
  python3 -I -c '
import http.server, sys
class Quiet(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self): self.send_error(404)
s = http.server.HTTPServer((sys.argv[1], int(sys.argv[2])), Quiet)
open(sys.argv[3], "w").write("up")
s.serve_forever()' "$1" "$2" "$3" </dev/null >/dev/null 2>&1 &
  pids+=($!)
  for _ in $(seq 100); do [ -s "$3" ] && break; sleep 0.1; done
  [ -s "$3" ]
}

# named CODE HOME PORT BIND: the pid the installer names after three answers of BIND.
named() {
  env -u ERGOSPHERE_PORT -u ERGOSPHERE_CONFIG HOME="$2" PATH="$w/bin:$PATH" TMPDIR="$w" \
    ERGOSPHERE_INSTALL_PORT_OFFERS="" python3 -I -c '
import os, pty, select, sys, time
argv, answers = sys.argv[1:sys.argv.index("--")], sys.argv[sys.argv.index("--") + 1:]
pid, fd = pty.fork()
if pid == 0:
    os.execvp(argv[0], argv)
buf, sent, end = b"", 0, time.time() + 60
while time.time() < end:
    if not select.select([fd], [], [], 1)[0]:
        continue
    try:
        b = os.read(fd, 4096)
    except OSError:
        break
    if not b:
        break
    buf += b
    if sent < len(answers) and buf.rstrip(b" ").endswith((b":", b"]")) and buf.endswith(b" "):
        os.write(fd, answers[sent].encode() + b"\n")
        sent += 1
if time.time() >= end:
    os.kill(pid, 9)
os.waitpid(pid, 0)
sys.stdout.write(buf.decode(errors="replace").replace("\r", ""))
' bash "$1/install.sh" --manual --check --dir "$2/app" --port "$3" -- "" "" "$4" "" "$4" "" "$4" |
    tee -a "$2/install.log" | sed -n "s/^failed at check: $4:$3 is in use by pid \([0-9]*\) .*/\1/p" | head -n 1
}

declare -A res
# check TAG BIND WANT: sets res[$side.TAG] from the pid named for BIND on $p.
check() {
  local got
  got=$(named "$code" "$h" "$p" "$2")
  if [ "$got" = "$3" ]; then res[$side.$1]="PASS names holder"
  else res[$side.$1]="FAIL names pid ${got:-none} (holder $3)"; fi
}
for side in A B; do
  dir=AB_${side}_DIR port=AB_PORT_${side}
  code=${!dir} p=${!port} h="$w/$side"
  mkdir -p "$h"
  if serve 127.0.0.1 "$p" "$h/one.up" && serve 127.0.0.2 "$p" "$h/two.up"; then
    one=${pids[0]} two=${pids[1]}
    log "$side: 127.0.0.1:$p pid $one, 127.0.0.2:$p pid $two"
    check lo1 127.0.0.1 "$one"
    check lo2 127.0.0.2 "$two"
  else
    res[$side.lo1]="FAIL listeners did not start" res[$side.lo2]="FAIL listeners did not start"
  fi
  cleanup
  if serve 0.0.0.0 "$p" "$h/any.up"; then
    log "$side: 0.0.0.0:$p pid ${pids[0]}"
    check wild 127.0.0.3 "${pids[0]}"
  else
    res[$side.wild]="FAIL listener did not start"
  fi
  cleanup
  [ -e "$h/app" ] && res[$side.lo1]="FAIL install dir created"
done

echo
echo "Issue #249: 'in use by pid' names the holder on the bind asked for (lo1: 127.0.0.1, lo2: 127.0.0.2, same port; wild: then a 0.0.0.0 listener, bind 127.0.0.3)"
printf '%-6s %-40s %-40s %s\n' check A B same
regress=() bfail=()
for c in lo1 lo2 wild; do
  a=${res[A.$c]:-"FAIL not run"} b=${res[B.$c]:-"FAIL not run"}
  same=NO; [ "$a" = "$b" ] && same=yes
  printf '%-6s %-40s %-40s %s\n' "$c" "${a:0:40}" "${b:0:40}" "$same"
  if [[ "$a" == PASS* && "$b" != PASS* ]]; then regress+=("$c"); fi
  if [[ "$b" != PASS* ]]; then bfail+=("$c"); fi
done
if [ ${#regress[@]} -gt 0 ]; then echo "REGRESSION: passes on A, fails on B: ${regress[*]}"; fi
if [ ${#bfail[@]} -gt 0 ]; then echo "INSTALL FAILURE on B: ${bfail[*]}"; exit 1; fi
exit 0
