#!/usr/bin/env bash
# RES-020: a fresh cluster of three controllers (m1, m2, m3) of the `live` fixture, whose daemons start with
# event_retention = 30 s and housekeeping_interval = 1 s in /etc/nca/config.json and trust the receivers' test CA.
# The machines' state is in memory (tmpfs on /var/lib/nca).
#   LIVE_PREFIX=.. LIVE_SUBNET_PREFIX=.. LIVE_CLONE=.. NCA_BIN=.. bash up.sh LOG_FILE      (bash up.sh clean)
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
export LIVE_PREFIX=${LIVE_PREFIX:?} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:?}
export NCA_BIN=${NCA_BIN:?} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export LIVE_RUN_EXTRA="--tmpfs /var/lib/nca:rw,mode=700,size=1g"
ARG=${1:?usage: up.sh LOG_FILE | up.sh clean}
[ "$ARG" = clean ] || ARG="$(realpath -m "$ARG")"
cd "$REPO" || exit 2
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m1 m2 m3)

if [ "$ARG" = clean ]; then
    docker rm -f -v "$(ctr registry)" >/dev/null 2>&1
    clean
    rm -rf "$LIVE_WORK"
    exit 0
fi
OUTLOG=$ARG
{
    echo "commit $(git rev-parse HEAD); binary $(basename "$NCA_BIN") sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); $("$NCA_BIN" --version)"
    uptime
} >"$OUTLOG"
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
umask 077
mkdir -p "$WORK/pki"
(
    cd "$WORK/pki" || exit 2
    openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.crt -days 2 -subj /CN=res020-test-ca \
        -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign >/dev/null 2>&1 &&
        printf 'subjectAltName=IP:%s\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n' "$CLIENT_IP" >ext &&
        openssl req -newkey rsa:2048 -nodes -keyout srv.key -out srv.csr -subj /CN=res020-receiver >/dev/null 2>&1 &&
        openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 2 -extfile ext >/dev/null 2>&1
) || { echo "certificates failed" >>"$OUTLOG"; exit 2; }
install -m 700 "$NCA_BIN" "$WORK/nca"
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    docker cp "$WORK/pki/ca.crt" "$(ctr "$machine"):/usr/local/share/ca-certificates/res020-test-ca.crt"
    mx "$machine" sh -c 'chmod 644 /usr/local/share/ca-certificates/res020-test-ca.crt; update-ca-certificates' >>"$LOG" 2>&1
    printf '{"event_retention": {"secs": 30, "nanos": 0}, "housekeeping_interval": {"secs": 1, "nanos": 0}}\n' |
        mx "$machine" sh -ec 'mkdir -p /etc/nca; chmod 700 /etc/nca; cat >/etc/nca/config.json; chmod 600 /etc/nca/config.json'
    mx "$machine" nca install >>"$LOG" 2>&1
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || { echo "no socket on $machine" >>"$OUTLOG"; exit 2; }
done
# The init output holds the admin key: it goes only to the key file, never to a log.
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" | python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "init gave no key" >>"$OUTLOG"; exit 2; }
join_machine m2 m1 controller
join_machine m3 m1 controller
three() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i) != 3 or any(m["state"] != "active" for m in i))' &&
        nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx 3
}
wait_until 120 "three active controllers" three || { echo "machines not active" >>"$OUTLOG"; exit 2; }
client_name=$(ctr client)
docker exec "$client_name" mkdir -p /tmp/r020
for f in driver.py receiver.py receiver_digest.py; do docker cp "$SELF/$f" "$client_name:/tmp/r020/$f"; done
docker cp "$WORK/pki/srv.crt" "$client_name:/tmp/r020/srv.crt"
docker cp "$WORK/pki/srv.key" "$client_name:/tmp/r020/srv.key"
for machine in "${MACHINES[@]}"; do
    mx "$machine" sh -c 'cat >/usr/local/bin/res020-sample.sh' <"$SELF/sample.sh"
done
echo "three controllers active; $(uptime)" >>"$OUTLOG"
