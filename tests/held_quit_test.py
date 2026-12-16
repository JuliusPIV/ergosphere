"""A page whose session another Ergosphere server runs offers no Quit (#134).

That page owns no grok and no terminal socket, so Quit there set "quitting"
and nothing ever ended it.  Runs tests/ab/held_quit.py on this checkout: two
throwaway servers on one HOME, the stand-in grok in one, Chrome on the other,
through every way a page gets into or out of the held state (opened held,
Resume into held, Quit while that Resume is pending, take-over ok and refused,
two tabs, the page's server stopping).

Run: NODE_PATH=<node_modules with playwright> python3 -B tests/held_quit_test.py
Uses ERGOSPHERE_TEST_PORT and the port after it when set (run_all), else two free ports.
Skipped without node, playwright or Chrome (/usr/bin/google-chrome or ERGO_CHROME).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Seconds node may run on after the last step stops the page server: the real
# wait is about 1 s; the leftover timer made it about 29 s (#270).
TAIL_LIMIT = 15


def ports():
    if os.environ.get("ERGOSPHERE_TEST_PORT"):
        first = int(os.environ["ERGOSPHERE_TEST_PORT"])
        return first, first + 1
    out = subprocess.run([sys.executable, "-I", str(ROOT / "tests" / "free_port.py"), "2"],
                         capture_output=True, text=True, check=True)
    first = int(out.stdout.strip())
    return first, first + 1


def alive(pid):
    """False once pid has exited, also while it waits unreaped as a zombie."""
    try:
        with open("/proc/%d/stat" % pid) as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


def child_pids(parent):
    """{pid: argv} of parent's direct children, from /proc."""
    found = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % name) as handle:
                ppid = int(handle.read().rsplit(")", 1)[1].split()[1])
            if ppid != parent:
                continue
            with open("/proc/%s/cmdline" % name, "rb") as handle:
                found[int(name)] = handle.read().decode(errors="replace").split("\0")
        except (OSError, IndexError, ValueError):
            continue
    return found


def watch(proc, port, deadline):
    """Run held_quit.py to its end, watching its page server and its node.

    Returns seconds from the page server's exit (step 7 stops it, the last
    step) to node's exit, or None when either was not seen.  Node stays up
    while any timer is pending (#270: a 30 s timer left over from a race)."""
    page_url = "http://127.0.0.1:%s" % port
    server = node = None
    server_gone = node_gone = None
    end = time.monotonic() + deadline
    while True:
        # Checked before the sample, so one sample always follows held_quit.py's
        # exit: it can exit within one sleep of node's exit.
        done = proc.poll() is not None or time.monotonic() >= end
        if server is None or node is None:
            for pid, argv in child_pids(proc.pid).items():
                if server is None and "--port" in argv and str(port) in argv:
                    server = pid
                # The browser run, not the short "require('playwright')" probe before it.
                if node is None and os.path.basename(argv[0]) == "node" and page_url in argv:
                    node = pid
        now = time.monotonic()
        if server is not None and server_gone is None and not alive(server):
            server_gone = now
        if node is not None and node_gone is None and not alive(node):
            node_gone = now
        if done:
            break
        time.sleep(0.1)
    if proc.poll() is None:
        proc.kill()
    proc.wait()
    if server_gone is None or node_gone is None:
        return None
    return node_gone - server_gone


def main():
    tmp = tempfile.mkdtemp(prefix="ergo-held-quit-")
    try:
        port, hold_port = ports()
        with open(os.path.join(tmp, "out.json"), "w+") as out, open(os.path.join(tmp, "err.txt"), "w+") as err:
            proc = subprocess.Popen([sys.executable, "-B", str(ROOT / "tests" / "ab" / "held_quit.py"), "run",
                                     str(ROOT), str(port), str(hold_port), tmp],
                                    stdout=out, stderr=err, text=True, cwd=tmp)
            tail = watch(proc, port, 500)
            out.seek(0)
            err.seek(0)
            stdout, stderr = out.read(), err.read()
        try:
            res = json.loads(stdout)
        except ValueError:
            print("FAIL held_quit.py gave no result: %s" % stderr.strip()[-500:])
            return 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if "unavailable" in res:
        print("SKIP browser: %s" % res["unavailable"])
        return 0
    fails = []
    for name, c in res["checks"].items():
        print("%s %s: %s" % ("ok  " if c["ok"] else "FAIL", name, c["value"]))
        if not c["ok"]:
            fails.append(name)
    if res.get("error"):
        print("browser error: %s" % res["error"])
    # Step 7's real wait ends within a /holder poll (1 s) of the server's exit;
    # a leftover 30 s timer kept node up about 29 s past it (#270).
    ok = tail is not None and tail < TAIL_LIMIT
    print("%s node_exits_after_last_step: %s" % ("ok  " if ok else "FAIL",
          "not observed" if tail is None else "%.1f s after the page server stopped" % tail))
    if not ok:
        fails.append("node_exits_after_last_step")
    print("PASS" if not fails else "FAIL: %s" % ", ".join(fails))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
