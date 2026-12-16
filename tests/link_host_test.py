"""The terminal bar's link always shows the full hostname (issue #233).

The bar shortens a long link.  Cut in the middle (first 40 + last 30
characters), two links that differ only in the host past character 40 looked
the same.  Each case runs the page's own showLink() in node with a stub DOM
and checks the bar text: the whole scheme://host[:port] is there, only the
path and query are cut, the tail still shows, and a short link is shown whole.

Run: python3 -B tests/link_host_test.py
Stdlib plus node, no network, no grok, no server.  Fails without node.
"""
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TAIL = "&client_id=legit-app"
PATH = "/oauth2/v2.0/authorize?response_type=code&scope=openid%20profile&state=abcdef0123456789"
HOSTS = ["https://login.example-identity-provider.invalid",
         "https://login.example-identity-provider.attacker.invalid",
         "https://a-very-long-subdomain-name-for-testing.example-identity-provider.invalid:8443"]
SHORT = "https://example.com/x?a=1"

STUB = r"""
var linkBox = {textContent: "", hidden: true, kids: [], appendChild: function (a) { this.kids.push(a); }};
var document = {createElement: function () { return {style: {}}; }};
var performance = {now: function () { return 0; }};
var linkPending = null, linkChangedAt = 0;
%s
var out = [];
JSON.parse(process.argv[1]).forEach(function (href) {
  linkBox.kids = [];
  showLink(href);
  out.push(linkBox.kids.length ? linkBox.kids[0].textContent : null);
});
console.log(JSON.stringify(out));
"""


def function_source(page, head):
    start = page.index(head)
    return page[start:page.index("\n}\n", start) + 3]


def show_link_source(page):
    # showLink and, once the fix is in, the label helper it calls.
    heads = ["function showLink(href) {"] + [h for h in ["function linkLabel(href) {"] if h in page]
    return "".join(function_source(page, h) for h in heads)


def main():
    if not shutil.which("node"):
        print("FAIL: node not found")
        return 1
    spec = importlib.util.spec_from_file_location("ergosphere", ROOT / "ergosphere.py")
    erg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(erg)
    links = [h + PATH + TAIL for h in HOSTS] + [SHORT]
    code = STUB % show_link_source(erg.chat_page(resume="x", running=True))
    proc = subprocess.run(["node", "-e", code, json.dumps(links)], capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        print("FAIL: node: " + proc.stderr.strip())
        return 1
    texts = json.loads(proc.stdout)
    failures = []
    for host, text in zip(HOSTS, texts):
        if not text or not text.startswith(host + "/"):
            failures.append("host cut: bar shows %r for host %s" % (text, host))
        elif not text.endswith(TAIL) or "..." not in text:
            failures.append("path not shortened to its tail: %r" % text)
    if len(set(texts[:2])) != 2:
        failures.append("two links on different hosts look the same in the bar: %r" % texts[0])
    if texts[-1] != SHORT:
        failures.append("short link changed: %r" % texts[-1])
    for failure in failures:
        print("FAIL: " + failure)
    if failures:
        return 1
    print("PASS: the bar shows each link's full host and only shortens the path")
    return 0


if __name__ == "__main__":
    sys.exit(main())
