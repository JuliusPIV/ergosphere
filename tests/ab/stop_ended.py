"""A tab attached when the server stops gets the ended frame (issue #254).

A /term handler that reached its read loop after STOP was set, but before
kill_all ran Live.shutdown, used to leave the loop and detach first: the ended
frame shutdown then published never reached that tab.  Every case forces its
order with hooks and events (no sleeps):

  stop_before_read   the handler's attach sizing waits until STOP is set;
                     shutdown waits until the handler reads or has detached
  stop_while_reading STOP and kill_all while the handler waits for a frame
  second_tab         one tab reading, a second one in the window above
  restart_no_stop    kill_all without STOP (Settings restart), same window
  quit_during_stop   the tab's Quit and kill_all shut the same grok at once
  tab_gone           the tab closes its socket in the window: stop stays bounded
  slow_scan          the handler's state scan stalls until the stop is done
  attach_after_stop  the handler attaches after shutdown already ran
  sigterm_serve      a real serve() in a child process: SIGTERM lands while
                     the handler is in the window; the tab gets ended and the
                     process exits

In-process servers on real loopback sockets; the "grok" is a sleeping python.
Stdlib only, no network, no real grok.

Run: python3 -B tests/ab/stop_ended.py run <code dir> <port>   (JSON on stdout)
     python3 -B tests/ab/stop_ended.py summary <A.json> <B.json>
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from quit_ended import Tab  # noqa: E402  (a raw /term client; stdlib only)

WAIT = 10
# kill_proc's bound is 3 s per signal; anything near WAIT means a hang.
STOP_BOUND = 5
ORDER = ["stop_before_read", "stop_while_reading", "second_tab", "restart_no_stop",
         "quit_during_stop", "tab_gone", "slow_scan", "attach_after_stop", "sigterm_serve"]


def load(code):
    spec = importlib.util.spec_from_file_location("ergosphere_stop_ended", os.path.join(code, "ergosphere.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Gate:
    """One /term handler's hold points.  Each hold waits for its `go` event."""

    def __init__(self, sizing=False, scan=False, attach=False, shutdown=False):
        self.hold = {"sizing": sizing, "scan": scan, "attach": attach}
        # Live.shutdown of this session waits until this handler reads or detached.
        self.hold_shutdown = shutdown
        self.at = {k: threading.Event() for k in self.hold}
        self.go = {k: threading.Event() for k in self.hold}
        self.reading, self.detached, self.done = threading.Event(), threading.Event(), threading.Event()
        self.moved = threading.Event()  # reading or detached

    def pause(self, point):
        if self.hold[point]:
            self.at[point].set()
            self.go[point].wait(WAIT)


class Hooks:
    def __init__(self, erg):
        self.erg = erg
        self.queue = {}      # sid -> gates the next /term handlers of that id take
        self.mine = {}        # handler thread id -> its gate
        self.waits = {}      # sid -> gates whose handler shutdown waits for
        self.barrier = None  # quit_during_stop: both shutdowns inside kill_proc
        self.barrier_ok = None
        real_term, real_read = erg.Handler._term, erg.Handler._read_frame
        real_attach, real_detach = erg.Live.attach, erg.Live.detach
        real_repaint, real_shutdown = erg.Live.repaint, erg.Live.shutdown
        real_state, real_kill = erg.settled_state, erg.kill_proc
        hooks = self

        def gate():
            return hooks.mine.get(threading.get_ident())

        def term(handler):
            query = urllib.parse.urlsplit(handler.path).query
            sid = (urllib.parse.parse_qs(query).get("resume") or [""])[0]
            pending = hooks.queue.get(sid) or []
            hooks.mine[threading.get_ident()] = pending.pop(0) if pending else None
            try:
                real_term(handler)
            finally:
                g = gate()
                hooks.mine.pop(threading.get_ident(), None)
                if g:
                    g.done.set()

        def read_frame(handler):
            g = gate()
            if g:
                g.reading.set()
                g.moved.set()
            return real_read(handler)

        def settled_state(sid, *a, **k):
            state = real_state(sid, *a, **k)
            if gate():
                gate().pause("scan")
            return state

        def attach(live, handler):
            if gate():
                gate().pause("attach")
            return real_attach(live, handler)

        def repaint(live, *a, **k):
            if gate():
                gate().pause("sizing")
            return real_repaint(live, *a, **k)

        def detach(live, client):
            real_detach(live, client)
            g = gate()
            if g:
                g.detached.set()
                g.moved.set()

        def shutdown(live):
            for g in hooks.waits.get(live.sid, []):
                g.moved.wait(WAIT)
            return real_shutdown(live)

        def kill_proc(proc):
            if hooks.barrier is not None:
                try:
                    hooks.barrier.wait(WAIT)
                except threading.BrokenBarrierError:
                    hooks.barrier_ok = False
            return real_kill(proc)

        erg.Handler._term, erg.Handler._read_frame = term, read_frame
        erg.Live.attach, erg.Live.detach = attach, detach
        erg.Live.repaint, erg.Live.shutdown = repaint, shutdown
        erg.settled_state, erg.kill_proc = settled_state, kill_proc

    def tab(self, port, sid, gate):
        self.queue.setdefault(sid, []).append(gate)
        if gate.hold_shutdown:
            self.waits.setdefault(sid, []).append(gate)
        return Tab(port, sid)


