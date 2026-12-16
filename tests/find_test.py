"""The session page has a find box (#76).

xterm.js draws the terminal, so the browser's own find cannot see its text.
The page gets a Find button in the bar and Ctrl+Shift+F (grok binds Ctrl+F
itself) to open a find box that searches the visible output and the
scrollback, and jumps to each match.

The stand-in grok prints numbered lines on the normal screen, so most of them
sit in xterm's scrollback, with "needle" on an early line (scrollback), a
late line (on screen) and across a wrapped line, then logs every byte it
reads.  The test checks that Ctrl+Shift+F never reaches grok.

Run: NODE_PATH=<node_modules with playwright> python3 -B tests/find_test.py
Stdlib only, no network, no real grok.  Uses ERGOSPHERE_TEST_PORT when set.
Skipped without node, playwright or Chrome (/usr/bin/google-chrome or ERGO_CHROME).
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN_PORTS = {9241, 9242, 9119, 9120, 9121}

# Normal screen, no alternate screen: 300 lines, so all but the last rows
# are scrollback.  The wrapped line puts "needle" across the row edge.
FAKE_GROK = r"""
import os, sys, tty
log = sys.argv[1]
fd = sys.stdin.fileno()
tty.setraw(fd)
cols = os.get_terminal_size(fd).columns
out = []
for i in range(300):
    word = " needle" if i in (5, 290) else ""
    out.append("row %03d%s" % (i, word))
out[150] = "x" * (cols - 3) + "needle wrapped"
out.append("READY $")
sys.stdout.write("\r\n".join(out))
sys.stdout.flush()
while True:
    data = os.read(fd, 1024)
    if not data:
        break
    with open(log, "a") as handle:
        handle.write(data.hex() + "\n")
