# COR-044 (live, scheduler core, both controls) and COR-306's control, on a 1.2.5 daemon. Usage: job.sh OUT (on a runner).
OUT=$(realpath -m "$1"); mkdir -p "$OUT"
H=docs/testing/1.2.2-backlog/helpers/COR-044
. docs/testing/1.2.5/daemon/helpers/RES-301/adapt.sh
export LIVE_PREFIX=nca-bl-cor044 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t3 PYTHONDONTWRITEBYTECODE=1
live=$HOME/nca123/bin/live
{ $live prepare && $live enroll; } >"$OUT/bringup.log" 2>&1 || tail -5 "$OUT/bringup.log"
bash $H/run.sh "$OUT/live"; echo "live exit $?"
$live clean >/dev/null 2>&1
git apply $H/core/add-module.patch && cp $H/core/cor044_placement.rs daemon/src/scheduler/cor044_placement.rs
(cd daemon && COR044_SEEDS=1000 cargo test --release --locked --lib cor044_placement -- --nocapture) >"$OUT/core-product.log" 2>&1
echo "core product exit $?"; tail -15 "$OUT/core-product.log"
git apply $H/ignore-disk-size.patch
(cd daemon && COR044_SEEDS=1000 cargo test --release --locked --lib cor044_placement -- --nocapture) >"$OUT/core-mutant.log" 2>&1
echo "core mutant exit $?"; tail -15 "$OUT/core-mutant.log"
(cd daemon && cargo build --release --locked) >"$OUT/build-mutant.log" 2>&1 || { tail -5 "$OUT/build-mutant.log"; exit 3; }
install -m 755 daemon/target/release/nca "$HOME/nca123/rel/mut-disk"
export NCA_BIN=$HOME/nca123/rel/mut-disk
{ $live prepare && $live enroll; } >"$OUT/bringup-mutant.log" 2>&1 || tail -5 "$OUT/bringup-mutant.log"
DIMS=disk bash $H/run.sh "$OUT/control"; echo "control live exit $?"
$live clean >/dev/null 2>&1
export LIVE_PREFIX=nca-pp-t5 LIVE_SUBNET_PREFIX=172.31.114 LIVE_CLONE=t5 LIVE_WORK=$HOME/nca123/live-nca-pp-t5
export PYTHONPATH=$PWD/sdk/python/src
bash docs/testing/1.2.2-backlog/helpers/RES-301/run.sh "$OUT/cor306-control-up" up
python3 -B docs/testing/1.2.5/daemon/helpers/COR-306/live.py "$OUT/cor306-control" disk
grep -h 'FAIL \|RESULT ' "$OUT"/cor306-control/*.log
