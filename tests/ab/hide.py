"""A/B check for issue #208: hide a session whose folder was deleted.

  python3 -B hide.py run <code-dir> <port> <work-dir>  -> JSON checks on stdout
  python3 -B hide.py summary <A-json> <B-json>         -> table on stdout;
                                                          exit 1 when a check fails on B or did not run

One seeded session whose folder does not exist.  POST /hide takes it out of
the session list and lists it in Settings; POST /hide with hidden false brings
it back; nothing under ~/.grok changes.  grok on the server's PATH is the
stand-in TUI (fakegrok.py): the server refuses to start without a grok.
Stdlib only.
"""
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
TITLE = "AB hide folder gone"
ORDER = ["hide_unlisted", "hide_in_settings", "unhide_back", "hide_grok_untouched"]


def request(base, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    # A POST needs the page's own Origin, as a browser sends it.
    req = urllib.request.Request(base + path, data=data,
                                 headers={"Origin": base, "Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def check(ok, value):
    return {"ok": bool(ok), "value": str(value)[:60]}


def tree_hash(root):
    digest = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            digest.update(os.path.relpath(path, root).encode() + b"\0")
            with open(path, "rb") as handle:
                digest.update(handle.read())
    return digest.hexdigest()[:12]


def run(code, port, work):
    home, bin_dir = os.path.join(work, "home"), os.path.join(work, "bin")
    os.makedirs(bin_dir)
    with open(os.path.join(bin_dir, "grok"), "w") as handle:
        handle.write('#!/bin/bash\nexec -a grok python3 -B "%s/fakegrok.py" "$@"\n' % HERE)
    os.chmod(os.path.join(bin_dir, "grok"), 0o755)
    sid = str(uuid.uuid4())
    folder = os.path.join(home, ".grok", "sessions", "ab", sid)
    os.makedirs(folder)
    with open(os.path.join(folder, "summary.json"), "w") as handle:
        json.dump({"info": {"id": sid, "cwd": os.path.join(work, "gone")}, "generated_title": TITLE,
                   "updated_at": "2026-01-01T00:00:00Z"}, handle)
    grok_root = os.path.join(home, ".grok")
    before = tree_hash(grok_root)
    config = os.path.join(work, "config.json")
    with open(config, "w") as handle:
        json.dump({"bind": "127.0.0.1", "port": int(port)}, handle)
    env = dict(os.environ, HOME=home, ERGOSPHERE_CONFIG=config, PATH=bin_dir + ":" + os.environ["PATH"])
    log_path = os.path.join(work, "server.log")
    log = open(log_path, "w")
    server = subprocess.Popen([sys.executable, "-B", os.path.join(os.path.abspath(code), "ergosphere.py"),
                               "--bind", "127.0.0.1", "--port", str(port)],
                              cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT)
    base = "http://127.0.0.1:%s" % port
    checks = {}
    try:
        # Wait for the ready line (or the server's exit), with a deadline.
        end = time.monotonic() + 60
        ready = lambda: "ERGOSPHERE_READY" in open(log_path).read()
        while not ready() and server.poll() is None and time.monotonic() < end:
            time.sleep(0.05)
        if not ready():
            raise RuntimeError("server not ready")
        listed = lambda: TITLE in request(base, "/")[1]
        if not listed():
            raise RuntimeError("seeded session not listed")
        h1, _ = request(base, "/hide", {"id": sid, "hidden": True})
        checks["hide_unlisted"] = check(h1 == 200 and not listed(), "hide %s, listed %s" % (h1, listed()))
        _code, settings = request(base, "/settings")
        checks["hide_in_settings"] = check(sid in settings, "settings names it: %s" % (sid in settings))
        h2, _ = request(base, "/hide", {"id": sid, "hidden": False})
        checks["unhide_back"] = check(h2 == 200 and listed(), "unhide %s, listed %s" % (h2, listed()))
        after = tree_hash(grok_root)
        checks["hide_grok_untouched"] = check(after == before, "~/.grok tree %s" % ("unchanged" if after == before else "changed"))
    except (RuntimeError, OSError, ValueError) as exc:
        for name in ORDER:
            checks.setdefault(name, check(False, "not reached: %s" % exc))
    finally:
        server.terminate()
        try:
            server.wait(10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
        log.close()
    return {"checks": checks}


def summary(apath, bpath):
    load = lambda p: json.load(open(p)) if os.path.exists(p) and os.path.getsize(p) else {}
    a, b = load(apath), load(bpath)
    width = 36
    lines = ["", "Issue #208: Hide and Unhide a session whose folder was deleted",
             "%-20s %-*s %-*s %s" % ("check", width, "A", width, "B", "same")]
    broken, failed_b = [], []
    for name in ORDER:
        ca = (a.get("checks") or {}).get(name) or {"ok": False, "value": "not run"}
        cb = (b.get("checks") or {}).get(name) or {"ok": False, "value": "not run"}
        cell = lambda c: ("%s %s" % ("PASS" if c["ok"] else "FAIL", c["value"]))[:width]
        for side, c in (("A", ca), ("B", cb)):
            if c["value"].startswith("not r"):
                broken.append("%s %s" % (side, name))
        if not cb["ok"]:
            failed_b.append(name)
        lines.append("%-20s %-*s %-*s %s" % (name, width, cell(ca), width, cell(cb), "yes" if ca == cb else "NO"))
    # A check that never ran measured nothing, so it fails the A/B on either side.
    if broken:
        lines.append("DID NOT RUN: %s" % ", ".join(broken))
    if failed_b:
        lines.append("B FAILS: %s" % ", ".join(failed_b))
    print("\n".join(lines))
    return 1 if broken or failed_b else 0


def main(argv):
    if len(argv) == 5 and argv[1] == "run":
        print(json.dumps(run(argv[2], argv[3], argv[4])))
        return 0
    if len(argv) == 4 and argv[1] == "summary":
        return summary(argv[2], argv[3])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
