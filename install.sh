#!/usr/bin/env bash
# Copyright (C) 2026 Julius Perkins
# Licensed under the GNU Affero General Public License v3.0 only.
# SPDX-License-Identifier: AGPL-3.0-only
#
# Ergosphere installer. The whole file is one { } group that ends on the last
# byte, so bash reads all of it before running anything and a truncated
# download is a syntax error that runs nothing. When piped, stdin is this
# script: prompts read /dev/tty. Every run observes the real state (files by
# sha256, config bytes, /health), changes only what differs, then reads the
# result back.

{
usage() {
  cat <<EOF
Ergosphere installer (installs the latest release unless --version is given)
  curl -fsSL ${SCRIPT_URL} | bash
  ... | bash -s -- [options]
With a terminal it asks: Automatic (recommended) or Manual? [A/m]
No terminal means automatic. Prerequisites are checked first and never installed.
  --auto       automatic, no questions
  --manual     ask install dir, port (also offers 8080, 8081), bind, optional agent (on /dev/tty)
  --dir DIR    install dir (default: \$HOME/.local/share/ergosphere)
  --port N     port (default: ERGOSPHERE_PORT, else ergosphere.json, else 9241)
  --bind ADDR  IPv4 address or localhost (default: ergosphere.json, else 127.0.0.1)
Settings live in the file named by ERGOSPHERE_CONFIG when it is set, else in
ergosphere.json next to ergosphere.py. A rerun keeps them;
--bind and --port change only those two keys.
  --yes        approve a non-loopback bind without asking
  --version vA.B.C  install this release instead of the latest (pin or roll back)
  --check      run the checks only: ask what a real run asks, download the release
               to a temp dir, check its files are all there and the install and
               config folders are writable with room for it, say what would
               happen to the server; run nothing from it, change nothing
  --help       this help
EOF
}

fail() {
  printf 'failed at %s: %s\n' "$1" "$2" >&2
  exit 1
}

cleanup() {
  local status=$?
  trap - EXIT
  # A server this run started but never verified is stopped, not left behind.
  if [[ -n "${STARTED_PID:-}" && "${VERIFIED:-0}" -eq 0 ]]; then
    kill "$STARTED_PID" 2>/dev/null || true
  fi
  if [[ -n "${STAGE:-}" ]]; then
    rm -rf -- "$STAGE"
  fi
  exit "$status"
}

row() {
  printf '  %-8s %-10s %s\n' "$1" "$2" "$3"
  if [[ "$1" != ok && "$1" != warn ]]; then
    BLOCKERS+=("$2")
  fi
}

sha_of() {
  sha256sum 2>/dev/null <"$1" | cut -d' ' -f1
}

tty_ok() {
  ( : </dev/tty >/dev/tty ) 2>/dev/null
}

ask() {
  tty_ok || fail check "manual mode needs a terminal (/dev/tty)"
  printf '%s' "$1" >/dev/tty
  IFS= read -r REPLY </dev/tty || fail check "could not read an answer"
  REPLY=${REPLY%$'\r'}
}

# same_addr BIND:PORT BIND:PORT. localhost is 127.0.0.1, as the server binds it.
same_addr() {
  local a=$1 b=$2
  if [[ "$a" == localhost:* ]]; then a=127.0.0.1:${a#*:}; fi
  if [[ "$b" == localhost:* ]]; then b=127.0.0.1:${b#*:}; fi
  [[ "$a" == "$b" ]]
}

is_loopback() {
  [[ "$1" == localhost || "$1" =~ ^127\. ]]
}

set_port() {
  if ! [[ "$1" =~ ^[0-9]{1,5}$ ]] || (( 10#$1 < 1 || 10#$1 > 65535 )); then
    fail check "port must be 1-65535: $1"
  fi
  PORT=$((10#$1))
}

set_bind() {
  local o
  if [[ "${1,,}" == localhost ]]; then
    BIND=localhost
    return 0
  fi
  [[ "$1" =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]] ||
    fail check "bind must be an IPv4 address or localhost: $1"
  for o in "${BASH_REMATCH[@]:1}"; do
    (( 10#$o <= 255 )) || fail check "bind must be an IPv4 address or localhost: $1"
  done
  BIND=$1
}

set_dir() {
  local d=$1
  if [[ "$d" == \~ || "$d" == \~/* ]]; then
    d="${HOME:-}${d:1}"
  fi
  [[ "$d" == /?* ]] || fail check "install dir must be an absolute path: $1"
  DEST=${d%/}
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --help) usage; exit 0 ;;
      --check) WANT_CHECK=1 ;;
      --auto) MODE=automatic ;;
      --manual) MODE=manual ;;
      --yes) ASSUME_YES=1 ;;
      --dir|--port|--bind|--version)
        [[ $# -ge 2 ]] || fail check "missing value for $1"
        case "$1" in
          --version)
            [[ "$2" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail check "--version needs a release tag like vA.B.C (digits), not $2"
            RELEASE=$2 PINNED=1 ;;
          --dir) set_dir "$2" ;;
          --port) set_port "$2"; ARG_PORT=$PORT ;;
          --bind) set_bind "$2"; ARG_BIND=$BIND ;;
        esac
        shift
        ;;
      *) fail check "unknown option: $1 (see --help)" ;;
    esac
    shift
  done
}

# Host prerequisites. Runs before any question, lists every item, and stops on
# anything missing without changing anything.
check_host() {
  local tool path ver rc t=()
  printf 'Checking prerequisites:\n'
  if [[ "${OSTYPE:-}" == linux* && -r /proc/self/stat && -d /proc/self/fd ]]; then
    row ok linux "${OSTYPE} with /proc"
  else
    row missing linux "need Linux with /proc (found ${OSTYPE:-unknown})"
  fi
  PYTHON=$(command -v python3 || true)
  if [[ -z "$PYTHON" ]]; then
    row missing python3 "install Python 3"
  elif ver=$("$PYTHON" -I -c 'import sys, pty, termios, fcntl; assert sys.version_info[0] == 3; print(sys.version.split()[0])' 2>/dev/null </dev/null); then
    row ok python3 "$PYTHON $ver (pty termios fcntl)"
  else
    row invalid python3 "$PYTHON is not a working Python 3 with pty, termios, fcntl"
  fi
  for tool in curl tar gzip nohup sha256sum; do
    path=$(command -v "$tool" || true)
    if [[ -n "$path" ]]; then
      row ok "$tool" "$path"
    else
      row missing "$tool" "install $tool"
    fi
  done
  CURL=$(command -v curl || true)
  GROK=$(command -v grok || true)
  if [[ -z "$GROK" ]]; then
    row missing grok "install grok and sign in"
  else
    # Keep the exit status: a broken grok that prints an error must block.
    if command -v timeout >/dev/null; then t=(timeout 15s); fi
    rc=0
    ver=$("${t[@]}" "$GROK" --version 2>&1 </dev/null) || rc=$?
    ver=${ver%%$'\n'*}
    if [[ "$rc" -eq 0 && -n "$ver" ]]; then
      row ok grok "$GROK $ver"
    else
      row invalid grok "$GROK --version exit $rc: ${ver:-no output}"
    fi
  fi
  printf '  note     grok sign-in is not checked; grok must already be signed in\n'
  if [[ ${#BLOCKERS[@]} -gt 0 ]]; then
    fail check "missing or broken: ${BLOCKERS[*]}. Install them and re-run; this installer does not install prerequisites"
  fi
  if [[ -n "${ERGOSPHERE_TOKEN:-}" ]]; then
    fail check "ERGOSPHERE_TOKEN is set. Token mode is for reverse proxies; unset ERGOSPHERE_TOKEN to use this installer"
  fi
}

choose_mode() {
  if [[ -n "$MODE" ]]; then
    return 0
  fi
  MODE=automatic
  tty_ok || return 0
  printf 'Automatic (recommended) or Manual? [A/m] ' >/dev/tty
  IFS= read -r REPLY </dev/tty || fail check "could not read the mode answer"
  REPLY=${REPLY%$'\r'}
  case "${REPLY,,}" in
    ""|a|auto|automatic) ;;
    m|manual) MODE=manual ;;
    *) fail check "answer A or m" ;;
  esac
}

ask_dir() {
  ask "Install dir [${DEST}]: "
  if [[ -n "$REPLY" ]]; then set_dir "$REPLY"; fi
}

# Offers the current port, then the ports in ERGOSPHERE_INSTALL_PORT_OFFERS
# (default 8080 8081), or takes a typed port. List entries are letters, so
# every number stays a port. Any answer counts as a given port, as a typed
# one did before the list.
ask_port() {
  local p n i keys=abcdefghi ports=("$PORT")
  for p in ${ERGOSPHERE_INSTALL_PORT_OFFERS-8080 8081}; do
    if [[ "$p" != "$PORT" && ${#ports[@]} -lt ${#keys} ]]; then ports+=("$p"); fi
  done
  printf 'Port:\n' >/dev/tty
  for i in "${!ports[@]}"; do printf '  %s) %s\n' "${keys:i:1}" "${ports[$i]}" >/dev/tty; done
  ask "Choose a-${keys:${#ports[@]}-1:1} or type a port [a]: "
  if [[ -z "$REPLY" ]]; then return 0; fi
  n=${REPLY,,}
  if [[ "$n" =~ ^[a-i]$ ]]; then
    p=${keys%%"$n"*}
    (( ${#p} < ${#ports[@]} )) || fail check "answer a-${keys:${#ports[@]}-1:1} or a port: $REPLY"
    n=${ports[${#p}]}
  fi
  set_port "$n"
  ARG_PORT=$PORT
}

# Prints "pid name" of a process listening on TCP port $1, when this user
# can see its sockets, or nothing.
port_holder() {
  "$PYTHON" -I -c '
import os, sys
port, inodes = int(sys.argv[1]), set()
for t in ("/proc/net/tcp", "/proc/net/tcp6"):
    try:
        rows = open(t).read().splitlines()[1:]
    except OSError:
        continue
    for row in rows:
        c = row.split()
        if len(c) > 9 and c[3] == "0A" and int(c[1].rsplit(":", 1)[1], 16) == port:
            inodes.add("socket:[%s]" % c[9])
for pid in sorted((p for p in os.listdir("/proc") if p.isdigit()), key=int):
    try:
        if any(os.readlink("/proc/%s/fd/%s" % (pid, fd)) in inodes for fd in os.listdir("/proc/%s/fd" % pid)):
            print(pid, open("/proc/%s/comm" % pid).read().strip())
            sys.exit(0)
    except OSError:
        pass' "$1" 2>/dev/null </dev/null || true
}

# True when BIND is 0.0.0.0 and the port is held on another address (say
# 127.0.0.2) by something other than this install's server: probe asks only
# 127.0.0.1, so bind the wildcard as the server does (#150). The port counts
# as free only when every socket listening on it is this install's server, so
# its server on 127.0.0.1:PORT does not hide another program on
# 127.0.0.2:PORT (#142).
wild_busy() {
  local own="" b p
  [[ "$BIND" == 0.0.0.0 ]] || return 1
  "$PYTHON" -I -c '
import socket, sys
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("0.0.0.0", int(sys.argv[1])))' "$PORT" 2>/dev/null </dev/null && return 1
  read -r b p own <<<"$(find_own)"
  [[ -n "$own" && "$p" == "$PORT" ]] || return 0
  "$PYTHON" -I -c '
import os, sys
port, pid = int(sys.argv[1]), sys.argv[2]
held = set()
for t in ("/proc/net/tcp", "/proc/net/tcp6"):
    try:
        rows = open(t).read().splitlines()[1:]
    except OSError:
        continue
    for row in rows:
        c = row.split()
        # IPv6 listeners count only on an IPv4-mapped address (::ffff:a.b.c.d);
        # an IPv6-only one does not clash with 0.0.0.0, and a dual-stack [::]
        # cannot share the port with an IPv4 socket at all.
        if len(c) <= 9 or c[3] != "0A":
            continue
        a, p = c[1].rsplit(":", 1)
        if int(p, 16) == port and (len(a) == 8 or a.startswith("0000000000000000FFFF0000")):
            held.add(c[9])
mine = set()
try:
    for fd in os.listdir("/proc/%s/fd" % pid):
        link = os.readlink("/proc/%s/fd/%s" % (pid, fd))
        if link.startswith("socket:["):
            mine.add(link[8:-1])
except OSError:
    sys.exit(0)
sys.exit(0 if held - mine or not held & mine else 1)' "$PORT" "$own" 2>/dev/null </dev/null
}

# True when BIND:PORT answers and is not this install's server. Sets HELD_BY.
port_taken() {
  local h
  probe "$BIND" "$PORT"
  case "$PROBE" in
    down) wild_busy || return 1 ;;
    match|moved)
      probe_script
      [[ "$PROBE_SCRIPT" != "$(realpath -m -- "$DEST/ergosphere.py")" ]] || return 1
      HELD_BY="an Ergosphere installed in ${PROBE_SCRIPT%/ergosphere.py} (pid $PROBE_PID)"
      return 0 ;;
  esac
  h=$(port_holder "$PORT")
  if [[ -n "$h" ]]; then HELD_BY="pid ${h%% *} (${h#* })"; else HELD_BY="a program this user cannot see"; fi
  return 0
}

# Asked after the config is read, so Enter keeps the saved values. The final
# bind:port must be free or this install's server; otherwise port and bind
# are asked again, up to 3 times. Nothing is changed before this.
ask_manual() {
  local cur=$PORT arg=$ARG_PORT tries=0 p
  while :; do
    ask_port
    ask "Bind [${BIND}] (anything but 127.0.0.1 lets anyone who reaches the port run grok as this user): "
    if [[ -n "$REPLY" ]]; then set_bind "$REPLY"; ARG_BIND=$BIND; fi
    port_taken || break
    tries=$((tries + 1))
    if [[ "$PORT" == 8080 ]]; then p=" (llama.cpp's llama-server uses 8080 by default)"; else p=""; fi
    if (( tries >= 3 )); then
      fail check "${BIND}:${PORT} is in use by ${HELD_BY}${p}; asked 3 times, nothing was changed"
    fi
    printf 'Warning: %s:%s is in use by %s%s; pick another port or bind.\n' "$BIND" "$PORT" "$HELD_BY" "$p" >/dev/tty
    PORT=$cur ARG_PORT=$arg
  done
  printf 'port: %s\n' "$PORT"
  ask "Agent name for ergosphere.json (optional, Enter to skip): "
  AGENT=$REPLY
  if [[ -n "$AGENT" ]]; then
    while :; do
      ask "Working directory for ${AGENT}: "
      AGENT_DIR=$REPLY
      if [[ "$AGENT_DIR" == /* && -d "$AGENT_DIR" ]]; then break; fi
      printf 'not an existing absolute directory: %s\n' "$AGENT_DIR" >/dev/tty
    done
  fi
}

# probe BIND PORT. Sets PROBE to match (this product at that bind/port, from
# its own /health), moved (this product on that port but another bind, as
# after a bind change that left a busy server running), down (nothing
# listening) or other, PROBE_PID to the serving pid and PROBE_AT to where it
# listens.
probe() {
  local host=$1 out rc=0 info
  if [[ "$host" == 0.0.0.0 ]]; then host=127.0.0.1; fi
  PROBE=other PROBE_PID="" PROBE_DIGEST="" PROBE_AT="$1:$2"
  out=$("$CURL" --noproxy '*' -s --max-time 3 "http://${host}:${2}/health") || rc=$?
  if [[ "$rc" -eq 7 ]]; then
    PROBE=down
  elif [[ "$rc" -eq 0 ]] && info=$(printf '%s' "$out" | "$PYTHON" -I -c '
import json, re, sys
d = json.load(sys.stdin)
norm = lambda b: "127.0.0.1" if b == "localhost" else b
ok = (isinstance(d, dict) and d.get("ok") is True and d.get("product") == "ergosphere"
      and type(d.get("port")) is int and d["port"] == int(sys.argv[2])
      and d.get("tls") is False and type(d.get("bind")) is str
      and re.fullmatch("[0-9A-Za-z.:]+", d["bind"]) and type(d.get("pid")) is int and d["pid"] > 0)
if not ok: sys.exit(1)
digest = d.get("code_sha256")
print("match" if norm(d["bind"]) == norm(sys.argv[1]) else "moved", d["bind"], d["pid"],
      digest if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest) else "")
' "$1" "$2" 2>/dev/null); then
    read -r PROBE info PROBE_PID PROBE_DIGEST <<<"$info"
    if [[ "$PROBE" == moved ]]; then PROBE_AT="$info:$2"; fi
  else
    PROBE_PID=
  fi
}

# Prints "bind port pid" for a running server from this install, found by
# its script path in /proc and its listening IPv4 socket, or nothing.
find_own() {
  "$PYTHON" -I -c '
import os, socket, sys
want = os.path.realpath(sys.argv[1])
for pid in sorted((p for p in os.listdir("/proc") if p.isdigit()), key=int):
    try:
        with open("/proc/%s/cmdline" % pid, "rb") as f:
            argv = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
        cwd = os.readlink("/proc/%s/cwd" % pid)
    except OSError:
        continue
    if not argv or not os.path.basename(argv[0]).startswith("python") or "--check" in argv:
        continue
    script = next((a for a in argv[1:] if a.endswith("ergosphere.py")), None)
    if not script or os.path.realpath(os.path.join(cwd, script)) != want:
        continue
    inodes = set()
    try:
        for fd in os.listdir("/proc/%s/fd" % pid):
            link = os.readlink("/proc/%s/fd/%s" % (pid, fd))
            if link.startswith("socket:["):
                inodes.add(link[8:-1])
        with open("/proc/%s/net/tcp" % pid) as f:
            rows = f.read().splitlines()[1:]
    except OSError:
        continue
    for row in rows:
        cols = row.split()
        if len(cols) > 9 and cols[3] == "0A" and cols[9] in inodes:
            addr, port = cols[1].split(":")
            print(socket.inet_ntoa(bytes.fromhex(addr)[::-1]), int(port, 16), pid)
            sys.exit(0)' "$DEST/ergosphere.py" 2>/dev/null </dev/null || true
}

# When nothing answers on the configured address, a server from this install
# may still run elsewhere: the port changed (here or in Settings) while grok
# sessions kept it running. Sets PROBE=moved and PROBE_AT when one answers.
probe_own() {
  local info b p pid
  info=$(find_own)
  [[ -n "$info" ]] || return 0
  read -r b p pid <<<"$info"
  probe "$b" "$p"
  if [[ "$PROBE" == match || "$PROBE" == moved ]] && [[ "$PROBE_PID" == "$pid" ]]; then
    PROBE=moved PROBE_AT="$b:$p"
    return 0
  fi
  fail check "Ergosphere pid $pid from $DEST listens on $b:$p but its /health did not answer as expected; stop it (kill $pid) and rerun"
}

# A matching /health may come from another install. Compare the running
# script path (resolved against the server's cwd) with this install's.
same_install() {
  probe_script
  if [[ "$PROBE_SCRIPT" != "$(realpath -m -- "$DEST/ergosphere.py")" ]]; then
    fail check "$PROBE_AT is used by an Ergosphere installed in ${PROBE_SCRIPT%/ergosphere.py}; it was not touched"
  fi
}

# Sets PROBE_SCRIPT to the resolved ergosphere.py that PROBE_PID runs.
probe_script() {
  local arg script="" cwd
  while IFS= read -r -d '' arg; do
    if [[ "$arg" == *ergosphere.py ]]; then script=$arg; break; fi
  done <"/proc/$PROBE_PID/cmdline"
  cwd=$(readlink "/proc/$PROBE_PID/cwd") || cwd=/
  if [[ "$script" != /* ]]; then script="$cwd/$script"; fi
  PROBE_SCRIPT=$(realpath -m -- "$script")
}

# Compare loaded runtime bytes, so chmod/touch and documentation edits do not
# restart a server. A legacy server without a fingerprint needs one upgrade.
server_stale() {
  local digest
  [[ -n "$PROBE_DIGEST" ]] || return 0
  digest=$("$PYTHON" -I -c '
import runpy, sys
print(runpy.run_path(sys.argv[1])["runtime_fingerprint"]())
' "$DEST/ergosphere.py" </dev/null) || fail install "could not fingerprint installed runtime"
  [[ "$PROBE_DIGEST" != "$digest" ]]
}

# settings_gate BIND:PORT stop|restart. Asks the server there for that
# Settings action, the server's own zero-sessions gate: it counts its sessions
# under its launch lock and, when there are none, refuses every launch from
# then on. stop (#246) then exits; restart (for servers without stop)
# re-execs. stop carries an expiry 5 s ahead while curl waits 10 s, so a
# request still queued when the installer gives up is refused later, never
# acted on. Sets GATE to ok, busy (GATE_SESSIONS is the server's count),
# unknown (the server has no such action) or the error to show; GATE_NEXT is
# the bind:port a restart reply names (where the re-exec'd server listens).
settings_gate() {
  local host=${1%:*} port=${1##*:} body out code
  if [[ "$host" == 0.0.0.0 ]]; then host=127.0.0.1; fi
  GATE="no answer" GATE_SESSIONS="" GATE_NEXT=""
  body='{"action":"restart"}'
  if [[ "$2" == stop ]]; then body="{\"action\":\"stop\",\"until\":$(( $(date +%s) + 5 ))}"; fi
  out=$("$CURL" --noproxy '*' -s --max-time 10 -w '\n%{http_code}' -H "Origin: http://${host}:${port}" \
    -H 'Content-Type: application/json' --data "$body" "http://${host}:${port}/settings") || return 0
  code=${out##*$'\n'}
  out=$(printf '%s' "${out%$'\n'*}" | "$PYTHON" -I -c '
import json, sys
d = json.load(sys.stdin)
n = d.get("sessions")
if d.get("ok") is True:
    b, p = d.get("bind"), d.get("port")
    print("ok", "%s:%s" % (b, p) if b and p else "")
elif type(n) is int and n > 0:
    print("busy", n)
elif d.get("error") == "unknown action":
    print("unknown")
else:
    print("error", str(d.get("error") or "no reason given")[:200])
' 2>/dev/null) || out="error no JSON reply"
  if [[ "$code" == 200 && "$out" == ok* ]]; then
    GATE=ok GATE_NEXT=${out#ok}
    GATE_NEXT=${GATE_NEXT# }
    return 0
  fi
  case "$out" in
    busy*) GATE=busy GATE_SESSIONS=${out#busy } ;;
    unknown) GATE=unknown ;;
    *) GATE="HTTP $code: ${out#error }" ;;
  esac
}

# wait_gone PID: waits up to 10 s for it to exit; false when it is still there.
wait_gone() {
  local deadline=$((SECONDS + 10))
  while kill -0 "$1" 2>/dev/null && (( SECONDS < deadline )); do sleep 0.2; done
  ! kill -0 "$1" 2>/dev/null
}

# cfg_py read AGENT AGENT_DIR | write BIND PORT SET_BIND SET_PORT AGENT AGENT_DIR
# ergosphere.json is an object with optional bind, port, agents (name to
# absolute path) and last. If it is missing, agents come from a legacy
# cwd-defaults.json, which is never changed. read prints tab-separated
# source/bind/port/agents/agent lines; write changes only what differs, writes
# atomically and reads back. Unknown keys (and last) are kept as they are.
cfg_py() {
  "$PYTHON" -I -c '
import json, os, sys
mode, cfg, legacy = sys.argv[1:4]
def bad(msg):
    print(msg, file=sys.stderr)
    sys.exit(1)
def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as exc:
        bad("%s is not readable JSON (%s); left unchanged" % (path, exc))
def agents_ok(a):
    return isinstance(a, dict) and all(isinstance(k, str) and k and isinstance(v, str)
                                       and os.path.isabs(v) for k, v in a.items())
if os.path.exists(cfg):
    source, d = "json", load(cfg)
    if not isinstance(d, dict):
        bad(cfg + " is not a JSON object; left unchanged")
    if "bind" in d and not isinstance(d["bind"], str):
        bad(cfg + ": bind must be a string; left unchanged")
    if "port" in d and (type(d["port"]) is not int or not 1 <= d["port"] <= 65535):
        bad(cfg + ": port must be an integer 1-65535; left unchanged")
    if "agents" in d and not agents_ok(d["agents"]):
        bad(cfg + ": agents must map names to absolute paths; left unchanged")
    if "last" in d and not isinstance(d["last"], dict):
        bad(cfg + ": last must be an object; left unchanged")
elif os.path.exists(legacy):
    source, d = "legacy", {"agents": load(legacy)}
    if not agents_ok(d["agents"]):
        bad(legacy + " is not a JSON object of agent to absolute path; left unchanged")
else:
    source, d = "new", {"agents": {}}
agents = d.get("agents", {})
if mode == "read":
    agent, adir = sys.argv[4:6]
    state = ("none" if not agent else "new" if agent not in agents
             else "same" if agents[agent] == adir else "differs")
    print("source\t" + source)
    print("bind\t%s" % d.get("bind", ""))
    print("port\t%s" % d.get("port", ""))
    print("agents\t" + (" ".join("%s=%s" % kv for kv in agents.items()) or "(none)"))
    print("agent\t" + state)
    sys.exit(0)
bind, port, set_bind, set_port, agent, adir = sys.argv[4:10]
if source == "json":
    before = json.loads(json.dumps(d))
    if set_bind == "1":
        d["bind"] = bind
    if set_port == "1":
        d["port"] = int(port)
else:
    before = None
    d = {"bind": bind, "port": int(port), "agents": dict(agents)}
if agent and agent not in d.get("agents", {}):
    d.setdefault("agents", {})[agent] = adir
if d == before:
    print("kept")
    sys.exit(0)
# Named like the server temp files, which .gitignore covers.
part = os.path.join(os.path.dirname(cfg), ".ergosphere.json.install.tmp")
try:
    os.makedirs(os.path.dirname(cfg), exist_ok=True)
    with open(part, "w", encoding="utf-8") as f:
        f.write(json.dumps(d, indent=2) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(part, cfg)
except OSError as exc:
    bad("could not write %s (%s)" % (cfg, exc))
if load(cfg) != d:
    bad("read-back: %s does not hold the intended settings" % cfg)
print("wrote")' "$@" </dev/null
}

# The file the server reads: ERGOSPHERE_CONFIG when set (relative to the
# server's cwd, the install dir), else ergosphere.json next to ergosphere.py.
# A legacy cwd-defaults.json is looked for next to it, as the server does.
set_config_file() {
  local c=${ERGOSPHERE_CONFIG:-}
  if [[ -z "$c" ]]; then
    CFG_FILE="$DEST/ergosphere.json"
  else
    # Same expansion as the server (pathlib expanduser), ~user included.
    # The trailing "." keeps a newline at the end of the name from $( ).
    if [[ "$c" == \~* ]]; then
      c=$("$PYTHON" -I -c 'import pathlib, sys; print(pathlib.Path(sys.argv[1]).expanduser(), end=".")' "$c" 2>/dev/null) ||
        fail check "ERGOSPHERE_CONFIG=${ERGOSPHERE_CONFIG}: cannot find that home directory"
      c=${c%.}
    fi
    if [[ "$c" != /* ]]; then c="$DEST/$c"; fi
    CFG_FILE=$c
  fi
  LEGACY_FILE="${CFG_FILE%/*}/cwd-defaults.json"
}

# Sets CFG_SOURCE (json, legacy or new), CFG_BIND, CFG_PORT, CFG_AGENTS and
# AGENT_STATE (none, new, same, differs) from the config on disk.
read_config() {
  local out k v
  out=$(cfg_py read "$CFG_FILE" "$LEGACY_FILE" "$AGENT" "$AGENT_DIR" 2>&1) ||
    fail check "$out"
  while IFS=$'\t' read -r k v; do
    case "$k" in
      source) CFG_SOURCE=$v ;;
      bind) CFG_BIND=$v ;;
      port) CFG_PORT=$v ;;
      agents) CFG_AGENTS=$v ;;
      agent) AGENT_STATE=$v ;;
    esac
  done <<<"$out"
}

# Resolves bind and port: --bind/--port (or ERGOSPHERE_PORT) > ergosphere.json
# > defaults. OLD_* is where a server from this install should be listening now.
load_config() {
  set_config_file
  read_config
  set_bind "${CFG_BIND:-127.0.0.1}"
  set_port "${CFG_PORT:-9241}"
  OLD_BIND=$BIND OLD_PORT=$PORT
  if [[ -n "$ARG_BIND" ]]; then set_bind "$ARG_BIND"; fi
  if [[ -n "$ARG_PORT" ]]; then set_port "$ARG_PORT"; fi
  # With no ergosphere.py in the install dir no server from it can be running,
  # so there is no old address to probe (a config without a port means 9241).
  if [[ "$CFG_SOURCE" != json || ! -f "$DEST/ergosphere.py" ]]; then OLD_BIND=$BIND OLD_PORT=$PORT; fi
}

# Checks that depend on the chosen settings. Still before any download.
check_target() {
  local cfg=$CFG_FILE up old=0 old_pid=""
  printf 'Checking install target:\n'
  if [[ -e "$DEST" && ! -d "$DEST" ]]; then
    row invalid dir "$DEST exists and is not a directory"
  elif [[ -d "$DEST" && ( ! -w "$DEST" || ! -x "$DEST" ) ]]; then
    row invalid dir "$DEST is not writable"
  elif [[ -d "$DEST" && ! -f "$DEST/ergosphere.py" && ! -f "$DEST/ergosphere.json" && ! -f "$DEST/cwd-defaults.json" && -n "$(ls -A -- "$DEST")" ]]; then
    row invalid dir "$DEST is not empty and is not an Ergosphere install"
  elif [[ -d "$DEST" ]]; then
    row ok dir "$DEST exists"
  else
    up=$DEST
    while [[ ! -e "$up" ]]; do up=${up%/*}; up=${up:-/}; done
    if [[ -d "$up" && -w "$up" && -x "$up" ]]; then
      row ok dir "$DEST will be created"
    else
      row invalid dir "cannot create $DEST ($up is not writable)"
    fi
  fi
  read_config
  if [[ -n "$AGENT" ]]; then
    if [[ ! "$AGENT" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]; then
      row invalid agent "name must be letters, digits, . _ - : $AGENT"
    elif [[ "$AGENT_DIR" != /* || ! -d "$AGENT_DIR" || "$AGENT_DIR" =~ [\"\\[:cntrl:]] ]]; then
      row invalid agent "working directory must be an existing absolute directory without quotes or backslashes"
    else
      case "$AGENT_STATE" in
        same) row ok agent "$AGENT=$AGENT_DIR already set" ;;
        differs) row warn agent "$AGENT not changed, use Settings (the config has another directory for it)" ;;
        *) row ok agent "$AGENT=$AGENT_DIR will be added" ;;
      esac
    fi
  fi
  case "$CFG_SOURCE" in
    json) row ok config "$cfg present: agents $CFG_AGENTS" ;;
    legacy) row ok config "missing; will be created from cwd-defaults.json (kept as is): agents $CFG_AGENTS" ;;
    *) row ok config "$cfg missing; will be created" ;;
  esac
  if (( PORT < 1024 )) && [[ "$EUID" -ne 0 ]]; then
    row invalid port "$PORT is privileged; pick a port above 1023"
  fi
  if [[ "$BIND" != 0.0.0.0 ]] && ! is_loopback "$BIND" && ! "$PYTHON" -I -c '
import socket, sys
socket.socket().bind((sys.argv[1], 0))' "$BIND" 2>/dev/null; then
    fail check "$BIND is not an address of this machine"
  fi
  # A bind/port change: the server from this install still listens on the
  # saved address and is restarted later, so only the new address must be free.
  if ! same_addr "$OLD_BIND:$OLD_PORT" "$BIND:$PORT"; then
    probe "$OLD_BIND" "$OLD_PORT"
    if [[ "$PROBE" == match || "$PROBE" == moved ]]; then
      same_install
      old=1 old_pid=$PROBE_PID
      row ok server "Ergosphere from this dir running on ${PROBE_AT}, pid $PROBE_PID; it moves to ${BIND}:${PORT}"
    fi
  fi
  # The new address is probed even when only the bind changed (#142): another
  # program may already listen there on the same port.
  probe "$BIND" "$PORT"
  # With old=1 this install's server was already found and reported above; it
  # may answer on the new address too (a move from or to 0.0.0.0): self.
  if [[ "$old" -eq 1 && ( "$PROBE" == match || "$PROBE" == moved ) && "$PROBE_PID" == "$old_pid" ]]; then
    PROBE=self
  fi
  if [[ "$PROBE" == down && "$old" -eq 0 ]]; then probe_own; fi
  if [[ "$PROBE" == match || "$PROBE" == moved ]]; then same_install; fi
  if [[ "$PROBE" == down || "$PROBE" == moved || "$PROBE" == self ]] && wild_busy; then PROBE=other; fi
  case "$PROBE" in
    self) ;;
    match) row ok server "Ergosphere from this dir already running on ${BIND}:${PORT}, pid $PROBE_PID" ;;
    moved) row ok server "Ergosphere from this dir running on ${PROBE_AT}, pid $PROBE_PID; it moves to ${BIND}:${PORT}" ;;
    down) row ok server "port $PORT is free" ;;
    *) row invalid server "port $PORT is in use by something that is not this Ergosphere at ${BIND}; it was not touched" ;;
  esac
  if is_loopback "$BIND"; then
    row ok bind "$BIND (loopback)"
  else
    row warn bind "$BIND: anyone who can reach port $PORT can run grok as this user"
  fi
  find_release
  if [[ ${#BLOCKERS[@]} -eq 0 ]]; then verify_release; fi
  if [[ ${#BLOCKERS[@]} -gt 0 ]]; then
    fail check "blocked by ${BLOCKERS[*]} (see above); nothing was changed"
  fi
}

# The release to install: --version, else the tag that GitHub's
# releases/latest page redirects to (a plain redirect, no API rate limit).
find_release() {
  local url="${ERGOSPHERE_INSTALL_LATEST_URL:-https://github.com/JuliusPIV/ergosphere/releases/latest}" loc
  if [[ "$PINNED" -eq 1 ]]; then
    row ok release "$RELEASE (--version)"
  elif [[ -n "${ERGOSPHERE_INSTALL_SOURCE_URL:-}" ]]; then
    row ok release "from ERGOSPHERE_INSTALL_SOURCE_URL"
    return 0
  else
    loc=$("$CURL" --proto '=http,https' -fsS --connect-timeout 15 --max-time 30 -o /dev/null \
      -w '%{redirect_url}' -- "$url" 2>/dev/null) || loc=""
    RELEASE=${loc##*/tag/}
    if [[ "$RELEASE" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
      row ok release "$RELEASE (latest)"
    else
      row missing release "could not find the latest release at $url; pass --version vA.B.C"
      return 0
    fi
  fi
  SOURCE_URL="https://github.com/JuliusPIV/ergosphere/archive/refs/tags/${RELEASE}.tar.gz"
}

# Only a bind chosen in this run is confirmed; a saved one was confirmed when set.
approve_bind() {
  if [[ -z "$ARG_BIND" ]] || is_loopback "$BIND" || [[ "$ASSUME_YES" -eq 1 ]]; then
    return 0
  fi
  tty_ok || fail check "non-loopback bind $BIND needs confirmation on a terminal, or --yes"
  printf 'Warning: anyone who can reach %s:%s can run grok as this user. Continue? [y/N] ' "$BIND" "$PORT" >/dev/tty
  IFS= read -r REPLY </dev/tty || REPLY=
  case "${REPLY%$'\r'}" in
    y|Y|yes|YES) ;;
    *) fail check "non-loopback bind $BIND was not approved; nothing was changed" ;;
  esac
}

download() {
  local url="${ERGOSPHERE_INSTALL_SOURCE_URL:-$SOURCE_URL}" hits types
  STAGE=$(mktemp -d "${TMPDIR:-/tmp}/ergosphere-install.XXXXXX") || fail download "could not create a temp dir"
  # Absolute, because verify_release cds into STAGE before running the release
  # check, and a relative TMPDIR would make SRC and the config path wrong there.
  STAGE=$(cd -- "$STAGE" && pwd) || fail download "could not resolve the temp dir"
  printf 'download: %s\n' "$url"
  "$CURL" --proto '=http,https' -fsSL --connect-timeout 15 --max-time 120 \
    -o "$STAGE/src.tar.gz" -- "$url" || fail download "could not fetch $url"
  # Only plain files and dirs: a link could point outside the install dir.
  # GNU tar itself strips leading / and refuses .. members.
  types=$(tar -tvzf "$STAGE/src.tar.gz" 2>/dev/null | cut -c1 | sort -u | tr -d '\n') ||
    fail download "archive is damaged or truncated"
  [[ "$types" =~ ^[-d]+$ ]] || fail download "archive holds links or special files"
  mkdir "$STAGE/x"
  tar -xzf "$STAGE/src.tar.gz" -C "$STAGE/x" --no-same-owner 2>/dev/null ||
    fail download "archive is damaged or truncated"
  hits=("$STAGE"/x/*/ergosphere.py)
  [[ ${#hits[@]} -eq 1 && -f "${hits[0]}" ]] || fail download "archive does not hold one ergosphere.py"
  SRC=${hits[0]%/ergosphere.py}
}

# vendor_names FILE: the vendor file names the release's ergosphere.py serves
# (its VENDOR_FILES literal), one per line. ast only parses the file; nothing
# from it runs. This installer comes from main, so the list must come from the
# release, not from here (#194).
vendor_names() {
  "$PYTHON" -I -B -c '
import ast, sys
try:
    with open(sys.argv[1], "rb") as f:
        tree = ast.parse(f.read())
    node = [n for n in tree.body if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "VENDOR_FILES" for t in n.targets)][-1]
    names = [v[0] for v in ast.literal_eval(node.value).values()]
except (OSError, SyntaxError, ValueError, TypeError, AttributeError, IndexError,
        KeyError, RecursionError, MemoryError):
    sys.exit(1)
if not names or not all(isinstance(n, str) and n not in ("", ".", "..") and "/" not in n
                        and "\0" not in n and "\n" not in n for n in names):
    sys.exit(1)
print("\n".join(names))' "$1" </dev/null 2>/dev/null
}

# Before anything changes. --check only looks at the downloaded files and runs
# nothing from them; it and a real run both build the candidate config with
# this installer's own cfg_py and check writability and free space. A real run
# also runs the release's own --check (vendor
# files, grok, the server's config validators) against the config this run
# would write, built in STAGE from copies; that --check never writes config.
verify_release() {
  local out sb=0 sp=0 cand legacy f names missing=()
  download
  if ! names=$(vendor_names "$SRC/ergosphere.py"); then
    row invalid release "cannot read the vendor file list (VENDOR_FILES) from its ergosphere.py"
    return 0
  fi
  while IFS= read -r f; do
    if [[ ! -f "$SRC/vendor/$f" ]]; then missing+=("vendor/$f"); fi
  done <<<"$names"
  if [[ ${#missing[@]} -gt 0 ]]; then
    row invalid release "archive is missing ${missing[*]}"
    return 0
  fi
  cand="$STAGE/cfg/ergosphere.json" legacy="$STAGE/cfg/cwd-defaults.json"
  mkdir -- "$STAGE/cfg" || fail download "could not create $STAGE/cfg"
  # Copy only the file the server would read: the legacy file is ignored once
  # ergosphere.json exists, so an unreadable one must not block the run.
  if [[ -e "$CFG_FILE" ]]; then
    cp -- "$CFG_FILE" "$cand" || fail check "could not read $CFG_FILE"
  elif [[ -e "$LEGACY_FILE" ]]; then
    cp -- "$LEGACY_FILE" "$legacy" || fail check "could not read $LEGACY_FILE"
  fi
  if [[ -n "$ARG_BIND" ]]; then sb=1; fi
  if [[ -n "$ARG_PORT" ]]; then sp=1; fi
  if ! out=$(cfg_py write "$cand" "$legacy" "$BIND" "$PORT" "$sb" "$sp" "$AGENT" "$AGENT_DIR" 2>&1); then
    out=${out//"$cand"/"$CFG_FILE"}
    row invalid config "${out//$'\n'/; }"
    return 0
  fi
  check_writes "$out" "$cand"
  if [[ "$WANT_CHECK" -eq 1 ]]; then
    row ok release "archive holds ergosphere.py and its vendor files (--check runs nothing from it)"
    return 0
  fi
  if out=$(cd -- "$STAGE" && unset ERGOSPHERE_PORT && PATH="${GROK%/*}:$PATH" ERGOSPHERE_CONFIG="$cand" \
      "$PYTHON" -I -B "$SRC/ergosphere.py" --check </dev/null 2>&1); then
    row ok release "ergosphere.py --check passed with the settings this run writes"
  else
    out=${out//"$cand"/"$CFG_FILE"}
    row invalid release "ergosphere.py --check failed: ${out//$'\n'/; }"
  fi
}

# Sets UP to the path itself when it exists, else its nearest existing parent.
# A variable, not $( ): that would drop a newline at the end of a folder name.
existing_up() {
  UP=$1
  while [[ ! -e "$UP" ]]; do UP=${UP%/*}; UP=${UP:-/}; done
}

# Prints the free KiB on the filesystem holding $1, or nothing when it cannot
# be read (callers treat empty as "could not read"). python3 is a checked
# prerequisite; stat, df and awk are not, and df --output is GNU-only.
# Root may also write into the blocks the filesystem reserves for root.
free_kib() {
  "$PYTHON" -I -c 'import os, sys
s = os.statvfs(sys.argv[1])
blocks = s.f_bfree if os.geteuid() == 0 else s.f_bavail
print(blocks * s.f_frsize // 1024)' "$1" 2>/dev/null </dev/null || true
}

# file_kib DIR SRC DEST: prints the device of DIR (symlinks followed: a
# symlinked vendor/ reports its target's filesystem, the one the copy uses);
# the KiB a copy of SRC takes there (rounded up to DIR's fragment size); and
# the KiB DEST and DEST.part hold now (their allocated blocks; 0 when missing
# or DEST is empty). One python3 call per file, not stat: see free_kib.
file_kib() {
  "$PYTHON" -I -c 'import os, sys
d, src, dst = sys.argv[1:4]
fr = os.statvfs(d).f_frsize or 4096
def held(p):
    return os.stat(p).st_blocks * 512 // 1024 if p and os.path.isfile(p) else 0
copy = -(-os.stat(src).st_size // fr) * fr
print(os.stat(d).st_dev, -(-copy // 1024), held(dst), held(dst + ".part" if dst else ""))' "$@" 2>/dev/null </dev/null || true
}

# Developer files in the release archive; the server never reads them (#97).
# Not export-ignore: ghflow's reviewers read a git archive of the repo.
# install_files and check_writes both use this, so the gate never checks a
# folder the install will not write in.
is_dev_file() {
  case "$1" in tests/*|docs/*|.git*|.ghflow*|install.sh) return 0 ;; esac
  return 1
}

# check_writes CFG_RESULT CANDIDATE. Every folder install_files and
# write_config will write in must be writable now (-w/-x, no probe writes),
# and each filesystem must hold what is copied there, so a read-only folder or
# a full disk stops at the gate instead of after half the files are replaced.
# CFG_RESULT is cfg_py's answer for the candidate config: wrote or kept.
check_writes() {
  local rel dir up dev new old part k free cfg_dir cfg_need dirs=() bad=()
  # Per filesystem (st_dev): running net growth, peak need, and a path to ask for its free space.
  # A symlinked folder such as vendor/ can sit on another disk than DEST.
  local -A net=() need=() fs_path=() seen=()
  while IFS= read -r -d '' rel; do
    rel=${rel#./}
    if [[ "$rel" == cwd-defaults.json || "$rel" == ergosphere.json || "$rel" == ergosphere.log ]]; then continue; fi
    if is_dev_file "$rel"; then continue; fi
    [[ "$(sha_of "$SRC/$rel")" != "$(sha_of "$DEST/$rel")" ]] || continue
    # install_files copies each file beside the old one, then moves it over,
    # which frees the old one. So the peak is the top of the running total in
    # the same order: earlier files' net growth plus this copy. The sum of all
    # new sizes would refuse an upgrade that replaces the files one at a time.
    # A stale .part from an earlier failed run is truncated by cp before the
    # copy is written, so its blocks are free again before the copy needs them.
    dir="$DEST/$rel"
    existing_up "${dir%/*}"; up=$UP
    read -r dev new old part < <(file_kib "$up" "$SRC/$rel" "$DEST/$rel") || true
    if [[ ! "${dev:-}" =~ ^[0-9]+$ || ! "${new:-}" =~ ^[0-9]+$ || ! "${old:-}" =~ ^[0-9]+$ || ! "${part:-}" =~ ^[0-9]+$ ]]; then
      row invalid space "could not read the size of $SRC/$rel"
      return 0
    fi
    fs_path[$dev]=${fs_path[$dev]:-$up}
    net[$dev]=$(( ${net[$dev]:-0} - part ))
    if (( net[$dev] + new > ${need[$dev]:-0} )); then need[$dev]=$(( net[$dev] + new )); fi
    net[$dev]=$(( net[$dev] + new - old ))
    dirs+=("${dir%/*}")
  done < <(cd "$SRC" && find . -type f -print0 | sort -z)
  for dir in ${dirs[@]+"${dirs[@]}"}; do
    existing_up "$dir"; up=$UP
    # One entry per folder: vendor/ holds several files.
    if [[ ( ! -d "$up" || ! -w "$up" || ! -x "$up" ) && -z "${seen[$up]:-}" ]]; then seen[$up]=1; bad+=("$up"); fi
  done
  if [[ "$1" == wrote ]]; then
    existing_up "${CFG_FILE%/*}"; cfg_dir=$UP
    if [[ ( ! -d "$cfg_dir" || ! -w "$cfg_dir" || ! -x "$cfg_dir" ) && -z "${seen[$cfg_dir]:-}" ]]; then bad+=("$cfg_dir"); fi
  fi
  if [[ ${#bad[@]} -gt 0 ]]; then
    row invalid write "not writable: ${bad[*]}"
  else
    row ok write "the install and config folders are writable"
  fi
  for k in "${!need[@]}"; do
    if (( need[$k] <= 0 )); then continue; fi
    free=$(free_kib "${fs_path[$k]}")
    if [[ ! "$free" =~ ^[0-9]+$ ]]; then
      row invalid space "could not read the free space of ${fs_path[$k]}"
    elif (( free < need[$k] )); then
      row invalid space "${fs_path[$k]} has $free KiB free, the release needs ${need[$k]} KiB"
    fi
  done
  if [[ "$1" == wrote ]]; then
    read -r _ cfg_need _ < <(file_kib "$cfg_dir" "$2" "") || true
    free=$(free_kib "$cfg_dir")
    if [[ ! "${cfg_need:-}" =~ ^[0-9]+$ ]]; then
      row invalid space "could not read the size of $2"
    elif [[ ! "$free" =~ ^[0-9]+$ ]]; then
      row invalid space "could not read the free space of $cfg_dir"
    elif (( free < cfg_need )); then
      row invalid space "$cfg_dir has $free KiB free, the config needs $cfg_need KiB"
    fi
  fi
}

# Copies only files whose sha256 differs from the archive, then reads each
# file back by hash. The user's config and log are never in this set.
install_files() {
  local rel n=0 files=0
  if [[ ! -d "$DEST" ]]; then
    mkdir -p -- "$DEST" || fail install "could not create $DEST"
    CHANGED+=("created $DEST")
  fi
  while IFS= read -r -d '' rel; do
    rel=${rel#./}
    if [[ "$rel" == cwd-defaults.json || "$rel" == ergosphere.json || "$rel" == ergosphere.log ]]; then continue; fi
    if is_dev_file "$rel"; then continue; fi
    if [[ "$(sha_of "$SRC/$rel")" != "$(sha_of "$DEST/$rel")" ]]; then
      { mkdir -p -- "$DEST/$(dirname -- "$rel")" &&
        cp -p -- "$SRC/$rel" "$DEST/$rel.part" &&
        mv -f -- "$DEST/$rel.part" "$DEST/$rel"; } 2>/dev/null || fail install "could not write $DEST/$rel"
      printf 'install: updated %s\n' "$rel"
      n=$((n + 1))
      if [[ "$(sha_of "$SRC/$rel")" != "$(sha_of "$DEST/$rel")" ]]; then
        fail install "read-back: $DEST/$rel does not match the archive"
      fi
    fi
    files=$((files + 1))
  done < <(cd "$SRC" && find . -type f -print0 | sort -z)
  [[ "$files" -gt 0 ]] || fail install "archive has no files"
  printf 'install: %s package files match the archive by sha256 (%s updated)\n' "$files" "$n"
  if [[ "$n" -gt 0 ]]; then CHANGED+=("$n package files"); fi
}

# "sha256 path" of every developer file in the releases whose installer
# copied them into DEST (all 15 releases before #97). Fixed: later
# installers copy none. Built from each tag's git archive.
OLD_DEV_FILES='
ac0752c3bd9baa66515814b556c37ba752883519d6774192ca33b0c7071d42b0 docs/images/chat.png
7187fd000376ad59936cdd130f15c283ca870dd540e224b0bd7d2fd747bd8ca8 docs/images/ergosphere-banner.svg
6a0fc91ac5f1d567c8ed3b8df7c46570c9253b0126538644c6e65aeb2c4a8546 docs/images/new-session.png
8447c8a32572a7b1288d16f6d7849036ce5bab70a071d4d3af8538cdac34be5e docs/images/session-list.png
762722e87f71b2efca433ddfa5a00bc0683cb76b61a72ef1f64382eb15de29c9 docs/images/settings.png
169f5a7dd1994c9eb515899b32dadb79a04cd66ef9592e31ae4a4ae0957fe837 .ghflow-allow
34da7c49ff845bafe52636ae7878defe4d26d182175000efad59e55592d4ef5f .ghflow.conf
5abee068f303e3d2c280d9529946a28ac5ad849f64cfafb01eb809d4d12fb7e0 .ghflow.conf
1f20f473aaa065da077385bbf5720c895b58dd467a3a721ba01f1cc792f0d2d7 .gitattributes
2b37aa6016d302851b7caeac134aca546464dd46033c404cf97daab13ad75c51 .gitignore
0c5c4f58cee98c93343176edbd3c2f5911fa15d1bb0ee88b39990c743e9f143b tests/ab/ab.py
442811ad6768f354564266425ff125e9ae6a4bedbe7ae936bec459e0c30457f7 tests/ab/ab.py
5876da9f6e6cae33e1d24dd202a9e7f707c9eedcf76b0cdb40ab4a1542645a50 tests/ab/ab.py
9089b6670a051ec69c30cb15e64ea1ddc0a9f0ca954d407de81c0fe0742a59b6 tests/ab/ab.py
6f1de28b8f625b18e09d491f9b073255ad824a3cf102fb86b8583d45571c5191 tests/ab/browser.js
a7c3136d59866ca66e9831817bb082de0b69b7de8f03f11885e8b40d0f09cec5 tests/ab/browser.js
b10e38e8288cdcf19557c1aa23efc1cadf234112c91648aa6fb6406fbfc6bfc5 tests/ab/browser.js
ddf2595e3be66616d46d03216b24499708aa47afecc18ac72c0984050726867c tests/ab/browser.js
1e9fc601efa91e328ace09eb7bb80b5090aa9f58f06e087e46d6e2a11bc310d3 tests/ab/fakegrok.py
ab52a2879f9de3ec91924fdd7983540bbe4d706f4ae09ac1f0fe8b4477c36168 tests/ab/fakegrok.py
3912af09b0e50f061d9e13b535d9509465a8d118d697026326203053b8125b2e tests/ab/run.sh
80f34c689ba1df54f8fa3824c28d19926d26b4a2d7a61581bc118c693ce2b962 tests/ab/run.sh
9c09c1941061ac933417a6fea5873ba33c9ad313d11c4c5c3fb240ca58c50c3c tests/ab/run.sh
d2ee83c9d5365dcf53535493940bf9d6ccd31cee0a54820410d5f6d829340fb8 tests/ab/run.sh
a71998fbeec9eec5824eabc9b4d70ff3e7f425d71e26ce69e889783ae9a8b33c tests/ab/slow_start.py
c639b9c6bfeed9a8a3b425198f9f1ca2686c92d4936fae66d2c873cb2587d6c4 tests/attach_race_test.py
4ccf2a6823e841c3e9aab6228467e6a8606583c5918a4f5cc268343630850695 tests/config_path_test.py
f63041fb994de2f0fb77bee2f2651d205a317296c1992cf2502d59a74aa2d7af tests/copyright_test.sh
a62b93e8c8cfb70a0b72191cb2c61e2b09edaf22238daaf17ab59d4d67d9318f tests/faq_test.sh
64028e72a1b8af1c5014bbcc1839a6ee3f705492cd5324e0e5e907b23613eb9c tests/free_port.py
f7a9fcbd58b6a45c67cf411d4836d02eb3fa0be4b5c4c4a85c39f08fa0f1c3db tests/high_fd_pty_test.py
5e8431df7856a74ff4e4c78710f36a9c4b5d01be50b05574ed231d4309ce58e6 tests/install_config_home_test.sh
7f4632718a30f9b8f6aac107dcaf8a0bade0f4c46ebea235410891325abec2ad tests/install_config_home_test.sh
5387ba59cca5de6392615067f2c863d76b59246fd3ad775ed12b43e75d1af2ba tests/install_config_noport_test.sh
6c099d4b38e0af2ff7051459bcb4569094a1e702ed1f21bb477571964de082ab tests/install_config_noport_test.sh
35afa1ed0c58572ca14e6f40899c95dfe5bfd7327c1877198e4284a4b153fdda tests/install_config_test.sh
956a599ef2e943e02402ef2f1772aab5fa11260f98afdaad93afc3341e859496 tests/install_config_test.sh
7d896970389d67dbcc290d9443a739c0a95d15fcc4c82450dcb49debdde24728 tests/install_port_menu_test.sh
bd8a51a2ef141feb102fe185bb798ec9155fa834dede986be6ccb3ea8ffb60cf tests/install_port_menu_test.sh
a7d33797d308ff1c61b8b0a843c0018cd70ba608edba890fd916ff1e397e8e18 tests/install_port_taken_test.sh
fcb03ae526aa97747594eb116be5684af2b5cb6ab50f03a303d5b24eb862d09c tests/install_port_taken_test.sh
c881bf76f1721ec9fd5f2de61767c469b07c500a43a57a375c325c216e458ff7 tests/install_verify_release_test.sh
bce6b58d8f2d58c2d1139d289eba189483550e470ad0de084a157479122763d5 tests/keyboard_fit_test.py
c4fcf15b53589df3ef88f4dfcb048bb938e473fb2fca31b5cb2d058672d2b387 tests/keyboard_fit_test.py
547aa4af7ea03d27bdacb4d1aac8131c546663e8a75269ac2f60e75338213a42 tests/launch_args_test.py
c1b98ae61779fdb68751fd1d7df533e0669674686221f68b4702ee55ee2b9386 tests/live_lock_io_test.py
ded26cb928fc326f6c8d96abf2c9a4b506eef7ff53b0defbac1ccb3608601dc4 tests/live_lock_io_test.py
c1a941e54ce209a4074587a856d8f7cae4460ff58872a6d64b31468d151d9a5b tests/missing_config_message_test.py
2f33cc2a84aac82d6657c2b29d63c51128381d6d42bfa9ec68539cb8296b90d6 tests/models_cache_test.py
850468620903b55bcd0b9b075a7f4a35fe9989c0773e31209602c1a701eef8cf tests/notify_marker_test.sh
5dcb5eb4eacbebb68c0def1e895b2909f0034a7a4b017127edf755c2bed38cb4 tests/pending_attach_test.py
a9793101bcb1abc3d81a6002b091d29fab7d9c80bef7edc8ee29c76453e6079d tests/pid_reuse_test.py
56ed11e7f2389b520bacc43a8b7a0aa5701b1875c3b807cf11a3358b4faba41d tests/quit_socket_failed_test.py
a3da2908804c9fc745a16f26e8bc6a6b38bbc430f73a8903e532a4910b509c0a tests/readme_claims_test.sh
7eeb642668075e0e18f1704ba34916ad7e8a5831ccdbb127a285b360fe1e4d3c tests/readme_uninstall_test.sh
2cd4d7d87ac1cc7e155d341c27d23476d4c7c6a09b5c840785e5d1f2aa2eab25 tests/release_version_test.sh
3ce7cc81394c99ba82c8aeac6546aa4874a33b99a824825c62e01be572e268f7 tests/release_version_test.sh
4b1254e1a54e9d7d554323a835279b016be17391c467be91f4e5c0e69f832291 tests/release_version_test.sh
378aefa1a90978590dffbfbd42775f03a2143bac62055ca48c284f06560c8bed tests/restart_config_test.py
141cd4e8ff6921b9db9a693021c302f357a7c1a53b62c7a738cbd70c050f1e27 tests/restart_reply_test.py
70f20f1ade1487d04041e7722200d772e9493601f5a23d6858187448595bed03 tests/restart_reply_test.py
05a67809593bd49082cddc65e469e61e73eb6845a1d299bf274782f087d29384 tests/restart_stop_test.py
29a2a935bb8f46be3393edbe6bd96addbd42258d551c3a07fae3761a34131fdf tests/resume_box_test.py
16e596dfd6e490c98aa22f90f4880820bf165608fea3c2a714c00e20f8bf5b34 tests/resume_race_test.py
997ca191e160bb5f88903973975ea67f9c3d018889225d4b99202165c0d10aa9 tests/roadmap_test.sh
d867403a752a399842338496aab5b19b29cf984e84f686c2a4f35eb8efee1a05 tests/run_all_browser_env_test.sh
6d10664e520af13ee93d017051b3b7717e8e405bd011f966a13ff517653e772e tests/run_all_capture_test.sh
228caafa4d29adf2ed2eeea55aea1b6936bd387f15b8ae334e8abedcab19cf0b tests/run_all.sh
812aa4ec09889365713c8d7991074bb3715ee552c7a9acf9f5661379dd7316c4 tests/run_all.sh
c851d4c473e868cfeb1d92b53ed1bf85d34de5138c5edd0a59d5e70d4ce0b711 tests/run_all.sh
cebc8bd1608732a88d73084a2e808b0f95176507720282c0624c94e5ba85baae tests/scroll_bar_test.py
15da658873dc77543adb3e3c81cd262448e24349aee3c62cb0b6734afa21ac18 tests/session_state_test.py
bdea4b244e2f211cc1963972e5bc7d7f5acac5cc9ac244ab8012d9ba4d731c54 tests/session_state_test.py
a9eda791534215f79499bc96511ad7998c88b390764cce74ec64079b10784ad6 tests/settings_restart_poll_test.py
c90b7acaa740ee39fe74eb51f50b8a01b6efea3b09bbf43277fec12ebcca0524 tests/settings_restart_poll_test.py
d20e56a705062c92a83d7ec03c862bf4eb5de5c4dde2e9f82407c23764e98007 tests/settings_restart_poll_test.py
0d830fdd426a91dfdbea2f39a069e653f87b48a2a87f92bd880c0e9cafc4b29c tests/slow_client_test.py
13805a52233593790aa10b95a044be526df2e225a37b9fb5d02b4f24e812a4e7 tests/slow_spawn_test.py
f20423f8bb5aa60eb210c66eb68586d03e95da861687d0964cfb53249d9867f8 tests/stop_finally_spawn_test.py
82e431459c338dd7cb92331041b89a7a250cac010c05082ffef0e87a90dca20a tests/stopped_open_test.py
4510737fe25a9b9f94485f82c23845281cd423c985ebdb43584a3681dc5011a5 tests/stop_pending_spawn_test.py
619c3ecefe3f3e5fe0e2380cd4d7896a4eb6c1cffbe9caece75518c6c3703c6c tests/test_cmd_test.sh
ec0ac3a38e06823e55631bb3b3194d4359ec0406212bde3a84b174779f14ab9b tests/tls_idle_test.py
3fbdf51c907eb4194d083d02a72971300fe2d47c73d6ef015a9aa15a5635f9ac tests/touch_scroll_test.py
b4ec575ef5a17f833893ba3da606024dee6bfd1d6e61d2964d6718f3a9b26f37 tests/touch_scroll_test.py
bd71a6f691606b7c7e734df1c75b98bb818b4b4fc8a9ce0d271cf2df0bebe65f tests/touch_scroll_test.py
cb2147bc7baa8a914ec759f3124a07f9d1ac641980e1e30b1937b53bedd6df0f tests/touch_scroll_test.py
92a738f1cb3d3dbb61e1af50c77c7a5184c356291af1293348f194540daae1b1 tests/viewport_test.py
d25f73bf53c6efca47966bde2a4578f15253966f22319ceba5b6049c77805367 tests/watchdog_test.py
abb51b59526abe314044d0ad43c5d442962df0b2065208a86fd600e8b9f5f7bf tests/writing_hints_test.py
'
# An old installer copies every developer file of its release in one run, and
# no release dropped one, so every pre-#97 install holds all of the first
# release's. A DEST missing one of these was not written by an old installer:
# a byte-identical file there is the user's own copy, and is kept.
OLD_INSTALL_SET='.ghflow-allow .ghflow.conf .gitignore docs/images/chat.png
docs/images/ergosphere-banner.svg docs/images/new-session.png
docs/images/session-list.png docs/images/settings.png'

# Installers before #97 copied the archive's developer files into DEST, and
# install_files never removes anything (#199). Removes only those: a regular
# file in DEST, reached through no link, at a path install_files skips, whose
# bytes match that path in a pre-#97 release (OLD_DEV_FILES), and only in a DEST
# that holds OLD_INSTALL_SET with a pre-#97 release's bytes (an old installer's
# evidence). Matching this
# archive is not enough: a file that only the current release has was never
# written by an old installer, so a user's copy of it is kept. A user's own
# file or an edited copy at that path is kept. Then the folders that leaves
# empty. A DEST holding .git is a checkout, which no installer wrote: it is
# left alone.
# install.sh is never removed: a user who copies the release's install.sh into
# DEST makes a file the bytes of which cannot be told from an old installer's.
# A stale install.sh is harmless, since the server never reads it.
remove_dev_files() {
  local rel dir real sha known n=0 dirs=()
  if [[ -e "$DEST/.git" || -L "$DEST/.git" ]]; then
    printf 'install: %s holds .git (a checkout), old developer files not checked\n' "$DEST"
    return 0
  fi
  known=$OLD_DEV_FILES
  # Each evidence file must hold a pre-#97 release's bytes, not just exist
  # (#199 r1-1). Only .ghflow.conf ever changed among them, so any mix of
  # listed versions is one real release's set.
  for rel in $OLD_INSTALL_SET; do
    [[ -f "$DEST/$rel" && ! -L "$DEST/$rel" ]] || return 0
    sha=$(sha_of "$DEST/$rel") || return 0
    grep -qxF -- "$sha $rel" <<<"$known" || return 0
  done
  real=$(realpath -- "$DEST") || fail install "could not resolve $DEST"
  while IFS= read -r rel; do
    case "$rel" in tests/*|docs/*|.git*|.ghflow*) ;; *) continue ;; esac
    dir=$(dirname -- "$rel")
    [[ -f "$DEST/$rel" && ! -L "$DEST/$rel" ]] || continue
    # An installer copy has the bytes of some release. Anything else at that
    # path (a user's own script, an edited file) is not ours to delete.
    # An unreadable file cannot be matched, so it is left (set -e would
    # otherwise stop the upgrade after install_files, #199 r2-1).
    sha=$(sha_of "$DEST/$rel") || continue
    grep -qxF -- "$sha $rel" <<<"$known" || continue
    # A linked folder on the way would point the rm outside DEST.
    if [[ "$dir" != . && "$(realpath -- "$DEST/$dir")" != "$real/$dir" ]]; then continue; fi
    rm -f -- "$DEST/$rel" || fail install "could not remove $DEST/$rel"
    printf 'install: removed old developer file %s\n' "$rel"
    n=$((n + 1))
    while [[ "$dir" != . ]]; do dirs+=("$dir"); dir=$(dirname -- "$dir"); done
  done < <(cut -d' ' -f2- <<<"$known" | sort -u)
  # Only folders a removal touched, deepest first, so a folder emptied by its
  # subfolders goes too. rmdir removes only empty folders; links are skipped.
  if [[ ${#dirs[@]} -gt 0 ]]; then
    while IFS= read -r dir; do
      if [[ -d "$DEST/$dir" && ! -L "$DEST/$dir" && "$(realpath -- "$DEST/$dir")" == "$real/$dir" ]]; then
        rmdir -- "$DEST/$dir" 2>/dev/null || true
      fi
    done < <(printf '%s\n' "${dirs[@]}" | sort -ur)
  fi
  if [[ "$n" -gt 0 ]]; then CHANGED+=("$n old developer files removed"); fi
}

# Creates ergosphere.json, or updates only the keys this run sets: bind/port
# when given, a manual agent when its name is new. cwd-defaults.json is never
# changed. The result is read back.
write_config() {
  local cfg=$CFG_FILE out sb=0 sp=0
  if [[ -n "$ARG_BIND" ]]; then sb=1; fi
  if [[ -n "$ARG_PORT" ]]; then sp=1; fi
  if [[ "$AGENT_STATE" == differs ]]; then
    CFG_NOTE="agent ${AGENT} not changed, use Settings ($cfg has another directory for it)"
  fi
  if [[ -n "$AGENT" && "$AGENT_STATE" == new && "$CFG_SOURCE" == json ]]; then AGENT_ADDED=1; fi
  out=$(cfg_py write "$cfg" "$LEGACY_FILE" "$BIND" "$PORT" "$sb" "$sp" "$AGENT" "$AGENT_DIR" 2>&1) ||
    fail install "$out"
  read_config
  [[ "$CFG_SOURCE" == json && ( -z "$CFG_BIND" || "${CFG_BIND,,}" == "${BIND,,}" ) &&
     ( -z "$CFG_PORT" || "$CFG_PORT" == "$PORT" ) ]] ||
    fail install "read-back: $cfg does not hold bind $BIND and port $PORT"
  if [[ -n "$AGENT" && "$AGENT_STATE" == new ]]; then
    fail install "read-back: agent $AGENT is not in $cfg"
  fi
  if [[ "$out" == wrote ]]; then
    printf 'config: wrote %s (read back: bind %s, port %s, agents %s)\n' "$cfg" "$BIND" "$PORT" "$CFG_AGENTS"
    CHANGED+=("config")
  else
    printf 'config: %s already matches\n' "$cfg"
  fi
}

# True when the server pid was started with --bind or --port arguments.
has_addr_args() {
  local arg
  while IFS= read -r -d '' arg; do
    if [[ "$arg" == --bind* || "$arg" == --port* ]]; then return 0; fi
  done <"/proc/$1/cmdline"
  return 1
}

# --check only: says what start_server would do with the server, from the
# same facts, and changes nothing. The archive's runtime fingerprint is
# computed here from its bytes, the way ergosphere.py's runtime_fingerprint
# does, so nothing from the download runs (#168). If a release changes that
# formula, the plan says restart where the real run may keep the server.
plan_server() {
  local why="" kids noun digest host
  probe "$OLD_BIND" "$OLD_PORT"
  if [[ "$PROBE" != match && "$PROBE" != moved ]] && ! same_addr "$OLD_BIND:$OLD_PORT" "$BIND:$PORT"; then probe "$BIND" "$PORT"; fi
  if [[ "$PROBE" == down ]]; then probe_own; fi
  if [[ "$PROBE" != match && "$PROBE" != moved ]]; then
    row ok plan "start a server on ${BIND}:${PORT}"
    return 0
  fi
  digest=$("$PYTHON" -I -c '
import hashlib, os, sys
d = hashlib.sha256()
for name in ("ergosphere.py", "vendor/addon-fit.js", "vendor/xterm.css", "vendor/xterm.js"):
    d.update(hashlib.sha256(open(os.path.join(sys.argv[1], name), "rb").read()).digest())
print(d.hexdigest())' "$SRC" </dev/null 2>/dev/null) || digest=""
  if [[ "$PROBE" == moved ]] || ! same_addr "$PROBE_AT" "$BIND:$PORT"; then
    why="settings move it from $PROBE_AT to ${BIND}:${PORT}"
  elif [[ -z "$PROBE_DIGEST" || "$PROBE_DIGEST" != "$digest" ]]; then
    why="runtime differs"
  elif has_addr_args "$PROBE_PID"; then
    why="it was started with --bind/--port; it would then read ergosphere.json"
  elif [[ -n "$AGENT" && "$AGENT_STATE" == new && "$CFG_SOURCE" == json ]]; then
    why="agent $AGENT would be added"
  fi
  if [[ -z "$why" ]]; then
    row ok plan "keep pid $PROBE_PID running (already up to date)"
    return 0
  fi
  # The server's own session count (the one its restart gate uses), read with
  # a GET: nothing is asked to stop. The real run decides again right before
  # a restart; a session can start or end in between.
  host=${PROBE_AT%:*}
  if [[ "$host" == 0.0.0.0 ]]; then host=127.0.0.1; fi
  kids=$("$CURL" --noproxy '*' -s --max-time 3 "http://${host}:${PROBE_AT##*:}/session-info" 2>/dev/null |
    "$PYTHON" -I -c '
import json, sys
n = json.load(sys.stdin).get("running")
print(n if type(n) is int and n >= 0 else "")' 2>/dev/null) || kids=""
  if [[ -z "$kids" ]]; then
    row ok plan "restart pid $PROBE_PID if it has no grok sessions then (it did not report a count): $why"
  elif [[ "$kids" -gt 0 ]]; then
    noun="grok sessions"
    if [[ "$kids" -eq 1 ]]; then noun="grok session"; fi
    row ok plan "keep pid $PROBE_PID running ($kids $noun open): $why"
  else
    row ok plan "restart pid $PROBE_PID (no grok sessions now): $why"
  fi
}

# The server reads bind and port from ergosphere.json, so it runs with no
# address arguments and without ERGOSPHERE_PORT, which would override the file.
start_server() {
  local out deadline at why="" legacy
  out=$(cd -- "$DEST" && unset ERGOSPHERE_PORT && "$PYTHON" ergosphere.py --check </dev/null 2>&1) ||
    fail install "ergosphere.py --check failed: ${out//$'\n'/; }"
  SRV_BIND=$BIND SRV_PORT=$PORT
  probe "$OLD_BIND" "$OLD_PORT"
  if [[ "$PROBE" != match && "$PROBE" != moved ]] && ! same_addr "$OLD_BIND:$OLD_PORT" "$BIND:$PORT"; then probe "$BIND" "$PORT"; fi
  if [[ "$PROBE" == down ]]; then probe_own; fi
  if [[ "$PROBE" == match || "$PROBE" == moved ]]; then
    same_install
    PID=$PROBE_PID
    if [[ "$PROBE" == moved ]] || ! same_addr "$PROBE_AT" "$BIND:$PORT"; then
      why="settings moved it from $PROBE_AT to ${BIND}:${PORT}"
    elif server_stale; then
      why="runtime differs"
    elif has_addr_args "$PID"; then
      why="it was started with --bind/--port; it now reads ergosphere.json"
    elif [[ "$AGENT_ADDED" -eq 1 ]]; then
      # The server reads agents at startup.
      why="agent $AGENT was added"
    fi
    if [[ -z "$why" ]]; then
      printf 'start: already running, pid %s (read back from /health)\n' "$PID"
      return 0
    fi
    # check_target saw the new address free, but the download took time.
    # Probe it again right before the restart, so a taken port stops nothing.
    at=$PROBE_AT
    probe "$BIND" "$PORT"
    if [[ "$PROBE" != down && "$PROBE_PID" != "$PID" ]]; then
      fail start "port $PORT is in use by something that is not this Ergosphere; it was not touched, and pid $PID keeps running on $at (rerun once $PORT is free)"
    fi
    # A restart kills its grok sessions, so only restart a server that has
    # none. The server decides and then takes no new session (#63); a count
    # taken here could miss a session started before the kill. stop (#246)
    # makes it exit and never re-exec; a release without stop gets restart.
    settings_gate "$at" stop
    legacy=0
    if [[ "$GATE" == unknown ]]; then legacy=1; settings_gate "$at" restart; fi
    if [[ "$GATE" == busy ]]; then
      local noun="grok sessions"
      if [[ "$GATE_SESSIONS" -eq 1 ]]; then noun="grok session"; fi
      SRV_BIND=${at%:*} SRV_PORT=${at##*:}
      SERVER_NOTE="Ergosphere pid $PID keeps running as before ($why) because it has $GATE_SESSIONS $noun open; when they are done run: kill $PID, then rerun this installer"
      printf 'start: already running, pid %s, not restarted (%s %s open): %s\n' "$PID" "$GATE_SESSIONS" "$noun" "$why"
      return 0
    fi
    # No answer in 10 s: the request may still be queued there. A stop
    # request has expired by then and is refused. A legacy restart request is
    # still counted against the sessions, so at most an idle server restarts.
    if [[ "$GATE" == "no answer" && "$legacy" -eq 0 ]]; then
      fail start "pid $PID on $at did not answer the stop request in 10 s; nothing was stopped, and the request expires, so it keeps running as it is (rerun this installer)"
    fi
    if [[ "$GATE" == "no answer" ]]; then
      fail start "pid $PID on $at did not answer the restart request in 10 s; nothing was stopped, but it may still restart itself on the new code if it has no grok sessions when it gets to the request (rerun this installer after that)"
    fi
    [[ "$GATE" == ok ]] || fail start "pid $PID on $at did not agree to stop ($GATE); it was left running"
    printf 'start: restarting pid %s (no grok sessions): %s\n' "$PID" "$why"
    if [[ "$legacy" -eq 1 ]]; then
      # SIGTERM right after the restart reply: it wins over the pending
      # restart from v0.2.3 on, so the server exits. Older ones re-exec anyway,
      # into the code just installed, which knows stop: ask that image once.
      kill "$PID" 2>/dev/null || true
      if ! wait_gone "$PID"; then
        settings_gate "${GATE_NEXT:-$at}" stop
        [[ "$GATE" == ok ]] || fail start "pid $PID did not stop after the restart request and then refused to stop ($GATE); it was left running"
      fi
    fi
    wait_gone "$PID" || fail start "pid $PID did not stop; it was left running"
    CHANGED+=("stopped old server $PID")
    probe "$BIND" "$PORT"
  fi
  [[ "$PROBE" == down ]] || fail start "port $PORT is in use by something that is not this Ergosphere; it was not touched"
  # cwd is the install dir. The server finds grok with shutil.which, so
  # keep grok's dir on PATH. exec keeps $! as the server's pid.
  (
    cd -- "$DEST" || exit 1
    unset ERGOSPHERE_PORT
    export PATH="${GROK%/*}:$PATH"
    exec nohup "$PYTHON" "$DEST/ergosphere.py"
  ) >>"$DEST/ergosphere.log" 2>&1 </dev/null &
  STARTED_PID=$!
  deadline=$((SECONDS + 10))
  while (( SECONDS < deadline )); do
    probe "$BIND" "$PORT"
    if [[ "$PROBE" == match && "$PROBE_PID" == "$STARTED_PID" ]]; then
      [[ "$(readlink "/proc/$STARTED_PID/cwd")" == "$(realpath -- "$DEST")" ]] ||
        fail start "server pid $STARTED_PID is not running in $DEST"
      ! has_addr_args "$STARTED_PID" || fail start "server pid $STARTED_PID has --bind/--port arguments"
      VERIFIED=1 PID=$STARTED_PID
      printf 'start: started pid %s in %s on %s:%s from ergosphere.json (read back from /health and /proc)\n' "$PID" "$DEST" "$BIND" "$PORT"
      CHANGED+=("server started")
      return 0
    fi
    kill -0 "$STARTED_PID" 2>/dev/null || break
    sleep 0.2
  done
  tail -n 20 -- "$DEST/ergosphere.log" >&2 || true
  fail start "server did not answer /health as pid $STARTED_PID on ${BIND}:${PORT}"
}

summary() {
  local url="http://${SRV_BIND}:${SRV_PORT}/" args=() base=() rerun env="" c list="" a addrs=()
  local BIND=$SRV_BIND PORT=$SRV_PORT
  if [[ "$BIND" == 0.0.0.0 ]]; then url="http://localhost:${PORT}/"; fi
  # Bind and port are in ergosphere.json, so the rerun line needs only --dir.
  if [[ "$DEST" != "$DEFAULT_DEST" ]]; then base+=(--dir "$DEST"); fi
  if [[ "$PINNED" -eq 1 ]]; then base+=(--version "$RELEASE"); fi
  args=(${base[@]+"${base[@]}"})
  if [[ -n "${ERGOSPHERE_INSTALL_SOURCE_URL:-}" ]]; then
    env="ERGOSPHERE_INSTALL_SOURCE_URL=$(printf '%q' "$ERGOSPHERE_INSTALL_SOURCE_URL") "
  fi
  rerun="curl -fsSL ${SCRIPT_URL} | ${env}bash"
  if [[ ${#args[@]} -gt 0 ]]; then rerun+=" -s -- --auto$(printf ' %q' "${args[@]}")"; fi
  printf '\nErgosphere is running.\n'
  printf '  url:      %s\n' "$url"
  printf '  bind:     %s\n' "$BIND"
  printf '  port:     %s\n' "$PORT"
  printf '  dir:      %s\n' "$DEST"
  printf '  config:   %s\n' "$CFG_FILE"
  printf '            Change settings in the web page under Settings, or rerun with --bind/--port.\n'
  printf '  agents:   %s\n' "$CFG_AGENTS"
  if [[ -n "$CFG_NOTE" ]]; then printf '  note:     %s\n' "$CFG_NOTE"; fi
  if [[ -n "$SERVER_NOTE" ]]; then printf '  note:     %s\n' "$SERVER_NOTE"; fi
  printf '  mode:     %s\n' "$MODE"
  printf '  log:      %s\n' "$DEST/ergosphere.log"
  printf '  pid:      %s\n' "$PID"
  printf '  stop:     kill %s   (also stops the grok sessions it started; closing a tab does not)\n' "$PID"
  printf '  rerun:    %s\n' "$rerun"
  for c in "${CHANGED[@]}"; do list+="${list:+, }$c"; done
  if [[ -z "$list" && -n "$SERVER_NOTE" ]]; then list="nothing; the running server is not updated yet (see note)"; fi
  printf '  changed:  %s\n' "${list:-nothing (files, config and server already matched)}"
  printf '  grok must already be signed in as this user.\n'
  printf '  access:\n'
  if is_loopback "$BIND"; then
    a=$BIND
    if [[ "$a" == localhost ]]; then a=127.0.0.1; fi
    printf '    This page is only reachable on this machine. From another computer, tunnel it:\n'
    printf '      ssh -N -L %s:%s:%s %s@%s\n' "$PORT" "$a" "$PORT" "$(id -un)" "$(hostname)"
    printf '    and open http://localhost:%s/\n' "$PORT"
    printf '    To listen on the network instead, rerun:\n'
    printf '      curl -fsSL %s | %sbash -s -- --auto%s\n' "$SCRIPT_URL" "$env" \
      "$(printf ' %q' ${base[@]+"${base[@]}"} --bind 0.0.0.0 --yes)"
    return 0
  fi
  if [[ "$BIND" == 0.0.0.0 ]]; then
    for a in $(hostname -I 2>/dev/null); do
      if [[ "$a" =~ ^[0-9.]+$ ]] && ! is_loopback "$a"; then addrs+=("$a"); fi
    done
  else
    addrs=("$BIND")
  fi
  for a in ${addrs[@]+"${addrs[@]}"}; do printf '    http://%s:%s/\n' "$a" "$PORT"; done
  if [[ ${#addrs[@]} -eq 0 ]]; then printf '    no IPv4 address found; use this machine'"'"'s address on port %s\n' "$PORT"; fi
  printf '    There is no login: anyone who can reach port %s can run grok as this user.\n' "$PORT"
}

main() {
  local arg
  if [ -z "${BASH_VERSION:-}" ]; then
    echo "failed at check: run this installer with bash" >&2
    exit 1
  fi
  set -euo pipefail
  RELEASE="" PINNED=0 SOURCE_URL=""
  SCRIPT_URL="https://raw.githubusercontent.com/JuliusPIV/ergosphere/main/install.sh"
  DEFAULT_DEST="${HOME:-}/.local/share/ergosphere"
  DEST=$DEFAULT_DEST BIND=127.0.0.1 PORT=9241 ARG_BIND="" ARG_PORT="" MODE="" WANT_CHECK=0 ASSUME_YES=0
  OLD_BIND="" OLD_PORT="" SRV_BIND="" SRV_PORT="" CFG_SOURCE="" CFG_BIND="" CFG_PORT="" AGENT_STATE=none AGENT_ADDED=0
  AGENT="" AGENT_DIR="" CFG_FILE="" LEGACY_FILE="" CFG_AGENTS="(none)" CFG_NOTE="" SERVER_NOTE="" PID=""
  STAGE="" SRC="" STARTED_PID="" VERIFIED=0 PROBE="" PROBE_PID="" PROBE_DIGEST="" PROBE_AT="" PROBE_SCRIPT="" HELD_BY=""
  PYTHON="" CURL="" GROK="" BLOCKERS=() CHANGED=()
  export PYTHONDONTWRITEBYTECODE=1
  trap cleanup EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM HUP
  # Help must work even when the surrounding installation settings are invalid.
  for arg in "$@"; do
    if [[ "$arg" == --help ]]; then usage; return 0; fi
  done
  parse_args "$@"
  # An explicit --port wins, so a bad ERGOSPHERE_PORT is only checked when used.
  # ERGOSPHERE_PORT counts as a given port, as it does for the server.
  if [[ -z "$ARG_PORT" && -n "${ERGOSPHERE_PORT:-}" ]]; then set_port "$ERGOSPHERE_PORT"; ARG_PORT=$PORT; fi
  check_host
  # --check asks no mode question (automatic unless --manual), but it asks
  # what the real run asks, so it stops where the real run would (#140).
  if [[ "$WANT_CHECK" -eq 0 ]]; then choose_mode; fi
  if [[ "$MODE" == manual ]]; then ask_dir; fi
  [[ -n "${HOME:-}" || "$DEST" != "$DEFAULT_DEST" ]] || fail check "HOME is not set; pass --dir"
  load_config
  if [[ "$MODE" == manual ]]; then ask_manual; fi
  # Every question comes before check_target, whose release check runs the
  # downloaded ergosphere.py in a real run.
  approve_bind
  check_target
  if [[ "$WANT_CHECK" -eq 1 ]]; then
    plan_server
    printf 'ready: checks passed, nothing changed\n'
    return 0
  fi
  install_files
  remove_dev_files
  write_config
  start_server
  summary
}

main "$@"; }