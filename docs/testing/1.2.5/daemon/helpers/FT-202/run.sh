#!/usr/bin/env bash
# FT-202 on a GitHub-hosted runner through .github/workflows/record.yml.
#   run.sh live OUT      the live part on the release binary the workflow built
#   run.sh process OUT   the in-process part (ft202_deadline.rs, fake runtime, real clock)
#   run.sh control OUT [NAMES]  the two negative controls (or those named): a patched build each,
#                        each on its own cluster
# EXPECTED.md says what is expected.
#
#   gh workflow run record.yml --ref final/FT-202 -f record=FT-202 -f ref=final/FT-202 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/FT-202/run.sh live "$RECORD_OUT"'
set -uo pipefail
MODE=${1:?live, process or control} OUT=${2:?output directory}
[ "$MODE" = live ] || [ "$MODE" = process ] || [ "$MODE" = control ] || exit 2
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner" >&2; exit 2; }
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
SHARED=$HERE/../shared
PRODUCT=982a4fc91a42772c5fa132d4d274b8cabb553455
mkdir -p "$OUT" "$HOME/nca127"
OUT=$(cd "$OUT" && pwd)
export PYTHONDONTWRITEBYTECODE=1 FIX_PREFIX=nca-ft202 FIX_SUBNET=172.31.226
export FIX_WORK=$HOME/nca127/live-$FIX_PREFIX

redact() {
    sed -u -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g; s/-----BEGIN [A-Z ]*PRIVATE KEY-----/<key>/g; s/nca_[a-z]*_?[0-9a-f]{12}_[A-Za-z0-9]{16}[A-Za-z0-9]*/<key>/g'
}

{
    echo "start $(date -u +%FT%TZ) $(uptime)"
    echo "run ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    docker version --format 'docker {{.Server.Version}}'
    echo "commit of the checkout $(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    echo "product files that differ from $PRODUCT: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD -- daemon sdk scripts aws-handler | wc -l)"
} 2>&1 | tee "$OUT/runner.txt"

BIN=$(cat "$HOME/nca123/rel/CURRENT")
echo "binary the workflow built: sha256 $(sha256sum "$BIN" | cut -d' ' -f1), $(stat -c %s "$BIN") bytes, $("$BIN" version 2>&1)" |
    tee -a "$OUT/runner.txt"
grep -h 'binary the workflow built\|product files' "$OUT/runner.txt" | sed 's/^/RESULT /'

finish() { echo "end $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/runner.txt"; }

if [ "$MODE" = process ]; then
    test=$ROOT/daemon/tests/ft202_deadline.rs
    cp "$HERE/ft202_deadline.rs" "$test"
    start=$SECONDS
    (cd "$ROOT/daemon" && cargo test --locked --test ft202_deadline --no-run) 2>&1 | tail -40 | tee "$OUT/compile.txt"
    rc=${PIPESTATUS[0]}
    echo "test build: exit status $rc after $((SECONDS - start)) s" | tee -a "$OUT/runner.txt"
    if [ "$rc" = 0 ]; then
        echo "test start $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/runner.txt"
        (cd "$ROOT/daemon" && timeout 1500 cargo test --locked --test ft202_deadline -- --nocapture) 2>&1 |
            redact | tee "$OUT/in-process.raw" | grep --line-buffered -E '^(RESULT|SUMMARY|FT-202|test |running|thread |error)'
        rc=${PIPESTATUS[0]}
        gzip -f "$OUT/in-process.raw"
        echo "test: exit status $rc" | tee -a "$OUT/runner.txt"
    fi
    rm -f "$test"
    finish
    exit "$rc"
fi

# The fixture reads the free space of the laptop's Windows disk; a runner has none, so the directory
# is made and the figure is that of the runner's own disk.
[ -d /mnt/c ] || sudo mkdir -p /mnt/c
command -v bc >/dev/null || sudo apt-get install -y -qq bc >/dev/null

mx() { bash "$SHARED/cluster.sh" mx "$@"; }

take_down() { # TAG
    local m dir=$OUT/$1
    mkdir -p "$dir"
    for m in m1 m2 m3; do
        mx "$m" journalctl -u nca --no-pager -o short-precise </dev/null 2>&1 | redact | gzip >"$dir/journal-$m.log.gz"
    done
    [ ! -f "$FIX_WORK/fixture.log" ] || redact <"$FIX_WORK/fixture.log" >"$dir/fixture.log"
    bash "$SHARED/cluster.sh" down 2>&1 | tee -a "$OUT/runner.txt"
}

bring_up() { # BINARY
    bash "$SHARED/cluster.sh" machines 3 --binary "$1" || return 1
    bash "$SHARED/cluster.sh" setup m1 </dev/null || return 1
    local m
    for m in m2 m3; do
        bash "$SHARED/cluster.sh" join "$m" --role controller </dev/null || return 1
    done
    local i
    for i in $(seq 60); do
        [ "$(bash "$SHARED/cluster.sh" cli m1 machines 2>/dev/null |
            python3 -c 'import json,sys; print(sum(m["state"]=="active" for m in json.load(sys.stdin)["items"]))' 2>/dev/null)" = 3 ] && break
        sleep 3
    done
    for m in m1 m2 m3; do mx "$m" iptables -P FORWARD DROP </dev/null || return 1; done
    bash "$SHARED/cluster.sh" endpoints
}

scenario() { # MODE BINARY TAG
    local rc
    echo "$3: binary sha256 $(sha256sum "$2" | cut -d' ' -f1)" | tee -a "$OUT/runner.txt"
    if bring_up "$2"; then
        eval "$(bash "$SHARED/cluster.sh" env)"
        python3 -B "$HERE/live.py" "$1" "$OUT/$3" 2>&1 | redact | tee "$OUT/$3.log"
        rc=${PIPESTATUS[0]}
    else
        echo "$3: the cluster did not come up" | tee -a "$OUT/runner.txt"
        rc=4
    fi
    take_down "$3"
    echo "$3: exit status $rc" | tee -a "$OUT/runner.txt"
    return "$rc"
}

if [ "$MODE" = live ]; then
    scenario check "$BIN" check
    rc=$?
    finish
    exit "$rc"
fi

# The controls: the build under test plus one patch each. Untimed, so the slow link step is left out.
export CARGO_PROFILE_RELEASE_LTO=false CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
NAMES=${3:-rollback retire-early}
for name in $NAMES; do
    start=$SECONDS
    git -C "$ROOT" apply "$HERE/control-$name.patch" || exit 1
    git -C "$ROOT" diff --stat -- daemon/src | tee -a "$OUT/runner.txt"
    (cd "$ROOT/daemon" && CARGO_TARGET_DIR="$ROOT/daemon/target-control" cargo build --release --locked) \
        >"$OUT/control-$name-build.log" 2>&1 || { tail -40 "$OUT/control-$name-build.log"; exit 1; }
    git -C "$ROOT" checkout -q -- daemon/src
    install -m 755 "$ROOT/daemon/target-control/release/nca" "$HOME/nca127/nca-$name"
    echo "control build $name: $((SECONDS - start)) s" | tee -a "$OUT/runner.txt"
done
rc=0
for name in $NAMES; do
    scenario "$name" "$HOME/nca127/nca-$name" "$name" || rc=1
done
finish
exit "$rc"
