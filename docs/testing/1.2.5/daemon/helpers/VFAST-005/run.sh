#!/usr/bin/env bash
# VFAST-005 on a GitHub-hosted runner through .github/workflows/record.yml.
#   run.sh check OUT      both parts on the release binary the workflow built
#   run.sh control OUT    builds release/1.2.4 at 573ac3c5 on the runner; part 1 on that build
# It brings the cluster up with the shared fixture and calls check.py. EXPECTED.md says what is expected.
#
#   gh workflow run record.yml --ref final/VFAST-005 -f record=VFAST-005 -f ref=final/VFAST-005 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/VFAST-005/run.sh check "$RECORD_OUT"'
set -uo pipefail
MODE=${1:?check or control} OUT=${2:?output directory}
[ "$MODE" = check ] || [ "$MODE" = control ] || exit 2
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner" >&2; exit 2; }
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
SHARED=$HERE/../shared
PRODUCT=982a4fc91a42772c5fa132d4d274b8cabb553455
CONTROL=573ac3c523a27337ced78e3afb02e4b2fccc8b1b
mkdir -p "$OUT" "$HOME/nca127"
OUT=$(cd "$OUT" && pwd)
export PYTHONDONTWRITEBYTECODE=1 FIX_PREFIX=nca-f5 FIX_SUBNET=172.31.225
export FIX_WORK=$HOME/nca127/live-$FIX_PREFIX

# The fixture reads the free space of the laptop's Windows disk; a runner has none, so the directory
# is made and the figure is that of the runner's own disk.
[ -d /mnt/c ] || sudo mkdir -p /mnt/c
command -v bc >/dev/null || sudo apt-get install -y -qq bc >/dev/null

{
    echo "start $(date -u +%FT%TZ) $(uptime)"
    echo "run ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    docker version --format 'docker {{.Server.Version}}'
    echo "AppArmor on the host: $(sudo grep -s '^wg ' /sys/kernel/security/apparmor/profiles || echo 'no wg profile')"
    echo "commit of the checkout $(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    echo "files outside docs/ that differ from $PRODUCT: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD -- . ':!docs' | wc -l)"
} 2>&1 | tee "$OUT/runner.txt"

BIN=$(cat "$HOME/nca123/rel/CURRENT")
if [ "$MODE" = control ]; then
    git -C "$ROOT" fetch -q --depth=1 origin "$CONTROL" || exit 1
    WT=$HOME/nca127/wt-control
    git -C "$ROOT" worktree add -q --detach "$WT" "$CONTROL" || exit 1
    echo "control source: $(git -C "$WT" rev-parse HEAD)" | tee -a "$OUT/runner.txt"
    start=$SECONDS
    (cd "$WT/daemon" && CARGO_TARGET_DIR="$ROOT/daemon/target-control" cargo build --release --locked) \
        >"$OUT/control-build.log" 2>&1 || { tail -30 "$OUT/control-build.log"; exit 1; }
    BIN=$HOME/nca127/nca-control
    install -m 755 "$ROOT/daemon/target-control/release/nca" "$BIN"
    echo "control build: $((SECONDS - start)) s" | tee -a "$OUT/runner.txt"
    # 1.2.4 hands `wg` the path of its key file, which Ubuntu 26.04's profile of `wg` forbids: without
    # this the control has no network between machines. scripts/run/host.sh does the same for such a product.
    if sudo grep -qs '^wg (' /sys/kernel/security/apparmor/profiles; then
        sudo apparmor_parser -R /etc/apparmor.d/wg && echo "AppArmor profile of wg removed for 1.2.4" |
            tee -a "$OUT/runner.txt"
    fi
fi
echo "binary under this run: sha256 $(sha256sum "$BIN" | cut -d' ' -f1), $(stat -c %s "$BIN") bytes, $("$BIN" version 2>&1)" |
    tee -a "$OUT/runner.txt"
echo "RESULT $(tail -1 "$OUT/runner.txt")"

docker pull -q python:3.11-alpine >/dev/null || exit 1

stop() {
    set +e
    local m
    for m in m1 m2 m3; do
        bash "$SHARED/cluster.sh" mx "$m" journalctl -u nca --no-pager -o short-precise </dev/null 2>&1 |
            sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g' |
            gzip >"$OUT/journal-$m.log.gz"
    done
    sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g' "$FIX_WORK/fixture.log" \
        >"$OUT/fixture.log"
    bash "$SHARED/cluster.sh" down 2>&1 | tee -a "$OUT/runner.txt"
    echo "end $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/runner.txt"
}
trap stop EXIT

set -e
bash "$SHARED/cluster.sh" machines 3 --binary "$BIN"
mx() { bash "$SHARED/cluster.sh" mx "$@"; }
if [ "$MODE" = check ]; then
    bash "$SHARED/cluster.sh" setup m1 </dev/null
else
    for m in m1 m2 m3; do
        mx "$m" nca install </dev/null
        timeout 60 sh -c "until docker exec $FIX_PREFIX-$m test -S /run/nca/nca.sock; do sleep 1; done"
    done
    (
        umask 077
        mx m1 nca --json init --name "$FIX_PREFIX" --advertise "$FIX_SUBNET.11:7400" </dev/null |
            python3 "$ROOT/scripts/live/lj.py" get api_key >"$FIX_WORK/api_key"
    )
    test -s "$FIX_WORK/api_key"
fi
for m in m2 m3; do
    bash "$SHARED/cluster.sh" join "$m" --role controller </dev/null
    # An invitation labels only a worker: a controller is labelled once it has joined.
    address=$(bash "$SHARED/cluster.sh" ip "$m"):7400
    id=$(bash "$SHARED/cluster.sh" cli m1 machines | python3 "$ROOT/scripts/live/lj.py" machine-id "$address")
    bash "$SHARED/cluster.sh" cli m1 machine label "$id" pods=yes >/dev/null
    echo "$m ($id) joined and labelled pods=yes"
done

# The image of part 2, on every machine before any part starts.
ref=$(sed 's#/live/busybox:stable#/live/py:alpine#' "$FIX_WORK/registry-push-ref")
docker tag python:3.11-alpine "$ref"
docker push -q "$ref" >/dev/null
for m in m1 m2 m3; do
    mx "$m" docker pull -q "$FIX_SUBNET.29:5000/live/py:alpine" </dev/null
    mx "$m" docker image inspect --format "$m holds {{.RepoTags}}" "$FIX_SUBNET.29:5000/live/busybox:stable" </dev/null
    mx "$m" iptables -P FORWARD DROP </dev/null
done
docker image rm "$ref" >/dev/null

eval "$(bash "$SHARED/cluster.sh" env)"
python3 -B "$HERE/check.py" "$MODE" "$OUT"
