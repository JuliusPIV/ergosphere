#!/usr/bin/env bash
# free_kib in install.sh must print the KiB available to a non-root user
# without stat, df or awk: none of them is a checked prerequisite (df --output
# is GNU-only, BusyBox df rejects it). It asks python3, which is checked.
# PATH here is an empty folder, so any of those tools would fail the call.
#
# Run: bash tests/install_free_space_test.sh
set -u
repo=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/ergosphere-free-space-test.XXXXXX")
trap 'rm -rf -- "$work"' EXIT

mkdir -p "$work/empty"
sed -n '/^free_kib()/,/^}/p' "$repo/install.sh" >"$work/fn.sh"
bash_bin=$(command -v bash)

# On the real filesystem free_kib must print a number. Its value is not
# compared with a second read: other writers on a shared disk move free space
# between two reads by any amount (issue 259).
# shellcheck disable=SC2016  # $1 and $2 are expanded by the inner bash
got=$(PYTHON=$(command -v python3) PATH="$work/empty" "$bash_bin" -c 'source "$1"; free_kib "$2"' _ "$work/fn.sh" "$work")
if [[ ! "$got" =~ ^[0-9]+$ ]]; then
  echo "FAIL: free_kib printed '$got' on the real filesystem, want a number of KiB"
  exit 1
fi
echo "ok:   free_kib reports $got KiB available with no stat, df or awk on PATH"

# The value, checked against fixed statvfs numbers so no other writer can move
# it. userpy runs the real python3 as a non-root user (euid 1000) whose
# os.statvfs reports, only for the folder asked about, 12345 blocks free to
# non-root (f_bavail), 99999 free in all (f_bfree), 2048-byte fragments
# (f_frsize) and 8192-byte blocks (f_bsize). Want f_bavail * f_frsize / 1024.
cat >"$work/userpy" <<EOF
#!$(command -v python3) -I
import os, sys
args = sys.argv[1:]
i = args.index("-c")
want = os.path.realpath(sys.argv[-1])
class Fixed:
    f_bavail, f_bfree, f_frsize, f_bsize = 12345, 99999, 2048, 8192
def statvfs(p):
    if os.path.realpath(p) != want:
        raise OSError("statvfs asked about %r, not %r" % (p, want))
    return Fixed()
os.statvfs = statvfs
os.geteuid = lambda: 1000
sys.argv = ["-c"] + args[i + 2:]
exec(compile(args[i + 1], "<string>", "exec"), {"__name__": "__main__"})
EOF
chmod +x "$work/userpy"
# shellcheck disable=SC2016  # $1 and $2 are expanded by the inner bash
got=$(PYTHON="$work/userpy" PATH="$work/empty" "$bash_bin" -c 'source "$1"; free_kib "$2"' _ "$work/fn.sh" "$work")
if [[ "$got" != 24690 ]]; then
  echo "FAIL: free_kib as non-root printed '$got' KiB, want 24690 (f_bavail 12345 * f_frsize 2048 / 1024)"
  exit 1
fi
echo "ok:   free_kib as non-root counts f_bavail in f_frsize units (24690 KiB)"

# Run as root (supported: ports below 1024), the copy may use the blocks the
# filesystem reserves for root (review finding on PR 197). rootpy runs the
# real python3 as if euid were 0, on a filesystem whose non-root space is
# used up (f_bavail 0) and whose reserved blocks hold 1000 KiB (f_bfree).
cat >"$work/rootpy" <<EOF
#!$(command -v python3) -I
import os, sys
args = sys.argv[1:]
i = args.index("-c")
class Reserved:
    f_bavail, f_bfree, f_frsize = 0, 1000, 1024
os.statvfs = lambda p: Reserved()
os.geteuid = lambda: 0
sys.argv = ["-c"] + args[i + 2:]
exec(compile(args[i + 1], "<string>", "exec"), {"__name__": "__main__"})
EOF
chmod +x "$work/rootpy"
# shellcheck disable=SC2016  # $1 and $2 are expanded by the inner bash
got=$(PYTHON="$work/rootpy" PATH="$work/empty" "$bash_bin" -c 'source "$1"; free_kib "$2"' _ "$work/fn.sh" "$work")
if [[ "$got" != 1000 ]]; then
  echo "FAIL: free_kib as root printed '$got' KiB, want 1000 (the root-reserved blocks)"
  exit 1
fi
echo "ok:   free_kib as root counts the root-reserved blocks (1000 KiB)"

# file_kib must size a copy in the destination filesystem's own allocation
# unit, not a fixed 4 KiB (review finding on PR 197). fakepy runs the real
# python3 with os.statvfs reporting 1 KiB fragments, as on a 1 KiB-block ext4.
# A 289408-byte file then takes 283 KiB; at a fixed 4 KiB it would be 284.
sed -n '/^file_kib()/,/^}/p' "$repo/install.sh" >"$work/fk.sh"
cat >"$work/fakepy" <<EOF
#!$(command -v python3) -I
import os, sys
args = sys.argv[1:]
i = args.index("-c")
real = os.statvfs
class Frag1k:
    def __init__(self, r):
        self.r = r
    def __getattr__(self, n):
        return 1024 if n == "f_frsize" else getattr(self.r, n)
os.statvfs = lambda p: Frag1k(real(p))
sys.argv = ["-c"] + args[i + 2:]
exec(compile(args[i + 1], "<string>", "exec"), {"__name__": "__main__"})
EOF
chmod +x "$work/fakepy"
python3 -I -c 'import sys; open(sys.argv[1], "wb").write(b"x" * 289408)' "$work/xterm.js"
# shellcheck disable=SC2016  # $1..$3 are expanded by the inner bash
got=$(PYTHON="$work/fakepy" PATH="$work/empty" "$bash_bin" -c 'source "$1"; file_kib "$2" "$3" ""' _ "$work/fk.sh" "$work" "$work/xterm.js")
read -r _ new _ <<<"$got"
if [[ "$new" != 283 ]]; then
  echo "FAIL: file_kib sized a 289408-byte copy on 1 KiB fragments as '${new:-}' KiB, want 283"
  exit 1
fi
echo "ok:   file_kib sizes a copy in the filesystem's 1 KiB fragments (283 KiB)"
exit 0
