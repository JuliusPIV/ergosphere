"""The Settings `stop` action (issue #246): the installer asks an idle server
to stop, and the server exits instead of re-exec'ing itself, with no SIGTERM
needed.  A busy server, an expired request or a request that overlaps a
restart (or another stop) changes nothing.

Cases:
  idle            200, launches refused, shutdown started; `serve` returns 0
                  without restart_self and without any signal
  sigterm         stop accepted, then SIGTERM: still exit 0, no restart_self
  busy            a grok spawning: 409 with the count, flags clear, launch ok
  expired         `until` in the past: 409, flags clear, no shutdown
  bad_until       `until` missing, a string, a bool: 400, flags clear
  restart_pending a restart under way: stop answers 409, RESTART kept, STOP clear
  stop_pending    a stop under way: a restart and a second stop answer 409

Run: python3 -B tests/settings_stop_test.py [case]
Stdlib only, no network: the handler runs against a fake server.
"""
import argparse
import importlib.util
import os
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WAIT = 10  # upper bound for one step, not a timing assumption
SID = "00000000-0000-4000-8000-000000000000"
# A config file that does not exist: the restart case reads none of the user's.
os.environ["ERGOSPHERE_CONFIG"] = os.path.join(tempfile.gettempdir(), "ergosphere-stop-test-%d-none.json" % os.getpid())


class FakeServer:
    def __init__(self):
        self.args = argparse.Namespace(cli_bind=None, cli_port=None, env_port=None, bind="127.0.0.1", port=1)
        self.config = {"bind": "127.0.0.1", "port": 1}
        self.stopped = threading.Event()

    def shutdown(self):
        self.stopped.set()


class Past(Exception):
    """open_live got past its RESTART/STOP checks (raised by the stub holder scan)."""


class World:
    def __init__(self):
        spec = importlib.util.spec_from_file_location("ergosphere", ROOT / "ergosphere.py")
        self.erg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.erg)
        self.erg.print = lambda *a, **k: None
        self.erg.endpoint_problem = lambda *_a: ""
        self.server = FakeServer()

        def holder(_sid):
            raise Past()
        self.erg.session_holder = holder

    def post(self, obj):
        """One /settings request; returns the (code, body) replies."""
        replies = []
        handler = self.erg.Handler.__new__(self.erg.Handler)
        handler.server = self.server
        handler._bound_endpoint = lambda: ("127.0.0.1", 1)
        handler._json_object = lambda: obj
        handler._json = lambda code, body: replies.append((code, body))
        handler._settings()
        return replies

    def stop(self, until=None):
        return self.post({"action": "stop", "until": time.time() + 30 if until is None else until})

    def launch_gate(self):
        try:
            self.erg.open_live(SID, ["grok"], "/", 80, 24)
        except Past:
            return "past"
        except RuntimeError as exc:
            return "refused" if ("restarting" in str(exc) or "stopping" in str(exc)) else "other: %s" % exc
        return "other: returned"

    def flags(self):
        return (self.erg.RESTART.is_set(), self.erg.STOP.is_set())


def code(replies):
    return replies[0][0] if replies else None


class FakeListener:
    """serve_forever handles one stop request (and maybe a SIGTERM), then returns."""
    server_address = ("127.0.0.1", 1)
    socket = None

    def __init__(self, world, signum):
        self.world, self.signum, self.replies = world, signum, None

    def serve_forever(self):
        self.replies = self.world.stop()
        if self.signum:
            os.kill(os.getpid(), self.signum)
            time.sleep(0.2)

    def shutdown(self):
        pass

    def server_close(self):
        pass


def run_serve(signum):
    w = World()
    erg = w.erg
    for name in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "ERGOSPHERE_TOKEN", erg.RESTART_FALLBACK_ENV):
        os.environ.pop(name, None)
    execs = []
    listener = FakeListener(w, signum)
    w.server = listener
    listener.args = argparse.Namespace(cli_bind=None, cli_port=None, env_port=None, bind="127.0.0.1", port=1)
    listener.config = {"bind": "127.0.0.1", "port": 1}
    erg.listen = lambda *_a: listener
    erg.restart_self = lambda *a: execs.append(a) or 0
    args = argparse.Namespace(bind="127.0.0.1", port=1, tls_cert=None, tls_key=None)
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    out, err = sys.stdout, sys.stderr
    try:
        rc = erg.serve(args, {"agents": {}})
    finally:
        sys.stdout, sys.stderr = out, err
        for s, handler in saved.items():
            signal.signal(s, handler)
    return rc, execs, listener.replies


