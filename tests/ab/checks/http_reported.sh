#!/bin/bash
# Issue #179: B must report every HTTP check.  Both sides run B's ab.py, so a
# check dropped from http_checks() is missing on A too and its row just
# vanishes from the table.  The names come from HTTP_CHECKS in this tree's
# ab.py and in the base tree's, so dropping a name from both lists here is
# still caught.  Run by run_checks.sh; rows on stdout, exit 1 when B misses one.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
python3 -B - "$HERE/ab.py" "${AB_A_DIR:-}/tests/ab/ab.py" "$AB_OUT/B" <<'EOF'
import ast, json, sys

def names(path):
    """HTTP_CHECKS from an ab.py, read without running it ([] if absent)."""
    try:
        tree = ast.parse(open(path, encoding="utf-8").read())
    except (OSError, SyntaxError):
        return []
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "HTTP_CHECKS" for t in node.targets):
            return list(ast.literal_eval(node.value))
    return []

def checks(path):
    try:
        return json.load(open(path, encoding="utf-8")).get("checks") or {}
    except (OSError, ValueError, AttributeError):
        return {}

here, base, bdir = sys.argv[1:4]
want = names(here)
want += [n for n in names(base) if n not in want]
if not want:
    print("HTTP FAILURE: no HTTP_CHECKS found in %s" % here)
    sys.exit(1)
got = dict(checks(bdir + "/http.json"))
got.update(checks(bdir + "/vendor.json"))
missing = [n for n in want if n not in got]
if missing:
    print("HTTP FAILURE: B did not report HTTP check(s): %s" % ", ".join(missing))
    sys.exit(1)
print("http_reported  PASS B reported all %d: %s" % (len(want), ", ".join(want)))
EOF
