#!/usr/bin/env bash
# SEC-046: a fresh cluster of five machine containers: controllers m1 (initialised), m2 and m4; workers m3 (W1, label
# w=w1) and m5 (W2, label w=w2); two private registries with a login, on the cluster's own network, and one image per
# worker and workload kind in its registry. The fixture's own `live enroll` makes four machines, so this sources the
# fixture and sets MACHINES itself; no shared file changes.
# Usage: LIVE_PREFIX=nca-bl-sec046 LIVE_SUBNET_PREFIX=172.31.244 LIVE_CLONE=t3 NCA_BIN=binary bash up.sh LOG_FILE
#        bash up.sh --clean      removes everything of the prefix, registries and private store included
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

if [ "${1:-}" = --clean ]; then
    docker rm -fv "$LIVE_PREFIX-reg1" "$LIVE_PREFIX-reg2" >/dev/null 2>&1
    docker volume ls -q --filter "name=^$LIVE_PREFIX" | xargs -r docker volume rm >/dev/null 2>&1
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
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
done
# The init output holds the admin key: it goes only to the key file, never to a log.
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" |
    python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "init gave no key" >>"$OUTLOG"; exit 2; }
# Joins: invite tokens are read into a shell variable and piped to `nca join`; nothing is logged.
join_as() {
    local machine=$1 role=$2 label=${3:-} token args
    args=(machine invite --role "$role" --expires-in 4h)
    [ -n "$label" ] && args+=(--label "$label")
    token=$(nca_on m1 "${args[@]}" | python3 "$HERE/lj.py" get value)
    printf '%s\n' "$token" |
        nca_on "$machine" join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of "$machine"):7400" >>"$LOG"
}
join_as m2 controller
join_as m4 controller
join_as m3 worker w=w1
join_as m5 worker w=w2
active5() {
    nca_on m1 machines |
        python3 -c 'import json,sys; items=json.load(sys.stdin)["items"]; sys.exit(len(items) != 5 or any(m["state"] != "active" for m in items))' &&
        nca_on m1 cluster status | python3 "$HERE/lj.py" len voter_ids | grep -qx 3
}
wait_until 180 "five active machines, three voters" active5 || { echo "cluster did not become active" >>"$OUTLOG"; exit 2; }
# The registries and the images.
python3 "$SELF/fixture.py" up >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
echo "cluster up: 3 controllers m1 m2 m4, workers m3 (w=w1) and m5 (w=w2), registries .27:5001 and .28:5002; $(uptime)" >>"$OUTLOG"
