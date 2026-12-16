#!/usr/bin/env bash
# The "in use by pid N" warning names the program on the bind address asked
# for, not just any program on that port (issue #249). Two plain HTTP servers
# (not Ergosphere) hold the same port, one on 127.0.0.1 and one on 127.0.0.2,
# each in its own process; manual mode is answered with each bind in turn and
# must name that bind's holder. Which of the two has the lower pid does not
# matter: the old code named the lower pid for both binds, so one of the two
# checks failed whatever the order. A third server on 0.0.0.0 checks that a
# wildcard listener is still named for a bind it covers (127.0.0.3).
#
# Run: ERGOSPHERE_TEST_PORT=<spare port> bash tests/install_port_holder_bind_test.sh
# Uses that port and the next one. Runs with --check and stops at the port
# question, so nothing is downloaded or installed. grok is a stub that only
# answers --version. A pty plays the terminal. Every server it starts is
# stopped at the end.
set -u
repo=$(cd "$(dirname "$0")/.." && pwd)
port=${ERGOSPHERE_TEST_PORT:-$(python3 -I "$repo/tests/free_port.py" 2)} || exit 1
wild=$((port + 1))
work=$(mktemp -d "${TMPDIR:-/tmp}/ergosphere-port-holder-test.XXXXXX")
pids=()
fail=0

# shellcheck disable=SC2317  # run by the EXIT trap
cleanup() {
  local p
  for p in ${pids[@]+"${pids[@]}"}; do kill "$p" 2>/dev/null; done
  rm -rf -- "$work"
}
trap cleanup EXIT

ok() { echo "ok:   $1"; }
bad() { echo "FAIL: $1"; fail=1; }

mkdir -p "$work/bin" "$work/u"
printf '#!/bin/sh\necho "grok 0.0.0-test"\n' >"$work/bin/grok"
chmod +x "$work/bin/grok"

# serve HOST PORT: a plain HTTP server (404 for everything) in its own
# process; prints its pid once the port is listening.
serve() {
  python3 -I -c '
import http.server, sys
class Quiet(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self): self.send_error(404)
s = http.server.HTTPServer((sys.argv[1], int(sys.argv[2])), Quiet)
open(sys.argv[3], "w").write("up")
s.serve_forever()' "$1" "$2" "$work/up.$1.$2" </dev/null >/dev/null 2>&1 &
  pids+=($!)
  for _ in $(seq 50); do [[ -s "$work/up.$1.$2" ]] && break; sleep 0.1; done
  [[ -s "$work/up.$1.$2" ]] || { bad "server on $1:$2 did not start"; exit 1; }
}
serve 127.0.0.1 "$port"
one=${pids[-1]}
serve 127.0.0.2 "$port"
two=${pids[-1]}
serve 0.0.0.0 "$wild"
any=${pids[-1]}

# run_manual PORT ANSWER... : install.sh --manual --check on a pty, typing one
# answer per prompt (each prompt ends in ": " or "] "). Prints everything shown.
run_manual() {
  local p=$1
  shift
  env -u ERGOSPHERE_PORT -u ERGOSPHERE_CONFIG HOME="$work/u" PATH="$work/bin:$PATH" TMPDIR="$work" \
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
        buf += b"<" + answers[sent - 1].encode() + b">\n"
if time.time() >= end:
    os.kill(pid, 9)
    buf += b"\n[driver: no answer left, installer killed]\n"
sys.stdout.write(buf.decode(errors="replace").replace("\r", ""))
sys.exit(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]))
' bash "$repo/install.sh" --manual --check --dir "$work/u/app" --port "$p" -- "$@"
}

# check BIND PORT PID: three answers of BIND on PORT stop the run, naming PID.
check() {
  local out rc=0
  out=$(run_manual "$2" "" "" "$1" "" "$1" "" "$1") || rc=$?
  if [[ "$rc" -ne 0 ]] && grep -q "^failed at check: $1:$2 is in use by pid $3 (python3); asked 3 times" <<<"$out"; then
    ok "$1:$2 names its holder, pid $3"
  else
    bad "$1:$2 should name pid $3: exit $rc, $(grep -E '^(failed at|Warning)' <<<"$out" | tail -n 1)"
  fi
}
check 127.0.0.1 "$port" "$one"
check 127.0.0.2 "$port" "$two"
check 127.0.0.3 "$wild" "$any"
if [[ -e "$work/u/app" ]]; then bad "install dir was created"; fi

exit "$fail"
