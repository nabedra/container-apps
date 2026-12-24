#!/usr/bin/env bash
# VTLS-003 on a test machine (scripts/aws/check). The record's bounds are times, so the reference machine.
# Control first (about 10 min), then the product (about 80 min; one domain is left failing for 70 of
# them while the other causes run beside it).
# minutes: 130
# timed: yes
# build: v125 5deee38c9d8b1dcaa351215aa1e5163ee8bb3224
#
# The control is release/1.2.5 at the commit that 1.2.6 was cut from. A file `smoke` beside this one makes a
# short run that only shows that every observation finds its field; it is never there in a counted run.
set -euo pipefail
here=$(dirname "$0")
parts=${VTLS_PARTS:-control product}
if [ -f "$here/smoke" ]; then
    # (a) reason, event, next try and fix; (e), (f) the stand-ins; (d) the machine names the program.
    export VTLS_CAUSES=a,e,f,d VTLS_NO_RECOVER=e,f VTLS_LEDGER_MINUTES=2
    echo "== SMOKE RUN: not the check, nothing here counts"
fi

for image in caddy:2.11.3 coredns/coredns:1.13.1 nginx:stable-alpine nginx:mainline-alpine busybox:stable \
    python:3.11-slim-bookworm registry:2.8.3; do
    docker pull -q "$image"
done
docker build -q -t nca-live-machine:1 -f scripts/live/Dockerfile.machine scripts/live >/dev/null

code=0
for part in $parts; do
    binary=$NCA_BIN
    [ "$part" != control ] || binary=${NCA_BIN_v125:?the 1.2.5 build is missing}
    echo "== $part"
    bash "$here/run.sh" "$part" "$binary" "$RECORD_OUT/$part" || code=1
done
for part in $parts; do
    echo "== judged: $part"
    cat "$RECORD_OUT/$part/judge.txt" 2>/dev/null || echo "NOT OBSERVED $part did not get to its end"
done
exit "$code"
