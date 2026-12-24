# Usage: job.sh OUT  (from the root of the checkout, on a runner). The cluster of RES-301, then the live case.
OUT=$(realpath -m "$1"); mkdir -p "$OUT"
. docs/testing/1.2.5/daemon/helpers/RES-301/adapt.sh
export LIVE_PREFIX=nca-pp-t5 LIVE_SUBNET_PREFIX=172.31.114 LIVE_CLONE=t5
export NCA_BIN=$(cat ~/nca123/rel/CURRENT) LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH=$PWD/sdk/python/src
bash docs/testing/1.2.2-backlog/helpers/RES-301/run.sh "$OUT" up || exit 2
git rev-parse HEAD; sha256sum "$NCA_BIN"; "$NCA_BIN" --version
python3 -B docs/testing/1.2.5/daemon/helpers/local-volume-once/check.py "$OUT/live-case"
if [ "${2:-}" = cor306 ]; then
    bash docs/testing/1.2.5/daemon/helpers/COR-306/armonly.sh
    python3 -B docs/testing/1.2.5/daemon/helpers/COR-306/live.py "$OUT/cor306"
fi
grep -h 'FAIL \|RESULT ' "$OUT"/*/*.log || true
