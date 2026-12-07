export LIVE_PREFIX=bbt-gap LIVE_SUBNET_PREFIX=172.31.248
export LIVE_CPUS=${LIVE_CPUS:-1.5} LIVE_MEMORY=${LIVE_MEMORY:-2g}
REPO=$HOME/wt/bbt-gap-live
export NCA_BIN=$REPO/daemon/target/debug/nca
OUT=$REPO/.agent/out; mkdir -p $OUT
