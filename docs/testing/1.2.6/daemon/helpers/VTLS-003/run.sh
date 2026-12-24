#!/usr/bin/env bash
# VTLS-003: one cluster of 3 machine containers with the shared ACME fixture, an outside host and the
# event receiver; then drive.py records and judge.py judges.
#
#   run.sh product|control BINARY OUTDIR       exit 0 only if every sentence of that kind holds
#
# Needs Docker with the images aws.sh pulls. Keys and tokens stay in $HOME/vtls3, never in OUTDIR.
set -euo pipefail
kind=$1 binary=$2
mkdir -p "$3"
out=$(cd "$3" && pwd)
here=$(cd "$(dirname "$0")" && pwd)
cluster=$here/../../../../1.2.5/daemon/helpers/shared/cluster.sh

case $kind in
product) octet=203 ;;
control) octet=204 ;;
*) echo "run.sh product|control BINARY OUTDIR" >&2; exit 2 ;;
esac
export FIX_PREFIX=nca-128t-v3${kind:0:1} FIX_SUBNET=172.31.$octet PYTHONDONTWRITEBYTECODE=1
export FIX_WORK=$HOME/vtls3/$kind
net=$FIX_PREFIX-net
export ACME_PREFIX=$FIX_PREFIX-acme ACME_WORK=$FIX_WORK/acme
export ACME_GATE_IP=$FIX_SUBNET.40 ACME_PEBBLE_IP=$FIX_SUBNET.41
export VTLS_RX=$FIX_WORK/rx
# The host outside the cluster needs a public address: the product says no private one (reading for (b)).
export VTLS_OUTSIDE_IP=198.51.100.4

down() { bash "$cluster" down >/dev/null 2>&1 || echo "cluster.sh down left something behind"; }
down
trap down EXIT
rm -rf "$VTLS_RX" "$ACME_WORK"
mkdir -p "$VTLS_RX"

bash "$cluster" machines 3 --binary "$binary"
# shellcheck source=docs/testing/1.2.6/daemon/helpers/shared/acme/fixture.sh
source "$here/../shared/acme/fixture.sh"
acme_start "$net" "$ACME_GATE_IP" "$ACME_PEBBLE_IP" "$ACME_WORK"
for m in m1 m2 m3; do
    acme_point "$FIX_PREFIX-$m"
    acme_trust "$FIX_PREFIX-$m"
    # 1.2.5 does not know these keys and ignores them.
    printf '{"acme_directory":"%s","extra_acme_roots":["/etc/nca-acme-root.pem"]}\n' "$ACME_DIRECTORY" |
        docker exec -i "$FIX_PREFIX-$m" sh -c 'install -d -m 700 /etc/nca && cat >/etc/nca/config.json'
done

# The receiver's certificate comes from the root the machines already trust.
(
    cd "$VTLS_RX"
    umask 077
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -subj /CN=receiver -keyout rx.key -out rx.csr 2>/dev/null
    printf 'subjectAltName=IP:%s\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\nauthorityKeyIdentifier=keyid\nsubjectKeyIdentifier=hash\n' \
        "$FIX_SUBNET.46" >rx.ext
    openssl x509 -req -in rx.csr -CA "$ACME_WORK/ca.pem" -CAkey "$ACME_WORK/ca.key" -CAcreateserial -days 7 \
        -extfile rx.ext -out rx.pem 2>/dev/null
    openssl rand -hex 32 >secret
)
docker run -d --name "$FIX_PREFIX-receiver" --network "$net" --ip "$FIX_SUBNET.46" --user "$(id -u):$(id -g)" \
    -v "$here:/vtls:ro" -v "$VTLS_RX:/rx" -e PYTHONDONTWRITEBYTECODE=1 python:3.11-slim-bookworm \
    python -u /vtls/receiver.py --cert /rx/rx.pem --key /rx/rx.key --secret-file /rx/secret --out /rx/events.jsonl >/dev/null
docker run -d --name "$FIX_PREFIX-outside" --network "$net" --ip "$FIX_SUBNET.45" python:3.11-slim-bookworm \
    python -u -m http.server 80 >/dev/null
# Its public address is a second one on the same interface; the machines and Pebble route to it.
inside() { # CONTAINER COMMAND...: in the network of a container that has no such command
    local of=$1
    shift
    docker run --rm --network "container:$of" --cap-add NET_ADMIN --entrypoint "$1" nca-live-machine:1 "${@:2}"
}
inside "$FIX_PREFIX-outside" ip addr add "$VTLS_OUTSIDE_IP/32" dev eth0
for of in "$FIX_PREFIX-m1" "$FIX_PREFIX-m2" "$FIX_PREFIX-m3" "$ACME_PREFIX-pebble"; do
    inside "$of" ip route add "$VTLS_OUTSIDE_IP/32" via "$FIX_SUBNET.45"
    # A record that points at a host nothing reaches would be another cause than (b).
    inside "$of" curl -s -o /dev/null -m 5 --retry 5 --retry-connrefused "http://$VTLS_OUTSIDE_IP/" ||
        { echo "$of does not reach $VTLS_OUTSIDE_IP" >&2; exit 1; }
done

# cluster.sh replaces keys and tokens in what it prints.
bash "$cluster" setup m1
bash "$cluster" join m2 --role controller -- --ingress
bash "$cluster" join m3 --role controller
eval "$(bash "$cluster" env)"
for i in $(seq 60); do
    [ "$(bash "$cluster" cli m1 machines 2>/dev/null | grep -o '"state": *"active"' | wc -l)" = 3 ] && break
    sleep 3
done

# A driver that breaks still leaves a record; the judge says what was not observed.
python3 -I "$here/drive.py" "$kind" "$out" 2>&1 | tee "$out/drive.log" || echo "drive.py ended with an error"
python3 -I "$here/judge.py" "$kind" "$out/record.json" | tee "$out/judge.txt"
