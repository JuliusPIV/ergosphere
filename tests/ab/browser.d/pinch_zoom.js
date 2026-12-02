// pinch_zoom (#158): a pinch zoom of the page outside the terminal sets the
// page scale (CDP Emulation.setPageScaleFactor, as a pinch does).  At scale 2
// the terminal keeps its rows, so grok is not resized; turning the phone
// while zoomed still refits to the landscape layout, and back at scale 1 the
// rows stay at that fit.  The listener is added after the page's own, so it
// reads the rows once the page has handled the resize event.
require('../browser_d.js').add(__filename, async t => {
  const ctx = await t.b.newContext({...t.devices['Pixel 7']});
  try {
    let {p, s, met} = await t.openPage(ctx);
    if (!met) return t.check(false, `no grok view at page size: ${t.seen(s)}`);
    const r0 = s.rows;
    await p.evaluate(() => visualViewport.addEventListener('resize', () => {
      window.abZoom = {rows: term.rows, scale: visualViewport.scale};
    }));
    const cdp = await ctx.newCDPSession(p);
    const zoom = async scale => {
      await p.evaluate(() => { window.abZoom = null; });
      await cdp.send('Emulation.setPageScaleFactor', {pageScaleFactor: scale});
      const end = Date.now() + t.WAIT;
      while (Date.now() < end) {
        const z = await p.evaluate(() => window.abZoom);
        if (z && Math.abs(z.scale - scale) < 0.01) return z.rows;
        await t.wait(50);
      }
      return `no resize at scale ${scale}`;
    };
    const r1 = await zoom(2);
    const vp = p.viewportSize();
    await p.setViewportSize({width: vp.height, height: vp.width});
    ({s, met} = await t.until(p, x => t.fitted(x) && x.rows !== r0));
    const turned = met ? s.rows : `still ${s.rows}`;
    const r2 = await zoom(1);
    ({s, met} = await t.until(p, x => t.fitted(x) && x.rows === turned));
    return t.check(r1 === r0 && r2 === turned && met,
      `rows ${r0}, zoom 2: ${r1}, turned: ${turned}, zoom 1: ${r2}, grok ${s.rows}x${s.cols}`);
  } finally {
    await ctx.close();
  }
});
