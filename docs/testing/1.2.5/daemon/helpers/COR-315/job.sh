# COR-315 on a 1.2.5 daemon, then its control. The check's `debugfs` reads of the raw disk are made after a flush of the
# device's cache (the shim logs the read before and after it). Usage: job.sh OUT (on a runner).
OUT=$(realpath -m "$1"); mkdir -p "$OUT"
H=docs/testing/1.2.2-backlog/helpers/COR-315
. docs/testing/1.2.5/daemon/helpers/RES-301/adapt.sh
for i in $(seq 0 63); do [ -e /dev/loop$i ] || sudo mknod /dev/loop$i b 7 $i; done
sudo mkdir -p /mnt/c; sudo mount --bind "$HOME" /mnt/c
export LIVE_PREFIX=nca-bl-cor315 LIVE_SUBNET_PREFIX=172.31.247 LIVE_CLONE=t5
printf '%s\n' '#!/bin/sh' 'for dev; do :; done' 'before=$(/usr/sbin/debugfs "$@" 2>/dev/null | sha256sum | cut -c1-16)' 'blockdev --flushbufs "$dev"' 'after=$(/usr/sbin/debugfs "$@" 2>/dev/null | sha256sum | cut -c1-16)' 'echo "$3 before-flush=$before after-flush=$after" >>/root/debugfs-flush.log' 'exec /usr/sbin/debugfs "$@"' >/tmp/debugfs-shim
chmod 755 /tmp/debugfs-shim
one() { # mode binary outdir
    export NCA_BIN=$2
    $HOME/nca123/bin/live clean >/dev/null 2>&1
    { $HOME/nca123/bin/live prepare && $HOME/nca123/bin/live enroll; } >"$3-bringup.log" 2>&1 || tail -5 "$3-bringup.log"
    for m in m1 m2 m3 m4; do
        docker exec $LIVE_PREFIX-$m sh -ec 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq e2fsprogs >/dev/null'
        docker cp /tmp/debugfs-shim $LIVE_PREFIX-$m:/usr/local/bin/debugfs
    done
    KEEP=1 REUSE=1 NCA_BIN=$2 bash $H/run.sh $1 "$3"; echo "$1 exit $?"
    for m in m1 m2 m3 m4; do docker exec $LIVE_PREFIX-$m cat /root/debugfs-flush.log 2>/dev/null | sed "s/^/$m /"; done >"$3/debugfs-flush.txt"
    grep -h 'PASS\|FAIL' "$3/check.log" | cut -c1-300
}
if [ "$1" != "" ]; then one product "$(cat ~/nca123/rel/CURRENT)" "$OUT/product"; fi
git apply $H/mutant.patch
(cd daemon && cargo build --release --locked) >"$OUT/build-mutant.log" 2>&1 || { tail -5 "$OUT/build-mutant.log"; exit 3; }
install -m 755 daemon/target/release/nca "$HOME/nca123/rel/mut-COR-315"
one mutant "$HOME/nca123/rel/mut-COR-315" "$OUT/mutant"
