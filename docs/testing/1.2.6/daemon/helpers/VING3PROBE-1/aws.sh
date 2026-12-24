#!/usr/bin/env bash
# The reach probe of VING-003 (../VING-003/reach.sh) proven both ways on the starting cluster of
# ../VING-003/run.sh: yes where Caddy reaches the authority, no where it is cut off. It records; it judges
# nothing. The build line for the control is here so that GitHub builds it meanwhile.
# minutes: 25
# judged: no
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
probe=$here/../VING-003/.probe.sh
awk '{print} /^mark "certificates"$/ {exit}' "$here/../VING-003/run.sh" >"$probe"
cat >>"$probe" <<'P'
source "$HERE/reach.sh"
ask() { # WHAT: one line, as run.sh writes it
    local m line="$1:"
    for m in m1 m2; do if caddy_reaches "$m"; then line+=" $m yes"; else line+=" $m no"; fi; done
    echo "PROBE $line"
}
ask "as set up"
mx m2 docker restart -t 5 nca-caddy >/dev/null && sleep 5
mx m2 sh -c 'docker kill -s KILL nca-caddy >/dev/null; sleep 1; docker start nca-caddy >/dev/null' && sleep 5
ask "after a restart and a kill of m2's Caddy"
mx m2 iptables -I OUTPUT -p tcp -d "$FIX_SUBNET.50" --dport 443 -j DROP
ask "m2 cut off from the authority"
mx m2 iptables -D OUTPUT -p tcp -d "$FIX_SUBNET.50" --dport 443 -j DROP
ask "m2 let through again"
mark "certificates"
P
bash "$probe" product "$RECORD_OUT/probe" || echo "probe exit $?"
rm -f "$probe"
