#!/usr/bin/env bash
# PYSEC-003, live part: a cluster of 3 controllers (m1 leader, m2, m4) and a worker (m3) on release nca-99c364ed; the
# end-to-end script of PYCMP-005 (e2e.py, UNCHANGED, 29 checks, 87 public calls) runs in the fixture's client container
# in a venv that holds a copy of the SDK package of this clone; its network namespace is captured with tcpdump for the
# whole run and live_runner.py records the connect() calls and the contents of the answers below the SDK.
# Usage: bash live.sh        (WSL; needs sudo for tcpdump in the client's namespace; SKIP_UP=1 when the cluster is
#                              already up; KEEP=1 leaves it up; about 15 minutes)
# Expectations (fixed before the run), V1 to V9 are printed by live_verdict.py:
#   I   instrument: a deliberate connection of the client to m1:7400 in its own 8 s capture is seen as exactly 1 SYN to m1
#       by pcap_summary.py (the same summariser used below);
#   V1  e2e.py ends with 29 of 29 checks passed and 87 of 87 public calls invoked (the result PYCMP-005 recorded);
#   V2  every connect() address of the process is 172.31.245.12:7400 (m2), the configured endpoint;
#   V3  every packet the client's namespace sent outside lo is TCP to 172.31.245.12:7400 and the only peer is that address;
#   V4  the number of connect() calls equals the number of SYN sent by the client;
#   V5  the answers held the addresses 172.31.245.11, .12, .13 and .14 (port 7400): 3 controllers and the worker;
#   V6  the answers held a leader_id and the address of that machine (written first as 0000000000000001 at .11, a wrong guess: see the note);
#   V7  the answers held a webhook URL (https://hook.example.com/nca);
#   V8  the answers held the bootstrap script of at least one join token (only its length and its hosts are kept);
#   V9  none of the other addresses or hosts of the answers is the destination of any connect().
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
export LIVE_PREFIX=nca-bl-pysec003 LIVE_SUBNET_PREFIX=172.31.245 LIVE_CLONE=t13
export NCA_BIN=$HOME/nca123/rel/nca-99c364ed
WORK=$HOME/nca123/live-$LIVE_PREFIX
LIVE=$HOME/nca123/bin/live
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYSEC-003/live"
mkdir -p "$OUT"
cd "$REPO"
exec > >(tee "$OUT/run.log") 2>&1
SUB=$LIVE_SUBNET_PREFIX
CLIENT=$LIVE_PREFIX-client
EP_IP=$SUB.12
PCAP=/tmp/$LIVE_PREFIX-main.pcap
D=/tmp/p3

echo "commit $(git rev-parse HEAD)  host python $(python3 --version 2>&1)  $(tcpdump --version 2>&1 | head -1)"
echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
echo "sdk tree sha256 $(cd sdk/python/src/nabedra_container_apps && find . -name '*.py' | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -c1-64)"
echo "e2e.py sha256 $(sha256sum "$HERE/../PYCMP-005/e2e.py" | cut -c1-64)  (git: $(git diff --quiet HEAD -- "$HERE/../PYCMP-005/e2e.py" && echo unchanged || echo CHANGED))"
echo "uptime $(uptime)"
if [ "${SKIP_UP:-0}" != 1 ]; then
    "$LIVE" prepare 2>&1 | tail -2 || exit 2
    "$LIVE" enroll 2>&1 | tail -3
fi
[ -s "$WORK/api_key" ] || { echo "no admin key: the cluster did not come up"; exit 2; }
"$LIVE" cli m1 cluster status | python3 -c 'import json,sys; s=json.load(sys.stdin); print("cluster: voters", len(s["voter_ids"]), "machines", s["machine_count"], "quorum", s["quorum_available"], "leader", s["leader_id"])'
"$LIVE" cli m1 machines | python3 -c 'import json,sys; [print(m["id"], m["address"], m["role"], m["state"], m["daemon_version"]) for m in json.load(sys.stdin)["items"]]'

CLIENT_IP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$CLIENT")
CPID=$(docker inspect -f '{{.State.Pid}}' "$CLIENT")
echo "client container $CLIENT at $CLIENT_IP; endpoint $EP_IP:7400 (m2)"

capture_start() {  # capture_start FILE
    sudo timeout -s INT 3000 nsenter -t "$CPID" -n tcpdump -nn -U -s 128 -i any -w "$1" >/dev/null 2>&1 &
    sleep 3
}
capture_stop() {
    sudo pkill -TERM -f "[t]cpdump -nn -U -s 128 -i any -w $1"; wait
    sudo tcpdump -nn -r "$1" > "$2" 2>/dev/null
    sudo rm -f "$1"
}

