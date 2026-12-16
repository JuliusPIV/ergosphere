#!/usr/bin/env bash
# The installer stops an idle server through its Settings gate, and the
# server must exit, never re-exec and serve again (issue #246):
#   1. late:   a curl stub holds the installer right after the server agreed
#      to stop, until that server has exited or serves again (same pid, new
#      start time), then asks it for a launch -> the server is gone, no grok
#      starts, so the installer's stop kills none (before: the server
#      re-exec'd, took the launch, and the installer's SIGTERM killed it);
#   2. legacy: the running server is an older release with no stop action
#      that re-execs even after SIGTERM (v0.2.2 and older) -> the installer
#      falls back to the restart action, and stops the re-exec'd image (the
#      code it just installed) with a stop (before: "did not stop", left
#      running).
# The legacy server is this tree's ergosphere.py with the stop action and the
# #46 fix taken out, and a wait for the SIGTERM before its re-exec, so the
# signal always lands first as it does for a real old server.
#
# Run: ERGOSPHERE_TEST_PORT=<spare port> bash tests/install_stop_gate_test.sh
# ERGOSPHERE_TEST_INSTALLER=<path> runs another install.sh, and
# ERGOSPHERE_TEST_CODE=<tree> packages another tree's ergosphere.py and
# vendor/ (the A/B run uses both for the base side).
# No network, no git: packages are served from 127.0.0.1 and grok is a stub
# that answers --version and otherwise sleeps. Every process it starts is
# stopped at the end.
set -u
repo=$(cd "$(dirname "$0")/.." && pwd)
port=${ERGOSPHERE_TEST_PORT:-$(python3 -I "$repo/tests/free_port.py" 3)} || exit 1
installer=${ERGOSPHERE_TEST_INSTALLER:-$repo/install.sh}
code=${ERGOSPHERE_TEST_CODE:-$repo}
work=$(mktemp -d "${TMPDIR:-/tmp}/ergosphere-stop-gate-test.XXXXXX")
home="$work/u" dest="$work/u/app"
real_curl=$(command -v curl) || { echo "FAIL: no curl"; exit 1; }
pids=()
fail=0

# shellcheck disable=SC2317  # run by the EXIT trap
cleanup() {
  local p
  if [[ -s "$work/grok.pid" ]]; then kill "$(cat "$work/grok.pid")" 2>/dev/null; fi
  for p in ${pids[@]+"${pids[@]}"}; do kill "$p" 2>/dev/null; done
  for _ in $(seq 100); do
    for p in ${pids[@]+"${pids[@]}"}; do kill -0 "$p" 2>/dev/null && break; p=""; done
    [[ -z "${p:-}" ]] && break
    sleep 0.1
  done
  for p in ${pids[@]+"${pids[@]}"}; do kill -9 "$p" 2>/dev/null && echo "note: pid $p ignored SIGTERM, killed"; done
  rm -rf -- "$work"
}
trap cleanup EXIT

ok() { echo "ok:   $1"; }
bad() { echo "FAIL: $1"; fail=1; }

# pack NAME: a release archive whose ergosphere.py has its own fingerprint.
pack() {
  local d="$work/pkg-$1/ergosphere-test"
  mkdir -p "$d"
  cp -p "$code/ergosphere.py" "$code/LICENSE" "$d/"
  cp -rp "$code/vendor" "$d/"
  printf '# install_stop_gate_test: %s\n' "$1" >>"$d/ergosphere.py"
}
tarball() { tar -czf "$work/www/$1.tar.gz" -C "$work/pkg-$1" ergosphere-test; }
mkdir -p "$work/bin" "$work/www" "$home"
for v in v1 v2 old v3; do pack "$v"; done

# The legacy server: no stop action (absent on the base side already), and
# the restart re-execs after SIGTERM, once the signal has arrived.
f="$work/pkg-old/ergosphere-test/ergosphere.py"
sed -i -e 's/if action == "stop":/if action == "stop-not-in-this-release":/' \
  -e 's/if RESTART.is_set() and not STOP.is_set() and not STOP_SIGNALED:/if RESTART.is_set():  # legacy/' \
  -e 's/if STOP_SIGNALED or caught:/if False:  # legacy/' \
  -e '/^def restart_self(old_bind, old_port):/a\    for _ in range(100):  # legacy: re-exec only once the SIGTERM is in\n        if STOP_SIGNALED:\n            break\n        time.sleep(0.1)' "$f"
if [[ "$(grep -c '# legacy' "$f")" -ne 3 ]] || grep -q 'if action == "stop":' "$f"; then
  echo "FAIL: could not build the legacy server from $code/ergosphere.py"
  exit 1
fi
for v in v1 v2 old v3; do tarball "$v"; done

cat >"$work/bin/grok" <<'EOF'
#!/bin/sh
for a in "$@"; do
  case "$a" in
    --version) echo "grok 0.0.0-test"; exit 0 ;;
    models) exit 0 ;;
  esac
done
exec sleep 600
EOF
chmod +x "$work/bin/grok"

