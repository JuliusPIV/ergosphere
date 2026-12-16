// find (#76): Ctrl+Shift+F opens the session page's find box, and typing
// selects a match on grok's screen.  The stand-in's last view line,
// "line 399", is on screen once it has drawn at the page's size.
require('../browser_d.js').add(__filename, async t => {
  const ctx = await t.b.newContext({viewport: {width: 1280, height: 800}});
  try {
    const {p, s, met} = await t.openPage(ctx);
    if (!met) return t.check(false, `not fitted: ${t.seen(s)}`);
    const state = () => p.evaluate(() => {
      const box = document.getElementById('find-box');
      const count = document.getElementById('find-count');
      return {open: !!box && !box.hidden, sel: term.getSelection(), count: count ? count.textContent : ''};
    });
    await p.keyboard.press('Control+Shift+F');
    let r = await state();
    if (!r.open) return t.check(false, 'no find box');
    await p.keyboard.type('LINE 399');
    const end = Date.now() + t.WAIT;
    while (r.sel.toLowerCase() !== 'line 399' && Date.now() < end) { await t.wait(25); r = await state(); }
    return t.check(r.sel.toLowerCase() === 'line 399', `selected "${r.sel}" ${r.count}`);
  } finally {
    await ctx.close();
  }
});
