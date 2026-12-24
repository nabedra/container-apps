#!/usr/bin/env bash
# VSTART-001, one full part: a fresh 3-machine cluster, 5 warm-ups, 70 counted repetitions, teardown.
# Usage: run.sh NAME NCA_BINARY OUT_DIR [WARMUPS REPS]     (NAME: a under test, c control)
# Copy of ../run.sh for the final round: one directory deeper, starts the cluster with final/cluster.sh,
# and two hooks for VFAST-001, which takes its part (1) from the same samples:
#   VSTART_MEASURE  the script run in place of ../measure.py (it imports measure.py unchanged)
#   VSTART_AFTER    a script run on the same cluster after it, before the teardown
# The control is this script with the other binary. Run from WSL.
set -euo pipefail
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$SELF/../../../../../../.." && pwd)
name=$1
binary=$(realpath "$2")
out=$(mkdir -p "$3" && realpath "$3")
warmups=${4:-5}
reps=${5:-70}
QUIET=${VSTART_QUIET:-$HOME/nca127/bin/quiet}
[ -x "$QUIET" ] || QUIET=true
subnet=${VSTART_SUBNET:-172.31.236}
work=${VSTART_WORK:-$HOME/nca127/work-t-start}/$name
image=$subnet.29:5000/vstart/nginx@sha256:0616b208d25086f7a903e993626c56193787307fec4423bf7d3ce77194d2b1c5

cleanup() {
	"$QUIET" off
	bash "$SELF/cluster.sh" down "$name"
}
trap cleanup EXIT

{
	printf 'part %s started %s\n' "$name" "$(date -u +%FT%TZ)"
	printf 'check_commit %s\n' "$(git -C "$ROOT" rev-parse HEAD)"
	sha256sum "$binary" | awk '{print "binary_sha256 " $1}'
	"$binary" version
	uname -r
	docker version --format 'outer_engine {{.Server.Version}}'
	nproc
	docker ps --format 'running_at_start {{.Names}}'
	uptime
} >"$out/provenance.txt"

"$QUIET" wait
bash "$SELF/cluster.sh" up "$name" "$binary" >>"$out/provenance.txt"
"$QUIET" on
status=0
NCA_API_KEY=$(cat "$work/api_key") PYTHONPATH=${VSTART_SDK:-$ROOT/sdk/python/src} PYTHONDONTWRITEBYTECODE=1 \
	python3 "${VSTART_MEASURE:-$SELF/../measure.py}" --prefix "nca-ts-$name" --endpoint "$subnet.11:7400" --image "$image" \
	--out "$out" --warmups "$warmups" --reps "$reps" || status=$?
if [ -n "${VSTART_AFTER:-}" ]; then
	after=0
	NCA_API_KEY=$(cat "$work/api_key") PYTHONPATH=${VSTART_SDK:-$ROOT/sdk/python/src} PYTHONDONTWRITEBYTECODE=1 \
		python3 "$VSTART_AFTER" --prefix "nca-ts-$name" --endpoint "$subnet.11:7400" --image "$image" \
		--out "$out/part2" --warmups "$warmups" --reps "$reps" || after=$?
	printf 'after_exit %s\n' "$after" >>"$out/provenance.txt"
fi
"$QUIET" off
{
	printf 'measure_exit %s\n' "$status"
	docker ps --format 'running_at_end {{.Names}}'
	uptime
	printf 'part ended %s\n' "$(date -u +%FT%TZ)"
} >>"$out/provenance.txt"
for m in m1 m2 m3; do
	docker exec "nca-ts-$name-$m" journalctl -u nca --no-pager -o short-precise >"$out/journal-$m.log" 2>&1 || true
done
exit "$status"
