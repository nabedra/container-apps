#!/usr/bin/env bash
# REC-022 against three isolated containers with real Docker, Raft and wall clocks.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
WORK=${REC022_WORK:-$ROOT/target/live/rec022}
LOG=$WORK/live.log
REC022_MODE=${REC022_MODE:-paired}
case $REC022_MODE in
    paired|ordinary) ;;
    *) printf 'Invalid REC022_MODE: %s\n' "$REC022_MODE" >&2; exit 2 ;;
esac
LIVE_PREFIX=${LIVE_PREFIX:-nca-rec022}
LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252}
mkdir -p "$WORK"
: >"$LOG"
source <(sed "s/\r$//" "$HERE/lib.sh")
LIVE_IMAGES=(busybox:stable "$CADDY_IMAGE" "$RESOLVER_IMAGE")

for machine in m1 m2 m3; do
    if docker container inspect "$(ctr "$machine")" >/dev/null 2>&1 ||
        docker volume inspect "$(ctr "$machine")-docker" >/dev/null 2>&1; then
        printf 'The REC-022 test prefix already has resources: %s\n' "$LIVE_PREFIX" >&2
        exit 1
    fi
done
if docker network inspect "$LIVE_NET" >/dev/null 2>&1; then
    printf 'The REC-022 test network already exists: %s\n' "$LIVE_NET" >&2
    exit 1
fi

finish() {
    local rc=$?
    if [ "$rc" -ne 0 ]; then
        printf 'REC-022 live failed, see %s\n' "$LOG"
        for m in m1 m2 m3; do
            mx "$m" journalctl -u nca.service -n 40 >>"$LOG" 2>&1 || true
        done
    fi
    if [ "${LIVE_KEEP:-0}" != 1 ]; then
        teardown || true
    fi
}
trap finish EXIT
: "${NCA_BIN:?supply a built Linux nca}"
test -x "$NCA_BIN"
command -v python3 >/dev/null

build_machine_image
pull_and_save_images
start_machines
prepare_machines
for machine in m1 m2 m3; do
    mx "$machine" nca install >>"$LOG" 2>&1
    wait_until 60 "socket on $machine" mx "$machine" test -S /run/nca/nca.sock
done
nca_on m1 init --name rec022 --advertise "$(ip_of m1):7400" >/dev/null
join=$(nca_on m1 token create --scope join-control-plane --ttl 15m --max-uses 2 | python3 "$HERE/lj.py" get token secret value join_token)
for machine in m2 m3; do
    printf '%s' "$join" | nca_on "$machine" join --peer "$(ip_of m1):7400" --token-stdin \
        --advertise "$(ip_of "$machine"):7400" >>"$LOG"
done
voters_ready() {
    nca_on m1 crons replay-status | python3 -c 'import json,sys; v=json.load(sys.stdin); assert v["active"] and len(v["membership"]["voters"]) == 3'
}
wait_until 180 "three voters" voters_ready

# This fixture spaces sweeps solely to expose a boundary after the first page.
# The production default has no reservation or grace period for operator cutoffs.
for machine in m1 m2 m3; do
    mx "$machine" cat /etc/nca/config.json |
        python3 -c 'import json,sys; v=json.load(sys.stdin); v["cron_interval"]={"secs":30,"nanos":0}; json.dump(v,sys.stdout)' |
        mx "$machine" sh -c 'cat > /etc/nca/config.json.new && mv /etc/nca/config.json.new /etc/nca/config.json'
    mx "$machine" systemctl restart nca
done
wait_until 60 "three voters after restarting scheduler configuration" voters_ready

cat >"$WORK/blueprint.json" <<'EOF'
{"apps":[{"name":"batch","jobs":[{"name":"tick","image":"busybox:stable","command":["sh","-c","echo tick"]}],"crons":[{"name":"cutoff","schedule":"* * * * *","job":"tick"},{"name":"ordinary","schedule":"* * * * *","job":"tick"}]}]}
EOF
mx m1 sh -c 'cat > /tmp/rec022.json' <"$WORK/blueprint.json"
nca_on m1 blueprint apply /tmp/rec022.json >>"$LOG"
now=$(date +%s)
sleep $(((72 - now % 60) % 60))
for cron in cutoff ordinary; do
    nca_on m1 crons recovery "batch/$cron" >"$WORK/before-$cron.json"
done
down=$(date +%s%3N)
containers=("$(ctr m1)" "$(ctr m2)" "$(ctr m3)")
docker kill "${containers[@]}" >>"$LOG"
for container in "${containers[@]}"; do
    test "$(docker inspect -f '{{.State.Running}}' "$container")" = false
done
log "all three stopped at $down"
sleep 420
docker start "${containers[@]}" >>"$LOG"
restored=$(date +%s%3N)
test "$((restored - down))" -ge 420000
log "all three restarted at $restored"

