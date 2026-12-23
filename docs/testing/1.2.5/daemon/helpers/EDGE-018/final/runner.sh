#!/usr/bin/env bash
# EDGE-018 on a GitHub-hosted runner through .github/workflows/record.yml: the committed check of
# docs/testing/1.2.2-backlog/helpers/EDGE-018/ (unchanged), its control on a fresh cluster and its offline
# control, on a cluster of the 1.2.5 fixture. EXPECTED.md says what differs and what is expected.
#
#   gh workflow run record.yml --ref final/EDGE-018 -f record=EDGE-018 -f ref=final/EDGE-018 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/EDGE-018/final/runner.sh "$RECORD_OUT"'
set -uo pipefail
OUT=${1:?output directory}
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner" >&2; exit 2; }
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
SHARED=$ROOT/docs/testing/1.2.5/daemon/helpers/shared
CHECK=$ROOT/docs/testing/1.2.2-backlog/helpers/EDGE-018
PRODUCT=982a4fc91a42772c5fa132d4d274b8cabb553455
mkdir -p "$OUT" "$HOME/nca127"
OUT=$(cd "$OUT" && pwd)
export PYTHONDONTWRITEBYTECODE=1 FIX_PREFIX=nca-e18 FIX_SUBNET=172.31.218 FIX_CPUS=2 FIX_MEMORY=3g
export FIX_WORK=$HOME/nca127/live-$FIX_PREFIX
# What the committed run.sh, collect.py and live.py read.
export LIVE_PREFIX=$FIX_PREFIX LIVE_SUBNET_PREFIX=$FIX_SUBNET LIVE_WORK=$FIX_WORK LIVE_CLONE=t14
BIN=$(cat "$HOME/nca123/rel/CURRENT")
export NCA_BIN=$BIN

# The fixture reads the free space of the laptop's Windows disk; a runner has none.
[ -d /mnt/c ] || sudo mkdir -p /mnt/c
command -v bc >/dev/null || sudo apt-get install -y -qq bc >/dev/null

now() { date -u +%FT%T.%3NZ; }
{
    echo "start $(now) $(uptime)"
    echo "run ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    docker version --format 'docker {{.Server.Version}}'
    python3 --version
    echo "commit of the checkout $(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    echo "files outside docs/ that differ from $PRODUCT: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD -- . ':!docs' | wc -l)"
    echo "binary: sha256 $(sha256sum "$BIN" | cut -d' ' -f1), $(stat -c %s "$BIN") bytes, $("$BIN" version 2>&1)"
    echo "sdk used by run.sh: $(readlink -f "$HOME/nca123/$LIVE_CLONE/sdk/python/src")"
} 2>&1 | tee "$OUT/runner.txt"

cl() { bash "$SHARED/cluster.sh" "$@"; }

active() {
    cl cli m1 machines |
        python3 -c 'import json,sys; i=json.load(sys.stdin)["items"]; sys.exit(len(i) != 4 or any(m["state"] != "active" for m in i))' &&
        cl cli m1 cluster status | python3 "$ROOT/scripts/live/lj.py" len voter_ids | grep -qx 3
}

bring_up() {
    cl machines 4 --binary "$BIN" || return 1
    cl setup m1 </dev/null || return 1
    cl join m2 --peer m1 --role controller -- --ingress || return 1
    cl join m3 --peer m2 --role worker || return 1
    cl join m4 --peer m2 --role controller || return 1
    local i m
    for i in $(seq 60); do
        active && break
        [ "$i" -lt 60 ] || { echo "the cluster did not form" >&2; return 1; }
        sleep 3
    done
    for m in m1 m2 m3 m4; do
        cl mx "$m" iptables -P FORWARD DROP </dev/null || return 1
        echo "$m: FORWARD $(cl mx "$m" iptables -S FORWARD </dev/null | head -1); nca sha256 $(cl mx "$m" sha256sum /usr/local/bin/nca </dev/null | cut -d' ' -f1)"
    done
    cl endpoints
    cl cli m1 cluster status
}

# The pods of the run: their CPU cap and how often they were throttled.
pods_cpu() {
    local m id alloc
    for m in m1 m2 m3 m4; do
        cl mx "$m" docker ps --filter label=nca.alloc --format '{{.ID}} {{.Label "nca.alloc"}}' </dev/null |
            while read -r id alloc; do
                echo "$m $alloc cpu.max $(cl mx "$m" docker exec "$id" cat /sys/fs/cgroup/cpu.max </dev/null)," \
                    "$(cl mx "$m" docker exec "$id" grep -E '^(nr_periods|nr_throttled|throttled_usec)' /sys/fs/cgroup/cpu.stat </dev/null | tr '\n' ' ')"
            done
    done
}

