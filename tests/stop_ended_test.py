"""A tab attached when the server stops gets the ended frame (issue #254).

Runs tests/ab/stop_ended.py on this checkout: every order a server stop can
take against one /term handler (before its read loop, while reading, a second
tab, a Settings restart, Quit at the same time, a tab that closes, a stalled
state scan, an attach after shutdown, a real SIGTERM to serve()), each forced
with hooks.

Run: ERGOSPHERE_TEST_PORT=<spare port> python3 -B tests/stop_ended_test.py
Stdlib only, no network, no real grok.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main():
    port = os.environ.get("ERGOSPHERE_TEST_PORT")
    if not port:
        print("FAIL: set ERGOSPHERE_TEST_PORT to a spare port")
        return 1
    proc = subprocess.run(
        [sys.executable, "-B", str(ROOT / "tests" / "ab" / "stop_ended.py"), "run", str(ROOT), port],
        capture_output=True, text=True, timeout=240,
    )
    try:
        checks = json.loads(proc.stdout)["checks"]
    except (ValueError, KeyError):
        print("FAIL: stop_ended.py rc=%s: %s %s" % (proc.returncode, proc.stdout[-500:], proc.stderr[-1500:]))
        return 1
    failed = [n for n, c in checks.items() if not c["ok"]]
    for name, check in checks.items():
        print("%s: %s: %s" % ("PASS" if check["ok"] else "FAIL", name, check["value"]))
    if failed:
        print("FAIL: %s" % ", ".join(failed))
        return 1
    print("PASS: every attached tab gets the ended frame on a server stop")
    return 0


if __name__ == "__main__":
    sys.exit(main())
