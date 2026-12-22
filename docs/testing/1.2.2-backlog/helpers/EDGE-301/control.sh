#!/usr/bin/env bash
# Negative control of EDGE-301: the tables of check.py against a daemon built with skip-zero-check.patch, with a copy
# of the SDK patched with skip-zero-check-sdk.patch (the SDK makes the same check before it sends anything).
# The cluster must have been made by up.sh with NCA_BIN=<mutant>. Usage: control.sh OUT_DIR
#   mutant: ~/nca123/bin/mutant <this dir>/skip-zero-check.patch ~/nca123/rel/mut-EDGE-301 be1fcf99
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/sdk/python"
cp -rL "$ROOT/sdk/python/src" "$tmp/sdk/python/src"
(cd "$tmp" && patch -p1 <"$HERE/skip-zero-check-sdk.patch") || exit 3
SDK_SRC="$tmp/sdk/python/src" WAIT_POLLS=0 bash "$HERE/run.sh" "$1" --only tables --tag m1
