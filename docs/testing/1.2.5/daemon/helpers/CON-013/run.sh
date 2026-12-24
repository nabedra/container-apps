#!/usr/bin/env bash
# CON-013 on a GitHub-hosted runner through .github/workflows/record.yml. EXPECTED.md says what is
# expected; analyze.py judges.
#
#   run.sh sim OUT     the simulated cluster (con013.rs) on the checkout, then its control (control.patch)
#   run.sh live OUT    the live cluster of 3 machines on the release binary the workflow built, then its
#                      control: the same on a release build of the checkout with control.patch
#   run.sh shake OUT   harness development: one seed outside 1 to 50 through everything. Nothing counts.
#   run.sh shake-live OUT   the same, the live cluster only
#
#   gh workflow run record.yml --ref final/CON-013 -f record=CON-013 -f ref=final/CON-013 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/CON-013/run.sh sim "$RECORD_OUT"'
set -uo pipefail
MODE=${1:?sim, live or shake} OUT=${2:?output directory}
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner" >&2; exit 2; }
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../../../../.." && pwd)
SHARED=$HERE/../shared
PRODUCT=982a4fc91a42772c5fa132d4d274b8cabb553455
SHIPPED=93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd
mkdir -p "$OUT" "$HOME/nca127"
OUT=$(cd "$OUT" && pwd)
export PYTHONDONTWRITEBYTECODE=1
status=0

redact() { sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g'; }

{
    echo "start $(date -u +%FT%TZ) $(uptime)"
    echo "run ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    docker version --format 'docker {{.Server.Version}}'
    df -h / | tail -n 1
    python3 -V
    echo "commit of the checkout $(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    echo "files of daemon, sdk, scripts and aws-handler that differ from $PRODUCT: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD -- daemon sdk scripts aws-handler | wc -l)"
    (cd "$HERE" && sha256sum con013.rs analyze.py drive.py proxy.py observe.py control.patch run.sh)
} 2>&1 | tee "$OUT/runner-$MODE.txt"

# A copy of the checkout, for the harness file and the control patch: the checkout stays as it is.
tree() { # DIR
    rm -rf "$1"
    mkdir -p "$1"
    git -C "$ROOT" archive HEAD | tar -x -C "$1"
}

judge() { # DIR NAME [race]
    local rc=0
    CON013_RACE=${3:-} python3 -I "$HERE/analyze.py" "$1" >"$1/analyze.out" 2>&1 || rc=$?
    sed "s/^/$2| /" "$1/analyze.out" | cut -c1-900
    echo "RESULT $2: analyze.py status $rc, $(tail -1 "$1/analyze.out")"
    [ -f "$1/checks.txt" ] || status=1
    # A judged line that fails on the product fails the run; a control is meant to fail.
    case $2 in *-control) ;; *) [ "$rc" -eq 0 ] || status=1 ;; esac
    # What is large is compressed; analyze.py reads it so.
    find "$1" -maxdepth 1 -type f -size +40k \( -name '*.jsonl' -o -name '*.json' -o -name '*.log' \) -exec gzip -9 {} +
}

# ── the simulated cluster ───────────────────────────────────────────────────────────────────────

