"""A /health poll cut off mid-body by a restart is retried, not raised (issue #265).

vendor_snapshot_test.py restarts the server and polls /health until the new
process answers.  The old process can exec while a poll's reply is half sent:
the headers arrive, the body does not, and http.client raises IncompleteRead
(an HTTPException, not an OSError).  health() must treat that poll like a
refused connection and poll again.

Run: python3 -B tests/health_poll_cut_test.py [vendor_snapshot_test.py]
The argument (default: the one next to this file) is the copy whose health()
is tested; tests/ab/checks/health_poll_cut.sh passes each side's.
Stdlib only, no network: a fake server on a loopback ephemeral port whose first
reply is cut after the headers and whose second reply is whole.
"""
import importlib.util
import json
import socket
import sys
import threading
import time
from pathlib import Path

TARGET = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parent / "vendor_snapshot_test.py"
BODY = json.dumps({"ok": True, "started": "new"}).encode()


def load_health(path):
    spec = importlib.util.spec_from_file_location("vendor_snapshot_under_test", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.health


def read_request(conn):
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk


def serve(listener, served):
    """First connection: headers promising a body, then close.  Later ones: the whole reply."""
    while True:
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        with conn:
            read_request(conn)
            head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
            if not served:
                conn.sendall(head % (len(BODY) + 200))
            else:
                conn.sendall(head % len(BODY) + BODY)
            served.append(1)


def main():
    health = load_health(TARGET)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    port = listener.getsockname()[1]
    served = []
    threading.Thread(target=serve, args=(listener, served), daemon=True).start()
    try:
        reply = health(port, time.time() + 10, not_started="old")
    except Exception as exc:  # noqa: BLE001 - the bug is exactly an exception escaping the poll
        return ["health() raised %s: %s; want it to poll again" % (type(exc).__name__, exc)]
    finally:
        listener.close()
    if reply != {"ok": True, "started": "new"}:
        return ["health() returned %r after %d replies; want the whole second reply" % (reply, len(served))]
    if len(served) < 2:
        return ["fake server sent %d replies; want the cut one and then the whole one" % len(served)]
    return []


if __name__ == "__main__":
    failures = main()
    for line in failures:
        print("FAIL: " + line)
    if failures:
        sys.exit(1)
    print("PASS: a /health poll cut off after the headers is polled again")