"""

BROWSER_JS = r"""
const {chromium} = require('playwright');
const [url, chrome] = process.argv.slice(1);
const WAIT = 30000;
const wait = ms => new Promise(r => setTimeout(r, ms));
const state = p => p.evaluate(() => {
  const buf = term.buffer.active;
  let ready = false;
  for (let y = buf.length - 1; y >= 0 && y >= buf.length - term.rows; y--) {
    const line = buf.getLine(y);
    if (line && line.translateToString(true).endsWith('READY $')) ready = true;
  }
  const box = document.getElementById('find-box');
  const count = document.getElementById('find-count');
  return {ready, top: buf.viewportY, rows: term.rows, sel: term.getSelection(),
    pos: term.getSelectionPosition() || null,
    button: !!document.getElementById('find-open'),
    open: !!box && !box.hidden,
    focused: document.activeElement ? document.activeElement.id : '',
    termFocused: document.activeElement === term.textarea,
    count: count ? count.textContent : '',
    copies: window.abCopies || 0};
});
async function until(p, pred) {
  const end = Date.now() + WAIT;
  let s = await state(p);
  while (!pred(s) && Date.now() < end) { await wait(25); s = await state(p); }
  return s;
}
(async () => {
  const b = await chromium.launch({executablePath: chrome});
  const res = {};
  try {
    const ctx = await b.newContext({viewport: {width: 1000, height: 600}});
    const p = await ctx.newPage();
    p.setDefaultTimeout(WAIT);
    // Counts clipboard writes: a find selection must not copy.
    await p.addInitScript(() => {
      window.abCopies = 0;
      try {
        Object.defineProperty(navigator, 'clipboard', {configurable: true,
          value: {writeText: () => { window.abCopies++; return Promise.resolve(); }}});
      } catch (err) {}
    });
    await p.goto(url);
    await p.click('#resume-yes');
    let s = await until(p, s => s.ready);
    res.loaded = s;
    if (!s.ready) throw new Error('stand-in output not seen');
    if (!s.button) { console.log(JSON.stringify(res)); return; }
    await p.click('#term');
    await p.keyboard.press('Control+Shift+F');
    res.opened = await until(p, s => s.open && s.focused === 'find-q');
    await p.keyboard.type('NEEDLE');
    res.first = await until(p, s => s.sel !== '');
    await p.keyboard.press('Enter');
    res.second = await until(p, s => s.pos && res.first.pos && s.pos.start.y !== res.first.pos.start.y);
    await p.keyboard.press('Enter');
    res.third = await until(p, s => s.pos && res.second.pos && s.pos.start.y !== res.second.pos.start.y);
    await p.keyboard.press('Enter');
    res.wrap = await until(p, s => s.pos && res.third.pos && s.pos.start.y !== res.third.pos.start.y);
    await p.keyboard.press('Shift+Enter');
    res.back = await until(p, s => s.pos && res.wrap.pos && s.pos.start.y !== res.wrap.pos.start.y);
    await p.fill('#find-q', 'no such text');
    res.none = await until(p, s => s.count === 'No matches');
    await p.keyboard.press('Escape');
    res.closed = await until(p, s => !s.open);
    await p.click('#find-open');
    res.button = await until(p, s => s.open && s.focused === 'find-q');
  } finally {
    await b.close();
  }
  console.log(JSON.stringify(res));
})().catch(e => { console.error(String(e && e.stack || e)); process.exit(1); });
"""


def free_port():
    if os.environ.get("ERGOSPHERE_TEST_PORT"):
        return int(os.environ["ERGOSPHERE_TEST_PORT"])
    while True:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        if port not in FORBIDDEN_PORTS:
            return port


def run_browser(url, home):
    node = shutil.which("node")
    chrome = os.environ.get("ERGO_CHROME", "/usr/bin/google-chrome")
    if not node or not os.path.exists(chrome):
        return None
    if subprocess.run([node, "-e", "require('playwright')"], capture_output=True, timeout=20).returncode:
        return None
    out = subprocess.run([node, "-e", BROWSER_JS, url, chrome],
                         capture_output=True, text=True, timeout=180, env=dict(os.environ, HOME=home))
    try:
        return json.loads(out.stdout)
    except ValueError:
        return {"error": "node failed: %s" % out.stderr.strip()[-500:]}


def visible(s):
    # The selected match's row is on screen.
    return bool(s.get("pos")) and s["top"] <= s["pos"]["start"]["y"] < s["top"] + s["rows"]


def main():
    fails = []

    def check(cond, msg):
        print(("ok:   " if cond else "FAIL: ") + msg)
        if not cond:
            fails.append(msg)

    tmp = tempfile.mkdtemp(prefix="ergo-find-")
    home = os.path.join(tmp, "home")
    work = os.path.join(tmp, "work")
    bindir = os.path.join(tmp, "bin")
    keys = os.path.join(tmp, "keys.log")
    sid = str(uuid.uuid4())
    sdir = os.path.join(home, ".grok", "sessions", "t", sid)
    os.makedirs(sdir)
    Path(sdir, "summary.json").write_text(json.dumps({"info": {"id": sid, "cwd": work},
        "generated_title": "find test", "updated_at": "2026-01-01T00:00:00Z"}))
    os.makedirs(work)
    os.makedirs(bindir)
    Path(tmp, "fake.py").write_text(FAKE_GROK)
    grok = os.path.join(bindir, "grok")
    # argv[0] must be "grok" for the server's /proc check.  stdin is the PTY.
    Path(grok).write_text('#!/bin/bash\nexec -a grok %s -B %s %s "$@"\n' % (
        sys.executable, os.path.join(tmp, "fake.py"), keys))
    os.chmod(grok, 0o755)
    port = free_port()
    cfg = os.path.join(tmp, "ergosphere.json")
    Path(cfg).write_text(json.dumps({"bind": "127.0.0.1", "port": port}))
    env = dict(os.environ, HOME=home, ERGOSPHERE_CONFIG=cfg,
               PATH=bindir + os.pathsep + os.environ.get("PATH", ""))
    env.pop("ERGOSPHERE_TOKEN", None)
    env.pop("ERGOSPHERE_PORT", None)
    srv = subprocess.Popen([sys.executable, "-B", str(ROOT / "ergosphere.py")], env=env, cwd=tmp,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        line = srv.stdout.readline()
        if "ERGOSPHERE_READY" not in line:
            print("FAIL server did not start: %r" % line)
            return 1
        res = run_browser("http://127.0.0.1:%d/chat?resume=%s" % (port, sid), home)
        if res is None:
            print("SKIP no node, playwright or Chrome")
            return 0
        if "error" in res:
            check(False, "browser: %s" % res["error"])
        else:
            check(res["loaded"]["button"], "the bar has a Find button")
            if res["loaded"]["button"]:
                s = res["opened"]
                check(s["open"] and s["focused"] == "find-q", "Ctrl+Shift+F opens the find box, focused")
                sent = bytes.fromhex("".join(Path(keys).read_text().split())) if os.path.exists(keys) else b""
                check(b"\x06" not in sent, "Ctrl+Shift+F is not sent to grok: %r" % sent)
                order = [res[k] for k in ("first", "second", "third", "wrap", "back")]
                rows = [s["pos"]["start"]["y"] if s.get("pos") else None for s in order]
                # Matches top to bottom: row 5 (scrollback), the wrapped row
                # 150, row 290; the first search starts from the top of the
                # screen, so it picks row 290, and Enter wraps around.
                first_row = rows[0]
                check(res["first"]["sel"].lower() == "needle" and res["first"]["count"].endswith("of 3"),
                      "typing selects a match: %r %r" % (res["first"]["sel"], res["first"]["count"]))
                check(rows[1] is not None and rows[1] < first_row and res["second"]["sel"].lower() == "needle",
                      "Enter wraps to the first match in the scrollback: rows %s" % rows)
                check(all(visible(s) for s in order), "each match is scrolled into view: %s" % [
                    (s["top"], s.get("pos")) for s in order])
                check(res["third"]["sel"].replace("\n", "").lower() == "needle" and rows[2] > rows[1],
                      "a match across a wrapped line: %r" % res["third"]["sel"])
                check(rows[3] == first_row and rows[4] == rows[2], "Shift+Enter goes back: rows %s" % rows)
                check(res["none"]["sel"] == "", "no match clears the selection: %r" % res["none"]["sel"])
                check(not res["closed"]["open"] and res["closed"]["termFocused"],
                      "Escape closes the box and focuses the terminal")
                check(res["button"]["open"], "the Find button opens the box")
                check(res["button"]["copies"] == 0, "a find selection is not copied: %d" % res["button"]["copies"])
    finally:
        srv.terminate()
        try:
            srv.wait(10)
        except subprocess.TimeoutExpired:
            srv.kill()
        subprocess.run(["pkill", "-f", "--", sid], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)
    print("PASS" if not fails else "FAIL")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
