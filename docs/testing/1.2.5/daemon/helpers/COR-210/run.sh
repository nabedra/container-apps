#!/usr/bin/env bash
# COR-210 on a GitHub-hosted runner through .github/workflows/record.yml. EXPECTED.md says what is expected.
#   run.sh live OUT                 the live parts on three machine containers, the release binary
#   run.sh inprocess OUT PARTS      in-process parts (p1,p2,p3,p4e,p4s,four,room,s5 or s6)
#   run.sh control OUT              the two negative controls, in-process, on patched sources
#
#   gh workflow run record.yml --ref final/COR-210 -f record=COR-210 -f ref=final/COR-210 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/COR-210/run.sh live "$RECORD_OUT"'
set -uo pipefail
MODE=${1:?live, inprocess or control} OUT=${2:?output directory} PARTS=${3:-}
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner" >&2; exit 2; }
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
SHARED=$HERE/../shared
PRODUCT=982a4fc91a42772c5fa132d4d274b8cabb553455
mkdir -p "$OUT" "$HOME/nca127"
OUT=$(cd "$OUT" && pwd)
export PYTHONDONTWRITEBYTECODE=1

redact() {
    sed -u -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'
}

BIN=$(cat "$HOME/nca123/rel/CURRENT")
{
    echo "start $(date -u +%FT%TZ) $(uptime)"
    echo "run ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
    echo "mode $MODE $PARTS"
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    docker version --format 'docker {{.Server.Version}}'
    echo "commit of the checkout $(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    echo "files outside docs/ that differ from $PRODUCT: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD -- . ':!docs' | wc -l)"
    echo "release binary: sha256 $(sha256sum "$BIN" | cut -d' ' -f1), $(stat -c %s "$BIN") bytes, $("$BIN" version 2>&1)"
} 2>&1 | tee "$OUT/runner.txt"
echo "RESULT $(tail -1 "$OUT/runner.txt")"

pack() { # directory: compress the raw data, keep the text results
    find "$1" -type f \( -name '*.json' -o -name 'audit-*.txt' -o -name '*-seeds.log' \) -exec gzip -f {} +
}

judge() { # directory expected-parts
    local rc
    COR210_EXPECT=$2 python3 -B "$HERE/analyze.py" "$1" >"$1/checks.txt" 2>&1
    rc=$?
    grep -aE '^(FAIL|ok) ' "$1/checks.txt" | cut -c1-500
    tail -n 1 "$1/checks.txt" | cut -c1-2000
    pack "$1"
    return $rc
}

inprocess() { # directory parts seeds
    local out=$1 rc start=$SECONDS
    mkdir -p "$out"
    ulimit -n "$(ulimit -Hn)"
    cp "$HERE/inprocess.rs" "$ROOT/daemon/tests/cor210_check.rs"
    (cd "$ROOT/daemon" && COR210_OUT=$out COR210_HELPERS=$HERE COR210_PARTS=$2 COR210_SEEDS=$3 \
        cargo test --locked --features integration-faults --test cor210_check -- --nocapture) 2>&1 |
        redact | gzip >"$out/harness.log.gz"
    rc=${PIPESTATUS[0]}
    rm -f "$ROOT/daemon/tests/cor210_check.rs"
    zcat "$out/harness.log.gz" | grep -aE '^(PART |part )|panicked at|^error|^test result|^ *Finished|^running ' |
        head -n 250 | tee "$out/parts.txt"
    zcat "$out/harness.log.gz" | grep -aE -A12 '^error(\[|:)' | head -n 120
    echo "in-process harness: status $rc after $((SECONDS - start)) s" | tee -a "$OUT/runner.txt"
    return "$rc"
}

SEEDS=$(seq -s, 1 50)

if [ "$MODE" = inprocess ]; then
    [ -n "$PARTS" ] || exit 2
    expected=""
    for p in ${PARTS//,/ }; do
        case $p in s5 | s6) ;; *) expected+="$p," ;; esac
    done
    harness=0
    inprocess "$OUT/inprocess" "$PARTS" "$SEEDS" || harness=$?
    judged=0
    judge "$OUT/inprocess" "$expected" || judged=$?
    echo "RESULT harness status $harness, analyzer status $judged"
    [ "$harness" = 0 ] && [ "$judged" = 0 ]
    exit
