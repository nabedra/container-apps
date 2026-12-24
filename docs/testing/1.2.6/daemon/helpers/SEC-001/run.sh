#!/usr/bin/env bash
# The 1.2.2 run.sh of SEC-001, for 1.2.6: the check.py and inv.py beside it, and after `remove` no
# container is left (there is no proxy and no resolver container). The rest is in the old folder.
# SEC-001: the host exposes only documented ports. Steps, in order (each writes OUT/<step>.log):
#   export LIVE_PREFIX=nca-bl-sec001 LIVE_SUBNET_PREFIX=172.31.242 LIVE_CLONE=t10 NCA_BIN=~/nca123/rel/nca-d93679da
#   bash run.sh OUT up         three machines (m1 init, controller and the one ingress machine (`nca init` makes the first machine ingress), m2 controller, m3 worker), no product; state fixture
#   bash run.sh OUT install    `nca install` on all three; state installed
#   bash run.sh OUT enroll     init, join; state enrolled
#   bash run.sh OUT workload   two apps (one with a Route), a connects_to, a job run triggered by hand; state workload
#   bash run.sh OUT daemons    restart the daemon of m1, m2, m3 one after the other; states daemons-m1/-m2/-m3, then daemons
#   bash run.sh OUT machine    restart the machine container m1 (the ingress machine); state machine
#   bash run.sh OUT remove     remove the workload; state removed
#   bash run.sh OUT control    negative control on m3: wildcard DNS listener
#   bash run.sh OUT chk STATE [check.py args]   one state again
#   bash run.sh OUT down       live clean, remove the outside container
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF" && git rev-parse --show-toplevel)"
OLD="$REPO/docs/testing/1.2.2-backlog/helpers/SEC-001"
OUT="$(realpath -m "${1:?usage: run.sh OUT step}")"
STEP=${2:?step}
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE LIVE_MACHINES=3
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
P=$LIVE_PREFIX
SS=$LIVE_SUBNET_PREFIX
PY=${PY:-$HOME/.local/bin/python3.13}
OUTC=$P-out
mkdir -p "$OUT"
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
MACHINES=(m1 m2 m3)   # live.sh sets four; this record runs three
LOGF="$OUT/$STEP${3:+-$3}.log"
exec > >(tee "$LOGF") 2>&1
chk() { # STATE [args]: one state of the cluster
    local s=$1
    shift
    "$PY" "$SELF/check.py" "$s" "$OUT" "$@"
    echo "exit $? for $s"
}
active3() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i))'
}
client() { ~/nca123/bin/live client "$@"; }
head_line() {
    echo "step $STEP $(date -u +%FT%TZ); commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
    echo "$(uptime)"
}
head_line

case $STEP in
up)
    docker network inspect "$P-net" >/dev/null 2>&1 && { echo "network $P-net exists; refusing"; exit 2; }
    prepare
    docker run -d --name "$OUTC" --network "$P-net" --ip "$SS.40" --cap-add NET_ADMIN --ulimit nofile=65536:65536 \
        --cpus 1 --memory 1g python:3.11-slim-bookworm sleep infinity >/dev/null
    docker exec "$OUTC" python3 --version
    docker image inspect -f '{{.Id}}' busybox:stable python:3.11-slim-bookworm
    for m in m1 m2 m3; do docker exec "$P-$m" docker --version; docker exec "$P-$m" ls /usr/local/bin/nca 2>&1 | head -1; done
    chk fixture --ingress ""
    ;;
install)
    test -x "$NCA_BIN"
    umask 077
    # 755, not 700 as before: 1.2.6 runs the ingress as its own user, which has to execute the binary.
    install -m 755 "$NCA_BIN" "$LIVE_WORK/nca"
    sha256sum "$LIVE_WORK/nca" | tee "$OUT/binary.sha256"
    for m in m1 m2 m3; do
        docker cp "$LIVE_WORK/nca" "$P-$m:/usr/local/bin/nca"
        docker exec "$P-$m" nca --version
        docker exec "$P-$m" nca install >>"$LOG" 2>&1
        wait_until 60 "NCA socket on $m" mx "$m" test -S /run/nca/nca.sock
        docker exec "$P-$m" systemctl is-active nca
    done
    chk installed --ingress ""
    ;;
