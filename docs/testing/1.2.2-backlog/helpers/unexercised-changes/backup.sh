#!/usr/bin/env bash
# Part B, "1 byte" in the refusals of a damaged backup file (PR #354). Usage: bash backup.sh up | run | down
#   up    a fifth, unenrolled machine nca-bl-chk-m5 (the fixture's machine image, the same binary, `nca install`)
#   run   a backup of the cluster (`nca cluster backup` on m1), the restore authority, then 8 damaged copies of the backup;
#         each is given to `nca init --restore` on m5, which must refuse it: the answer is recorded, nothing is enrolled
#   down  remove m5 and its volume
# Expectations, written before the run (the wording of PR #354, daemon/src/cluster/backup_file.rs):
#   N bytes = the length the trailer records; "lost" = bytes missing inside the content, "added" = bytes inserted
#   lost1   "its trailer records N bytes of content but the file holds N-1, so 1 byte was lost"
#   lost2   "... holds N-2, so 2 bytes were lost"          added1  "... holds N+1, so 1 byte was added"
#   added2  "... holds N+2, so 2 bytes were added"         after1  "it holds 1 byte after the end of the backup"
#   after2  "it holds 2 bytes after the end of the backup" cut1    "its trailer is missing its last 1 byte"
#   cut2    "its trailer is missing its last 2 bytes"
# and no answer says "1 bytes", "2 byte " or "were 1". Each refusal leaves m5 unenrolled (nca status still says so).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/env.sh"
S=$LIVE_SUBNET_PREFIX
M5=$LIVE_PREFIX-m5
M1=$LIVE_PREFIX-m1
OUT=$UC_OUT/backup
mkdir -p "$OUT"
W=$HOME/nca123/chk-backup-work
case ${1:-} in
up)
    docker run -d --name "$M5" --hostname m5 --privileged --cgroupns=private --cpus 1 --memory 1g \
        --network "$LIVE_PREFIX-net" --ip "$S.15" --tmpfs /run --tmpfs /run/lock --tmpfs /tmp \
        -v "$M5-docker:/var/lib/docker" -v /lib/modules:/lib/modules:ro nca-live-machine:1 >"$OUT/m5-up.log" 2>&1 || { cat "$OUT/m5-up.log"; exit 1; }
    for i in $(seq 1 45); do docker exec "$M5" systemctl is-active --quiet multi-user.target 2>/dev/null && break; sleep 1; done
    docker cp "$NCA_BIN" "$M5:/usr/local/bin/nca" >>"$OUT/m5-up.log" 2>&1
    docker exec "$M5" nca install >>"$OUT/m5-up.log" 2>&1
    for i in $(seq 1 60); do docker exec "$M5" test -S /run/nca/nca.sock 2>/dev/null && break; sleep 1; done
    echo "m5 status before: $(docker exec "$M5" nca status 2>&1 | head -c 300 | tr '\n' ' ')" | tee -a "$OUT/run.log"
    ;;
run)
    rm -rf "$W"; mkdir -p "$W"
    { echo "uptime $(uptime)"; echo "binary sha256 $(sha256sum "$NCA_BIN" | cut -c1-16)"; } | tee "$OUT/run.log"
    docker exec "$M1" rm -f /var/tmp/chk-backup.db /var/tmp/chk-auth.json
    docker exec "$M1" nca cluster backup --out /var/tmp/chk-backup.db 2>&1 | tee -a "$OUT/run.log"
    docker exec "$M1" nca cluster restore-authority --out /var/tmp/chk-auth.json 2>&1 | tee -a "$OUT/run.log"
    docker cp "$M1:/var/tmp/chk-backup.db" "$W/backup.db" >/dev/null
    docker cp "$M1:/var/tmp/chk-auth.json" "$W/auth.json" >/dev/null
    docker exec "$M1" rm -f /var/tmp/chk-backup.db /var/tmp/chk-auth.json
    SHA=$(sha256sum "$W/auth.json" | cut -d' ' -f1)
    python3 - "$W" <<'PY' | tee -a "$OUT/run.log"
import sys
w = sys.argv[1]
data = open(f"{w}/backup.db", "rb").read()
trailer = data[-64:]
content = data[:-64]
assert trailer[:16] == b"nca-backup-file\n", trailer[:16]
n = int.from_bytes(trailer[24:32], "big")
assert n == len(content), (n, len(content))
print(f"backup file {len(data)} bytes, trailer records {n} bytes of content, state format {int.from_bytes(trailer[16:20], 'big')}")
cases = {
    "lost1": content[:100] + content[101:] + trailer,
    "lost2": content[:100] + content[102:] + trailer,
    "added1": content[:100] + b"\x00" + content[100:] + trailer,
    "added2": content[:100] + b"\x00\x00" + content[100:] + trailer,
    "after1": data + b"\x00",
    "after2": data + b"\x00\x00",
    "cut1": data[:-1],
    "cut2": data[:-2],
}
for name, blob in cases.items():
    open(f"{w}/{name}.db", "wb").write(blob)
    print(f"case {name}: {len(blob)} bytes")
PY
    docker cp "$W/auth.json" "$M5:/var/tmp/auth.json" >/dev/null
    for c in lost1 lost2 added1 added2 after1 after2 cut1 cut2; do
        docker cp "$W/$c.db" "$M5:/var/tmp/$c.db" >/dev/null
        docker exec "$M5" nca init --name chk-restore --advertise "$S.15:7400" --restore "/var/tmp/$c.db" \
            --restore-authority /var/tmp/auth.json --restore-authority-sha256 "$SHA" >"$W/$c.out" 2>&1
        rc=$?
        if [ $rc -eq 0 ]; then echo "case $c: exit 0 (output withheld, it may hold a key)"; else echo "case $c: exit $rc: $(head -c 700 "$W/$c.out" | tr '\n' ' ')"; fi
    done 2>&1 | tee -a "$OUT/run.log"
    echo "m5 status after: $(docker exec "$M5" nca status 2>&1 | head -c 300 | tr '\n' ' ')" | tee -a "$OUT/run.log"
    echo "uptime $(uptime)" | tee -a "$OUT/run.log"
    rm -rf "$W"
    ;;
down)
    docker rm -f "$M5" >/dev/null 2>&1
    docker volume rm "$M5-docker" >/dev/null 2>&1
    rm -rf "$W"
    echo "m5 left: containers $(docker ps -aq --filter "name=^$M5\$" | wc -l), volumes $(docker volume ls -q --filter "name=^$M5-docker\$" | wc -l)"
    ;;
*) echo "usage: backup.sh up|run|down" >&2; exit 2 ;;
esac
