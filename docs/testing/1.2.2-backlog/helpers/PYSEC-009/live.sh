#!/usr/bin/env bash
# PYSEC-009, live part: a cluster of 3 controllers (m1, m2, m4) and a worker (m3) on release nca-99c364ed, a key whose
# cluster_id was edited and re-encoded, and the counts of connections and requests that reach the cluster.
# Usage: bash live.sh        (WSL; needs sudo for tcpdump in two network namespaces; about 6 minutes; removes its cluster)
# Expectations are in live_client.py (what each case must return) and here:
#   - the cluster has 3 voters and 4 active machines, the binary is the one named below;
#   - per forged case the client container opens exactly 1 TCP connection to m2:7400 and m2 sees exactly 1 SYN from it;
#   - the verify case (correct key) opens exactly 1 connection, and so does the base case;
#   - the controllers' journals hold no `audit action=` line that names pysec009-canary.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
export LIVE_PREFIX=nca-bl-pysec009 LIVE_SUBNET_PREFIX=172.31.235 LIVE_CLONE=t2
export NCA_BIN=$HOME/nca123/rel/nca-99c364ed
WORK=$HOME/nca123/live-$LIVE_PREFIX
LIVE=$HOME/nca123/bin/live
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYSEC-009/live"
mkdir -p "$OUT"
cd "$REPO"
exec > >(tee "$OUT/run.log") 2>&1

cleanup() {
    echo "== cleaning up =="
    "$LIVE" clean >/dev/null 2>&1
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l)"
    rm -rf "$WORK"
    echo "uptime $(uptime)"
}
trap cleanup EXIT

echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)"
echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
echo "uptime $(uptime)"
if docker network inspect $(docker network ls -q) --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null | tr ' ' '\n' | grep -q "^$LIVE_SUBNET_PREFIX\."; then
    echo "subnet $LIVE_SUBNET_PREFIX is in use"; exit 2
fi
echo "== prepare and enroll =="
"$LIVE" prepare 2>&1 | tail -2 || exit 2
"$LIVE" enroll 2>&1 | tail -3
[ -s "$WORK/api_key" ] || { echo "no admin key: the cluster did not come up"; exit 2; }
echo "== cluster =="
"$LIVE" cli m1 cluster status | python3 -c 'import json,sys; s=json.load(sys.stdin); print("voters", len(s["voter_ids"]), "machines", s["machine_count"], "quorum", s["quorum_available"], "leader", s["leader_id"])'
"$LIVE" cli m1 machines | python3 -c 'import json,sys; [print(m["id"], m["role"], m["state"], m["daemon_version"]) for m in json.load(sys.stdin)["items"]]'

SUB=$LIVE_SUBNET_PREFIX
CLIENT=$LIVE_PREFIX-client
IDS=$(python3 "$HERE/forge_key.py" "$WORK/api_key" "$WORK/forged_key")
echo "forged key written ($IDS)"
REAL=${IDS#real=}; REAL=${REAL%% *}
CLIENT_IP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$CLIENT")
echo "client container $CLIENT at $CLIENT_IP, endpoint m2 $SUB.12:7400"

# cx KEYFILE CASE: the case inside the client container; the key is read from the file into the environment of the exec only.
cx() {
    NCA_API_KEY=$(cat "$1") docker exec -i -e PYTHONPATH=/sdk/src -e PYTHONDONTWRITEBYTECODE=1 -e NCA_API_KEY \
        -e "NCA_ENDPOINT=https://$SUB.12:7400" -e "NCA_REAL_CLUSTER_ID=$REAL" -e "NCA_FIXTURE_IMAGE=$SUB.29:5000/live/busybox:stable" \
        "$CLIENT" python3 - "$2" <"$HERE/live_client.py"
}
# tcpdump in the network namespace of the client and of m2 for 14 s (SIGINT by timeout), around one case
with_capture() {
    local name=$1 keyfile=$2 case=$3 cpid spid rc
    cpid=$(docker inspect -f '{{.State.Pid}}' "$CLIENT"); spid=$(docker inspect -f '{{.State.Pid}}' "$LIVE_PREFIX-m2")
    sudo timeout -s INT 14 nsenter -t "$cpid" -n tcpdump -nn -l -i any "tcp dst port 7400" >"$OUT/$name.client.pcap.txt" 2>/dev/null &
    sudo timeout -s INT 14 nsenter -t "$spid" -n tcpdump -nn -l -i any "tcp dst port 7400 and src host $CLIENT_IP" >"$OUT/$name.m2.pcap.txt" 2>/dev/null &
    sleep 2.5
    cx "$keyfile" "$case" | tee "$OUT/$name.json"
    rc=${PIPESTATUS[0]}
    wait
    echo "case $name: exit $rc; connections opened by the client (SYN to :7400) $(grep -c 'Flags \[S\],' "$OUT/$name.client.pcap.txt"), SYN seen by m2 from the client $(grep -c 'Flags \[S\],' "$OUT/$name.m2.pcap.txt"), client packets with payload $(grep -c 'Flags \[P\.\]' "$OUT/$name.client.pcap.txt")"
    return "$rc"
}
audit() {  # audit NAME FROM TO: audit lines and lines naming pysec009 in the journals of the 3 controllers
    local m n=0 t=0
    for m in m1 m2 m4; do
        docker exec "$LIVE_PREFIX-$m" journalctl -u nca --since "@$2" --until "@$3" --no-pager -o short-iso 2>/dev/null >"$OUT/$1.$m.journal.txt"
        n=$((n + $(grep -c 'audit action=' "$OUT/$1.$m.journal.txt"))); t=$((t + $(grep -c 'pysec009' "$OUT/$1.$m.journal.txt")))
        grep 'audit action=' "$OUT/$1.$m.journal.txt" >"$OUT/$1.$m.audit.txt"; rm -f "$OUT/$1.$m.journal.txt"
    done
    echo "journals of m1 m2 m4, $1 window: $n audit lines, $t lines naming pysec009 (audit lines kept in $1.*.audit.txt)"
}

FAILED=0
echo "== A: correct key =="
A0=$(date +%s); with_capture A-base "$WORK/api_key" base || FAILED=$((FAILED + 1)); A1=$(date +%s)
audit A "$A0" "$((A1 + 1))"
echo "== B: forged key (cluster_id edited, metadata re-encoded) =="
B0=$(date +%s)
for c in status-first deploy-first list-first watch-first; do
    with_capture "B-$c" "$WORK/forged_key" "$c" || FAILED=$((FAILED + 1))
done
B1=$(date +%s)
audit B "$B0" "$((B1 + 1))"
echo "== C: correct key again =="
with_capture C-verify "$WORK/api_key" verify || FAILED=$((FAILED + 1))
echo "== result: $FAILED case(s) with failed expectations =="
echo "cluster state: $("$LIVE" cli m1 cluster status | python3 -c 'import json,sys; s=json.load(sys.stdin); print("apps", s["app_count"], "revision", s["revision"], "voters", len(s["voter_ids"]))')"
exit "$FAILED"
