#!/usr/bin/env bash
# VING-002: nothing a cluster does to itself loses a request. EXPECTED.md says what counts.
# minutes: 90
# timed: yes
#
# To fill in when 1.2.6 exists (and remove the "later-" from these two lines). `old` is the release build of
# 1.2.5, the negative control; `next` is the product with another version number, for (5): a patch of
# `version` in daemon/Cargo.toml and daemon/Cargo.lock, kept beside this file.
#   later-build: old <commit of release/1.2.5>
#   later-build: next docs/testing/1.2.6/daemon/helpers/VING-002/next-version.patch
set -euo pipefail
here=$(dirname "$0")
mkdir -p "$RECORD_OUT"
export PATH=$PATH:/usr/sbin

case "$("$NCA_BIN" --version)" in
*1.2.5*)
    echo "no 1.2.6 yet: only the negative control runs, on $("$NCA_BIN" --version)"
    exec bash "$here/run.sh" "$NCA_BIN" "$RECORD_OUT/control" control
    ;;
esac
: "${NCA_BIN_old:?fill in the build of 1.2.5}" "${NCA_BIN_next:?fill in the build with another version}"
product=0 control=0
bash "$here/run.sh" "$NCA_BIN" "$RECORD_OUT/product" product "$NCA_BIN_next" || product=$?
PHASES="1 3 5" bash "$here/run.sh" "$NCA_BIN_old" "$RECORD_OUT/control" control || control=$?
echo "product: exit $product, control: exit $control"
[ "$product" = 0 ] && [ "$control" = 0 ]
