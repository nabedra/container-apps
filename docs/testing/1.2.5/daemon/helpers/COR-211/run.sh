#!/usr/bin/env bash
# COR-211 on a GitHub-hosted runner through .github/workflows/record.yml.
#   run.sh check OUT      all parts on the release binary the workflow built
#   run.sh control OUT    builds F with readiness-from-count.patch on the runner; parts (b) and (a)
# It brings the cluster up with the shared fixture, runs driver.py beside sampler.py and judges with
# analyze.py. EXPECTED.md says what is expected.
#
#   gh workflow run record.yml --ref final/COR-211 -f record=COR-211 -f ref=final/COR-211 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/COR-211/run.sh check "$RECORD_OUT"'
set -uo pipefail
MODE=${1:?check or control} OUT=${2:?output directory}
case $MODE in check) DRIVE=full ;; control) DRIVE=control ;; *) exit 2 ;; esac
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner" >&2; exit 2; }
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
SHARED=$HERE/../shared
PRODUCT=982a4fc91a42772c5fa132d4d274b8cabb553455
mkdir -p "$OUT" "$HOME/nca127"
OUT=$(cd "$OUT" && pwd)
export PYTHONDONTWRITEBYTECODE=1 FIX_PREFIX=nca-c211 FIX_SUBNET=172.31.226
export FIX_WORK=$HOME/nca127/live-$FIX_PREFIX
redact() { sed -u -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'; }
mx() { bash "$SHARED/cluster.sh" mx "$@" </dev/null; }

# The fixture reads the free space of the laptop's Windows disk; a runner has none, so the directory
# is made and the figure is that of the runner's own disk.
[ -d /mnt/c ] || sudo mkdir -p /mnt/c
command -v bc >/dev/null || sudo apt-get install -y -qq bc >/dev/null

{
    echo "start $(date -u +%FT%TZ) $(uptime)"
    echo "run ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
    echo "mode $MODE"
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    docker version --format 'docker {{.Server.Version}}'
    python3 --version
    echo "commit of the checkout $(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    echo "files outside docs/ that differ from $PRODUCT: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD -- . ':!docs' | wc -l)"
    echo "sdk tree $(git -C "$ROOT" rev-parse HEAD:sdk/python/src)"
} 2>&1 | tee "$OUT/env.txt"

BIN=$(cat "$HOME/nca123/rel/CURRENT")
if [ "$MODE" = control ]; then
    WT=$HOME/nca127/wt-control
    git -C "$ROOT" worktree add -q --detach "$WT" "$PRODUCT" || exit 1
    git -C "$WT" apply -v "$HERE/readiness-from-count.patch" || exit 1
    echo "control source: $(git -C "$WT" rev-parse HEAD) with readiness-from-count.patch" | tee -a "$OUT/env.txt"
    git -C "$WT" diff | tee "$OUT/control.diff"
    start=$SECONDS
    # The product's binary is already copied out of this target directory: only the workspace's own crate
    # is built again.
    (cd "$WT/daemon" && CARGO_TARGET_DIR="$ROOT/daemon/target" cargo build --release --locked) \
        >"$OUT/control-build.log" 2>&1 || { tail -30 "$OUT/control-build.log"; exit 1; }
    BIN=$HOME/nca127/nca-control
    install -m 755 "$ROOT/daemon/target/release/nca" "$BIN"
    echo "control build: $((SECONDS - start)) s" | tee -a "$OUT/env.txt"
fi
echo "RESULT binary under this run: sha256 $(sha256sum "$BIN" | cut -d' ' -f1), $(stat -c %s "$BIN") bytes, $("$BIN" version 2>&1)" |
    tee -a "$OUT/env.txt"

stop() {
    set +e
    local m
    for m in m1 m2 m3; do
        mx "$m" journalctl -u nca --no-pager -o short-precise 2>&1 |
            grep -E 'WARN|ERROR|rollout|leader' | grep -v 'nca_v1' | redact | gzip >"$OUT/journal-$m.log.gz"
    done
    redact <"$FIX_WORK/fixture.log" >"$OUT/fixture.log"
    bash "$SHARED/cluster.sh" down </dev/null 2>&1 | tee -a "$OUT/env.txt"
    echo "end $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/env.txt"
}
trap stop EXIT

