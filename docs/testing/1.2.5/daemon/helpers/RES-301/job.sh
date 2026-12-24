# Usage: job.sh OUT STEP...  (steps of RES-301's run.sh), on a 1.2.5 daemon.
# The run of seeds 50 to 99 also carries the live case and its control, on a cluster of their own beside it.
OUT=$(realpath -m "$1"); shift; mkdir -p "$OUT"
. docs/testing/1.2.5/daemon/helpers/RES-301/adapt.sh
if [ "$*" = "up release:50:99 clean" ]; then
    bash docs/testing/1.2.5/daemon/helpers/local-volume-once/job.sh "$OUT" 2>&1 | tee "$OUT/live-job.log" &
    live=$!
fi
LIVE_PREFIX=nca-pp-t5 LIVE_SUBNET_PREFIX=172.31.114 LIVE_CLONE=t5 bash docs/testing/1.2.2-backlog/helpers/RES-301/run.sh "$OUT" "$@"; rc=$?
[ -n "${live:-}" ] && wait $live
grep -h 'FAIL \| done in ' "$OUT"/*.log | cut -c1-600 | head -60; cat "$OUT/run.txt"; grep -h 'requests-through-proxy' "$OUT/up.log"
exit $rc
