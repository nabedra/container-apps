#!/usr/bin/env bash
# SEC-201: every controller presents a certificate for the admin host name from the key's CA.
# Builds a cluster of three controllers (m1 init with --admin-san nca.test --admin-san 10.77.0.50; m2 and m3 join as
# controllers with `nca join --peer ... --token-stdin --advertise ...`, nothing else), runs check.py, removes the cluster.
# Usage: LIVE_PREFIX=nca-bl-sec201 LIVE_SUBNET_PREFIX=172.31.247 LIVE_CLONE=t5 \
#        NCA_BIN=<binary> [SKIP_PREPARE=1] bash run.sh OUT_DIR [real|control]
# Needs sudo (nsenter, iptables in the client container's network namespace). Exit 0 only when every line passed.
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUT="$(realpath -m "${1:?usage: run.sh OUT_DIR [real|control]}")"
MODE=${2:-real}
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE LIVE_MACHINES=3
export NCA_BIN=${NCA_BIN:?NCA_BIN: the daemon binary} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
ADMIN_NAME=nca.test
ADMIN_IP=10.77.0.50
mkdir -p "$OUT"
cd "$REPO"

# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
HERE_LIVE=$HERE   # scripts/live, set by live.sh

three_active() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i))' &&
        nca_on m1 cluster status | python3 "$HERE_LIVE/lj.py" len voter_ids | grep -qx 3
}

if docker network inspect $(docker network ls -q) --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
    [ -n "${SKIP_PREPARE:-}" ] || { echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2; }
fi
echo "mode $MODE; commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
echo "uptime at start: $(uptime)"
[ -n "${SKIP_PREPARE:-}" ] || ~/nca123/bin/live prepare >/dev/null || exit 2

umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock
done
# The stdout of init holds the admin key: it goes through a pipe into the key file and nowhere else.
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" --admin-san "$ADMIN_NAME" --admin-san "$ADMIN_IP" |
    python3 "$HERE_LIVE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "no admin key: init failed"; ~/nca123/bin/live clean >/dev/null 2>&1; exit 2; }
join_machine m2 m1 controller
join_machine m3 m1 controller
wait_until 180 "three active machines and three voters" three_active || echo "cluster did not reach 3 voters"
export LIVE_WORK
python3 "$SELF/check.py" --out "$OUT" --mode "$MODE" 2>&1 | tee "$OUT/run.log"
rc=${PIPESTATUS[0]}
[ -n "${KEEP:-}" ] || ~/nca123/bin/live clean >/dev/null 2>&1
rm -rf "$WORK"
echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l)" | tee -a "$OUT/run.log"
echo "uptime at end: $(uptime)" | tee -a "$OUT/run.log"
exit "$rc"