def start_live(erg, cwd):
    sid = str(uuid.uuid4())
    erg.open_live(sid, [sys.executable, "-c", "import time; time.sleep(60)", sid], cwd, 80, 24)
    return sid


def wait(event, what):
    if not event.wait(WAIT):
        raise RuntimeError("never happened: %s" % what)


def timed_kill_all(erg):
    start = time.monotonic()
    erg.kill_all()
    return time.monotonic() - start


def close(tab):
    # Tab.close leaves the fd open (its makefile reader holds it): no FIN.
    try:
        tab.sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    tab.close()


def finish(erg, tabs, gates):
    for tab in tabs:
        close(tab)
    for g in gates:
        g.done.wait(WAIT)
    erg.STOP.clear()


def case_stop_before_read(erg, hooks, port, cwd):
    sid = start_live(erg, cwd)
    g = Gate(sizing=True, shutdown=True)
    tab = hooks.tab(port, sid, g)
    try:
        wait(g.at["sizing"], "attach sizing")
        erg.STOP.set()
        g.go["sizing"].set()
        took = timed_kill_all(erg)
        got = tab.got("ended")
    finally:
        g.go["sizing"].set()
        finish(erg, [tab], [g])
    return got and took < STOP_BOUND, "stop took %.1fs, ended=%s" % (took, got)


def case_stop_while_reading(erg, hooks, port, cwd):
    sid = start_live(erg, cwd)
    g = Gate()
    tab = hooks.tab(port, sid, g)
    try:
        wait(g.reading, "handler reading")
        erg.STOP.set()
        took = timed_kill_all(erg)
        got = tab.got("ended")
    finally:
        finish(erg, [tab], [g])
    return got and took < STOP_BOUND, "stop took %.1fs, ended=%s" % (took, got)


def case_second_tab(erg, hooks, port, cwd):
    sid = start_live(erg, cwd)
    first, second = Gate(), Gate(sizing=True, shutdown=True)
    one = hooks.tab(port, sid, first)
    two = None
    try:
        wait(first.reading, "first tab reading")
        two = hooks.tab(port, sid, second)
        wait(second.at["sizing"], "second tab sizing")
        erg.STOP.set()
        second.go["sizing"].set()
        took = timed_kill_all(erg)
        got1, got2 = one.got("ended"), two.got("ended")
    finally:
        second.go["sizing"].set()
        finish(erg, [t for t in (one, two) if t], [first, second])
    return got1 and got2 and took < STOP_BOUND, "reading=%s window=%s" % (got1, got2)


def case_restart_no_stop(erg, hooks, port, cwd):
    # A Settings restart runs kill_all with STOP clear.
    sid = start_live(erg, cwd)
    g = Gate(sizing=True, shutdown=True)
    tab = hooks.tab(port, sid, g)
    try:
        wait(g.at["sizing"], "attach sizing")
        g.go["sizing"].set()
        took = timed_kill_all(erg)
        got = tab.got("ended")
    finally:
        g.go["sizing"].set()
        finish(erg, [tab], [g])
    return got and took < STOP_BOUND, "stop took %.1fs, ended=%s" % (took, got)


