#!/usr/bin/env bash
# IDM-010 with the repeating fixture, on a GitHub-hosted runner through record.yml.
#   run.sh shake OUT     seeds 9 5 10 15, part B 40 s, the request limit probe: the harness once through every step (not counted)
#   run.sh product OUT   seeds 1..50, part B 300 s; the voters run the product
#   run.sh control OUT   the same with voters built from ../record-every-report.patch; exit 0 when it fails as expected
# The two machines that do not vote run the build of fixture.patch in part A and the product in part B.
set -uo pipefail
mode=${1:?shake, product or control}
mkdir -p "${2:?output directory}"
OUT=$(cd "$2" && pwd)
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
export LIVE_PREFIX=${LIVE_PREFIX:-nca-pp-t12} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.120} LIVE_CLONE=${LIVE_CLONE:-t12}
export LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX PYTHONPATH=$ROOT/sdk/python/src PYTHONDONTWRITEBYTECODE=1
case $mode in
shake) seeds="9 5 10 15" window=40 ;;
product | control) seeds=$(seq 1 50 | tr '\n' ' ') window=300 ;;
*) echo "unknown mode $mode" >&2; exit 2 ;;
esac
work=${RUNNER_TEMP:-$ROOT/.run}/idm010
mkdir -p "$work"
PRODUCT_BIN=$work/nca-product
install -m 755 "$(cat ~/nca123/rel/CURRENT)" "$PRODUCT_BIN"
export PRODUCT_BIN

build() { # build PATCH OUT
    git -C "$ROOT" apply "$1" || return 1
    (cd "$ROOT/daemon" && cargo build --release --locked) >"$work/build.log" 2>&1
    local rc=$?
    [ $rc = 0 ] && install -m 755 "$ROOT/daemon/target/release/nca" "$2"
    git -C "$ROOT" checkout -q -- daemon
    [ $rc = 0 ] || { grep -E -A20 '^(error|warning: unused)' "$work/build.log" | head -80; tail -20 "$work/build.log"; }
    return $rc
}

build "$HERE/fixture.patch" "$work/nca-fixture" || { echo "build exit 1" >"$OUT/steps.txt"; exit 1; }
VOTER_BIN=$PRODUCT_BIN
if [ "$mode" = control ]; then
    build "$HERE/../record-every-report.patch" "$work/nca-control" || { echo "build exit 1" >"$OUT/steps.txt"; exit 1; }
    VOTER_BIN=$work/nca-control
fi
export VOTER_BIN WORKER_BIN=$work/nca-fixture
{
    echo "mode $mode; commit $(git -C "$ROOT" rev-parse HEAD)"
    echo "git status of daemon and sdk: $(git -C "$ROOT" status --porcelain -- daemon sdk | wc -l) changed files"
    sha256sum "$PRODUCT_BIN" "$VOTER_BIN" "$WORKER_BIN" | sed "s|$work/||"
    echo "kernel $(uname -r), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2/1024)}' /proc/meminfo) MiB, docker $(docker version --format '{{.Server.Version}}')"
    uptime
} | tee "$OUT/runner.txt"

bash "$HERE/up.sh" "$OUT/up.log" || { cat "$OUT/up.log"; echo "up exit 1" >"$OUT/steps.txt"; exit 1; }
cat "$OUT/up.log" | tail -12
# shellcheck disable=SC2086
python3 "$HERE/run.py" A "$OUT" $seeds
a=$?
python3 "$HERE/run.py" B "$OUT" "$window"
b=$?
p=0
if [ "$mode" = shake ]; then
    python3 "$HERE/run.py" PROBE "$OUT"
    p=$?
fi
python3 "$HERE/run.py" LOGS "$OUT"
uptime | tee -a "$OUT/runner.txt"
# shellcheck disable=SC2086
python3 "$HERE/analyse.py" "$OUT" "$(echo $seeds | wc -w)" "$window" | tee "$OUT/analyse.stdout"
rc=${PIPESTATUS[0]}
(cd "$OUT" && tar czf seeds.tar.gz seed-*.json && rm -f seed-*.json)
if [ "$mode" = control ]; then
    # the control has to fail the event check, the allocation rows and the steady pod
    python3 - "$OUT/summary.json" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))
a, b = s["aggregate"], s["part_b"]
failed = a["A4_events_once"] < a["seeds_judged"] and a["A6_alloc_rows"] < a["seeds_judged"] and not b["B2_ok"]
print("CONTROL", "fails as expected" if failed else "does NOT fail")
sys.exit(0 if failed and a["seeds_judged"] == a["seeds_asked"] else 1)
PY
    rc=$?
fi
[ "$p" = 0 ] || rc=1
printf 'partA exit %s\npartB exit %s\nprobe exit %s\ncheck exit %s\n' "$a" "$b" "$p" "$rc" >"$OUT/steps.txt"
exit "$rc"