def case_idle():
    failures = []
    w = World()
    replies = w.stop()
    if code(replies) != 200:
        return ["idle: stop replied %r, want 200" % replies]
    if not w.server.stopped.wait(WAIT):
        failures.append("idle: stop accepted but shutdown never started")
    if w.launch_gate() != "refused":
        failures.append("idle: a launch got past an accepted stop")
    rc, execs, replies = run_serve(None)
    if code(replies) != 200:
        failures.append("idle: in serve, stop replied %r, want 200" % replies)
    if execs:
        failures.append("idle: an accepted stop re-exec'd the server (restart_self%r)" % (execs[0],))
    if rc != 0:
        failures.append("idle: serve returned %r after a stop, want 0" % rc)
    return failures


def case_sigterm():
    rc, execs, replies = run_serve(signal.SIGTERM)
    if code(replies) != 200 or execs or rc != 0:
        return ["sigterm: stop %r then SIGTERM: rc %r, restart_self %r" % (replies, rc, execs)]
    return []


def case_busy():
    w = World()
    w.erg.STARTING.add(SID)
    replies = w.stop()
    w.erg.STARTING.discard(SID)
    failures = []
    if code(replies) != 409 or not replies or replies[0][1].get("sessions") != 1:
        failures.append("busy: stop replied %r, want 409 with sessions 1" % replies)
    if any(w.flags()) or w.server.stopped.is_set():
        failures.append("busy: a refused stop left RESTART/STOP %r or started shutdown" % (w.flags(),))
    if w.launch_gate() != "past":
        failures.append("busy: a launch was refused after a refused stop")
    return failures


def case_expired():
    w = World()
    replies = w.stop(time.time() - 1)
    if code(replies) != 409 or any(w.flags()) or w.server.stopped.is_set():
        return ["expired: stop replied %r, flags %r, shutdown %s; want 409 and nothing changed"
                % (replies, w.flags(), w.server.stopped.is_set())]
    return []


def case_bad_until():
    failures = []
    for bad in ("missing", "soon", True):
        w = World()
        obj = {"action": "stop"}
        if bad != "missing":
            obj["until"] = bad
        replies = w.post(obj)
        if code(replies) != 400 or any(w.flags()) or w.server.stopped.is_set():
            failures.append("bad_until/%r: replied %r, flags %r; want 400 and nothing changed" % (bad, replies, w.flags()))
    return failures


def case_restart_pending():
    w = World()
    first = w.post({"action": "restart"})
    if code(first) != 200:
        return ["restart_pending: restart replied %r" % first]
    replies = w.stop()
    if code(replies) != 409 or w.flags() != (True, False):
        return ["restart_pending: stop replied %r, flags %r; want 409 with RESTART kept and STOP clear"
                % (replies, w.flags())]
    return []


def case_stop_pending():
    failures = []
    w = World()
    if code(w.stop()) != 200:
        return ["stop_pending: the first stop was not accepted"]
    for what, obj in (("restart", {"action": "restart"}), ("stop", {"action": "stop", "until": time.time() + 30})):
        replies = w.post(obj)
        if code(replies) != 409 or w.flags() != (True, True):
            failures.append("stop_pending: a %s replied %r, flags %r; want 409 and the stop kept" % (what, replies, w.flags()))
    return failures


CASES = {
    "idle": case_idle,
    "sigterm": case_sigterm,
    "busy": case_busy,
    "expired": case_expired,
    "bad_until": case_bad_until,
    "restart_pending": case_restart_pending,
    "stop_pending": case_stop_pending,
}


def main(argv):
    names = argv or list(CASES)
    failures = []
    for name in names:
        got = CASES[name]()
        print(("FAIL: " + "; ".join(got)) if got else "ok:   %s" % name, flush=True)
        failures += got
    print("PASS" if not failures else "FAIL (%d)" % len(failures))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
