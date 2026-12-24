# Usage: job.sh OUT STEP...  (steps of RES-301's run.sh), on a 1.2.5 daemon.
OUT=$(realpath -m "$1"); shift
. docs/testing/1.2.5/daemon/helpers/RES-301/adapt.sh
export LIVE_PREFIX=nca-pp-t5 LIVE_SUBNET_PREFIX=172.31.114 LIVE_CLONE=t5
bash docs/testing/1.2.2-backlog/helpers/RES-301/run.sh "$OUT" "$@"; rc=$?
grep -h 'FAIL \| done in ' "$OUT"/*.log | cut -c1-600 | head -60; cat "$OUT/run.txt"; grep -h 'requests-through-proxy' "$OUT/up.log"
exit $rc
