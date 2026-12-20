#!/usr/bin/env bash
# EDGE-305: a fresh cluster of TWO privileged Docker machines (m1 init and controller, m2 worker labelled site=b), the
# loop devices of the check and an execve trace of the machines' PID namespaces.
#   up    LOG_FILE : prepare, enroll, build the images (devices.sh), attach one loop device per image, start the trace
#   clean LOG_FILE : stop the trace, detach exactly the loop devices this script took, remove machines, network, files
# Usage: LIVE_PREFIX=nca-bl-edge305 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t18 NCA_BIN=binary bash up.sh up|clean LOG_FILE
# Files in $WORK (= ~/nca123/live-$LIVE_PREFIX): img/ (the images), ref/ (pristine copies), loops.tsv (name, loop device),
# exec.trace (every execve of the two machines' PID namespaces: time, namespace, host pid, path, argv), api_key (never printed).
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
MODE="${1:?usage: up.sh up|clean LOG_FILE}"
OUTLOG="$(realpath -m "${2:?usage: up.sh up|clean LOG_FILE}")"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
HERE_LIVE=$HERE
MACHINES=(m1 m2)
LOOPS=$WORK/loops.tsv

if [ "$MODE" = clean ]; then
    if sudo test -f "$WORK/bpftrace.pid"; then sudo kill "$(sudo cat "$WORK/bpftrace.pid")" 2>/dev/null; sleep 1; fi
    clean >>"$OUTLOG" 2>&1
    if [ -f "$LOOPS" ]; then
        # only the devices this script took, and only while they are still backed by this script's images
        while IFS=$'\t' read -r name dev; do
            if sudo losetup -nO BACK-FILE "$dev" 2>/dev/null | grep -qx "$WORK/img/$name.img"; then
                sudo losetup -d "$dev" && echo "detached $dev ($name)" >>"$OUTLOG"
            fi
        done <"$LOOPS"
    fi
    echo "left: $(docker ps -a --format '{{.Names}}' | grep -c "^$LIVE_PREFIX") containers, $(docker network ls --format '{{.Name}}' | grep -c "^$LIVE_PREFIX") networks, $(docker volume ls --format '{{.Name}}' | grep -c "^$LIVE_PREFIX") volumes with prefix $LIVE_PREFIX" >>"$OUTLOG"
    cat "$OUTLOG" | tail -12
    rm -rf "$WORK"
    exit 0
fi

{
    echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); machines ${MACHINES[*]}"
    echo "$(uptime)"
} >"$OUTLOG"
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
test -x "$NCA_BIN" || exit 2
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
for machine in "${MACHINES[@]}"; do
    docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "NCA socket on $machine" mx "$machine" test -S /run/nca/nca.sock || exit 2
done
# The init output holds the admin key: it goes only to the key file, never to a log.
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" | python3 "$HERE_LIVE/lj.py" get api_key >"$KEY_FILE"
[ -s "$KEY_FILE" ] || { echo "init gave no key" >>"$OUTLOG"; exit 2; }
token=$(nca_on m1 machine invite --role worker --label site=b | python3 "$HERE_LIVE/lj.py" get value)
printf '%s\n' "$token" | nca_on m2 join --peer "$(ip_of m1):7400" --token-stdin --advertise "$(ip_of m2):7400" >>"$LOG"
unset token
two_active() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=2 or any(m["state"]!="active" for m in i))'
}
wait_until 120 "two active machines" two_active || { echo "machines not active" >>"$OUTLOG"; exit 2; }
echo "two machines active: $(uptime)" >>"$OUTLOG"

# The machine image has no mke2fs, which a real host has (e2fsprogs): without it the daemon cannot format at all
# ("start failed: mkfs.ext4 could not run"). It is installed before the trace starts.
for machine in "${MACHINES[@]}"; do
    mx "$machine" sh -ec 'DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq e2fsprogs >/dev/null && command -v mkfs.ext4' >>"$OUTLOG" 2>&1 ||
        { echo "e2fsprogs missing on $machine" >>"$OUTLOG"; exit 2; }
done

# The images and one loop device each (taken with `losetup -f --show`, noted, detached by exact name at the end).
bash "$SELF/devices.sh" "$WORK/img" >>"$OUTLOG" 2>&1 || { echo "devices.sh failed" >>"$OUTLOG"; exit 2; }
mkdir -p "$WORK/ref"
: >"$LOOPS"
for img in "$WORK"/img/dev*.img; do
    name=$(basename "$img" .img)
    cp --sparse=always "$img" "$WORK/ref/$name.img"
    dev=$(sudo losetup -f --show "$img") || { echo "losetup failed for $name" >>"$OUTLOG"; exit 2; }
    printf '%s\t%s\n' "$name" "$dev" >>"$LOOPS"
done
{ echo "loop devices taken:"; cat "$LOOPS"; } >>"$OUTLOG"

# The execve trace: every execve and execveat made in the PID namespace of m1 or m2 (their own processes: systemd, the
# daemon and what it runs, the inner Docker). Nothing outside the two machines passes the filter.
ns_of() { sudo readlink "/proc/$(docker inspect -f '{{.State.Pid}}' "$(ctr "$1")")/ns/pid" | tr -dc 0-9; }
NS1=$(ns_of m1); NS2=$(ns_of m2)
echo "pid namespaces: m1=$NS1 m2=$NS2" >>"$OUTLOG"
sudo bash -c "BPFTRACE_STRLEN=200 bpftrace '$SELF/exec.bt' $NS1 $NS2 >'$WORK/exec.trace' 2>'$WORK/bpftrace.err' & echo \$! >'$WORK/bpftrace.pid'"
sleep 1; sudo chmod 644 "$WORK/exec.trace" "$WORK/bpftrace.err"
for _ in $(seq 1 30); do grep -q Attaching "$WORK/exec.trace" "$WORK/bpftrace.err" 2>/dev/null && break; sleep 1; done
mx m1 true; sleep 1
echo "trace started: $(grep -c . "$WORK/exec.trace") lines, $(uptime)" >>"$OUTLOG"
echo up
