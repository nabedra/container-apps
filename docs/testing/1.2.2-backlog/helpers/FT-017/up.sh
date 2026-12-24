#!/usr/bin/env bash
# FT-017: a fresh cluster of FIVE Docker machines: m1 (init), m2 and m3 controllers (3 voters in all), m4 and m5 workers
# (the two members). m4's /var/lib/nca is a 64 MiB ext4 filesystem (no blocks reserved for root, `mkfs.ext4 -m 0`) on a
# loop device that this script makes on the WSL host (image file in $WORK, device number in $WORK/loopdev) and mounts
# inside m4's container only, before `nca install` and `nca join`, so all state of m4 is on it from its first byte.
# Docker's data directory of m4 (/var/lib/docker, a Docker volume) is not on it.
# Usage: LIVE_PREFIX=nca-bl-ft017 LIVE_SUBNET_PREFIX=172.31.247 LIVE_CLONE=t5 NCA_BIN=binary bash up.sh LOG_FILE
#        bash up.sh LOG_FILE clean   removes the machines, client, registry, network, and the loop device and image this script made.
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE [clean]}")"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
HERE_LIVE=$HERE
MACHINES=(m1 m2 m3 m4 m5)
IMG=$WORK/m4-nca.img

if [ "${2:-}" = clean ]; then
    docker exec "$(ctr m4)" umount /var/lib/nca >/dev/null 2>&1
    clean
    docker rm -f "$(ctr m5)" >/dev/null 2>&1
    docker volume rm "$(ctr m5)-docker" >/dev/null 2>&1
    if [ -f "$WORK/loopdev" ]; then
        dev=$(cat "$WORK/loopdev")
        # only the device this script made: it must still be backed by this script's image
        if sudo losetup -nO BACK-FILE "$dev" 2>/dev/null | grep -qx "$IMG"; then sudo losetup -d "$dev"; fi
    fi
    rm -rf "$WORK"
    exit 0
fi

five_active() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=5 or any(m["state"]!="active" for m in i))' &&
        nca_on m1 cluster status | python3 "$HERE_LIVE/lj.py" len voter_ids | grep -qx 3
}

{
    echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); machines ${MACHINES[*]}"
    echo "$(uptime)"
} >"$OUTLOG"
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
test -x "$NCA_BIN" || exit 2
umask 077

# The loop device and filesystem of m4.
truncate -s 64M "$IMG"
sudo mkfs.ext4 -q -F -m 0 -L ft017 "$IMG" >>"$OUTLOG" 2>&1 || { echo "mkfs failed" >>"$OUTLOG"; exit 2; }
dev=$(sudo losetup -f --show "$IMG") || { echo "losetup failed" >>"$OUTLOG"; exit 2; }
echo "$dev" >"$WORK/loopdev"
echo "loop device $dev on $IMG" >>"$OUTLOG"
sudo tune2fs -l "$dev" | grep -E "Block count|Reserved block count|Free blocks|Block size|Filesystem features" >>"$OUTLOG"
minor=${dev#/dev/loop}
docker exec "$(ctr m4)" sh -ec "[ -b $dev ] || mknod $dev b 7 $minor; mkdir -p /var/lib/nca; mount $dev /var/lib/nca" >>"$OUTLOG" 2>&1 ||
    { echo "mount in m4 failed" >>"$OUTLOG"; exit 2; }
docker exec "$(ctr m4)" sh -c 'findmnt /var/lib/nca; df -B1 /var/lib/nca' >>"$OUTLOG"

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
join_machine m2 m1 controller
join_machine m3 m1 controller
join_machine m4 m1 worker
join_machine m5 m1 worker
wait_until 180 "five active machines, three voters" five_active || { echo "machines not active" >>"$OUTLOG"; exit 2; }
echo "five machines active, three voters; $(uptime)" >>"$OUTLOG"
for machine in "${MACHINES[@]}"; do
    if docker exec "$(ctr "$machine")" journalctl -u nca --no-pager | grep -q "wg could not configure"; then
        echo "runner without WireGuard ($machine)" >>"$OUTLOG"
        exit 97
    fi
done
echo "no 'wg could not configure' line on any machine" >>"$OUTLOG"
docker exec "$(ctr m4)" sh -c 'df -B1 /var/lib/nca /var/lib/docker; findmnt -o TARGET,SOURCE,FSTYPE /var/lib/nca /var/lib/docker; du -sb /var/lib/nca; ls -la /var/lib/nca' >>"$OUTLOG" 2>&1