def case_quit_during_stop(erg, hooks, port, cwd):
    # The tab's Quit and kill_all's shutdown both run kill_proc at once.
    sid = start_live(erg, cwd)
    with erg.LIVE_LOCK:
        live = erg.LIVE[sid]
    g = Gate()
    tab = hooks.tab(port, sid, g)
    hooks.barrier, hooks.barrier_ok = threading.Barrier(2), True
    try:
        wait(g.reading, "handler reading")
        erg.STOP.set()
        tab.send({"type": "stop"})
        took = timed_kill_all(erg)
        got = tab.got("ended")
        g.done.wait(WAIT)
        dead = live.proc.poll() is not None
        with erg.LIVE_LOCK:
            gone = sid not in erg.LIVE
    finally:
        hooks.barrier = None
        finish(erg, [tab], [g])
    ok = got and dead and gone and hooks.barrier_ok and took < STOP_BOUND
    return ok, "ended=%s both in kill=%s dead=%s" % (got, hooks.barrier_ok, dead)


def case_tab_gone(erg, hooks, port, cwd):
    # The page closes its socket in the window: the handler leaves on EOF.
    sid = start_live(erg, cwd)
    g = Gate(sizing=True, shutdown=True)
    tab = hooks.tab(port, sid, g)
    try:
        wait(g.at["sizing"], "attach sizing")
        erg.STOP.set()
        close(tab)
        g.go["sizing"].set()
        took = timed_kill_all(erg)
        left = g.done.wait(WAIT)
    finally:
        g.go["sizing"].set()
        finish(erg, [tab], [g])
    return left and took < STOP_BOUND, "stop took %.1fs, handler left=%s" % (took, left)


def case_slow_scan(erg, hooks, port, cwd):
    # The state scan read "running here", then stalled past the whole stop.
    sid = start_live(erg, cwd)
    g = Gate(scan=True)
    tab = hooks.tab(port, sid, g)
    try:
        wait(g.at["scan"], "state scan")
        erg.STOP.set()
        took = timed_kill_all(erg)
        g.go["scan"].set()
        got = tab.got("ended")
    finally:
        g.go["scan"].set()
        finish(erg, [tab], [g])
    return got and took < STOP_BOUND, "stop took %.1fs, ended=%s" % (took, got)


def case_attach_after_stop(erg, hooks, port, cwd):
    # The handler took the Live from LIVE, then attached after shutdown ran.
    sid = start_live(erg, cwd)
    g = Gate(attach=True)
    tab = hooks.tab(port, sid, g)
    try:
        wait(g.at["attach"], "attach")
        erg.STOP.set()
        took = timed_kill_all(erg)
        g.go["attach"].set()
        got = tab.got("ended")
    finally:
        g.go["attach"].set()
        finish(erg, [tab], [g])
    return got and took < STOP_BOUND, "stop took %.1fs, ended=%s" % (took, got)


CHILD = r"""
import argparse, json, os, signal, sys, threading
sys.path.insert(0, sys.argv[1])
import stop_ended as se
erg = se.load(sys.argv[2])
port, out, cwd = int(sys.argv[3]), sys.argv[4], sys.argv[5]
for name in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "ERGOSPHERE_TOKEN", erg.RESTART_FALLBACK_ENV):
    os.environ.pop(name, None)
erg.find_session = lambda s: {"id": s, "cwd": cwd, "title": ""}
hooks = se.Hooks(erg)
real_repaint = erg.Live.repaint
result = {"ended": False}

def repaint(live, *a, **k):
    # The window: the handler is past attach and SIGTERM is already in.
    if hooks.mine.get(threading.get_ident()):
        os.kill(os.getpid(), signal.SIGTERM)
        erg.STOP.wait(se.WAIT)
    return real_repaint(live, *a, **k)

erg.Live.repaint = repaint

def drive():
    import socket, time
    deadline = time.monotonic() + se.WAIT
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            time.sleep(0.05)
    sid = se.start_live(erg, cwd)
    tab = hooks.tab(port, sid, se.Gate(shutdown=True))
    result["ended"] = tab.got("ended")

threading.Thread(target=drive, name="drive", daemon=True).start()
args = argparse.Namespace(bind="127.0.0.1", port=port, tls_cert=None, tls_key=None)
rc = erg.serve(args, {"agents": {}})
# kill_all has run: the ended frame was queued for the tab, or never will be.
for t in threading.enumerate():
    if t.name == "drive":
        t.join(se.WAIT)
with open(out, "w") as fh:
    json.dump({"rc": rc, "ended": result["ended"]}, fh)
"""


