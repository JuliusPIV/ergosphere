#!/bin/bash
# Issue #259: tests/install_free_space_test.sh must not depend on other writers
# on the same disk.  Runs each side's copy of that test with a python3 shim
# first on PATH that, whenever free_kib's statvfs code is run on a folder,
# first writes and fsyncs 16 MiB there: an induced writer between the test's
# reads.  Run by run_checks.sh; exits 0 when B's test passes.
set -u
w="$AB_OUT/free_space_writer"
rm -rf "$w"; mkdir -p "$w/shim" "$w/tmp" || exit 2
real=$(command -v python3) || exit 2
cat >"$w/shim/python3" <<EOF
#!$real -I
import os, sys
args = sys.argv[1:]
if "-c" in args and "statvfs" in args[args.index("-c") + 1] and os.path.isdir(args[-1]):
    with open(os.path.join(args[-1], "induced-writer.bin"), "wb") as f:
        f.write(os.urandom(16 * 1024 * 1024))
        f.flush()
        os.fsync(f.fileno())
os.execv("$real", ["$real"] + args)
EOF
chmod +x "$w/shim/python3" || exit 2

side() { # label tree
  if PATH="$w/shim:$PATH" TMPDIR="$w/tmp" bash "$2/tests/install_free_space_test.sh" >"$w/$1.out" 2>&1; then
    echo "$1: PASS free-space test with a 16 MiB writer between its reads"
    return 0
  fi
  echo "$1: FAIL $(grep -m1 FAIL "$w/$1.out")"
  return 1
}
echo "Issue #259: free-space test is not moved by another writer on the disk"
side A "$AB_A_DIR"
side B "$AB_B_DIR"
