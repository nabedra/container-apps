#!/usr/bin/env bash
# VPQ-001. Nothing in the row is a bound in time, so the usual machine. The control and the product run side
# by side, each with its own cluster of containers.
# minutes: 80
# build: old 5deee38c
#
# The commit's own build is the product. `old` is release/1.2.5 as users run it: the control, and the release
# the product cluster updates from. VPQ_SMOKE=1 (helpers/SMOKEVPQ-1) is not the check: one cluster, once, to
# see that every observation finds what it reads. VPQ_SMOKE=67 (helpers/SMOKEVPQ-2): the quiet control, and
# beside it the parts of (6) and (7), not judged.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
old=$NCA_BIN_old new=$NCA_BIN

sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q tcpdump python3-cryptography >/dev/null
docker pull -q python:3.12-alpine >/dev/null
printf 'FROM debian:trixie-slim\nRUN apt-get update && apt-get install -y --no-install-recommends chromium ca-certificates && rm -rf /var/lib/apt/lists/*\n' |
    docker build -q -t nca-vpq-chromium:1 - >/dev/null

# Test releases: the two builds with a key made here, signed.
fix=$root/docs/testing/1.2.4/daemon/helpers/shared/final
# shellcheck source=docs/testing/1.2.4/daemon/helpers/shared/final/aws.sh
source "$fix/aws.sh"
UPD=$HOME/nca127/rel/vpq
own_key "$old" "$UPD/A"
own_key "$new" "$UPD/B"
before=$("$UPD/A" --version | awk '{print $NF}')
after=$("$UPD/B" --version | awk '{print $NF}')
[ "$before" != "$after" ] || { echo "both builds are $before"; exit 1; }
bash "$fix/releases.sh" sign "$UPD/A" "$before" "$UPD/release-A" --updates-from
bash "$fix/releases.sh" sign "$UPD/B" "$after" "$UPD/release-B" --updates-from "$before"

mode=product
[ "${VPQ_SMOKE:-}" != 67 ] || mode=smoke
if [ "${VPQ_SMOKE:-}" = 1 ]; then
    mkdir -p "$RECORD_OUT"
    exec python3 -I "$here/run.py" smoke "$UPD/A" "$UPD/B" "$RECORD_OUT" --upd "$UPD"
fi
mkdir -p "$RECORD_OUT/control" "$RECORD_OUT/product"
python3 -I "$here/run.py" control "$UPD/A" "$RECORD_OUT/control" --upd "$UPD" &
control=$!
sleep 45 # the two clusters load their images one after the other
product_rc=0
python3 -I "$here/run.py" $mode "$UPD/A" "$UPD/B" "$RECORD_OUT/product" --upd "$UPD" || product_rc=$?
control_rc=0
wait "$control" || control_rc=$?

say() { python3 -I -c '
import json, sys
for k, v in json.load(open(sys.argv[1])).items():
    print("RESULT %s %s (%s) %s" % (sys.argv[2], {True: "PASS", False: "FAIL", None: "NOT OBSERVED"}[v["verdict"]], k, v["detail"]))
' "$1" "$2" 2>/dev/null || echo "RESULT $2 NOT OBSERVED: the run left no result"; }
echo "──────── results"
say "$RECORD_OUT/control/result-control.json" control
say "$RECORD_OUT/control/result-control.json" control >/dev/null
if [ $mode = smoke ]; then
    echo "SMOKE control as expected: $([ $control_rc = 0 ] && echo yes || echo NO); parts of (6) and (7): $product_rc (0 is: everything was found)"
    [ "$control_rc" = 0 ] && [ "$product_rc" = 0 ]
    exit
fi
say "$RECORD_OUT/product/result-product.json" product
echo "RESULT control as expected (fails 1 and 4, its connections live through the quiet minutes): $([ $control_rc = 0 ] && echo yes || echo NO)"
echo "RESULT product, all seven sentences: $([ $product_rc = 0 ] && echo PASS || echo NOT PASSED)"
[ "$control_rc" = 0 ] && [ "$product_rc" = 0 ]
