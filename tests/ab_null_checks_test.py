"""tests/ab/checks/null_checks.sh: a check B reports as null fails the A/B (#234).

Both A/B sides run B's checks, so a check B reports as null is null on both
sides: ab.py summary shows FAIL "not run" on both, which is no regression, and
the A/B used to exit 0.  Runs the check script on side folders written here (no
server, no browser): a check that is null, a string, or an object without "ok"
or "value" on B must exit 1 and name it; a complete run must exit 0.

Run: python3 -B tests/ab_null_checks_test.py
"""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "ab", "checks", "null_checks.sh")
os.environ["AB_A_DIR"] = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(HERE, "ab"))
import ab  # noqa: E402

GOOD = {"ok": True, "value": "ok"}


def write_side(root, label, checks):
    d = os.path.join(root, label)
    os.makedirs(d)
    # As run.sh writes them: vendor_listed in vendor.json, HTTP checks in
    # http.json, page checks in browser.json.
    http = {n: v for n, v in checks.items() if n in ab.HTTP_CHECKS and n != "vendor_listed"}
    page = {n: v for n, v in checks.items() if n not in ab.HTTP_CHECKS}
    with open(os.path.join(d, "vendor.json"), "w", encoding="utf-8") as fh:
        json.dump({"checks": {"vendor_listed": checks["vendor_listed"]}}, fh)
    with open(os.path.join(d, "http.json"), "w", encoding="utf-8") as fh:
        json.dump({"checks": http, "info": {"code_sha256": "x"}}, fh)
    with open(os.path.join(d, "browser.json"), "w", encoding="utf-8") as fh:
        json.dump({"browser": "x", "checks": page}, fh)


def run_check(name=None, value=None):
    checks = {n: GOOD for n in ab.all_checks()}
    if name is not None:
        checks[name] = value
    with tempfile.TemporaryDirectory() as root:
        write_side(root, "A", checks)
        write_side(root, "B", checks)
        env = dict(os.environ, AB_OUT=root)
        p = subprocess.run(["bash", SCRIPT], capture_output=True, text=True, timeout=60, env=env)
        return p.returncode, p.stdout + p.stderr


def main():
    fail = 0
    modules = ab.module_names()
    cases = [("wheel_scroll", None), ("wheel_scroll", "x"), ("resume_box", {"value": "no ok"}),
             ("ended_view", {"ok": True}), ("open_session", None)]
    if modules:
        cases.append((modules[0], None))
    for name, value in cases:
        rc, out = run_check(name, value)
        if rc != 1 or "malformed: %s=" % name not in out or "Traceback" in out:
            print("FAIL: %s=%s on B: rc=%s, want 1 naming it:\n%s" % (name, json.dumps(value), rc, out))
            fail = 1
    rc, out = run_check()
    if rc != 0 or "PASS" not in out:
        print("FAIL: every check reported: rc=%s, want 0:\n%s" % (rc, out))
        fail = 1
    if fail:
        return 1
    print("PASS: a check B reports as null or malformed fails the A/B; a complete run passes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