# Beside the committed check: the names asked from a machine's own network (NCA's resolver answers that
# from its whole table), and the time of the route's answer for the app `fz`.
probe() {
    local m id ns="" at="" name i
    for m in m1 m2 m3 m4; do
        id=$(cl mx "$m" docker ps -q --filter label=nca.alloc=cl/main/0 </dev/null)
        [ -n "$id" ] || continue
        at=$m
        ns=$(cl mx "$m" docker exec "$id" cat /etc/resolv.conf </dev/null | awk '/^nameserver/ {print $2; exit}')
    done
    echo "asked on $at, of the resolver the pod of cl uses: $ns"
    for name in db.internal fz.internal; do
        echo "--- $(now) nslookup -type=A $name $ns"
        cl mx "$at" docker run --rm --pull never --network host "$FIX_SUBNET.29:5000/live/busybox:stable" \
            nslookup -type=A "$name" "$ns" </dev/null 2>&1
        echo "exit $?"
    done
    for m in m1 m2; do
        for i in 1 2 3; do
            echo "$(now) route fresh.edge018.test on $m: $(cl mx "$m" curl -sS -o /dev/null -m 8 \
                -w 'HTTP %{http_code} after %{time_total} s' -H 'Host: fresh.edge018.test' \
                "http://$(cl ip "$m")/" </dev/null 2>&1)"
        done
    done
}

keep_logs() { # directory
    local m
    for m in m1 m2 m3 m4; do
        cl mx "$m" journalctl -u nca --no-pager -o short-precise </dev/null 2>&1 |
            sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g' |
            gzip >"$1/journal-$m.log.gz"
    done
    sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g' "$FIX_WORK/fixture.log" \
        >"$1/fixture.log"
}

one_run() { # directory [control]
    local dir=$1 control=${2:-}
    mkdir -p "$dir"
    echo "=== $(basename "$dir"): bring-up $(now) $(uptime)"
    bring_up 2>&1 | tee "$dir/bring-up.log"
    [ "${PIPESTATUS[0]}" = 0 ] || { keep_logs "$dir"; return 1; }
    echo "=== $(basename "$dir"): check $(now) $(uptime)"
    EDGE018_CONTROL=$control bash "$CHECK/run.sh" "$dir"
    echo "=== $(basename "$dir"): record reading"
    python3 "$HERE/record_reading.py" "$dir" 2>&1 | tee "$dir/record_reading.log"
    echo "record_reading status ${PIPESTATUS[0]}" | tee -a "$dir/record_reading.log"
    echo "=== $(basename "$dir"): probe $(now)"
    probe 2>&1 | tee "$dir/probe.log"
    pods_cpu 2>&1 | tee "$dir/pods-cpu.log"
    keep_logs "$dir"
    echo "=== $(basename "$dir"): end $(now) $(uptime)"
}

stop() {
    cl down 2>&1 | tee -a "$OUT/runner.txt"
    echo "end $(now) $(uptime)" | tee -a "$OUT/runner.txt"
}
trap stop EXIT

one_run "$OUT/product" || exit 1
cl down || exit 1

one_run "$OUT/control-scale1" scale1 || exit 1
# check.sh reads "<step> exit <n>" lines in .txt files as a failed check; the control is meant to fail.
mv "$OUT/control-scale1/uptime.txt" "$OUT/control-scale1/uptime.log"

mkdir -p "$OUT/control-swap"
cp "$OUT/product/raw.json" "$OUT/control-swap/raw.json"
python3 "$CHECK/analyze.py" "$OUT/control-swap" --swap-markers 2>&1 | tee "$OUT/control-swap/analyze.log"
echo "analyze status ${PIPESTATUS[0]}" | tee -a "$OUT/control-swap/analyze.log"
rm "$OUT/control-swap/raw.json"

gzip -9 "$OUT/product/raw.json" "$OUT/control-scale1/raw.json"
for d in product control-scale1 control-swap; do
    echo "RESULT $d: $(tail -n 1 <(grep -a 'checks pass' "$OUT/$d/analyze.log"))"
    grep -a '^FAIL ' "$OUT/$d/analyze.log" | sed "s/^/RESULT $d: /"
done
for d in product control-scale1; do
    grep -a -E '^(PASS|FAIL) record reading' "$OUT/$d/record_reading.log" | sed "s/^/RESULT $d: /"
done
