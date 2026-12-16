// resume_bar (#53): the prompt on a stopped session is a slim bar on the
// terminal's top edge.  Quit the shared session, click its ended terminal at
// 1280x800 and at 320x568 with a stand-in keyboard open (the visual viewport
// shrunk and panned, as iOS does): the prompt must cover at most the
// terminal's top two rows, lie in the visible area, show Resume and Back
// whole and clickable, and leave the page bar's Resume clickable.  The bar's Resume then brings the session back.
function fakeKeyboard() {
  window.KB = null;
  const P = VisualViewport.prototype;
  for (const k of ['height', 'offsetTop']) {
    const real = Object.getOwnPropertyDescriptor(P, k).get;
    Object.defineProperty(P, k, {configurable: true,
      get() { return window.KB ? window.KB[k] : real.call(this); }});
  }
}

const measure = p => p.evaluate(() => {
  const r = el => { const b = el.getBoundingClientRect(); return {l: b.left, t: b.top, r: b.right, b: b.bottom}; };
  const box = document.getElementById('resume-ask');
  const s = {status: document.getElementById('status').textContent, open: !box.hidden,
    vv: {l: 0, t: visualViewport.offsetTop, r: innerWidth, b: visualViewport.offsetTop + visualViewport.height},
    vvTop: document.documentElement.style.getPropertyValue('--vv-top')};
  if (!s.open) return s;
  s.box = r(box);
  s.screen = r(document.querySelector('#term .xterm-screen'));
  s.rowH = (s.screen.b - s.screen.t) / term.rows;
  const stop = document.getElementById('stop'), sb = r(stop);
  const sh = document.elementFromPoint((sb.l + sb.r) / 2, (sb.t + sb.b) / 2);
  s.stopHit = !!sh && (sh === stop || stop.contains(sh));
  s.buttons = ['resume-yes', 'resume-back'].map(id => {
    const el = document.getElementById(id);
    if (!el) return {id, missing: true};
    const b = r(el);
    const hit = document.elementFromPoint((b.l + b.r) / 2, (b.t + b.b) / 2);
    return {id, rect: b, hit: !!hit && (hit === el || el.contains(hit))};
  });
  return s;
});

const inside = (a, b) => a.l >= b.l - 1 && a.t >= b.t - 1 && a.r <= b.r + 1 && a.b <= b.b + 1;
// Terminal rows the prompt reaches down to, counted from the terminal's top.
const rows = s => Math.round((s.box.b - s.screen.t) / s.rowH * 10) / 10;
// Problems with one measured prompt, or [] when it is fine.
function problems(name, s) {
  if (!s.open) return [`${name}: no prompt (${s.status})`];
  const out = [];
  if (s.box.t > s.screen.t + 1 || rows(s) > 2) out.push(`${name}: reaches ${rows(s)} rows into the terminal`);
  if (!s.stopHit) out.push(`${name}: page bar Resume covered`);
  if (!inside(s.box, s.vv)) out.push(`${name}: outside the visible area`);
  for (const btn of s.buttons) {
    if (btn.missing) out.push(`${name}: no ${btn.id}`);
    else if (!inside(btn.rect, s.box) || !inside(btn.rect, s.vv) || !btn.hit) out.push(`${name}: ${btn.id} cut off or covered`);
  }
  return out;
}

require('../browser_d.js').add(__filename, async t => {
  const pageUntil = async (p, pred) => {
    const end = Date.now() + t.WAIT;
    let s = await measure(p);
    while (!pred(s) && Date.now() < end) { await t.wait(50); s = await measure(p); }
    return s;
  };
  const desk = await t.b.newContext({viewport: {width: 1280, height: 800}});
  let phone = null;
  try {
    const {p, s: first, met} = await t.openPage(desk);
    if (!met) return t.check(false, `no grok view at page size: ${t.seen(first)}`);
    await p.click('#stop');
    let s = await pageUntil(p, x => x.status === 'Ended');
    if (s.status !== 'Ended') return t.check(false, `Quit did not end it: ${s.status}`);
    await p.click('#term', {position: {x: 20, y: 60}});
    const d = await pageUntil(p, x => x.open);

    phone = await t.b.newContext({viewport: {width: 320, height: 568}, isMobile: true, hasTouch: true, deviceScaleFactor: 2});
    const q = await phone.newPage();
    q.setDefaultTimeout(t.WAIT);
    await q.addInitScript(fakeKeyboard);
    await q.goto(t.url);
    s = await pageUntil(q, x => x.status === 'Ended');
    await q.click('#term', {position: {x: 20, y: 60}});
    s = await pageUntil(q, x => x.open);
    if (s.open) {
      await q.evaluate(() => {
        window.KB = {height: innerHeight - 260, offsetTop: 260};
        visualViewport.dispatchEvent(new Event('resize'));
        visualViewport.dispatchEvent(new Event('scroll'));
      });
      s = await pageUntil(q, x => x.vvTop === x.vv.t + 'px');
    }
    const k = s;
    const bad = [...problems('1280x800', d), ...problems('320 keyboard', k)];
    // Bring the shared session back for the checks after this one.
    await p.click('#resume-yes');
    s = await pageUntil(p, x => x.status === 'Running' && !x.open);
    if (s.status !== 'Running' || s.open) bad.push(`Resume: ${s.status}, prompt ${s.open ? 'open' : 'closed'}`);
    const size = x => x.open ? `${Math.round(x.box.r - x.box.l)}x${Math.round(x.box.b - x.box.t)} at y${Math.round(x.box.t)}, ${rows(x)} rows` : 'none';
    return t.check(!bad.length, `1280x800 ${size(d)}, 320 keyboard ${size(k)}` + (bad.length ? `: ${bad.join('; ')}` : ', Resume live'));
  } finally {
    if (phone) await phone.close();
    await desk.close();
  }
});