enroll)
    nca_on m1 init --name "$P" --advertise "$(ip_of m1):7400" | python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
    join_machine m2 m1 controller
    join_machine m3 m2 worker
    wait_until 180 "three active machines" active3 || { echo "machines not active"; nca_on m1 machines | head -c 600; exit 3; }
    nca_on m1 cluster status | python3 -c 'import json,sys; d=json.load(sys.stdin); print("voters", len(d["voter_ids"]), "leader", d["leader_id"])'
    nca_on m1 machines | python3 -c 'import json,sys; [print(m["id"], m["state"], m.get("role"), m.get("ingress")) for m in json.load(sys.stdin)["items"]]'
    sleep 20   # the proxy of the ingress machine comes up with its resolver
    chk enrolled
    ;;
workload)
    ref=$(cat "$LIVE_WORK/registry-push-ref")
    client m2 python3 - deploy < "$OLD/workload.py"
    run=$(client m2 python3 - trigger < "$OLD/workload.py" | tee /dev/stderr | awk '/^run /{print $2}')
    echo "$run" >"$OUT/run-id.txt"
    sleep 15
    curl -sk --max-time 10 --resolve web.sec001.test:443:"$(ip_of m1)" -w ' http=%{http_code}\n' https://web.sec001.test/ | tee "$OUT/route-answer.txt"
    chk workload --dns
    client m2 python3 - wait "$run" < "$OLD/workload.py"
    ;;
daemons)
    for m in m1 m2 m3; do
        mx "$m" systemctl restart nca
        wait_until 60 "NCA socket on $m" mx "$m" test -S /run/nca/nca.sock
        wait_until 180 "three active machines" active3 || echo "machines not active after $m"
        sleep 20
        chk daemons --machines "$m" --label "daemons-$m" --no-scan
    done
    chk daemons --dns
    ;;
machine)
    docker restart "$P-m1" >/dev/null
    wait_until 120 "inner Docker on m1" inner_docker_up m1
    wait_until 60 "NCA socket on m1" mx m1 test -S /run/nca/nca.sock
    wait_until 240 "three active machines" active3 || echo "machines not active after the machine restart of m1"
    wait_until 300 "web 2 and client 3 pods" bash -c '
        w=0; c=0
        for m in m1 m2 m3; do
            w=$((w + $(docker exec '"$P"'-$m docker ps --format "{{.Names}}" | grep -c -- "-web-")))
            c=$((c + $(docker exec '"$P"'-$m docker ps --format "{{.Names}}" | grep -c -- "-client-")))
        done
        [ "$w" = 2 ] && [ "$c" = 3 ]' || echo "pods not all back"
    sleep 20
    chk machine --dns
    ;;
remove)
    client m2 python3 - remove < "$OLD/workload.py"
    wait_until 180 "no pod containers left" bash -c '
        n=0
        for m in m1 m2 m3; do n=$((n + $(docker exec '"$P"'-$m docker ps -q | wc -l))); done
        [ "$n" -eq 0 ]'
    sleep 10
    chk removed
    ;;
control)
    # The negative control. The daemon of m3 is stopped so that its address is free, and a DNS listener on
    # 0.0.0.0:53 (UDP and TCP) runs in the machine's network namespace. The same check, same expectations.
    mx m3 systemctl stop nca
    docker rm -f "$P-fakedns" >/dev/null 2>&1
    docker run -d --name "$P-fakedns" --network "container:$P-m3" -v "$OLD/fakedns.py:/f.py:ro" python:3.11-slim-bookworm python /f.py >/dev/null
    sleep 3
    chk control --machines m3 --ingress "" --dns --dns-outside-only
    docker rm -f "$P-fakedns" >/dev/null 2>&1
    ;;
down)
    docker rm -f "$OUTC" "$P-fakedns" >/dev/null 2>&1
    ~/nca123/bin/live clean
    echo "left over:"; docker ps -a --format '{{.Names}}' | grep "$P" ; docker network ls --format '{{.Name}}' | grep "$P"; docker volume ls -q | grep "$P"
    echo "(none above means clean)"
    ;;
chk)   # run.sh OUT chk STATE [args]: one state again
    shift 2
    chk "$@"
    ;;
*) echo "unknown step $STEP"; exit 2 ;;
esac