# The curl stub. With $work/hook holding "late", the installer's /settings
# request that the server answers 200 is held: the stub waits until that
# server has exited or serves again, then asks it for a launch, once.
cat >"$work/bin/curl" <<EOF
#!/usr/bin/env bash
real=$(printf '%q' "$real_curl") work=$(printf '%q' "$work") port=$port
EOF
cat >>"$work/bin/curl" <<'EOF'
url="http://127.0.0.1:$port"
c() { "$real" --noproxy '*' -s --max-time 5 "$@"; }
health() { c "$url/health" | python3 -I -c "import json,sys; d=json.load(sys.stdin); print(d['pid'], d['started'])" 2>/dev/null; }
if [[ "$(cat "$work/hook" 2>/dev/null)" != late || " $* " != *"/settings "* ]]; then exec "$real" "$@"; fi
rm -f "$work/hook"
before=$(health)
srv=${before%% *}
out=$("$real" "$@"); rc=$?
if [[ "${out##*$'\n'}" == 200 ]]; then
  state=timeout
  for i in $(seq 150); do
    if ! kill -0 "$srv" 2>/dev/null; then state=gone; break; fi
    now=$(health)
    if [[ -n "$now" && "${now%% *}" == "$srv" && "$now" != "$before" ]]; then state=reexec; break; fi
    sleep 0.1
  done
  c -H "Origin: $url" -H 'Content-Type: application/json' --data "{\"approval\":\"ask\",\"cwd\":\"$work\"}" "$url/launch" >"$work/hook.out"
  for _ in $(seq 50); do pgrep -P "$srv" >"$work/grok.pid" && break; [[ "$state" == gone ]] && break; sleep 0.1; done
  echo "late done: $state after $i polls" >>"$work/hook.log"
fi
printf '%s' "$out"
exit "$rc"
EOF
chmod +x "$work/bin/curl"

python3 -I -c '
import functools, http.server, sys
h = functools.partial(http.server.SimpleHTTPRequestHandler, directory=sys.argv[1])
h.log_message = lambda *a: None
s = http.server.HTTPServer(("127.0.0.1", 0), h)
open(sys.argv[2], "w").write(str(s.server_address[1]))
s.serve_forever()' "$work/www" "$work/www.port" </dev/null >/dev/null 2>&1 &
pids+=($!)
for _ in $(seq 50); do [[ -s "$work/www.port" ]] && break; sleep 0.1; done
www="http://127.0.0.1:$(cat "$work/www.port")"

# inst PKG: runs the installer on that package.
inst() {
  env -u ERGOSPHERE_PORT -u ERGOSPHERE_CONFIG HOME="$home" PATH="$work/bin:$PATH" TMPDIR="$work" \
    ERGOSPHERE_INSTALL_SOURCE_URL="$www/$1.tar.gz" \
    setsid -w bash "$installer" --auto --dir "$dest" --port "$port" </dev/null 2>&1
}
field() { sed -n "s/^  $1: *//p" <<<"$2" | head -n 1; }
pid_now() {
  "$real_curl" --noproxy '*' -s --max-time 3 "http://127.0.0.1:$port/health" |
    python3 -I -c 'import json,sys; print(json.load(sys.stdin)["pid"])' 2>/dev/null
}
track() {
  [[ -n "$1" && " ${pids[*]} " != *" $1 "* ]] && pids+=("$1")
  return 0
}

out=$(inst v1); rc=$?
pid1=$(field pid "$out")
track "$pid1"
if [[ "$rc" -ne 0 || -z "$pid1" || "$(pid_now)" != "$pid1" ]]; then
  bad "fresh install: rc $rc, pid '${pid1:-none}'"
  printf '%s\n' "$out" | tail -n 15
  exit 1
fi

# 1. The installer is held after the server agreed to stop.
echo late >"$work/hook"
out=$(inst v2); rc=$?
pid2=$(field pid "$out")
track "$pid2"
gpid=$(cat "$work/grok.pid" 2>/dev/null)
hook=$(sed -n 's/^late done: //p' "$work/hook.log" 2>/dev/null)
if [[ "$hook" == gone* && -z "$gpid" && "$rc" -eq 0 && -n "$pid2" && "$pid2" != "$pid1" && "$(pid_now)" == "$pid2" ]]; then
  ok "late: pid $pid1 exited after agreeing to stop; no launch reached it; new pid $pid2"
else
  bad "late: server after agreeing: ${hook:-hook never ran}; launch: $(head -c 120 "$work/hook.out" 2>/dev/null); grok ${gpid:-none} $([[ -n "$gpid" ]] && { kill -0 "$gpid" 2>/dev/null && echo alive || echo killed; }); rc $rc, pid $pid1 -> ${pid2:-none}"
  printf '%s\n' "$out" | grep -m3 -E 'failed|start:'
fi
if [[ -n "$gpid" ]]; then kill "$gpid" 2>/dev/null; rm -f "$work/grok.pid"; fi

# 2. An older server without stop that re-execs after SIGTERM.
out=$(inst old); rc=$?
pid_old=$(field pid "$out")
track "$pid_old"
if [[ "$rc" -ne 0 || -z "$pid_old" || "$(pid_now)" != "$pid_old" ]]; then
  bad "legacy: could not install the legacy server: rc $rc"
  printf '%s\n' "$out" | tail -n 15
  exit 1
fi
out=$(inst v3); rc=$?
pid3=$(field pid "$out")
track "$pid3"
if [[ "$rc" -eq 0 && -n "$pid3" && "$pid3" != "$pid_old" && "$(pid_now)" == "$pid3" ]] && ! kill -0 "$pid_old" 2>/dev/null; then
  ok "legacy: pid $pid_old (re-exec'd after SIGTERM) stopped; new pid $pid3"
else
  bad "legacy: rc $rc, pid $pid_old -> ${pid3:-none} (old $(kill -0 "$pid_old" 2>/dev/null && echo 'still running' || echo gone))"
  printf '%s\n' "$out" | grep -m3 -E 'failed|start:'
fi

exit "$fail"
