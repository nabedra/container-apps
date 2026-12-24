if [ "${2:-}" = cor306 ]; then exec bash docs/testing/1.2.5/daemon/helpers/COR-306/job.sh "$1"; fi
# The live case on the product as built by the job, then the same steps on a debug build of 982a4fc9 (release/1.2.5),
# each on a cluster of RES-301's up.sh without its NFS server. Usage: job.sh OUT  (after RES-301/adapt.sh).
OUT=$(realpath -m "$1"); mkdir -p "$OUT"
export LIVE_PREFIX=nca-pp-lv LIVE_SUBNET_PREFIX=172.31.115 LIVE_CLONE=t5 PYTHONDONTWRITEBYTECODE=1
export LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX PYTHONPATH=$PWD/sdk/python/src
R=docs/testing/1.2.2-backlog/helpers/RES-301
sed 's/^    nfs_up >>.*$/    :/' $R/up.sh >$R/up-nonfs.sh
( git fetch -q --depth=1 origin 982a4fc91a42772c5fa132d4d274b8cabb553455 &&
  git worktree add -q /tmp/rel125 982a4fc91a42772c5fa132d4d274b8cabb553455 &&
  cd /tmp/rel125/daemon && CARGO_TARGET_DIR=/tmp/rel125-target cargo build --locked -j 3 ) >"$OUT/build-control.log" 2>&1 &
build=$!
one() { # name binary
    export NCA_BIN=$2
    echo "=== $1: $NCA_BIN $(sha256sum "$NCA_BIN" | cut -d' ' -f1) $("$NCA_BIN" --version)"
    bash $R/up-nonfs.sh up "$OUT/$1-up.log" || { tail -20 "$OUT/$1-up.log"; return 2; }
    python3 -B docs/testing/1.2.5/daemon/helpers/local-volume-once/check.py "$OUT/$1"
    bash $R/up-nonfs.sh clean >/dev/null 2>&1
}
git rev-parse HEAD
one product "$(cat ~/nca123/rel/CURRENT)"
wait $build || { tail -20 "$OUT/build-control.log"; exit 3; }
git -C /tmp/rel125 rev-parse HEAD
install -m 755 /tmp/rel125-target/debug/nca "$HOME/nca123/rel/nca-rel125-debug"
one control "$HOME/nca123/rel/nca-rel125-debug"
