"""After a window resize, the terminal fills the width (#224).

xterm 5.5 takes the cell width as the row width, rounded to a whole pixel,
over the columns the terminal has.  On a resize those are the old columns,
so a single fit could land one column short (14 px font, 600 px high: 447 px
wide gave 52 columns with 9 px of an 8.4 px cell left, 902 px gave 106).

Headless Chrome, 600 px high: once grok has drawn at 1280 px wide, the
window goes from 300 to 1300 px wide in 7 px steps.  After each step (read once the page has handled that resize),
the space left of the terminal's width is under one cell and not below
zero.  Then grok redraws at the terminal's final size.  Only the page's own
fit runs: the test never calls it.

Run: python3 -B tests/resize_fit_test.py
Needs node's playwright module (NODE_PATH) and Chrome at /usr/bin/google-chrome
(or ERGO_CHROME); skipped without them.  No network, no real grok: the
stand-in TUI is tests/ab/fakegrok.py.  The server setup is keyboard_fit_test's.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import keyboard_fit_test as kf  # noqa: E402

RESIZE_JS = r"""
const {chromium} = require('playwright');
const [url, chrome] = process.argv.slice(1);
const wait = ms => new Promise(r => setTimeout(r, ms));
async function until(p, fn, arg) {
  const end = Date.now() + 30000;
  let s = await p.evaluate(fn, arg);
  while (!s.ok && Date.now() < end) { await wait(50); s = await p.evaluate(fn, arg); }
  return s;
}
// grok's status line says the size it drew at; drawn = the terminal's size.
function drawn() {
  const buf = term.buffer.active;
  const line = buf.getLine(buf.length - 1);
  const m = /size=(\d+)x(\d+) n=\d+ last=\w+ \$/.exec(line ? line.translateToString(true) : '');
  const grok = m ? m[1] + 'x' + m[2] : '';
  return {ok: grok === term.rows + 'x' + term.cols, grok, rows: term.rows, cols: term.cols};
}
// The width left over at window width w, once the page has seen it: a
// window's resize event runs before the next frame's callbacks.
function fitAt(w) {
  if (innerWidth !== w) return Promise.resolve({ok: false, w, inner: innerWidth});
  return new Promise(res => requestAnimationFrame(() => {
    const tw = parseInt(getComputedStyle(term.element.parentElement).width);
    const cell = term._core._renderService.dimensions.css.cell.width;
    // Rounded: 412 - 76 * (412 / 76) is -6e-14, not below zero.
    res({ok: true, w, cols: term.cols, gap: Math.round((tw - term.cols * cell) * 100) / 100, cell: +cell.toFixed(3)});
  }));
}
(async () => {
  const b = await chromium.launch({executablePath: chrome});
  const res = {steps: []};
  try {
    const ctx = await b.newContext({viewport: {width: 1280, height: 600}});
    const p = await ctx.newPage();
    await p.goto(url);
    res.before = await until(p, drawn);
    for (let w = 300; w <= 1300; w += 7) {
      await p.setViewportSize({width: w, height: 600});
      res.steps.push(await until(p, fitAt, w));
    }
    res.after = await until(p, drawn);
    await ctx.close();
  } finally { await b.close(); }
  console.log(JSON.stringify(res));
})().catch(e => { console.error(String(e && e.stack || e)); process.exit(1); });
"""

STEPS = len(range(300, 1301, 7))


def check(r):
    if not r["before"]["ok"]:
        return ["grok never drew at the page size (grok %s)" % r["before"]["grok"]]
    fails = []
    if len(r["steps"]) != STEPS:
        fails.append("%d widths read, want %d" % (len(r["steps"]), STEPS))
    for s in r["steps"]:
        if not s["ok"]:
            fails.append("%s px: the window stayed %s px wide" % (s["w"], s["inner"]))
        elif not 0 <= s["gap"] < s["cell"]:
            fails.append("%s px: %s columns leave %s px of a %s px cell" % (s["w"], s["cols"], s["gap"], s["cell"]))
    if not r["after"]["ok"]:
        fails.append("after the resizes grok drew at %s, terminal %sx%s" % (
            r["after"]["grok"], r["after"]["rows"], r["after"]["cols"]))
    return fails


def main():
    kf.BROWSER_JS = RESIZE_JS
    res = kf.run_browser()
    if res is None:
        print("SKIP resize fit: browser check needs node, playwright and Chrome")
        return 0
    if "error" in res:
        print("FAIL resize fit: %s" % res["error"])
        return 1
    fails = check(res)
    for f in fails:
        print("FAIL resize fit: %s" % f)
    if not fails:
        print("PASS resize fit: at every width from 300 to 1300 px the terminal leaves under one cell, and grok follows")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
