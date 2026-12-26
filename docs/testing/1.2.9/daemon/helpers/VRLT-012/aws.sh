#!/usr/bin/env bash
# minutes: 60
# timed: yes
# build: old docs/testing/1.2.9/daemon/helpers/VRLT-012/old.patch docs/testing/1.2.4/daemon/helpers/VUPD-002/interval60.patch docs/testing/1.2.9/daemon/helpers/VRLT-012/builtin.patch
# build: next docs/testing/1.2.4/daemon/helpers/VUPD-002/interval60.patch docs/testing/1.2.9/daemon/helpers/VRLT-012/builtin.patch docs/testing/1.2.9/daemon/helpers/VRLT-012/faults.patch
set -eEuo pipefail
trap 'echo "Fixture command failed at line $LINENO" >&2' ERR
here=$(cd "$(dirname "$0")" && pwd)
root=$PWD
shared="$root/docs/testing/1.2.4/daemon/helpers/shared/final"
source "$shared/aws.sh"
export FIX_UPD="$HOME/nca127/rel/vrlt012" FIX_PREFIX=vrlt012 FIX_SUBNET=172.31.229
export FIX_WORK="$HOME/nca127/live-vrlt012"
export LIVE_CPUS=1.5 LIVE_MEMORY=2g
export UPD="$FIX_UPD"
mkdir -p "$RECORD_OUT" "$FIX_WORK"
umask 077
own_key "$NCA_BIN_old" "$UPD/A"
own_key "$NCA_BIN_next" "$UPD/B"
[ "$("$UPD/A" --version | awk '{print $NF}')" = 1.2.8 ]
[ "$("$UPD/B" --version | awk '{print $NF}')" = 1.2.9 ]
bash "$shared/releases.sh" sign "$UPD/A" 1.2.8 "$UPD/release-A" --updates-from
bash "$shared/releases.sh" sign "$UPD/B" 1.2.9 "$UPD/release-B" --updates-from 1.2.8
(cd "$UPD" && sha256sum A B) >"$RECORD_OUT/releases.sha256"
git rev-parse HEAD >"$RECORD_OUT/commit"

# Retrieve the actual old SDK and helper settings from the source commit.
old_commit=b06e6d84a65c0142bea8dced1c2fa93c5f411f69
old="$FIX_WORK/old-source"
mkdir -p "$old"
git fetch -q --depth 1 https://github.com/nabedra/container-apps "$old_commit"
git archive "$old_commit" sdk/python aws-handler | tar -xf - -C "$old"

# The pre-existing deterministic local AWS job fixture supplies an image, not EC2.
# Never grant this Docker test an AWS role.
docker network create --subnet "$FIX_SUBNET.0/24" "$FIX_PREFIX-net" >/dev/null
metadata="metadata-$FIX_PREFIX"
cleanup() {
    docker rm -f "$metadata" >/dev/null 2>&1 || true
    bash "$shared/cluster.sh" down >/dev/null 2>&1 || true
}
trap cleanup EXIT
docker run -d --name "$metadata" --network "$FIX_PREFIX-net" --ip "$FIX_SUBNET.49" \
    -v "$here/fixture.py:/fixture.py:ro" python:3.11-slim-bookworm python -u /fixture.py >/dev/null
cat >"$FIX_WORK/90-fixture.conf" <<EOF
[Service]
Environment=NCA_TEST_METADATA_URL=http://$FIX_SUBNET.49:8080
Environment=NCA_TEST_EC2_ENDPOINT=http://$FIX_SUBNET.49:8080
EOF
export LIVE_RUN_EXTRA="--mount type=bind,src=$FIX_WORK/90-fixture.conf,dst=/etc/systemd/system/nca.service.d/90-fixture.conf,readonly"
bash "$shared/cluster.sh" up --binary "$UPD/A" --serve "$UPD/release-A" --controllers 3 --workers 2 --ingress m4
# Setup and join persisted config.json from 1.2.8, whose metadata_url defaults to
# null. The 1.2.9 environment-backed default cannot override an explicit null.
# Set the URL in that configuration and restart 1.2.8 before any workload or
# traffic starts, so the baseline and updated machines use the same zone facts.
fixture_url="http://$FIX_SUBNET.49:8080"
for machine in m1 m2 m3 m4 m5; do
    docker exec "$FIX_PREFIX-$machine" sh -ec '
        cfg=/etc/nca/config.json
        sed -i "s|\"metadata_url\":[[:space:]]*null|\"metadata_url\": \"$1\"|" "$cfg"
        grep -Fq "\"metadata_url\": \"$1\"" "$cfg"
        systemctl restart nca
    ' _ "$fixture_url"
    timeout 90 bash -c '
        until docker exec "$1" sh -ec "systemctl is-active --quiet nca && nca --json status >/dev/null" 2>/dev/null; do sleep 2; done
    ' _ "$FIX_PREFIX-$machine"
done
timeout 120 bash -c '
    while ! docker exec "$1" nca --json machines 2>/dev/null | python3 -c "
import json, sys
try:
    machines = json.load(sys.stdin)[\"items\"]
except (ValueError, KeyError):
    sys.exit(1)
sys.exit(not (len(machines) == 5 and all(m[\"state\"] == \"active\" and m[\"cloud\"] == \"aws\"
                                    and m.get(\"zone\") for m in machines)))
"; do sleep 2; done
' _ "$FIX_PREFIX-m1"
echo "Fixture has five active 1.2.8 members reporting AWS zone facts"
registry=$(docker port "$FIX_PREFIX-registry" 5000/tcp)
python3 "$root/docs/testing/1.2.6-aws/daemon/helpers/VAWS-004/image/images.py" push "$registry"

# Trust a test-owned certificate in the HTTPS client throughout the update.
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 2 \
    -subj /CN=vrlt012-ca -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -keyout "$FIX_WORK/web-ca.key" -out "$FIX_WORK/web-ca.crt" >/dev/null 2>&1
openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
    -subj /CN=vrlt012.test -keyout "$FIX_WORK/web.key" -out "$FIX_WORK/web.csr" >/dev/null 2>&1
printf '%s\n' "subjectAltName=DNS:vrlt012.test" "basicConstraints=critical,CA:FALSE" \
    "keyUsage=critical,digitalSignature" "extendedKeyUsage=serverAuth" >"$FIX_WORK/web.ext"
openssl x509 -req -in "$FIX_WORK/web.csr" -CA "$FIX_WORK/web-ca.crt" -CAkey "$FIX_WORK/web-ca.key" \
    -CAcreateserial -days 1 -extfile "$FIX_WORK/web.ext" -out "$FIX_WORK/web.crt" >/dev/null 2>&1

export NEW_SOURCE="$root" OLD_SOURCE="$old"
export PYTHONPATH="$old/sdk/python/src:$old/aws-handler" PYTHONDONTWRITEBYTECODE=1
python3 "$here/compat.py" describe >"$RECORD_OUT/old-wire.json"
PYTHONPATH="$root/sdk/python/src:$root/aws-handler" python3 "$here/compat.py" describe >"$RECORD_OUT/new-wire.json"
python3 -u "$here/run.py" "$RECORD_OUT"
