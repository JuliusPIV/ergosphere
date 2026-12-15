// resize_fit (#224): at a 600 px high window, widen it from 300 to 1300 px
// in 7 px steps.  After each step the width left over is under one cell and
// not below zero (one fit could land a column short: 447 and 902 px left
// 9 px of an 8.4 px cell).  Then grok draws at the final size.
require('../browser_d.js').add(__filename, async t => {
  const ctx = await t.b.newContext({viewport: {width: 1280, height: 600}});
  try {
    let {p, s, met} = await t.openPage(ctx);
    if (!met) return t.check(false, `no grok view at page size: ${t.seen(s)}`);
    // Read once the page has seen width w: a window's resize event runs
    // before the next frame's callbacks.
    const at = w => p.evaluate(w => innerWidth !== w ? null : new Promise(res => requestAnimationFrame(() => {
      const tw = parseInt(getComputedStyle(term.element.parentElement).width);
      const cell = term._core._renderService.dimensions.css.cell.width;
      // Rounded: 412 - 76 * (412 / 76) is -6e-14, not below zero.
      res({cols: term.cols, gap: Math.round((tw - term.cols * cell) * 100) / 100, cell});
    })), w);
    const bad = [];
    let n = 0;
    for (let w = 300; w <= 1300; w += 7, n++) {
      await p.setViewportSize({width: w, height: 600});
      const end = Date.now() + t.WAIT;
      let r = await at(w);
      while (!r && Date.now() < end) { await t.wait(50); r = await at(w); }
      if (!r) bad.push(`${w}px:width`);
      else if (!(r.gap >= 0 && r.gap < r.cell)) bad.push(`${w}px:${r.cols}c`);
    }
    ({s, met} = await t.until(p, t.fitted));
    return t.check(met && !bad.length, `${bad.length} of ${n} short${bad.length ? ': ' + bad.join(' ') : ''}, grok ${s.rows}x${s.cols}`);
  } finally {
    await ctx.close();
  }
});
