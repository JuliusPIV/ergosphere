"""A pinch zoom of the page outside the terminal leaves grok's size alone (#158).

The session page follows the visual viewport so a phone keyboard does not
hide grok's input line (#119, #137).  A pinch zoom of the page also shrinks
the visual viewport, but by its scale: the terminal must keep its rows, or
grok's terminal, shared by every viewer of the session, is resized.

Pixel 7 profile: wait for grok to draw at the page size, set the page scale
factor to 2 (CDP Emulation.setPageScaleFactor, what a pinch zoom does), read
the rows right after the page has handled the visual viewport's resize
event.  Then turn the phone (a real window resize) while still zoomed: the
terminal must refit to the new layout and grok redraw at it, not wait for
the zoom to end.  Back at scale 1 the rows stay as they were fitted while
zoomed, and grok is at that size.

Keyboard and pan while zoomed (iOS model, as keyboard_fit_test fakes it: the
page sees only visualViewport's height, offsetTop and events; keyboard 300px):
open the keyboard at scale 1, zoom to 2, close the keyboard, pan to the top
and back to the bottom, open the keyboard again.  At every step grok's input
line (the terminal's last row) can be seen or panned to: with the visual
viewport at the bottom of the layout it is inside it, and panning never moves
the page out of the layout.  Rows follow the keyboard, not the zoom.

Run: python3 -B tests/pinch_zoom_fit_test.py
Needs node's playwright module (NODE_PATH) and Chrome at /usr/bin/google-chrome
(or ERGO_CHROME); skipped without them.  No network, no real grok: the
stand-in TUI is tests/ab/fakegrok.py.  The server setup is keyboard_fit_test's.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import keyboard_fit_test as kf  # noqa: E402

PINCH_JS = r"""
const {chromium, devices} = require('playwright');
const [url, chrome] = process.argv.slice(1);
const wait = ms => new Promise(r => setTimeout(r, ms));
// A refit and grok's redraw take well under a second; a broken page must
// fail inside the 120 s the harness gives the whole browser run.
const WAIT = 8000;
async function state(p) {
  return p.evaluate(() => {
    const buf = term.buffer.active;
    const line = buf.getLine(buf.length - 1);
    const m = /size=(\d+)x(\d+) n=\d+ last=\w+ \$/.exec(line ? line.translateToString(true) : '');
    return {rows: term.rows, cols: term.cols, grok: m ? m[1] + 'x' + m[2] : '',
      scale: visualViewport.scale, vvh: Math.round(visualViewport.height)};
  });
}
async function settle(p, pred, ms) {
  const end = Date.now() + ms;
  let s = await state(p);
  while (!pred(s) && Date.now() < end) { await wait(100); s = await state(p); }
  return s;
}
const drawn = s => s.grok === s.rows + 'x' + s.cols;
// Zoom to `scale` and return the rows as they are once every resize
// listener has run: this one is added after the page's, so it runs last.
async function zoom(p, cdp, scale) {
  await p.evaluate(() => { window.ZR = null; });
  await cdp.send('Emulation.setPageScaleFactor', {pageScaleFactor: scale});
  const end = Date.now() + 30000;
  let zr = null;
  while (Date.now() < end) {
    zr = await p.evaluate(() => window.ZR);
    if (zr && Math.abs(zr.scale - scale) < 0.01) return zr;
    await wait(50);
  }
  return {error: 'no visualViewport resize at scale ' + scale, last: zr};
}
function fakeViewport() {
  window.VV = null;
  const P = VisualViewport.prototype;
  for (const k of ['height', 'offsetTop']) {
    const real = Object.getOwnPropertyDescriptor(P, k).get;
    Object.defineProperty(P, k, {configurable: true,
      get() { return window.VV ? window.VV[k] : real.call(this); }});
  }
}
// Rows, grok's size, --vv-top and where the first and last rows lie against
// the (faked) visual viewport and the layout (innerHeight).
async function view(p) {
  return p.evaluate(() => {
    const buf = term.buffer.active;
    const line = buf.getLine(buf.length - 1);
    const m = /size=(\d+)x(\d+) n=\d+ last=\w+ \$/.exec(line ? line.translateToString(true) : '');
    const el = document.querySelector('#term .xterm-rows');
    const first = el.children[0].getBoundingClientRect();
    const last = el.children[term.rows - 1].getBoundingClientRect();
    const vv = visualViewport;
    return {rows: term.rows, cols: term.cols, grok: m ? m[1] + 'x' + m[2] : '',
      top: document.documentElement.style.getPropertyValue('--vv-top'),
      last: Math.round(last.top) + '-' + Math.round(last.bottom),
      vis: Math.round(vv.offsetTop) + '-' + Math.round(vv.offsetTop + vv.height),
      firstVisible: first.top >= vv.offsetTop - 1,
      lastVisible: last.top >= vv.offsetTop - 1 && last.bottom <= vv.offsetTop + vv.height + 1,
      inLayout: first.top >= -1 && last.bottom <= innerHeight + 1};
  });
}
async function settleView(p, pred, ms) {
  const end = Date.now() + ms;
  let s = await view(p);
  while (!pred(s) && Date.now() < end) { await wait(100); s = await view(p); }
  return s;
}
async function keyboardZoomed(b) {
  const K = 300;
  const ctx = await b.newContext({...devices['Pixel 7']});
  const out = {};
  try {
    const p = await ctx.newPage();
    await p.addInitScript(fakeViewport);
    await p.goto(url);
    const r0 = (await settle(p, drawn, 30000)).rows;
    const L = await p.evaluate(() => innerHeight);
    // quiet: set the values the next real event reads, send no event.
    const set = (vv, quiet) => p.evaluate(([vv, quiet]) => {
      window.VV = vv;
      if (quiet) return;
      visualViewport.dispatchEvent(new Event('resize'));
      visualViewport.dispatchEvent(new Event('scroll'));
    }, [vv, !!quiet]);
    await set({height: L - K, offsetTop: K});
    out.open1 = await settleView(p, s => drawn(s) && s.rows < r0, WAIT);
    const rk = out.open1.rows;
    // Zoom to 2 with the keyboard open; iOS keeps the view above the keyboard.
    const cdp = await ctx.newCDPSession(p);
    await set({height: (L - K) / 2, offsetTop: L - (L - K) / 2}, true);
    await cdp.send('Emulation.setPageScaleFactor', {pageScaleFactor: 2});
    await settleView(p, () => false, 0);
    const end = Date.now() + 30000;
    while (Date.now() < end && Math.abs(await p.evaluate(() => visualViewport.scale) - 2) > 0.01) await wait(50);
    await set({height: (L - K) / 2, offsetTop: L - (L - K) / 2});
    out.zoomed = await settleView(p, s => drawn(s) && s.rows === rk, WAIT);
    await set({height: L / 2, offsetTop: L / 2});
    out.closed = await settleView(p, s => drawn(s) && s.rows === r0, WAIT);
    await set({height: L / 2, offsetTop: 0});
    out.panTop = await settleView(p, drawn, WAIT);
    await set({height: L / 2, offsetTop: L / 2});
    out.panBottom = await settleView(p, drawn, WAIT);
    await set({height: (L - K) / 2, offsetTop: L - (L - K) / 2});
    out.open2 = await settleView(p, s => drawn(s) && s.rows === rk, WAIT);
    out.r0 = r0;
  } finally { await ctx.close(); }
  return out;
}
(async () => {
  const b = await chromium.launch({executablePath: chrome});
  const res = {};
  try {
    const ctx = await b.newContext({...devices['Pixel 7']});
    const p = await ctx.newPage();
    await p.goto(url);
    res.before = await settle(p, drawn, 30000);
    await p.evaluate(() => visualViewport.addEventListener('resize', () => {
      window.ZR = {rows: term.rows, cols: term.cols, scale: visualViewport.scale,
        vvh: Math.round(visualViewport.height)};
    }));
    const cdp = await ctx.newCDPSession(p);
    res.zoomed = await zoom(p, cdp, 2);
    // Turn the phone while zoomed: the layout becomes landscape.
    const vp = p.viewportSize();
    await p.setViewportSize({width: vp.height, height: vp.width});
    res.turned = await settle(p, s => drawn(s) && s.rows !== res.before.rows, WAIT);
    res.unzoomed = await zoom(p, cdp, 1);
    res.after = await settle(p, s => drawn(s) && s.rows === res.turned.rows, WAIT);
    await ctx.close();
    res.kb = await keyboardZoomed(b);
  } finally { await b.close(); }
  console.log(JSON.stringify(res));
})().catch(e => { console.error(String(e && e.stack || e)); process.exit(1); });
"""


def check(r):
    b, z, t, u, a = r["before"], r["zoomed"], r["turned"], r["unzoomed"], r["after"]
    if b["grok"] != "%sx%s" % (b["rows"], b["cols"]):
        return ["grok never drew at the page size (grok %s, terminal %sx%s)" % (b["grok"], b["rows"], b["cols"])]
    fails = []
    for name, s, want in (("scale 2", z, b), ("back at scale 1", u, t)):
        if "error" in s:
            fails.append("%s: %s" % (name, s["error"]))
        elif (s["rows"], s["cols"]) != (want["rows"], want["cols"]):
            fails.append("%s: terminal %sx%s (visual viewport %spx), want %sx%s" % (
                name, s["rows"], s["cols"], s["vvh"], want["rows"], want["cols"]))
    if t["grok"] != "%sx%s" % (t["rows"], t["cols"]) or t["rows"] == b["rows"]:
        fails.append("turned while zoomed: terminal %sx%s, grok %s, still the portrait fit %sx%s" % (
            t["rows"], t["cols"], t["grok"] or "-", b["rows"], b["cols"]))
    if a["grok"] != t["grok"]:
        fails.append("after the zoom: grok %s, want %s" % (a["grok"], t["grok"]))
    return fails + check_keyboard(r["kb"])


def check_keyboard(k):
    fails = []
    rk = k["open1"]["rows"]
    steps = (
        ("keyboard open at scale 1", k["open1"], None, ("lastVisible", "firstVisible")),
        ("zoomed to 2 with the keyboard open", k["zoomed"], rk, ("lastVisible", "inLayout")),
        ("keyboard closed while zoomed", k["closed"], k["r0"], ("lastVisible", "inLayout")),
        ("zoomed, panned to the top", k["panTop"], k["r0"], ("firstVisible", "inLayout")),
        ("zoomed, panned to the bottom", k["panBottom"], k["r0"], ("lastVisible", "inLayout")),
        ("keyboard opened while zoomed", k["open2"], rk, ("lastVisible", "inLayout")),
    )
    for name, s, rows, need in steps:
        bad = [n for n in need if not s[n]]
        if rows is not None and s["rows"] != rows:
            bad.append("rows %s, want %s" % (s["rows"], rows))
        if s["grok"] != "%sx%s" % (s["rows"], s["cols"]):
            bad.append("grok %s, terminal %sx%s" % (s["grok"] or "-", s["rows"], s["cols"]))
        if bad:
            fails.append("%s: %s (last row y %s, visible y %s, --vv-top %s)" % (
                name, ", ".join(bad), s["last"], s["vis"], s["top"]))
    if not rk < k["r0"]:
        fails.append("keyboard open at scale 1: rows %s, not fewer than %s" % (rk, k["r0"]))
    return fails


def main():
    kf.BROWSER_JS = PINCH_JS
    res = kf.run_browser()
    if res is None:
        print("SKIP pinch zoom fit: browser check needs node, playwright and Chrome")
        return 0
    print("browser: %s" % json.dumps(res))
    if "error" in res:
        print("FAIL pinch zoom fit: %s" % res["error"])
        return 1
    fails = check(res)
    for f in fails:
        print("FAIL pinch zoom fit: %s" % f)
    if not fails:
        print("PASS pinch zoom fit: a page zoom keeps the terminal's rows and grok's size; a turn, a keyboard and a pan while zoomed keep grok's input line in reach")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