SIM_TREE=$HOME/nca127/c013-tree
sim_build() { # LOG
    (cd "$SIM_TREE/daemon" && CARGO_TARGET_DIR=$HOME/nca127/c013-target \
        cargo test --locked --features integration-faults --test con013 --no-run) >"$1" 2>&1
    local rc=$?
    SIM_BIN=$(sed -n 's/.*Executable tests\/con013.rs (\(.*\))$/\1/p' "$1" | tail -1)
    case $SIM_BIN in /*) ;; *) SIM_BIN=$SIM_TREE/daemon/$SIM_BIN ;; esac
    if [ "$rc" -ne 0 ] || [ ! -x "$SIM_BIN" ]; then
        grep -E '^(error|warning)' -A14 "$1" | head -120
        echo "RESULT the harness did not build ($rc)"
        exit 2
    fi
    echo "harness binary $(sha256sum "$SIM_BIN" | cut -d' ' -f1)"
}

sim_run() { # DIR SEEDS ROLLBACK_SEEDS LIMIT
    mkdir -p "$1"
    echo "$(basename "$1") start $(date -u +%FT%TZ) $(uptime)" | tee "$1/env.txt"
    (cd "$SIM_TREE/daemon" && OUT=$1 SEEDS=$2 ROLLBACK_SEEDS=$3 timeout -k 30 "$4" "$SIM_BIN" --exact con013 \
        --nocapture --test-threads=1) >"$1/harness.log" 2>&1
    echo "harness status $?" | tee -a "$1/env.txt"
    echo "$(basename "$1") end $(date -u +%FT%TZ) $(uptime)" | tee -a "$1/env.txt"
    grep -aE '^(cluster:|seed [0-9]|PROBLEM|seeds done|[0-9]+ app and pod|test )|panicked' "$1/harness.log" | cut -c1-400
    redact <"$1/harness.log" >"$1/harness.redacted" && mv "$1/harness.redacted" "$1/harness.log"
}

sim() { # SEEDS ROLLBACK_SEEDS CONTROL_SEEDS
    tree "$SIM_TREE"
    cp "$HERE/con013.rs" "$SIM_TREE/daemon/tests/con013.rs"
    sim_build "$OUT/sim-build.log"
    sim_run "$OUT/sim" "$1" "$2" 1500
    judge "$OUT/sim" sim judged
    echo "== control of the simulated cluster"
    patch -p1 -d "$SIM_TREE" <"$HERE/control.patch" || exit 2
    touch "$SIM_TREE/daemon/src/machine/reconciler.rs"
    sim_build "$OUT/sim-control-build.log"
    sim_run "$OUT/sim-control" "$3" "" 900
    judge "$OUT/sim-control" sim-control judged
    find "$OUT" -maxdepth 1 -name '*-build.log' -exec gzip -9 {} +
}

# ── the live cluster ────────────────────────────────────────────────────────────────────────────

export FIX_PREFIX=nca-con13 FIX_SUBNET=172.31.226
export FIX_WORK=$HOME/nca127/live-$FIX_PREFIX
cluster() { bash "$SHARED/cluster.sh" "$@"; }
PROXY_PID=""
down() {
    [ -z "$PROXY_PID" ] || sudo kill "$PROXY_PID" 2>/dev/null
    PROXY_PID=""
    cluster down >/dev/null 2>&1
}

live_part() { # NAME BINARY SEEDS
    local dir=$OUT/$1 m port
    mkdir -p "$dir"
    echo "$1 start $(date -u +%FT%TZ) $(uptime)" | tee "$dir/env.txt"
    echo "binary sha256 $(sha256sum "$2" | cut -d' ' -f1), $(stat -c %s "$2") bytes, $("$2" version 2>&1 | head -1)" |
        tee -a "$dir/env.txt"
    cluster machines 3 --binary "$2" 2>&1 | redact | tee -a "$dir/env.txt"
    cluster setup m1 </dev/null >"$dir/setup.log" 2>&1 || { redact <"$dir/setup.log"; echo "RESULT $1: setup failed"; status=1; down; return; }
    redact <"$dir/setup.log" >"$dir/setup.redacted" && mv "$dir/setup.redacted" "$dir/setup.log"
    for m in m2 m3; do
        cluster join "$m" --role controller </dev/null 2>&1 | redact >>"$dir/setup.log"
    done

    port=$(docker port "$FIX_PREFIX-registry" 5000/tcp | head -n 1)
    : >"$dir/attempts.jsonl"
    sudo sh -c "nohup python3 -I '$HERE/proxy.py' '$dir' '$FIX_PREFIX' m1,m2,m3 '$port' >'$dir/proxy.log' 2>&1 & echo \$! >'$dir/proxy.pid'"
    sleep 3
    PROXY_PID=$(cat "$dir/proxy.pid")
    grep -q '^proxy up' "$dir/proxy.log" || { cat "$dir/proxy.log"; echo "RESULT $1: no proxy"; status=1; down; return; }
    for m in m1 m2 m3; do
        # Read whole before writing: in one pipeline the writer would truncate the file first.
        local config
        config=$(cluster mx "$m" cat /etc/nca/config.json </dev/null |
            python3 -c 'import json,sys; c=json.load(sys.stdin); c["docker_socket"]="/run/nca-c013.sock"; print(json.dumps(c, indent=2))')
        [ -n "$config" ] || { echo "RESULT $1: no config on $m"; status=1; down; return; }
        printf '%s\n' "$config" | cluster mx "$m" sh -ec 'cat > /etc/nca/config.json'
        cluster mx "$m" systemctl restart nca </dev/null
        timeout 90 sh -c "until docker exec $FIX_PREFIX-$m test -S /run/nca/nca.sock; do sleep 1; done"
    done
    active() {
        cluster cli m1 machines |
            python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i) != 3 or any(x["state"] != "active" for x in i))' &&
            cluster cli m1 cluster status | python3 -c 'import json,sys; sys.exit(len(json.load(sys.stdin)["voter_ids"]) != 3)'
    }
    local end=$((SECONDS + 180))
    until active 2>/dev/null; do
        [ $SECONDS -lt $end ] || { echo "RESULT $1: the cluster did not form"; status=1; down; return; }
        sleep 3
    done
    sleep 15
    {
        echo "machine docker $(cluster mx m1 docker version --format '{{.Server.Version}}' </dev/null)"
        echo "machine runtimes $(cluster mx m1 docker info --format '{{range $k, $v := .Runtimes}}{{$k}} {{end}}' </dev/null)"
        echo "drive start $(date -u +%FT%TZ) $(uptime)"
    } | tee -a "$dir/env.txt"
    CON013_PART=$1 CON013_MACHINES=m1,m2,m3 CON013_SEEDS=$3 timeout -k 30 1200 python3 -B "$HERE/drive.py" "$dir" \
        >"$dir/drive.log" 2>&1
    echo "drive status $?" | tee -a "$dir/env.txt"
    echo "drive end $(date -u +%FT%TZ) $(uptime)" | tee -a "$dir/env.txt"
    redact <"$dir/drive.log" | tail -n 25 | cut -c1-300
    for m in m1 m2 m3; do
        cluster mx "$m" journalctl -u nca --no-pager -o short-precise </dev/null 2>&1 | redact >"$dir/journal-$m.log"
        echo "$m: $(grep -c "started only on Docker's network" "$dir/journal-$m.log") pods started only on Docker's network" |
            tee -a "$dir/env.txt"
    done
    down
    sudo chown -R "$(id -u):$(id -g)" "$dir"
    judge "$dir" "$1"
}

live_prepare() {
    # The fixture reads the free space of the laptop's Windows disk; a runner has none.
    [ -d /mnt/c ] || sudo mkdir -p /mnt/c
    command -v bc >/dev/null || sudo apt-get install -y -qq bc >/dev/null
    trap down EXIT
    BIN=$(cat "$HOME/nca123/rel/CURRENT")
    echo "product binary sha256 $(sha256sum "$BIN" | cut -d' ' -f1) (shipped: $SHIPPED)" | tee -a "$OUT/runner-$MODE.txt"
    echo "RESULT $(tail -1 "$OUT/runner-$MODE.txt")"
}

live_control_build() {
    local tree=$HOME/nca127/c013-tree-live start=$SECONDS
    tree "$tree"
    patch -p1 -d "$tree" <"$HERE/control.patch" || exit 2
    (cd "$tree/daemon" && CARGO_TARGET_DIR=$HOME/nca127/c013-release CARGO_PROFILE_RELEASE_LTO=false \
        CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16 cargo build --release --locked) >"$OUT/live-control-build.log" 2>&1 ||
        { tail -40 "$OUT/live-control-build.log"; echo "RESULT the control did not build"; exit 2; }
    CONTROL_BIN=$HOME/nca127/c013-release/release/nca
    echo "control build $((SECONDS - start)) s" | tee -a "$OUT/runner-$MODE.txt"
    gzip -9 "$OUT/live-control-build.log"
}

case $MODE in
sim) sim 1-50 101-110 1-10 ;;
live)
    live_prepare
    live_part live "$BIN" 1001
    echo "== control of the live cluster"
    live_control_build
    live_part live-control "$CONTROL_BIN" 1001
    ;;
shake)
    sim 9001 9101 9001
    rm -rf "$HOME/nca127/c013-target"
    live_prepare
    live_part shake "$BIN" 9002
    ;;
shake-live)
    live_prepare
    live_part shake "$BIN" 9002
    ;;
*) echo "sim, live, shake or shake-live" >&2; exit 2 ;;
esac
echo "end $(date -u +%FT%TZ) $(uptime)" | tee -a "$OUT/runner-$MODE.txt"
du -sh "$OUT"
exit $status
