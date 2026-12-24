# COR-306, the live scenarios again (the first run's check passed a list to cluster.deploy). Usage: rerun.sh OUT
OUT=$(realpath -m "$1"); mkdir -p "$OUT"
. docs/testing/1.2.5/daemon/helpers/RES-301/adapt.sh
export LIVE_PREFIX=nca-pp-c6 LIVE_SUBNET_PREFIX=172.31.116 LIVE_CLONE=t5 PYTHONDONTWRITEBYTECODE=1
export NCA_BIN=$(cat ~/nca123/rel/CURRENT) LIVE_WORK=$HOME/nca123/live-nca-pp-c6 PYTHONPATH=$PWD/sdk/python/src
R=docs/testing/1.2.2-backlog/helpers/RES-301
sed 's/^    nfs_up >>.*$/    :/' $R/up.sh >$R/up-nonfs.sh
git rev-parse HEAD; sha256sum "$NCA_BIN"
bash $R/up-nonfs.sh up "$OUT/up.log" || { tail -20 "$OUT/up.log"; exit 2; }
bash docs/testing/1.2.5/daemon/helpers/COR-306/armonly.sh 2>&1 | tee "$OUT/armonly.log"
python3 -B docs/testing/1.2.5/daemon/helpers/COR-306/live.py "$OUT" memory cpu disk arch