fi

if [ "$MODE" = control ]; then
    held=0
    control() { # name patch parts seeds expected-parts lines-that-must-be-FAIL...
        local name=$1 patch=$2 parts=$3 seeds=$4 expected=$5 line
        shift 5
        git -C "$ROOT" apply "$HERE/$patch" || exit 1
        echo "CONTROL $name: patched $(git -C "$ROOT" diff --stat | tail -1)"
        inprocess "$OUT/$name" "$parts" "$seeds"
        git -C "$ROOT" apply -R "$HERE/$patch" || exit 1
        judge "$OUT/$name" "$expected"
        for line in "$@"; do
            if grep -qaE "^FAIL $line: " "$OUT/$name/checks.txt"; then
                echo "CONTROL $name: $line failed, as expected"
            else
                echo "CONTROL $name: $line did NOT fail"
                held=1
            fi
        done
    }
    control overlap overlap.patch p3 1 p3, p3.one-per-volume p3.confirmed-stop
    control nohold nohold.patch p1,four,s5 1,2,3,4,5,6 p1,four, \
        p1.hold-drain p1.hold-traffic four.hold-drain s5.bounds
    [ -z "$(git -C "$ROOT" status --porcelain -- daemon)" ] || echo "CONTROL the source was left patched"
    exit $held
fi

[ "$MODE" = live ] || exit 2
export FIX_PREFIX=nca-c210 FIX_SUBNET=172.31.210
export FIX_WORK=$HOME/nca127/live-$FIX_PREFIX
# The fixture reads the free space of the laptop's Windows disk; a runner has none, so the directory
# is made and the figure is that of the runner's own disk.
[ -d /mnt/c ] || sudo mkdir -p /mnt/c
command -v bc >/dev/null || sudo apt-get install -y -qq bc >/dev/null
docker pull -q python:3.11-alpine >/dev/null || exit 1
cluster() { bash "$SHARED/cluster.sh" "$@"; }

stop() {
    set +e
    local m
    for m in m1 m2 m3; do
        cluster mx "$m" journalctl -u nca --no-pager -o short-precise </dev/null 2>&1 | redact |
            gzip >"$OUT/journal-$m.log.gz"
    done
    redact <"$FIX_WORK/fixture.log" >"$OUT/fixture.log"
    cluster down 2>&1 | tee -a "$OUT/runner.txt"
    echo "end $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/runner.txt"
}
trap stop EXIT

set -e
cluster machines 3 --binary "$BIN"
cluster setup m1 </dev/null
cluster join m2 --role controller -- --ingress </dev/null
cluster join m3 --role controller </dev/null
formed() {
    cluster cli m1 machines | python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i) != 3 or any(m["state"] != "active" for m in i))' &&
        cluster cli m1 cluster status | python3 -c 'import json,sys; sys.exit(len(json.load(sys.stdin)["voter_ids"]) != 3)'
}
for _ in $(seq 60); do formed && break; sleep 3; done
formed
cluster cli m1 machines | python3 -c 'import json,sys
for m in json.load(sys.stdin)["items"]: print("RESULT machine", m["address"], m["role"], m["state"], "ingress" if m.get("ingress") else "")'

port=$(cat "$FIX_WORK/registry-push-ref")
port=${port%%/live/*}
for v in v1 v2; do
    docker build -q --build-arg APP_VERSION=$v -t "$port/live/cor210:$v" "$HERE/srv" >/dev/null
    docker push -q "$port/live/cor210:$v" >/dev/null
    docker image rm "$port/live/cor210:$v" >/dev/null
done
for m in m1 m2 m3; do
    cluster mx "$m" iptables -P FORWARD DROP </dev/null
    cluster mx "$m" sqlite3 /var/lib/nca/state.db <"$HERE/audit.sql" >/dev/null
done

set +e
python3 -B "$HERE/collect.py" "$OUT/live" p1 p2 p3 p5live p6live 2>&1 | redact | tee "$OUT/collect.log"
judge "$OUT/live" p1,p2,p3,p5live,p6live
rc=$?
echo "RESULT analyzer status $rc"
exit $rc
