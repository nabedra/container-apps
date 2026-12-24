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
echo "box image: $(docker image inspect caddy:2.11.3 --format '{{.Id}} {{.RepoDigests}}')"
echo "root of the fixture: $(openssl x509 -in "$WORK/acme/ca.pem" -noout -fingerprint -sha256 | cut -d= -f2 | cut -c1-23)"
for m in m1 m2; do
    echo "== $m"
    echo "image in the machine: $(mx "$m" docker image inspect caddy:2.11.3 --format '{{.Id}} {{.RepoDigests}}')"
    echo "image of the container: $(mx "$m" docker inspect nca-caddy --format '{{.Image}} created {{.Created}}')"
    mx "$m" docker exec nca-caddy sh -c 'ls /nca-acme-root.pem 2>&1; echo "certificates in the bundle: $(grep -c BEGIN /etc/ssl/certs/ca-certificates.crt)"; env | grep -i "ssl_\|XDG" ; ls -l /etc/ssl/cert.pem' || true
    echo "root in the container: $(mx "$m" docker exec nca-caddy cat /nca-acme-root.pem 2>/dev/null | openssl x509 -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2 | cut -c1-23)"
    echo "trust settings in Caddy's config: $(mx "$m" docker exec nca-caddy wget -qO- http://127.0.0.1:2019/config/ | grep -oE '"(trusted[a-z_]*|root[a-z_]*|ca)":[^,}]{0,80}' | sort | uniq -c | head -8)"
    mx "$m" docker logs -t nca-caddy 2>&1 | grep -E 'certificate obtained successfully|unknown authority' | grep -v PRIVATE | head -3 | cut -c1-260
done
P
bash "$probe" product "$RECORD_OUT/probe" || echo "probe exit $?"
rm -f "$probe"
