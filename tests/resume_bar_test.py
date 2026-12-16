"""The stopped session's prompt is a slim bar on the terminal's top edge (#53).

A click on a stopped session's terminal asks whether to resume.  That prompt
must leave the last screen readable: a bar at the top of the terminal
("Session stopped", Resume, Back) that covers at most its top two rows, fits
the page width, keeps both buttons visible and clickable, and leaves the page
bar's own Resume clickable.  Checked at a desktop
size, on a phone, at 320 px wide, and at 320 px with a stand-in on-screen
keyboard open (visualViewport shrunk and panned, as iOS does).  Last, the
bar's Resume brings the session live and the bar closes.

Run: NODE_PATH=<node_modules with playwright> python3 -B tests/resume_bar_test.py
Stdlib only, no network, no real grok: "grok" is tests/ab/fakegrok.py.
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

BROWSER_JS = r"""
const {chromium, devices} = require('playwright');
const [url, chrome] = process.argv.slice(1);
const WAIT = 30000;
const wait = ms => new Promise(r => setTimeout(r, ms));
// Real height and offsetTop unless a stand-in keyboard is set.
function fakeKeyboard() {
  window.KB = null;
  const P = VisualViewport.prototype;
  for (const k of ['height', 'offsetTop']) {
    const real = Object.getOwnPropertyDescriptor(P, k).get;
    Object.defineProperty(P, k, {configurable: true,
      get() { return window.KB ? window.KB[k] : real.call(this); }});
  }
}
const state = p => p.evaluate(() => {
  const r = el => { const b = el.getBoundingClientRect(); return {l: b.left, t: b.top, r: b.right, b: b.bottom}; };
  const box = document.getElementById('resume-ask');
  const s = {status: document.getElementById('status').textContent, open: !box.hidden,
    vv: {t: visualViewport.offsetTop, b: visualViewport.offsetTop + visualViewport.height, w: innerWidth},
    vvTop: document.documentElement.style.getPropertyValue('--vv-top')};
  if (!s.open) return s;
  s.box = r(box);
  const screen = document.querySelector('#term .xterm-screen');
  s.screen = screen ? r(screen) : null;
  s.rowH = screen ? (s.screen.b - s.screen.t) / term.rows : 0;
  const stop = document.getElementById('stop'), sb = r(stop);
  const sh = document.elementFromPoint((sb.l + sb.r) / 2, (sb.t + sb.b) / 2);
  s.stopHit = !!sh && (sh === stop || stop.contains(sh));
  s.buttons = {};
  for (const id of ['resume-yes', 'resume-back']) {
    const el = document.getElementById(id);
    if (!el) { s.buttons[id] = null; continue; }
    const b = r(el);
    const hit = document.elementFromPoint((b.l + b.r) / 2, (b.t + b.b) / 2);
    s.buttons[id] = {rect: b, text: el.textContent, hit: !!hit && (hit === el || el.contains(hit)),
      href: el.getAttribute('href')};
  }
  return s;
});
async function until(p, pred) {
  const end = Date.now() + WAIT;
  let s = await state(p);
  while (!pred(s) && Date.now() < end) { await wait(50); s = await state(p); }
  return s;
}
// Open the page, wait for Ended, click the terminal: the prompt opens.
async function ask(ctx, kb) {
  const p = await ctx.newPage();
  p.setDefaultTimeout(WAIT);
  await p.addInitScript(fakeKeyboard);
  await p.goto(url);
  const ended = await until(p, s => s.status === 'Ended');
  if (ended.status !== 'Ended') return {p, s: ended};
  await p.click('#term', {position: {x: 20, y: 60}});
  let s = await until(p, s => s.open);
  if (s.open && kb) {
    await p.evaluate(kb => {
      const h = innerHeight - kb;
      window.KB = {height: h, offsetTop: innerHeight - h};
      visualViewport.dispatchEvent(new Event('resize'));
      visualViewport.dispatchEvent(new Event('scroll'));
    }, kb);
    s = await until(p, s => s.vvTop === s.vv.t + 'px');
  }
  return {p, s};
}
(async () => {
  const b = await chromium.launch({executablePath: chrome});
  const res = {};
  try {
    const sizes = [
      ['desktop 1280x800', {viewport: {width: 1280, height: 800}}, 0],
      ['Pixel 7', {...devices['Pixel 7']}, 0],
      ['phone 320x568', {viewport: {width: 320, height: 568}, isMobile: true, hasTouch: true, deviceScaleFactor: 2}, 0],
      ['phone 320x568, keyboard open', {viewport: {width: 320, height: 568}, isMobile: true, hasTouch: true, deviceScaleFactor: 2}, 260],
    ];
    let last = null;
    for (const [name, opts, kb] of sizes) {
      const ctx = await b.newContext(opts);
      const {p, s} = await ask(ctx, kb);
      res[name] = s;
      if (last) await last.close();
      last = ctx;
      if (name === sizes[sizes.length - 1][0] && s.open && s.buttons['resume-yes']) {
        await p.click('#resume-yes');
        res.resumed = await until(p, s => s.status === 'Running' && !s.open);
      }
    }
    if (last) await last.close();
  } finally {
    await b.close();
  }
  console.log(JSON.stringify(res));
})().catch(e => { console.error(String(e && e.stack || e)); process.exit(1); });
"""

SIZES = ["desktop 1280x800", "Pixel 7", "phone 320x568", "phone 320x568, keyboard open"]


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


def run_browser():
    node = shutil.which("node")
    chrome = os.environ.get("ERGO_CHROME", "/usr/bin/google-chrome")
    if not node or not os.path.exists(chrome):
        print("note: no node or Chrome, browser check skipped")
        return None
    if subprocess.run([node, "-e", "require('playwright')"], capture_output=True, timeout=20).returncode:
        print("note: no playwright module for node, browser check skipped")
        return None
    tmp = tempfile.mkdtemp(prefix="ergo-resume-bar-")
    home = os.path.join(tmp, "home")
    work = os.path.join(tmp, "work")
    bindir = os.path.join(tmp, "bin")
    # A fresh id: the server looks for a session's holder machine-wide.
    sid = str(uuid.uuid4())
    sdir = os.path.join(home, ".grok", "sessions", "t", sid)
    for d in (sdir, work, bindir):
        os.makedirs(d)
    # A stopped session: listed, but no grok runs it until Resume.
    Path(sdir, "summary.json").write_text(json.dumps({"info": {"id": sid, "cwd": work},
        "generated_title": "resume bar test", "updated_at": "2026-01-01T00:00:00Z"}))
    grok = os.path.join(bindir, "grok")
    # argv[0] must be "grok" for the server's /proc check.
    Path(grok).write_text('#!/bin/bash\nexec -a grok %s -B %s "$@"\n' % (
        sys.executable, ROOT / "tests" / "ab" / "fakegrok.py"))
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
            return {"error": "server did not start: %r" % line}
        url = "http://127.0.0.1:%d/chat?resume=%s" % (port, sid)
        out = subprocess.run([node, "-e", BROWSER_JS, url, chrome],
                             capture_output=True, text=True, timeout=180, env=dict(os.environ, HOME=home))
        try:
            return json.loads(out.stdout)
        except ValueError:
            return {"error": "node failed: %s" % out.stderr.strip()[-500:]}
    finally:
        srv.terminate()
        try:
            srv.wait(10)
        except subprocess.TimeoutExpired:
            srv.kill()
        shutil.rmtree(tmp, ignore_errors=True)


def inside(a, b):
    """Rect a lies within rect b (1 px slack for subpixel edges)."""
    return a["l"] >= b["l"] - 1 and a["t"] >= b["t"] - 1 and a["r"] <= b["r"] + 1 and a["b"] <= b["b"] + 1




def check_size(name, s):
    if s is None:
        return ["%s: not measured" % name]
    if s.get("status") != "Ended":
        return ["%s: the stopped session's page is not Ended: %r" % (name, s.get("status"))]
    if not s.get("open"):
        return ["%s: a click on the ended terminal opened no prompt" % name]
    fails = []
    box, vv = s["box"], s["vv"]
    seen = {"l": 0, "t": vv["t"], "r": vv["w"], "b": vv["b"]}
    scr = s["screen"]
    if not scr or not s["rowH"]:
        fails.append("%s: no terminal screen" % name)
    elif box["t"] > scr["t"] + 1 or box["b"] > scr["t"] + 2 * s["rowH"]:
        fails.append("%s: the prompt (y %d-%d) covers more than the terminal's top two rows (y %d-%d)" % (
            name, box["t"], box["b"], scr["t"], scr["t"] + 2 * s["rowH"]))
    if not s["stopHit"]:
        fails.append("%s: the page bar's Resume is covered" % name)
    if not inside(box, seen):
        fails.append("%s: the prompt %r is not inside the visible area %r" % (name, box, seen))
    for bid, label in (("resume-yes", "Resume"), ("resume-back", "Back")):
        btn = s["buttons"].get(bid)
        if not btn:
            fails.append("%s: no %s button" % (name, label))
            continue
        if btn["text"] != label:
            fails.append("%s: %s reads %r" % (name, bid, btn["text"]))
        if not inside(btn["rect"], box) or not inside(btn["rect"], seen):
            fails.append("%s: %s %r is cut off (prompt %r, visible %r)" % (name, label, btn["rect"], box, seen))
        if not btn["hit"]:
            fails.append("%s: %s is covered, a click at its centre misses it" % (name, label))
    back = s["buttons"].get("resume-back")
    if back and back["href"] != "/":
        fails.append("%s: Back goes to %r, not the session list" % (name, back["href"]))
    return fails


def check(res):
    if "error" in res:
        return ["browser: %s" % res["error"]]
    fails = []
    for name in SIZES:
        fails += check_size(name, res.get(name))
    r = res.get("resumed")
    if r is None:
        fails.append("the bar's Resume was not pressed")
    elif r["status"] != "Running" or r["open"]:
        fails.append("the bar's Resume did not bring the session live with the bar closed: %r" % r)
    return fails


def main():
    res = run_browser()
    if res is None:
        print("SKIP browser")
        return 0
    print("browser: %s" % json.dumps(res))
    fails = check(res)
    for f in fails:
        print("FAIL %s" % f)
    print("PASS" if not fails else "FAIL")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
