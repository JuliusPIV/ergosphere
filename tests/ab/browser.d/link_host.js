// link_host (#233): the bar shows a long link's full hostname and shortens
// only the path.  Two links whose hosts differ past character 40 go through
// the page's own openLink() (as an open frame from grok does), and the bar
// text must start with each one's whole scheme://host/ and differ.
const PATH = '/oauth2/v2.0/authorize?response_type=code&scope=openid%20profile&state=abcdef0123456789&client_id=legit-app';
const HOSTS = ['https://login.example-identity-provider.invalid',
  'https://login.example-identity-provider.attacker.invalid'];

require('../browser_d.js').add(__filename, async t => {
  const ctx = await t.b.newContext({viewport: {width: 1280, height: 800}});
  try {
    const {p, met} = await t.openPage(ctx);
    if (!met) return t.check(false, 'page did not fit');
    const texts = [];
    for (const host of HOSTS) {
      const text = await p.evaluate(u => {
        openLink(u);
        const a = document.querySelector('#link a');
        return a ? a.textContent : '';
      }, host + PATH);
      texts.push(text);
    }
    const whole = HOSTS.every((h, i) => texts[i].startsWith(h + '/'));
    const short = texts.every(x => x.includes('...') && x.endsWith('legit-app'));
    return t.check(whole && short && texts[0] !== texts[1],
      `${whole ? 'full host' : 'host cut'}; ${texts[0] === texts[1] ? 'same text' : 'texts differ'}; bar "${texts[1]}"`);
  } finally {
    await ctx.close();
  }
});
