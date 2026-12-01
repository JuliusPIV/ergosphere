"""A/B check for issue #96: a SIGTERM during a Settings restart's log drain stops the server.

  python3 -B restart_drain_stop.py run <code-dir> <port> <work-dir> -> JSON checks on stdout
  python3 -B restart_drain_stop.py summary <A-json> <B-json>         -> table on stdout;
                                                                    exit 1 when a check fails on B

run starts that side's real ergosphere.py with stdout and stderr on a pipe,
reads it to the ready line, then fills the pipe so the next log write blocks
(as a slow or stalled log does).  POST /settings restart: its log line blocks
the log writer, so restart_self's drain waits LOG_DRAIN_WAIT.  Once the
listener is closed (the server is past serve's stop check), SIGTERM, as the
installer sends after the restart gate.  The pid must go: on main it
re-exec'd and served on under the same pid ("did not stop").  Then, with the
log read normally, a restart with no signal must still come back on the same
pid.  grok is the stand-in TUI (fakegrok.py).  Stdlib only.
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import blocked_log  # noqa: E402  (fill, read_until, request, F_SETPIPE_SZ)

STOP_WAIT = 15.0
ORDER = ["stop_in_drain", "restart_no_stop"]


def check(ok, value):
    return {"ok": bool(ok), "value": str(value)[:60]}


def listening(port):
    try:
        socket.create_connection(("127.0.0.1", int(port)), timeout=1).close()
        return True
    except OSError:
        return False


def wait_for(cond, deadline):
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def start(code, port, work, tag):
    home, bin_dir = os.path.join(work, tag, "home"), os.path.join(work, tag, "bin")
    os.makedirs(os.path.join(home, ".grok", "sessions"))
    os.makedirs(bin_dir)
    with open(os.path.join(bin_dir, "grok"), "w") as handle:
        handle.write('#!/bin/bash\nexec -a grok python3 -B "%s/fakegrok.py" "$@"\n' % HERE)
    os.chmod(os.path.join(bin_dir, "grok"), 0o755)
    config = os.path.join(work, tag, "config.json")
    with open(config, "w") as handle:
        json.dump({"bind": "127.0.0.1", "port": int(port)}, handle)
    env = dict(os.environ, HOME=home, ERGOSPHERE_CONFIG=config, PATH=bin_dir + ":" + os.environ["PATH"])
    for name in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "ERGOSPHERE_TOKEN"):
        env.pop(name, None)
    rfd, wfd = os.pipe()
    import fcntl
    fcntl.fcntl(wfd, blocked_log.F_SETPIPE_SZ, 4096)
    filler = os.open("/proc/self/fd/%d" % wfd, os.O_WRONLY | os.O_NONBLOCK)
    server = subprocess.Popen(
        [sys.executable, "-B", os.path.join(code, "ergosphere.py"), "--bind", "127.0.0.1", "--port", str(port)],
        cwd=os.path.join(work, tag), env=env, stdout=wfd, stderr=wfd)
    os.close(wfd)
    return server, rfd, filler


def flow(rfd, log, readers):
    """Read the log from now on (one reader per server); it ends at EOF."""
    if not readers:
        readers.append(threading.Thread(
            target=blocked_log.read_until, args=(rfd, log, ["\x00never\x00"], 60), daemon=True))
        readers[0].start()


def stop(server, rfd, filler, log, path, readers):
    flow(rfd, log, readers)
    if server.poll() is None:
        server.kill()
    server.wait()
    # The last write end: the reader sees EOF and returns before rfd closes.
    os.close(filler)
    readers[0].join(10)
    if not readers[0].is_alive():
        os.close(rfd)
    with open(path, "w") as handle:
        handle.write(log[0].replace("\0", ""))


def stop_in_drain(code, port, work):
    base = "http://127.0.0.1:%s" % port
    server, rfd, filler = start(code, port, work, "drain")
    log, readers = [""], []
    try:
        if not blocked_log.read_until(rfd, log, ["ERGOSPHERE_READY"], 60):
            return check(False, "server not ready")
        blocked_log.fill(filler)
        status, body = blocked_log.request(base, "/settings", {"action": "restart"})
        if status != 200:
            return check(False, "restart %s %s" % (status, body.get("error", "")))
        # The listener closes after serve's stop check; the drain waits behind
        # the blocked log for LOG_DRAIN_WAIT (2 s) from about then.
        if not wait_for(lambda: not listening(port), 10):
            return check(False, "listener never closed")
        server.terminate()
        began = time.monotonic()
        try:
            rc = server.wait(STOP_WAIT)
            return check(True, "exit %s in %.1fs" % (rc, time.monotonic() - began))
        except subprocess.TimeoutExpired:
            pass
        # Let the log flow so a re-exec'd image can answer, then say what runs.
        flow(rfd, log, readers)
        wait_for(lambda: listening(port), 10)
        status, body = blocked_log.request(base, "/health")
        same = status == 200 and body.get("pid") == server.pid
        return check(False, "pid %s left running%s" % (server.pid, ", re-exec'd and serving" if same else ""))
    finally:
        stop(server, rfd, filler, log, os.path.join(work, "drain.log"), readers)


def restart_no_stop(code, port, work):
    base = "http://127.0.0.1:%s" % port
    server, rfd, filler = start(code, port, work, "plain")
    log, readers = [""], []
    try:
        if not blocked_log.read_until(rfd, log, ["ERGOSPHERE_READY"], 60):
            return check(False, "server not ready")
        _status, before = blocked_log.request(base, "/health")
        flow(rfd, log, readers)
        status, body = blocked_log.request(base, "/settings", {"action": "restart"})
        if status != 200:
            return check(False, "restart %s %s" % (status, body.get("error", "")))

        def back():
            code_, now = blocked_log.request(base, "/health", timeout=1)
            return code_ == 200 and now.get("started") != before.get("started")

        if not wait_for(back, 30):
            return check(False, "did not come back in 30s (alive=%s)" % (server.poll() is None))
        _status, now = blocked_log.request(base, "/health")
        return check(now.get("pid") == server.pid, "back on pid %s (was %s)" % (now.get("pid"), server.pid))
    finally:
        stop(server, rfd, filler, log, os.path.join(work, "plain.log"), readers)


def run(code, port, work):
    checks = {}
    for name, fn in (("stop_in_drain", stop_in_drain), ("restart_no_stop", restart_no_stop)):
        try:
            checks[name] = fn(code, port, work)
        except (OSError, ValueError) as exc:
            checks[name] = check(False, "error: %s" % exc)
    return {"checks": checks}


def summary(apath, bpath):
    load = lambda p: (json.load(open(p)).get("checks") or {}) if os.path.exists(p) and os.path.getsize(p) else {}
    a, b = load(apath), load(bpath)
    width = 40
    lines = ["", "Issue #96: SIGTERM while a Settings restart drains a blocked log; the pid must exit",
             "%-16s %-*s %-*s %s" % ("check", width, "A", width, "B", "same")]
    failed = []
    for name in ORDER:
        ca = a.get(name) or {"ok": False, "value": "not run"}
        cb = b.get(name) or {"ok": False, "value": "not run"}
        cell = lambda c: ("%s %s" % ("PASS" if c["ok"] else "FAIL", c["value"]))[:width]
        if not cb["ok"]:
            failed.append(name)
        lines.append("%-16s %-*s %-*s %s" % (name, width, cell(ca), width, cell(cb), "yes" if ca == cb else "NO"))
    if failed:
        lines.append("FAIL on B: %s" % ", ".join(failed))
    print("\n".join(lines))
    return 1 if failed else 0


def main(argv):
    if len(argv) == 5 and argv[1] == "run":
        os.makedirs(argv[4], exist_ok=True)
        print(json.dumps(run(argv[2], argv[3], argv[4])))
        return 0
    if len(argv) == 4 and argv[1] == "summary":
        return summary(argv[2], argv[3])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
