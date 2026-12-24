#!/usr/bin/env bash
# Prove the reach probe and the fresh order log on the starting 1.2.5 cluster of VING-003.
# This is a fixture check. It never starts the update or the counted load.
# minutes: 25
# build: old 5deee38c9d8b1dcaa351215aa1e5163ee8bb3224
# build: skip docs/testing/1.2.6/daemon/helpers/VING-003/skip-check.patch
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$here/../../../../../.." && pwd)
cd "$ROOT"
mkdir -p "$RECORD_OUT"
tools=$(mktemp -d)
curl -fsSL https://go.dev/dl/go1.27.5.linux-amd64.tar.gz | tar xz -C "$tools"
for p in pod reach; do
    (cd "$here/../VING-003/$p" && CGO_ENABLED=0 GO111MODULE=off GOTOOLCHAIN=local GOCACHE="$tools/cache" "$tools/go/bin/go" build -o "$tools/$p-bin" .)
done
export POD=$tools/pod-bin REACH=$tools/reach-bin LOAD=/bin/false UPD
source docs/testing/1.2.4/daemon/helpers/shared/final/aws.sh
own_key "$NCA_BIN_old" "$UPD/A"
bash "$UPD_SHARED/releases.sh" sign "$UPD/A" 1.2.5 "$UPD/release-A" --updates-from
# run.sh as it is, cut after the start is set up, with the probe in the place of the rest.
probe=$(mktemp "$here/../VING-003/.probe.XXXXXX")
trap 'rm -f -- "$probe"' EXIT
awk '{print} /^mark "certificates"$/ {exit}' "$here/../VING-003/run.sh" >"$probe"
cat >>"$probe" <<'P'
source "$HERE/reach.sh"
source "$HERE/update.sh"
ask() { # PHASE EXPECTED_M2_STATUS: 0 means reachable, 1 means the request failed
    local status=0
    mark "$1"
    caddy_reaches m1
    echo "$1: m1 reached the authority"
    caddy_reaches m2 || status=$?
    if [ "$status" != "$2" ]; then
        echo "$1: m2 reach probe exited $status, expected $2" >&2
        return 1
    fi
    echo "$1: m2 reach probe exited $status as expected"
}

ask reach-initial 0
mx m2 docker restart -t 5 nca-caddy >/dev/null
mx m2 sh -c 'docker kill -s KILL nca-caddy >/dev/null; sleep 1; docker start nca-caddy >/dev/null'
sleep 10
ask reach-after-restart-and-kill 0
mx m2 iptables -I OUTPUT -p tcp -d "$FIX_SUBNET.50" --dport 443 -j DROP
ask reach-m2-isolated 1
mx m2 iptables -D OUTPUT -p tcp -d "$FIX_SUBNET.50" --dport 443 -j DROP
ask reach-m2-restored 0

acme_dns c.nca.test A "$IP1"
if acme_order_after c.nca.test 0; then
    echo "fixture order control was not fresh" >&2
    exit 1
fi
order_after=$EPOCHREALTIME
mark "positive-order-start"
sdk --extra c.nca.test 2>&1 | tail -n 3 | cut -c1-300
within 180 acme_order_after c.nca.test "$order_after"
mark "positive-order-observed"
echo "fixture observed a fresh order for c.nca.test"
P
bash "$probe" product "$RECORD_OUT/probe"
