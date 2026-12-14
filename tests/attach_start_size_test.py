"""A page attaching to a grok that has drawn nothing yet does not bump its size (#252).

Every /term attach repaints: the PTY goes one row short, then back, so grok
redraws every cell over the replay.  Right after a Create or a Resume the page
attaches while grok may still be starting.  A grok that reads its size inside
that bump starts one row short of the page (seen as start_size_test's "grok
started at 41x130, the page's terminal is 42x130" on a loaded host).  With
nothing replayed there is nothing to repaint: the attach only sets the page's
size, and the bump stays for an attach that did get a replay.

The order is forced, not timed: the stand-in grok blocks on a FIFO before it
reads its PTY size.  A hook on the server's PTY resize releases it the moment
the size drops below the page's, and waits for the size it read; with no such
drop it is released once the attach has set its size.  A stand-in that drew
first is released only then: it read its size before it drew.

  fresh:    started at the page's size, nothing drawn, attach at that size
  new size: started at another size, nothing drawn (a second tab, or a refit)
  replayed: grok drew something first; the attach still bumps and comes back

Run: python3 -B tests/attach_start_size_test.py [code-dir]
Stdlib only, no network, no real grok: the stand-in is python.
"""
import base64
import contextlib
import importlib.util
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="ergo-attach-size-")
os.environ["HOME"] = os.path.join(TMP, "home")
os.makedirs(os.environ["HOME"])
WAIT = 10

# argv: fifo log draw.  Draws "hi" if draw is "1", waits for the FIFO, then
# logs the PTY size it reads, as grok reads it at start.
STAND_IN = r"""
import fcntl, struct, sys, termios, time
fifo, log, draw = sys.argv[1:4]
if draw == "1":
    sys.stdout.write("hi"); sys.stdout.flush()
with open(fifo) as f:
    f.read()
rows, cols = struct.unpack("HHHH", fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8))[:2]
with open(log, "w") as f:
    f.write("%d %d" % (rows, cols))
time.sleep(60)
"""


def load(code):
    spec = importlib.util.spec_from_file_location("ergosphere", Path(code) / "ergosphere.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def until(pred):
    end = time.monotonic() + WAIT
    while time.monotonic() < end:
        got = pred()
        if got:
            return got
        time.sleep(0.01)
    return None


def attach(port, sid, cols, rows):
    """Open /term and read until the reattach "session" frame; return the socket."""
    origin = "http://127.0.0.1:%d" % port
    sock = socket.create_connection(("127.0.0.1", port), timeout=WAIT * 2)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall(("GET /term?resume=%s&cols=%d&rows=%d HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n"
                  "Origin: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                  "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (
                      sid, cols, rows, port, origin, key)).encode())
    reader = sock.makefile("rb")
    if b" 101 " not in reader.readline():
        sock.close()
        return None
    while reader.readline() not in (b"\r\n", b""):
        pass
    while True:
        head = reader.read(2)
        if len(head) < 2:
            sock.close()
            return None
        n = head[1] & 0x7F
        if n == 126:
            n = int.from_bytes(reader.read(2), "big")
        elif n == 127:
            n = int.from_bytes(reader.read(8), "big")
        payload = reader.read(n)
        if head[0] & 0x0F == 1 and json.loads(payload).get("type") == "session":
            return sock


def run_case(erg, port, name, start, page, draw):
    sid = str(uuid.uuid4())
    case_dir = os.path.join(TMP, name)
    os.makedirs(case_dir)
    fifo = os.path.join(case_dir, "go")
    log = os.path.join(case_dir, "size")
    os.mkfifo(fifo)
    cmd = [sys.executable, "-c", STAND_IN, fifo, log, "1" if draw else "0", sid]
    page_cols, page_rows = page
    sizes = []
    released = threading.Event()
    sized = threading.Event()
    real_resize, real_repaint = erg.resize_pty, erg.Live.repaint
    live_box = {}

    def release():
        if released.is_set():
            return
        released.set()
        with open(fifo, "w") as f:
            f.write("go")
        until(lambda: os.path.exists(log) and os.path.getsize(log) > 0)

    def resize_pty(master, proc, cols, rows):
        live = live_box.get("live")
        if live is not None and proc is live.proc:
            real_resize(master, proc, cols, rows)
            sizes.append((int(rows), int(cols)))
            # A grok still starting reads its size now, inside the bump.  One
            # that drew already read its size before it drew.
            if not draw and int(rows) < page_rows:
                release()
            return
        real_resize(master, proc, cols, rows)

    def repaint(self, *a, **k):
        try:
            return real_repaint(self, *a, **k)
        finally:
            if self is live_box.get("live"):
                sized.set()

    erg.resize_pty, erg.Live.repaint = resize_pty, repaint
    sock = None
    try:
        live, _ = erg.open_live(sid, cmd, TMP, start[0], start[1])
        live_box["live"] = live
        if draw and not until(lambda: bytes(live.buffer)):
            return "%s: the stand-in drew nothing" % name
        sock = attach(port, sid, page_cols, page_rows)
        if sock is None:
            return "%s: /term did not attach" % name
        if not sized.wait(WAIT):
            return "%s: the attach never sized the PTY" % name
        release()
        try:
            got = tuple(int(x) for x in Path(log).read_text().split())
        except (OSError, ValueError):
            return "%s: the stand-in logged no size" % name
        print("%s: PTY sizes set %s, stand-in read %sx%s" % (name, sizes, got[1], got[0]))
        if got != (page_rows, page_cols):
            return "%s: a grok reading its size during the attach got %sx%s, the page is %sx%s" % (
                name, got[1], got[0], page_cols, page_rows)
        dipped = any(r < page_rows for r, _ in sizes)
        if draw and not dipped:
            return "%s: an attach with a replay did not repaint (sizes %s)" % (name, sizes)
        if not draw and dipped:
            return "%s: an attach with nothing replayed bumped the size (sizes %s)" % (name, sizes)
        return None
    finally:
        released.set()
        if not os.path.exists(log):
            # Unblock a stand-in still waiting so kill_all is not slowed.
            fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
            os.close(fd)
        if sock is not None:
            sock.close()
        erg.resize_pty, erg.Live.repaint = real_resize, real_repaint
        erg.kill_all()


CASES = [
    # name, spawn (cols, rows), page (cols, rows), drew before the attach
    ("fresh", (130, 42), (130, 42), False),
    ("new size", (130, 42), (100, 30), False),
    ("replayed", (130, 42), (130, 42), True),
]


def main():
    erg = load(sys.argv[1] if len(sys.argv) > 1 else ROOT)
    erg.REPAINT_PAUSE = 0
    erg.find_session = lambda s: {"id": s, "cwd": TMP, "title": ""}
    server = ThreadingHTTPServer(("127.0.0.1", 0), erg.Handler)
    server.token = None
    server.tls = False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    failures = []
    notes = io.StringIO()
    try:
        for name, start, page, draw in CASES:
            with contextlib.redirect_stdout(notes):
                failure = run_case(erg, port, name, start, page, draw)
            if failure:
                failures.append(failure)
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(TMP, ignore_errors=True)
    for line in notes.getvalue().splitlines():
        if ": PTY sizes set " in line:
            print(line)
    for failure in failures:
        print("FAIL: " + failure)
    if failures:
        return 1
    print("PASS: an attach to a grok that drew nothing sets the page's size with no bump: %s" % (
        ", ".join(c[0] for c in CASES)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