bash "$SHARED/cluster.sh" up --binary "$BIN" --controllers 3 --workers 0 --ingress m2 </dev/null 2>&1 |
    redact | tee "$OUT/up.log"
[ "${PIPESTATUS[0]}" = 0 ] || exit 3

# The images of the pods, pushed to the fixture's registry.
ref=$(cat "$FIX_WORK/registry-push-ref")
repo=${ref%/busybox:stable}/cor211
: >"$OUT/images.log"
push() { # tag, then docker build arguments
    local tag=$1
    shift
    docker build -q -t "$repo:$tag" "$@" >>"$OUT/images.log" 2>&1 || exit 3
    docker push "$repo:$tag" >>"$OUT/images.log" 2>&1 || exit 3
    docker image rm "$repo:$tag" >/dev/null 2>&1
}
push v1 --build-arg TAG=v1 "$HERE/image"
push v2 --build-arg TAG=v2 "$HERE/image"
mkdir -p "$FIX_WORK/empty"
printf 'FROM busybox:stable\nLABEL cor211=exit1\nCMD ["sh", "-c", "exit 1"]\n' >"$FIX_WORK/Dockerfile.exit1"
push exit1 -f "$FIX_WORK/Dockerfile.exit1" "$FIX_WORK/empty"
v2_digest=$(awk '$1 == "v2:" && $2 == "digest:" { print $3 }' "$OUT/images.log")
[ -n "$v2_digest" ] || { echo "no digest of v2 in images.log" >&2; exit 3; }
echo "v2 image digest $v2_digest" | tee -a "$OUT/env.txt"

# (b) has a bound in time and runs first: a 1-minute load below 8, waited for up to 10 minutes.
waited=0
while awk '{ exit !($1 >= 8) }' /proc/loadavg && [ $waited -lt 600 ]; do
    sleep 15
    waited=$((waited + 15))
done
echo "waited ${waited}s for load; driver start: $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/env.txt"

rm -f "$OUT/stop"
python3 -B "$HERE/sampler.py" "$FIX_PREFIX" "$OUT/docker.jsonl" "$OUT/stop" >"$OUT/sampler.err" 2>&1 &
sampler=$!
sleep 3
PYTHONPATH="$ROOT/sdk/python/src" timeout 2400 python3 -B -u "$HERE/driver.py" \
    --prefix "$FIX_PREFIX" --subnet "$FIX_SUBNET" --key-file "$FIX_WORK/api_key" \
    --registry "$FIX_SUBNET.29:5000" --mode "$DRIVE" --out "$OUT/polls.jsonl" >"$OUT/driver.out" 2>"$OUT/driver.err"
rc=$?
echo "driver exit $rc" >>"$OUT/env.txt"
echo "driver end: $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/env.txt"
sleep 2
touch "$OUT/stop"
wait $sampler
rm -f "$OUT/stop"
redact <"$OUT/driver.err" >"$OUT/driver.err.new" && mv "$OUT/driver.err.new" "$OUT/driver.err"
gzip -f "$OUT/polls.jsonl" "$OUT/docker.jsonl"
python3 -B "$HERE/analyze.py" "$OUT/polls.jsonl.gz" "$OUT/docker.jsonl.gz" "$DRIVE" "$v2_digest" >"$OUT/checks.txt" 2>&1
verdict=$?
echo "analyze exit $verdict" >>"$OUT/env.txt"
cat "$OUT/checks.txt"
if [ "$MODE" = check ]; then
    python3 -B "$HERE/reread.py" "$OUT" 2>&1 | tee "$OUT/reread.txt"
    python3 -B "$HERE/beside.py" "$OUT" 2>&1 | tee "$OUT/beside.txt"
fi
tail -5 "$OUT/driver.err"
exit $verdict
