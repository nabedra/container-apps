# Several records side by side on one runner, each on clusters of its own: COR-306 (live part and its control),
# COR-044 (live part, control, scheduler core), RES-301's two controls, COR-315 (and its control). Mutants are debug
# builds. Usage: job.sh OUT
OUT=$(realpath -m "$1"); mkdir -p "$OUT/built"
. docs/testing/1.2.5/daemon/helpers/RES-301/adapt.sh
export PYTHONDONTWRITEBYTECODE=1
ln -sfn "$PWD" "$HOME/nca123/t3"; ln -sfn "$PWD" "$HOME/nca123/t5"
for i in $(seq 0 63); do [ -e /dev/loop$i ] || sudo mknod /dev/loop$i b 7 $i; done
sudo mkdir -p /mnt/c; sudo mount --bind "$HOME" /mnt/c
CUR=$(cat ~/nca123/rel/CURRENT)
R=docs/testing/1.2.2-backlog/helpers/RES-301
sed 's/^    nfs_up >>.*$/    :/' $R/up.sh >$R/up-nonfs.sh
git rev-parse HEAD; sha256sum "$CUR"

mutants() {
    build() { # name patch
        git apply "$2" &&
            (cd daemon && CARGO_INCREMENTAL=1 CARGO_TARGET_DIR=/tmp/mut-target cargo build --locked -j 3) >"$OUT/build-$1.log" 2>&1 &&
            install -m 755 /tmp/mut-target/debug/nca "$HOME/nca123/rel/mut-$1"
        echo "build $1 exit $?"
        git checkout -q daemon
        touch "$OUT/built/$1"
    }
    build disk docs/testing/1.2.2-backlog/helpers/COR-044/ignore-disk-size.patch
    build clamp $R/clamp-available.patch
    build nostop docs/testing/1.2.5/daemon/helpers/RES-301/leave-stopping-out-125.patch
    build COR-315 docs/testing/1.2.2-backlog/helpers/COR-315/mutant.patch
}
need() { while [ ! -e "$OUT/built/$1" ]; do sleep 5; done; }

