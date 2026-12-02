#!/bin/bash
# Issue #234: a check B reports as null (or as anything that is not an object
# with "ok" and "value") must fail the A/B.  Both sides run B's checks, so a
# null shows "not run" on both sides, which ab.py summary does not count as a
# regression.  Reads the A/B side folders run.sh wrote; run by run_checks.sh.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
python3 -B - "$HERE" "$AB_OUT/B" <<'EOF'
import json, sys
sys.path.insert(0, sys.argv[1])
import ab

checks = ab.side(sys.argv[2])[0]
names = ab.all_checks()
bad = [n for n in names if n in checks
       and not (isinstance(checks[n], dict) and "ok" in checks[n] and "value" in checks[n])]
print("Issue #234: every check B reports is an object with ok and value")
if bad:
    print("CHECK FAILURE: B reported check(s) as null or malformed: %s"
          % ", ".join("%s=%s" % (n, json.dumps(checks[n])[:40]) for n in bad))
    sys.exit(1)
print("B: PASS %d of %d checks reported, none null or malformed" % (sum(n in checks for n in names), len(names)))
EOF
