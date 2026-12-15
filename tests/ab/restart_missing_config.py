"""A/B check for issue #106: a Settings restart with the config file deleted
reports the port the restarted server really listens on.

  python3 -B restart_missing_config.py run <code-dir> <port> <work-dir> -> JSON checks on stdout
  python3 -B restart_missing_config.py summary <A-json> <B-json>        -> table on stdout;
                                                                      exit 1 when a check fails on B
  python3 -B restart_missing_config.py serve <code-dir> <default-port> [args]  (internal)

run starts that side's real ergosphere.py with its port only in the config
file (no --port, no ERGOSPHERE_PORT), deletes the file, and presses Restart.
The restarted server falls back to the default port.  "serve" loads
ergosphere.py with DEFAULT_PORT set to a free port from the OS, so the real
default port is never touched; the restart re-execs this same command line,
so the new process gets the same default.  On main the reply named the old
port while the server came back on the default one.  grok is the stand-in TUI
(fakegrok.py).  Stdlib only.
"""
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ORDER = ["restart_missing_config"]
WAIT = 20.0


def check(ok, value):
    return {"ok": bool(ok), "value": str(value)[:70]}


def free_port(avoid):
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port != avoid:
            return port


def request(port, path, body=None):
    url = "http://127.0.0.1:%d%s" % (port, path)
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers={
        "Origin": "http://127.0.0.1:%d" % port, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def health(port, started=None):
    try:
        status, body = request(port, "/health")
    except (OSError, ValueError):
        return None
    if status != 200 or (started is not None and body.get("started") == started):
        return None
    return body


def wait_for(cond, deadline):
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        value = cond()
        if value:
            return value
        time.sleep(0.05)
    return cond()


def run(code, port, work):
    port = int(port)
    default = free_port(port)
    home, bin_dir = os.path.join(work, "home"), os.path.join(work, "bin")
    os.makedirs(os.path.join(home, ".grok", "sessions"))
    os.makedirs(bin_dir)
    with open(os.path.join(bin_dir, "grok"), "w") as handle:
        handle.write('#!/bin/bash\nexec -a grok python3 -B "%s/fakegrok.py" "$@"\n' % HERE)
    os.chmod(os.path.join(bin_dir, "grok"), 0o755)
    config = os.path.join(work, "ergosphere.json")
    with open(config, "w") as handle:
        json.dump({"bind": "127.0.0.1", "port": port}, handle)
    env = dict(os.environ, HOME=home, ERGOSPHERE_CONFIG=config, PATH=bin_dir + ":" + os.environ["PATH"])
    for name in ("ERGOSPHERE_PORT", "NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID", "ERGOSPHERE_TOKEN"):
        env.pop(name, None)
    with open(os.path.join(work, "server.log"), "wb") as log:
        server = subprocess.Popen(
            [sys.executable, "-B", os.path.abspath(__file__), "serve", code, str(default)],
            cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    try:
        before = wait_for(lambda: health(port), WAIT)
        if not before:
            return check(False, "server not up on %d" % port)
        os.unlink(config)
        status, reply = request(port, "/settings", {"action": "restart"})
        if status != 200:
            return check(False, "restart HTTP %s %s" % (status, reply.get("error", "")))
        said = reply.get("port")
        # The restarted process (same pid, new start time) on either port.
        landed = wait_for(lambda: next((p for p in (default, port) if health(p, before["started"])), None), WAIT)
        if not landed:
            return check(False, "reply said %s; no restarted server on %d or %d" % (said, default, port))
        return check(said == landed, "reply said %s, server on %s (old %d, default %d)" % (said, landed, port, default))
    finally:
        server.kill()
        server.wait()


def serve(code, default, argv):
    spec = importlib.util.spec_from_file_location("ergosphere", os.path.join(code, "ergosphere.py"))
    erg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(erg)
    erg.DEFAULT_PORT = int(default)
    return erg.main(argv)


def summary(a_path, b_path):
    def load(path):
        try:
            with open(path) as handle:
                return json.load(handle)
        except (OSError, ValueError):
            return {}
    a, b = load(a_path), load(b_path)
    rc = 0
    for name in ORDER:
        ra, rb = a.get(name), b.get(name)
        sa = "PASS" if ra and ra["ok"] else "FAIL"
        sb = "PASS" if rb and rb["ok"] else "FAIL"
        print("%-24s A %s (%s)  B %s (%s)" % (name, sa, ra and ra["value"], sb, rb and rb["value"]))
        if sb != "PASS":
            rc = 1
    return rc


def main(argv):
    if argv[:1] == ["run"] and len(argv) == 4:
        print(json.dumps({"restart_missing_config": run(*argv[1:])}))
        return 0
    if argv[:1] == ["summary"] and len(argv) == 3:
        return summary(argv[1], argv[2])
    if argv[:1] == ["serve"] and len(argv) >= 3:
        return serve(argv[1], argv[2], argv[3:])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
