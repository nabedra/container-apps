# COR-044, the simulated part on the scheduler core, 1,000 seeds, product and control. Usage: core.sh OUT
OUT=$(realpath -m "$1"); mkdir -p "$OUT"
H=$PWD/docs/testing/1.2.2-backlog/helpers/COR-044
git rev-parse HEAD
git apply $H/core/add-module.patch && cp $H/core/cor044_placement.rs daemon/src/scheduler/cor044_placement.rs &&
    cat docs/testing/1.2.5/daemon/helpers/COR-044/push.rs >>daemon/src/scheduler/cor044_placement.rs || exit 3
cd daemon
CARGO_INCREMENTAL=1 COR044_SEEDS=1000 cargo test --locked --lib cor044_placement -- --nocapture >"$OUT/core-product.log" 2>&1
echo "core product exit $?"; tail -25 "$OUT/core-product.log"; grep -m8 -A12 '^error' "$OUT/core-product.log"
cd .. && git apply $H/ignore-disk-size.patch && cd daemon || exit 3
CARGO_INCREMENTAL=1 COR044_SEEDS=1000 cargo test --locked --lib cor044_placement -- --nocapture >"$OUT/core-mutant.log" 2>&1
echo "core mutant exit $?"; tail -25 "$OUT/core-mutant.log"