cor306_on() { # binary outdir scenarios...
    local bin=$1 dir=$2; shift 2
    export LIVE_PREFIX=nca-pp-c6 LIVE_SUBNET_PREFIX=172.31.116 LIVE_CLONE=t5 NCA_BIN=$bin
    export LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX PYTHONPATH=$PWD/sdk/python/src
    mkdir -p "$dir"
    bash $R/up-nonfs.sh up "$dir/up.log" || { tail -20 "$dir/up.log"; return 2; }
    bash docs/testing/1.2.5/daemon/helpers/COR-306/armonly.sh
    python3 -B docs/testing/1.2.5/daemon/helpers/COR-306/live.py "$dir" "$@"
    bash $R/up-nonfs.sh clean >/dev/null 2>&1
}
cor044_on() { # binary outdir
    export LIVE_PREFIX=nca-bl-cor044 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t3 NCA_BIN=$1
    export LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX
    mkdir -p "$2"
    { ~/nca123/bin/live prepare && ~/nca123/bin/live enroll; } >"$2/bringup.log" 2>&1 || tail -5 "$2/bringup.log"
    bash docs/testing/1.2.2-backlog/helpers/COR-044/run.sh "$2" >/dev/null 2>&1; echo "cor044 $2 exit $?"
    zcat "$2/check.log.gz" | tail -8
    ~/nca123/bin/live clean >/dev/null 2>&1
}
placement() {
    (cor306_on "$CUR" "$OUT/cor306" memory cpu disk arch exact)
    (cor044_on "$CUR" "$OUT/cor044-live")
    need disk
    (cor306_on "$HOME/nca123/rel/mut-disk" "$OUT/cor306-control" disk)
    (cor044_on "$HOME/nca123/rel/mut-disk" "$OUT/cor044-control")
}
res301_controls() {
    export LIVE_PREFIX=nca-pp-t5 LIVE_SUBNET_PREFIX=172.31.114 LIVE_CLONE=t5
    need clamp
    NCA_BIN=$HOME/nca123/rel/mut-clamp bash $R/run.sh "$OUT/clamp" up shrink clean; echo "clamp control exit $?"
    grep -h 'FAIL \| done in ' "$OUT"/clamp/shrink.log | cut -c1-400
    need nostop
    NCA_BIN=$HOME/nca123/rel/mut-nostop bash $R/run.sh "$OUT/nostop" up release:0:0 clean; echo "nostop control exit $?"
    grep -h 'FAIL \| done in ' "$OUT"/nostop/release-0.log | cut -c1-400
}
cor315() {
    export LIVE_PREFIX=nca-bl-cor315 LIVE_SUBNET_PREFIX=172.31.247 LIVE_CLONE=t5
    printf '%s\n' '#!/bin/sh' 'for dev; do :; done' 'before=$(/usr/sbin/debugfs "$@" 2>/dev/null | sha256sum | cut -c1-16)' 'blockdev --flushbufs "$dev"' 'after=$(/usr/sbin/debugfs "$@" 2>/dev/null | sha256sum | cut -c1-16)' 'echo "$3 before-flush=$before after-flush=$after" >>/root/debugfs-flush.log' 'exec /usr/sbin/debugfs "$@"' >/tmp/debugfs-shim
    chmod 755 /tmp/debugfs-shim
    one() { # mode binary outdir
        export NCA_BIN=$2
        mkdir -p "$3"
        { ~/nca123/bin/live prepare && ~/nca123/bin/live enroll; } >"$3/bringup.log" 2>&1 || tail -5 "$3/bringup.log"
        for m in m1 m2 m3 m4; do
            docker exec $LIVE_PREFIX-$m sh -ec 'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq e2fsprogs >/dev/null'
            docker cp /tmp/debugfs-shim $LIVE_PREFIX-$m:/usr/local/bin/debugfs
        done
        KEEP=1 REUSE=1 NCA_BIN=$2 bash docs/testing/1.2.2-backlog/helpers/COR-315/run.sh $1 "$3" >/dev/null 2>&1; echo "cor315 $1 exit $?"
        for m in m1 m2 m3 m4; do docker exec $LIVE_PREFIX-$m cat /root/debugfs-flush.log 2>/dev/null | sed "s/^/$m /"; done >"$3/debugfs-flush.txt"
        grep -h 'PASS\|FAIL' "$3/check.log" | cut -c1-200
        ~/nca123/bin/live clean >/dev/null 2>&1
    }
    one product "$CUR" "$OUT/cor315"
    need COR-315
    one mutant "$HOME/nca123/rel/mut-COR-315" "$OUT/cor315-control"
}
core() {
    need COR-315
    git worktree add -q /tmp/core HEAD
    H=$PWD/docs/testing/1.2.2-backlog/helpers/COR-044
    cd /tmp/core && git apply $H/core/add-module.patch && cp $H/core/cor044_placement.rs daemon/src/scheduler/cor044_placement.rs || return 3
    cd daemon
    CARGO_TARGET_DIR=/tmp/core-target COR044_SEEDS=1000 cargo test --locked -j 3 --lib cor044_placement -- --nocapture >"$OUT/core-product.log" 2>&1
    echo "core product exit $?"; tail -12 "$OUT/core-product.log"
    git apply $H/ignore-disk-size.patch
    CARGO_INCREMENTAL=1 CARGO_TARGET_DIR=/tmp/core-target COR044_SEEDS=1000 cargo test --locked -j 3 --lib cor044_placement -- --nocapture >"$OUT/core-mutant.log" 2>&1
    echo "core mutant exit $?"; tail -12 "$OUT/core-mutant.log"
}
mutants 2>&1 | tee "$OUT/mutants.log" &
(placement) 2>&1 | tee "$OUT/placement.log" &
(res301_controls) 2>&1 | tee "$OUT/res301-controls.log" &
(cor315) 2>&1 | tee "$OUT/cor315.log" &
(core) 2>&1 | tee "$OUT/core.log" &
wait
grep -h 'FAIL \|RESULT \| exit ' "$OUT"/*.log | cut -c1-300 | head -150
