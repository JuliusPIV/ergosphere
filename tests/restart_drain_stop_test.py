"""A SIGTERM or SIGINT that lands after `serve` checked for a stop, while
`restart_self` drains the log or is about to exec, still stops the server
instead of re-exec'ing it under the same pid (issue #96).

Each case forces the signal into one point of the restart path with a hook,
never a sleep:
  print     - the "restarting:" print, after serve's own stop check
  drain     - inside drain_log (the #205 wait, where the installer's kill landed)
  drain2    - two signals inside drain_log
  switch    - caught by the C-level handler between signal.signal's pending
              check and the switch to the default action; Python cannot force
              that race, so the hook writes the byte CPython's C handler writes
              to the wakeup fd
  execve    - right at execve, in a child process: it must die by the signal
  none      - no signal: the restart still execs (no regression)
  emfile    - no signal and no free descriptor for the wakeup pipe: still execs
  emfile_drain - no free descriptor, signal inside drain_log: still stops
signal in serve_forever, kill_all and server_close: tests/restart_stop_test.py.

Run: python3 -B tests/restart_drain_stop_test.py
Stdlib only, no network: `serve` runs with a fake listener and execve stubbed.
"""
import argparse
import errno
import importlib.util
import os
import signal
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXEC_EXIT = 3  # the child's stubbed execve exits with this


class FakeListener:
    server_address = ("127.0.0.1", 1)
    socket = None

    def serve_forever(self):
        pass

    def shutdown(self):
        pass

    def server_close(self):
        pass


def load():
    spec = importlib.util.spec_from_file_location("ergosphere", ROOT / "ergosphere.py")
    erg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(erg)
    for name in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "ERGOSPHERE_TOKEN", erg.RESTART_FALLBACK_ENV):
        os.environ.pop(name, None)
    erg.listen = lambda *_a: FakeListener()
    erg.RESTART.set()
    return erg


def run_serve(erg):
    args = argparse.Namespace(bind="127.0.0.1", port=1, tls_cert=None, tls_key=None)
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    out, err = sys.stdout, sys.stderr
    try:
        return erg.serve(args, {"agents": {}})
    finally:
        sys.stdout, sys.stderr = out, err
        for s, handler in saved.items():
            signal.signal(s, handler)


def check(signum, where):
    erg = load()
    execs, fired = [], []

    def fire(times=1):
        fired.append(where)
        for _ in range(times):
            # Delivered to this thread; its Python handler runs before this returns.
            signal.raise_signal(signum)

    def hooked_print(*a, **_k):
        if where == "print" and not fired and a and str(a[0]).startswith("restarting:"):
            fire()

    erg.print = hooked_print
    real_drain = erg.drain_log

    def hooked_drain(*a, **k):
        # Once: start_log_writer also registers drain_log with atexit.
        if where in ("drain", "drain2", "emfile_drain") and not fired:
            fire(2 if where == "drain2" else 1)
        return real_drain(*a, **k)

    erg.drain_log = hooked_drain
    real_signal = signal.signal
    if where == "switch":
        def hooked_signal(sig, handler):
            if sig == signum and handler == signal.SIG_DFL and not fired:
                fired.append(where)
                fd = signal.set_wakeup_fd(-1)
                signal.set_wakeup_fd(fd)
                if fd >= 0:
                    os.write(fd, bytes([signum]))
            return real_signal(sig, handler)

        erg.signal = type("SignalProxy", (), {})()
        for name in dir(signal):
            if not name.startswith("__"):
                setattr(erg.signal, name, getattr(signal, name))
        erg.signal.signal = hooked_signal
    real_execve, real_pipe = os.execve, os.pipe
    os.execve = lambda *a: execs.append(a[0])
    if where.startswith("emfile"):
        def no_fds():
            raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

        os.pipe = no_fds
    try:
        try:
            rc = run_serve(erg)
        except OSError as exc:
            return ["%s at %s: serve raised %r" % (signal.Signals(signum).name, where, exc)]
    finally:
        os.execve, os.pipe = real_execve, real_pipe
    name = "%s at %s" % (signal.Signals(signum).name, where)
    if where in ("none", "emfile"):
        if not execs:
            return ["no signal (%s): the restart did not exec (rc %r)" % (where, rc)]
        return []
    if not fired:
        return ["%s: the hook never ran (no signal sent), so the window is not guarded" % name]
    if execs:
        return ["%s re-exec'd the server instead of stopping (rc %r)" % (name, rc)]
    if rc != 0:
        return ["%s: serve returned %r, want 0" % (name, rc)]
    return []


def child(signum):
    """Signal right at execve: the process must end by that signal, not exec."""
    erg = load()
    erg.print = lambda *a, **k: None

    def execve(*_a):
        signal.raise_signal(signum)
        os._exit(EXEC_EXIT)

    os.execve = execve
    rc = run_serve(erg)
    os._exit(10 + (rc or 0))


def check_execve(signum):
    name = "%s at execve" % signal.Signals(signum).name
    proc = subprocess.run(
        [sys.executable, "-B", __file__, "child", str(int(signum))],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=60,
    )
    if proc.returncode == -signum:
        return []
    if proc.returncode == EXEC_EXIT:
        return ["%s: the server exec'd anyway" % name]
    return ["%s: exit %r, want killed by the signal: %s" % (name, proc.returncode, proc.stderr.decode()[-300:])]


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "child":
        child(signal.Signals(int(sys.argv[2])))
        return 99
    failures = check(signal.SIGTERM, "none") + check(signal.SIGTERM, "emfile")
    for signum in (signal.SIGTERM, signal.SIGINT):
        for where in ("print", "drain", "drain2", "switch", "emfile_drain"):
            failures += check(signum, where)
        failures += check_execve(signum)
    for failure in failures:
        print("FAIL: " + failure)
    if failures:
        return 1
    print("PASS: a stop during the restart's drain or exec wins; no signal still execs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
