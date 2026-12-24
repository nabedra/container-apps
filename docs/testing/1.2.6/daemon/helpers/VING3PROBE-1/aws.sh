#!/usr/bin/env bash
# Why does the reach probe of VING-003 say "no"? The starting cluster of ../VING-003/run.sh, then the probe
# with its error shown. It records; it judges nothing.
# minutes: 25
# judged: no
# build: old 5deee38c9d8b1dcaa351215aa1e5163ee8bb3224
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$here/../../../../../.." && pwd)
cd "$ROOT"
mkdir -p "$RECORD_OUT"
tools=$(mktemp -d)
curl -fsSL https://go.dev/dl/go1.27.5.linux-amd64.tar.gz | tar xz -C "$tools"
(cd "$here/../VING-003/pod" && CGO_ENABLED=0 GO111MODULE=off GOTOOLCHAIN=local GOCACHE="$tools/cache" "$tools/go/bin/go" build -o "$tools/pod-bin" .)
export POD=$tools/pod-bin LOAD=/bin/false UPD
source docs/testing/1.2.4/daemon/helpers/shared/final/aws.sh
own_key "$NCA_BIN_old" "$UPD/A"
bash "$UPD_SHARED/releases.sh" sign "$UPD/A" 1.2.5 "$UPD/release-A" --updates-from
# run.sh as it is, cut after the start is set up, with the probe in the place of the rest.
probe=$here/../VING-003/.probe.sh
awk '{print} /^mark "certificates"$/ {exit}' "$here/../VING-003/run.sh" >"$probe"
cat >>"$probe" <<'P'
for m in m1 m2; do
    echo "== $m"
    mx "$m" docker inspect nca-caddy --format 'network {{.HostConfig.NetworkMode}} dns {{.HostConfig.Dns}} image {{.Config.Image}}'
    mx "$m" docker exec nca-caddy sh -c 'cat /etc/resolv.conf; wget -O /dev/null https://acme-v02.api.letsencrypt.org/directory 2>&1; echo "wget exit $?"; nslookup acme-v02.api.letsencrypt.org 2>&1 | tail -8; env | grep -ci proxy' || echo "exec exit $?"
    echo "-- as run.sh asks:"
    mx "$m" docker exec nca-caddy wget -qO- https://acme-v02.api.letsencrypt.org/directory | head -c 200; echo " [exit ${PIPESTATUS[0]}]"
done
P
bash "$probe" product "$RECORD_OUT/probe" || echo "probe exit $?"
rm -f "$probe"
