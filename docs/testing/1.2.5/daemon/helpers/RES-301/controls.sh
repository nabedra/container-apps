# RES-301's two negative controls on a 1.2.5 daemon (the second patch is rewritten for the code as it is now).
OUT=$(realpath -m "$1"); mkdir -p "$OUT"
H=docs/testing/1.2.2-backlog/helpers/RES-301
build() { # patch name
    git apply "$1" && (cd daemon && cargo build --release --locked) >"$OUT/build-$2.log" 2>&1 || { tail -5 "$OUT/build-$2.log"; exit 3; }
    install -m 755 daemon/target/release/nca "$HOME/nca123/rel/mut-$2"
    git apply -R "$1"
}
build $H/clamp-available.patch clamp
build docs/testing/1.2.5/daemon/helpers/RES-301/leave-stopping-out-125.patch nostop
. docs/testing/1.2.5/daemon/helpers/RES-301/adapt.sh
export LIVE_PREFIX=nca-pp-t5 LIVE_SUBNET_PREFIX=172.31.114 LIVE_CLONE=t5
NCA_BIN=$HOME/nca123/rel/mut-clamp bash $H/run.sh "$OUT/clamp" up shrink clean; echo "clamp control exit $?"
grep -h 'FAIL \| done in ' "$OUT"/clamp/shrink.log | cut -c1-400
NCA_BIN=$HOME/nca123/rel/mut-nostop bash $H/run.sh "$OUT/nostop" up release:0:1 clean; echo "nostop control exit $?"
grep -h 'FAIL \| done in ' "$OUT"/nostop/release-0.log | cut -c1-400