def case_sigterm_serve(erg, hooks, port, cwd):
    out = os.path.join(cwd, "child.json")
    script = os.path.join(cwd, "child.py")
    with open(script, "w") as fh:
        fh.write(CHILD)
    code = os.path.dirname(os.path.abspath(erg.__file__))
    start = time.monotonic()
    proc = subprocess.Popen([sys.executable, "-B", script, HERE, code, str(port), out, cwd],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        _, err = proc.communicate(timeout=WAIT * 3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return False, "server did not exit after SIGTERM"
    took = time.monotonic() - start
    try:
        with open(out) as fh:
            res = json.load(fh)
    except (OSError, ValueError):
        return False, "no result, rc=%s: %s" % (proc.returncode, err.decode(errors="replace")[-200:])
    ok = res["ended"] and res["rc"] == 0 and proc.returncode == 0
    return ok, "rc=%s ended=%s exit in %.1fs" % (res["rc"], res["ended"], took)


CASES = {name: globals()["case_" + name] for name in ORDER}


def one(name, *args):
    try:
        ok, value = CASES[name](*args)
    except Exception as exc:
        ok, value = False, "%s: %s" % (type(exc).__name__, exc)
    return {"ok": bool(ok), "value": value}


def run(code, port):
    tmp = tempfile.mkdtemp(prefix="ergo-stop-ended-")
    os.environ["HOME"] = tmp
    checks = {}
    with contextlib.redirect_stdout(io.StringIO()):
        erg = load(code)
        erg.find_session = lambda s: {"id": s, "cwd": tmp, "title": ""}
        hooks = Hooks(erg)
        # The child serve() first: it has exited before this process binds the
        # same port, so the run needs one port only.
        checks["sigterm_serve"] = one("sigterm_serve", erg, hooks, int(port), tmp)
        server = ThreadingHTTPServer(("127.0.0.1", int(port)), erg.Handler)
        server.daemon_threads = True
        server.token = None
        server.tls = False
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            for name in ORDER:
                if name not in checks:
                    checks[name] = one(name, erg, hooks, server.server_address[1], tmp)
        finally:
            erg.STOP.set()
            erg.kill_all()
            server.shutdown()
            server.server_close()
            shutil.rmtree(tmp, ignore_errors=True)
    return {"checks": checks}


def summary(apath, bpath):
    def load_checks(p):
        if os.path.exists(p) and os.path.getsize(p):
            return json.load(open(p)).get("checks") or {}
        return {}
    a, b = load_checks(apath), load_checks(bpath)
    width = 38
    lines = ["", "Issue #254: a tab attached when the server stops gets the ended frame",
             "%-18s %-*s %-*s %s" % ("check", width, "A", width, "B", "same")]
    bad = []
    for name in ORDER:
        ca = a.get(name) or {"ok": False, "value": "not run"}
        cb = b.get(name) or {"ok": False, "value": "not run"}
        cell = lambda c: ("%s %s" % ("PASS" if c["ok"] else "FAIL", c["value"]))[:width]
        if not cb["ok"]:
            bad.append(name)
        lines.append("%-18s %-*s %-*s %s" % (name, width, cell(ca), width, cell(cb),
                                             "yes" if ca["ok"] == cb["ok"] else "NO"))
    if bad:
        lines.append("FAIL on B: %s" % ", ".join(bad))
    print("\n".join(lines))
    return 1 if bad else 0


def main(argv):
    if len(argv) == 4 and argv[1] == "run":
        print(json.dumps(run(argv[2], argv[3])))
        return 0
    if len(argv) == 4 and argv[1] == "summary":
        return summary(argv[2], argv[3])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
