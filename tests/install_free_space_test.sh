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
want=$(( $(stat -f -c '%a * %S' -- "$work") / 1024 ))

bash_bin=$(command -v bash)
# shellcheck disable=SC2016  # $1 and $2 are expanded by the inner bash
got=$(PYTHON=$(command -v python3) PATH="$work/empty" "$bash_bin" -c 'source "$1"; free_kib "$2"' _ "$work/fn.sh" "$work")
# The filesystem is live: allow a few MiB of drift between the two reads.
if [[ ! "$got" =~ ^[0-9]+$ ]] || (( got - want > 4096 || want - got > 4096 )); then
  echo "FAIL: free_kib printed '$got', want about $want (stat -f)"
  exit 1
fi
echo "ok:   free_kib reports $got KiB available with no stat, df or awk on PATH"
exit 0
