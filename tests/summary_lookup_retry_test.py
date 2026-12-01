"""The exit scan marks a session "unsaved" only when its summary stays unreadable (#44).

find_session() returns None both for a missing summary and for one that is
briefly unreadable (a mount hiccup, or a summary being rewritten).  The exit
scan (Live._publish_unsaved) must not take a moment's failed read as "grok
never saved", or the page shows Unsaved for a session that is fine.  Cases:
  transient  summary.json is unreadable at exit and readable again a moment
             later: no "unsaved" flag, no unsaved frame
  half       summary.json stays unparseable (grok died mid-write): "unsaved"

Run: python3 -B tests/summary_lookup_retry_test.py
Stdlib only.  HOME is a temp dir, so the real ~/.grok is never touched.
"""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="ergo-lookup-retry-")
os.environ["HOME"] = TMP


def load_ergosphere():
    spec = importlib.util.spec_from_file_location("ergosphere", ROOT / "ergosphere.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ergo = load_ergosphere()
def summary_text(sid):
    return json.dumps({"info": {"id": sid, "cwd": "/w"}, "generated_title": "t",
                       "updated_at": "2026-01-01T00:00:00Z"})


class FakeLive:
    """Only the fields _publish_unsaved reads or writes."""

    def __init__(self, sid):
        self.sid = sid
        self.lock = threading.Lock()
        self.unsaved = False
        self.clients = [object()]
        self.frames = []

    def _ended_frame(self):
        return json.dumps({"type": "ended", **({"unsaved": True} if self.unsaved else {})})

    def _enqueue(self, client, frame, *args):
        self.frames.append(json.loads(frame))


def make_session(sid, text):
    folder = Path(TMP) / ".grok" / "sessions" / "grp" / sid
    folder.mkdir(parents=True, exist_ok=True)
    summary = folder / "summary.json"
    summary.write_text(text)
    return summary


def run_exit_scan(live):
    ergo.summary_scan_slots.acquire()
    ergo.Live._publish_unsaved(live)


def case_transient():
    sid = str(uuid.uuid4())
    summary = make_session(sid, "{not json")
    live = FakeLive(sid)

    def repair():
        time.sleep(0.2)
        summary.write_text(summary_text(sid))

    threading.Thread(target=repair, daemon=True).start()
    run_exit_scan(live)
    assert not live.unsaved, "a transient read failure marked the session unsaved"
    assert live.frames == [], f"unexpected frames: {live.frames}"


def case_half():
    sid = str(uuid.uuid4())
    make_session(sid, summary_text(sid)[:20])
    live = FakeLive(sid)
    run_exit_scan(live)
    assert live.unsaved, "a summary that never parses should stay unsaved"
    assert live.frames == [{"type": "ended", "unsaved": True}], live.frames


CASES = {"transient": case_transient, "half": case_half}


def main():
    names = sys.argv[1:] or list(CASES)
    failed = []
    try:
        for name in names:
            try:
                CASES[name]()
                print(f"ok {name}")
            except AssertionError as err:
                failed.append(name)
                print(f"FAIL {name}: {err}")
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    if failed:
        sys.exit(1)
    print("PASS summary_lookup_retry_test")


if __name__ == "__main__":
    main()
