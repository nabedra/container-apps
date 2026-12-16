#!/usr/bin/env bash
# FT-024: five machine containers (m1 m2 m4 controllers and voters; m3 m5 workers, the "members") with a test DNS
# server as the only host resolver of every machine, set before any daemon starts (the daemon reads /etc/resolv.conf
# once, at its start).
# Usage: LIVE_PREFIX=nca-bl-ft024 LIVE_SUBNET_PREFIX=172.31.243 LIVE_CLONE=t9 NCA_BIN=binary bash up.sh LOG_FILE
#        bash up.sh --clean      removes everything of the prefix
# Steps: live prepare (machines, client container, fixture registry; no daemon); the test authoritative server
# (CoreDNS, <subnet>.40, zone example.test, every other name NXDOMAIN, every query logged); resolv.conf of every machine;
# daemon install on every machine; m1 init; m2 and m4 join as controllers; m3 and m5 join as workers with the labels
# role=member and slot=a / slot=b (apps use `requires` to stay on the members).
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m1 m2 m3 m4 m5)
HERE_LIVE=$HERE
DNS_IP=$LIVE_SUBNET_PREFIX.40

if [ "${1:-}" = --clean ]; then
    docker rm -f "$LIVE_PREFIX-dns" >/dev/null 2>&1
    clean
    rm -rf "$WORK"
    exit 0
fi
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE | --clean}")"
{
    echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    echo "$(uptime)"
} >"$OUTLOG"
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
docker rm -f "$LIVE_PREFIX-dns" >/dev/null 2>&1
docker run -d --name "$LIVE_PREFIX-dns" --network "$LIVE_NET" --ip "$DNS_IP" -v "$SELF/dns:/etc/coredns:ro" \
    --cpus 0.5 --memory 128m coredns/coredns:1.13.1 -conf /etc/coredns/Corefile >>"$OUTLOG" 2>&1 || exit 2
sleep 3
for m in "${MACHINES[@]}"; do
    docker exec "$(ctr "$m")" sh -c "printf 'nameserver %s\n' '$DNS_IP' > /etc/resolv.conf"
    echo "$m resolv.conf: $(docker exec "$(ctr "$m")" cat /etc/resolv.conf)" >>"$OUTLOG"
done
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
done
# The init output holds the admin key: it goes only to the key file, never to a log.
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
    python3 "$HERE_LIVE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "init gave no key" >>"$OUTLOG"; exit 2; }
join_labelled() {   # machine peer role [labels...]
    local machine=$1 peer=$2 role=$3 token
    shift 3
    token=$(nca_on "$peer" machine invite --role "$role" "$@" | python3 "$HERE_LIVE/lj.py" get value)
    printf '%s\n' "$token" |
        nca_on "$machine" join --peer "$(ip_of "$peer"):7400" --token-stdin --advertise "$(ip_of "$machine"):7400" >>"$LOG"
}
join_labelled m2 m1 controller || exit 2
join_labelled m4 m2 controller || exit 2
join_labelled m3 m2 worker --label role=member --label slot=a || exit 2
join_labelled m5 m2 worker --label role=member --label slot=b || exit 2
active5() {
    nca_on m1 machines |
        python3 -c 'import json,sys; items=json.load(sys.stdin)["items"]; sys.exit(len(items) != 5 or any(m["state"] != "active" for m in items))' &&
        nca_on m1 cluster status | python3 "$HERE_LIVE/lj.py" len voter_ids | grep -qx 3
}
wait_until 180 "five active machines, three voters" active5 || { echo "cluster not complete" >>"$OUTLOG"; tail -5 "$LOG" >>"$OUTLOG"; exit 2; }
echo "five machines active, three voters; $(uptime)" >>"$OUTLOG"
