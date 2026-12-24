#!/usr/bin/env bash
# VPQ-001. Nothing in the row is a bound in time, so the usual machine. The control and the product run side
# by side, each with its own cluster of containers.
# minutes: 80
# build: next docs/testing/1.2.6/daemon/helpers/VPQ-001/as126.patch
#
# Until 1.2.6 exists the checked commit holds the daemon of release/1.2.5: `next` is that daemon under the
# version 1.2.6, so that the update and everything after it can be tried. For the counted run the line above
# becomes `# build: old 361a196e` (release/1.2.5): the commit's own build is then the product.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
if [ -n "${NCA_BIN_old:-}" ]; then old=$NCA_BIN_old new=$NCA_BIN; else old=$NCA_BIN new=$NCA_BIN_next; fi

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

mkdir -p "$RECORD_OUT/control" "$RECORD_OUT/product"
python3 -I "$here/run.py" control "$UPD/A" "$RECORD_OUT/control" --upd "$UPD" &
control=$!
sleep 45 # the two clusters load their images one after the other
product_rc=0
python3 -I "$here/run.py" product "$UPD/A" "$UPD/B" "$RECORD_OUT/product" --upd "$UPD" || product_rc=$?
control_rc=0
wait "$control" || control_rc=$?

say() { python3 -I -c '
import json, sys
for k, v in json.load(open(sys.argv[1])).items():
    print("RESULT %s %s (%s) %s" % (sys.argv[2], {True: "PASS", False: "FAIL", None: "NOT OBSERVED"}[v["verdict"]], k, v["detail"]))
' "$1" "$2" 2>/dev/null || echo "RESULT $2 NOT OBSERVED: the run left no result"; }
echo "──────── results"
say "$RECORD_OUT/control/result-control.json" control
say "$RECORD_OUT/product/result-product.json" product
echo "RESULT control as expected (fails 1 and 4, its connections live through the quiet minutes): $([ $control_rc = 0 ] && echo yes || echo NO)"
echo "RESULT product, all seven sentences: $([ $product_rc = 0 ] && echo PASS || echo NOT PASSED)"
[ "$control_rc" = 0 ] && [ "$product_rc" = 0 ]