if [[ $REC022_MODE == ordinary ]]; then
    last_missed=$(( ((restored - 1) / 60000) * 60000 ))
    verify_ordinary_window() {
        local machine
        for machine in m1 m2 m3; do
            mx "$machine" sqlite3 -batch -noheader /var/lib/nca/state.db \
                "SELECT scheduled_at, job_run FROM cron_occurrence WHERE cron='batch/ordinary' ORDER BY scheduled_at" \
                >"$WORK/$machine.occurrences" || return 1
        done
        python3 - "$WORK" "$last_missed" <<'PY'
import json, pathlib, sys
work = pathlib.Path(sys.argv[1])
last_missed = int(sys.argv[2])
floor = json.loads((work / "before-ordinary.json").read_text())["fence"]["floor"]
next_tick = last_missed + 60000
expected = list(range((floor // 60000 + 1) * 60000, next_tick + 1, 60000))
assert len(expected) >= 8, expected
common = None
for node in ("m1", "m2", "m3"):
    rows = (work / f"{node}.occurrences").read_text().splitlines()
    window = [(int(at), run) for at, run in (row.split("|", 1) for row in rows)
              if floor < int(at) <= next_tick]
    assert [at for at, _ in window] == expected, (node, window, expected)
    assert all(run for _, run in window)
    assert common is None or common == window, (node, common, window)
    common = window
PY
    }
    wait_until 150 "all voters replayed every due tick and the successor without a cutoff" verify_ordinary_window
    printf 'REC-022 ordinary-only live passed: 3 voters, independent seven-minute outage, no cutoff. Evidence in %s\n' "$WORK"
    exit 0
fi

first_page_ready() {
    nca_on m1 crons recovery batch/cutoff >"$WORK/pre-cutoff.json" &&
        python3 - "$WORK/before-cutoff.json" "$WORK/pre-cutoff.json" <<'PY'
import json, sys
before, after = [json.load(open(path))["fence"]["floor"] for path in sys.argv[1:]]
assert after > before
PY
}
wait_until 40 "first ready leader applied the ordinary prefix" first_page_ready
cutoff=$(( ((restored - 5000) / 60000) * 60000 ))
read -r version resume floor < <(python3 - "$WORK/pre-cutoff.json" <<'PY'
import sys,json
v=json.load(open(sys.argv[1]))["fence"]
print(v["version"],v["resume_cursor"],v["floor"])
PY
)
test "$((cutoff - floor))" -ge 120000
nca_on m1 crons recover batch/cutoff --cutoff "$cutoff" --version "$version" --resume-cursor "$resume" --floor "$floor" >"$WORK/receipt.json"
nca_on m2 crons recover batch/cutoff --cutoff "$cutoff" --version "$version" --resume-cursor "$resume" --floor "$floor" >"$WORK/retried.json"
cmp "$WORK/receipt.json" "$WORK/retried.json"
nca_on m3 crons recovery batch/cutoff --cutoff "$cutoff" --version "$version" >"$WORK/read-receipt.json"

verify_window() {
    local machine
    for machine in m1 m2 m3; do
        mx "$machine" sqlite3 -batch -noheader /var/lib/nca/state.db \
            'SELECT cron, scheduled_at, job_run FROM cron_occurrence ORDER BY cron, scheduled_at' \
            >"$WORK/$machine.occurrences" || return 1
    done
    python3 - "$WORK" "$floor" "$cutoff" <<'PY'
import json, pathlib, sys
work = pathlib.Path(sys.argv[1])
floor, cutoff = map(int, sys.argv[2:])
receipt = json.loads((work / "receipt.json").read_text())["receipt"]
assert receipt == json.loads((work / "read-receipt.json").read_text())["receipt"]
assert receipt["cutoff"] == receipt["scheduled_at"] == cutoff and receipt["run"]
base = json.loads((work / "before-ordinary.json").read_text())["fence"]["floor"]
for node in ("m1", "m2", "m3"):
    rows = (work / f"{node}.occurrences").read_text().splitlines()
    data = {}
    for row in rows:
        cron, at, run = row.split("|", 2)
        assert run
        data.setdefault(cron, []).append(int(at))
    assert [i for i in data["batch/cutoff"] if floor < i <= cutoff] == [cutoff]
    assert cutoff + 60000 in data["batch/cutoff"]
    assert [i for i in data["batch/ordinary"] if base < i <= cutoff] == list(range((base // 60000 + 1) * 60000, cutoff + 1, 60000))
    assert cutoff + 60000 in data["batch/ordinary"]
PY
}
wait_until 120 "all voters agree on both recovery windows and successor ticks" verify_window
printf 'REC-022 live passed: 3 voters, seven-minute outage, cutoff and ordinary replay. Evidence in %s\n' "$WORK"
