#!/usr/bin/env bash
# FT-005: a fresh cluster of THREE Docker machines (m1 init, m2 and m3 joined as controllers: 3 voters), no worker.
# m3's /var/lib/nca is a 64 MiB ext4 filesystem (no blocks reserved for root, `mkfs.ext4 -m 0`) on a loop device that this
# script makes on the WSL host (image file in $WORK, device in $WORK/loopdev) and mounts inside m3's container only,
# before `nca install` and `nca join`, so the whole state of m3 is on it from its first byte.
# Usage: LIVE_PREFIX=nca-bl-ft005 LIVE_SUBNET_PREFIX=172.31.243 LIVE_CLONE=t9 NCA_BIN=binary bash up.sh LOG_FILE
#        bash up.sh LOG_FILE clean     removes the machines, client, registry, network, the loop device and its image.
set -u
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SELF/../../../../.." && pwd)"
OUTLOG="$(realpath -m "${1:?usage: up.sh LOG_FILE [clean]}")"
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export LIVE_MACHINES=3
export NCA_BIN=${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)} LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
cd "$REPO"
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
HERE_LIVE=$HERE
MACHINES=(m1 m2 m3)
IMG=$WORK/m3-nca.img

if [ "${2:-}" = clean ]; then
    docker exec "$(ctr m3)" umount /var/lib/nca >/dev/null 2>&1
    clean
    if [ -f "$WORK/loopdev" ]; then
        dev=$(cat "$WORK/loopdev")
        # only the device this script made: it must still be backed by this script's image
        if sudo losetup -nO BACK-FILE "$dev" 2>/dev/null | grep -qx "$IMG"; then sudo losetup -d "$dev"; fi
    fi
    rm -rf "$WORK"
    exit 0
fi

three_active() {
    nca_on m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i)!=3 or any(m["state"]!="active" for m in i))' &&
        nca_on m1 cluster status | python3 "$HERE_LIVE/lj.py" len voter_ids | grep -qx 3
}

{
    echo "commit $(git rev-parse HEAD); binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1); machines ${MACHINES[*]}"
    echo "$(uptime)"
} >"$OUTLOG"
prepare >>"$OUTLOG" 2>&1 || { tail -5 "$OUTLOG"; exit 2; }
test -x "$NCA_BIN" || exit 2
umask 077

# The loop device and filesystem of m3.
truncate -s 64M "$IMG"
sudo mkfs.ext4 -q -F -m 0 -L ft005 "$IMG" >>"$OUTLOG" 2>&1 || { echo "mkfs failed" >>"$OUTLOG"; exit 2; }
dev=$(sudo losetup -f --show "$IMG") || { echo "losetup failed" >>"$OUTLOG"; exit 2; }
echo "$dev" >"$WORK/loopdev"
echo "loop device $dev on $IMG" >>"$OUTLOG"
sudo tune2fs -l "$dev" | grep -E "Block count|Reserved block count|Free blocks|Block size|Filesystem features" >>"$OUTLOG"
minor=${dev#/dev/loop}
docker exec "$(ctr m3)" sh -ec "[ -b $dev ] || mknod $dev b 7 $minor; mkdir -p /var/lib/nca; mount $dev /var/lib/nca" >>"$OUTLOG" 2>&1 ||
    { echo "mount in m3 failed" >>"$OUTLOG"; exit 2; }
docker exec "$(ctr m3)" sh -c 'findmnt /var/lib/nca; df -B1 /var/lib/nca' >>"$OUTLOG"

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
wait_until 180 "three active machines, three voters" three_active || { echo "machines not active" >>"$OUTLOG"; exit 2; }
echo "three machines active, three voters; $(uptime)" >>"$OUTLOG"
docker exec "$(ctr m3)" sh -c 'df -B1 /var/lib/nca; du -sb /var/lib/nca; ls -la /var/lib/nca' >>"$OUTLOG"
