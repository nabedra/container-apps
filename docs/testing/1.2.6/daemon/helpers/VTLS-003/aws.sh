#!/usr/bin/env bash
# VTLS-003 on a test machine (scripts/aws/check). The record's bounds are times, so the reference machine.
# Control first (about 10 min), then the product (about 80 min; one domain is left failing for 70 of
# them while the other causes run beside it).
# minutes: 130
# timed: yes
#
# TO FILL IN when 1.2.6 is the product: the control is release/1.2.5. Add this line to the header above,
# with one space after the "#", and with the commit of release/1.2.5 that 1.2.6 was cut from:
#   build: v125 361a196e64622b0004191610d63097677e32d4d5
# Until then the product's build is 1.2.5 itself and serves as the control.
set -euo pipefail
here=$(dirname "$0")
parts=${VTLS_PARTS:-control product}

for image in caddy:2.11.3 coredns/coredns:1.13.1 nginx:stable-alpine nginx:mainline-alpine busybox:stable \
    python:3.11-slim-bookworm registry:2.8.3; do
    docker pull -q "$image"
done
docker build -q -t nca-live-machine:1 -f scripts/live/Dockerfile.machine scripts/live >/dev/null

code=0
for part in $parts; do
    binary=$NCA_BIN
    [ "$part" != control ] || binary=${NCA_BIN_v125:-$NCA_BIN}
    echo "== $part"
    bash "$here/run.sh" "$part" "$binary" "$RECORD_OUT/$part" || code=1
done
for part in $parts; do
    echo "== judged: $part"
    cat "$RECORD_OUT/$part/judge.txt" 2>/dev/null || echo "NOT OBSERVED $part did not get to its end"
done
exit "$code"
