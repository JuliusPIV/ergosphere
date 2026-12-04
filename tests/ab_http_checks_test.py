"""tests/ab/checks/http_reported.sh: B must report every HTTP check (#179).

Both A/B sides run B's ab.py, so an HTTP check dropped from it is missing on
both sides and the row simply disappears.  Runs the check on a B side folder
written here (no server, no browser):
- B lacks session_list: exit 1, naming it;
- the base tree's ab.py names a check this tree dropped: exit 1, naming it;
- B reports every check: exit 0.

Run: python3 -B tests/ab_http_checks_test.py
"""
import json
import os
import subprocess
import sys
import tempfile

TESTS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(TESTS)
CHECK = os.path.join(TESTS, "ab", "checks", "http_reported.sh")
sys.path.insert(0, os.path.join(TESTS, "ab"))
import ab  # noqa: E402  this tree's HTTP_CHECKS

ALL = list(ab.HTTP_CHECKS)


def run(names, base_dir=REPO):
    with tempfile.TemporaryDirectory() as root:
        b = os.path.join(root, "B")
        os.makedirs(b)
        vendor = {n: {"ok": True, "value": "ok"} for n in names if n == "vendor_listed"}
        http = {n: {"ok": True, "value": "ok"} for n in names if n != "vendor_listed"}
        with open(os.path.join(b, "http.json"), "w", encoding="utf-8") as fh:
            json.dump({"checks": http, "info": {}}, fh)
        with open(os.path.join(b, "vendor.json"), "w", encoding="utf-8") as fh:
            json.dump({"checks": vendor}, fh)
        env = dict(os.environ, AB_OUT=root, AB_A_DIR=base_dir)
        p = subprocess.run(["bash", CHECK], capture_output=True, text=True, timeout=60, env=env)
        return p.returncode, p.stdout + p.stderr


def base_with_extra(root, extra):
    """A base tree whose ab.py lists one more HTTP check than this tree's."""
    d = os.path.join(root, "tests", "ab")
    os.makedirs(d)
    with open(os.path.join(d, "ab.py"), "w", encoding="utf-8") as fh:
        fh.write("HTTP_CHECKS = %r\n" % (tuple(ALL + [extra]),))
    return root


def main():
    if not os.path.isfile(CHECK):
        print("FAIL: %s is missing: nothing makes B report every HTTP check" % CHECK)
        return 1
    fail = 0
    rc, out = run([n for n in ALL if n != "session_list"])
    if rc != 1 or "B did not report HTTP check(s): session_list" not in out:
        print("FAIL: session_list dropped: rc=%s, want 1 naming it:\n%s" % (rc, out))
        fail = 1
    with tempfile.TemporaryDirectory() as root:
        rc, out = run(ALL, base_with_extra(root, "dropped_here"))
    if rc != 1 or "B did not report HTTP check(s): dropped_here" not in out:
        print("FAIL: check dropped from this tree's HTTP_CHECKS: rc=%s, want 1 naming it:\n%s" % (rc, out))
        fail = 1
    rc, out = run(ALL)
    if rc != 0 or "PASS" not in out:
        print("FAIL: every HTTP check reported: rc=%s, want 0:\n%s" % (rc, out))
        fail = 1
    if fail:
        return 1
    print("PASS: a dropped HTTP check fails the A/B; a complete run passes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