echo "== I: instrument check (a deliberate connection to m1) =="
capture_start "$PCAP"
docker exec "$CLIENT" python3 -c "import socket; s = socket.create_connection(('$SUB.11', 7400), 5); s.close()"
sleep 2
capture_stop "$PCAP" "$OUT/instrument.tcpdump.txt"
python3 "$HERE/pcap_summary.py" "$OUT/instrument.tcpdump.txt" "$CLIENT_IP" "$EP_IP" 7400 --expect-other "$SUB.11:7400" | tee "$OUT/instrument.summary.txt" | tail -6
rm -f "$OUT/instrument.tcpdump.txt"

echo "== client venv with a copy of the SDK package =="
docker exec "$CLIENT" sh -c "rm -rf $D && mkdir -p $D/scratch && python3 -m venv $D/venv && cp -r /sdk/src/nabedra_container_apps \$($D/venv/bin/python -c 'import sysconfig; print(sysconfig.get_paths()[\"purelib\"])')/ && find $D/venv -name __pycache__ -prune -exec rm -rf {} + ; $D/venv/bin/python -I -B -c 'import nabedra_container_apps as n, os; print(\"package\", os.path.dirname(os.path.realpath(n.__file__)), \"version\", n.__version__)'; python3 --version; openssl version"
docker cp "$HERE/../PYCMP-005/e2e.py" "$CLIENT:$D/e2e.py"
docker cp "$HERE/../PYCOR-012/expected.txt" "$CLIENT:$D/expected.txt"
docker cp "$HERE/live_runner.py" "$CLIENT:$D/live_runner.py"

echo "== main run: e2e.py under live_runner.py, the client's namespace captured =="
export NCA_API_KEY=$(cat "$WORK/api_key")
echo "start $(date -u +%T)  uptime $(uptime)"
capture_start "$PCAP"
docker exec -e NCA_API_KEY -e "NCA_ENDPOINT=https://$EP_IP:7400" -e "NCA_FIXTURE_IMAGE=$SUB.29:5000/live/busybox:stable" \
    -e "PYCMP5_EXPECTED=$D/expected.txt" -e "PYCMP5_WORK=$D/scratch" -w "$D" "$CLIENT" \
    timeout 1700 "$D/venv/bin/python" -I -B "$D/live_runner.py" "$D/e2e.py" "$D/e2e.json" "$D/report.json" 2>&1 | python3 "$HERE/../PYCMP-005/redact.py" > "$OUT/e2e.log"
echo "e2e exit ${PIPESTATUS[0]}"
sleep 2
capture_stop "$PCAP" "$OUT/main.tcpdump.txt"
echo "end $(date -u +%T)  uptime $(uptime)"
docker cp "$CLIENT:$D/e2e.json" "$OUT/e2e.json" && docker cp "$CLIENT:$D/report.json" "$OUT/report.json"
grep -E "^(CHECK .* FAIL|COVERAGE|SUMMARY|PLAN|python )" "$OUT/e2e.log" | cut -c1-400
unset NCA_API_KEY
python3 "$HERE/pcap_summary.py" "$OUT/main.tcpdump.txt" "$CLIENT_IP" "$EP_IP" 7400 | tee "$OUT/main.summary.txt"
gzip -9 -f "$OUT/main.tcpdump.txt"
echo "== verdict =="
python3 "$HERE/live_verdict.py" "$OUT/e2e.json" "$OUT/report.json" "$OUT/main.summary.txt" "$EP_IP" 7400 "$SUB" | tee "$OUT/verdict.txt"
RC=${PIPESTATUS[0]}
docker exec "$CLIENT" rm -rf "$D"
echo "cluster after: $("$LIVE" cli m1 cluster status | python3 -c 'import json,sys; s=json.load(sys.stdin); print("apps", s["app_count"], "revision", s["revision"], "voters", len(s["voter_ids"]))')"
echo "uptime $(uptime)"
if [ "${KEEP:-0}" != 1 ]; then
    "$LIVE" clean >/dev/null 2>&1
    rm -rf "$WORK"
    echo "left with prefix $LIVE_PREFIX: containers $(docker ps -aq --filter "name=$LIVE_PREFIX" | wc -l), networks $(docker network ls -q --filter "name=$LIVE_PREFIX" | wc -l), volumes $(docker volume ls -q --filter "name=$LIVE_PREFIX" | wc -l)"
fi
exit "$RC"
