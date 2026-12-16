"""tests/ab/ab.py summary: a malformed check fails the run without a traceback (#251).

Runs `ab.py summary` on side folders written here (no server, no browser): a
check reported as a string, or as an object without "ok" or without "value",
must print the table, show that row as not reported and exit 1 with a line
naming it; a complete run must exit 0.

Run: python3 -B tests/ab_summary_malformed_test.py
"""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
AB = os.path.join(HERE, "ab", "ab.py")
os.environ["AB_A_DIR"] = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(HERE, "ab"))
import ab  # noqa: E402

GOOD = {"ok": True, "value": "ok"}


def write_side(root, label, checks):
    d = os.path.join(root, label)
    os.makedirs(d)
    http = {n: v for n, v in checks.items() if n in ab.HTTP_CHECKS and n != "vendor_listed"}
    page = {n: v for n, v in checks.items() if n not in ab.HTTP_CHECKS}
    with open(os.path.join(d, "vendor.json"), "w", encoding="utf-8") as fh:
        json.dump({"checks": {"vendor_listed": checks["vendor_listed"]}}, fh)
    with open(os.path.join(d, "http.json"), "w", encoding="utf-8") as fh:
        json.dump({"checks": http, "info": {"code_sha256": "x"}}, fh)
    with open(os.path.join(d, "browser.json"), "w", encoding="utf-8") as fh:
        json.dump({"browser": "x", "checks": page}, fh)
    return d


def run_summary(name=None, value=None):
    checks = {n: GOOD for n in ab.all_checks()}
    if name is not None:
        checks[name] = value
    with tempfile.TemporaryDirectory() as root:
        a, b = write_side(root, "A", checks), write_side(root, "B", checks)
        p = subprocess.run([sys.executable, "-B", AB, "summary", a, b],
                           capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr


def main():
    fail = 0
    for name, value in [("wheel_scroll", {"ok": True}), ("resume_box", {"value": "v"}),
                        ("ended_view", "x"), ("health", 7), ("vendor_listed", ["x"])]:
        rc, out = run_summary(name, value)
        row = [ln for ln in out.splitlines() if ln.startswith(name + " ")]
        if (rc != 1 or "Traceback" in out or not row or "not reported" not in row[0]
                or not any(name in ln and "malformed" in ln for ln in out.splitlines() if ln.startswith("BROKEN"))):
            print("FAIL: %s=%s on both sides: rc=%s, want 1, a not-reported row and a line naming it:\n%s"
                  % (name, json.dumps(value), rc, out))
            fail = 1
    rc, out = run_summary()
    if rc != 0 or "Traceback" in out or "same on every check" not in out:
        print("FAIL: every check reported: rc=%s, want 0:\n%s" % (rc, out))
        fail = 1
    if fail:
        return 1
    print("PASS: a malformed check shows as not reported and fails the summary; a complete run passes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
