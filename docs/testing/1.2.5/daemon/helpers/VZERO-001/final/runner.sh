#!/usr/bin/env bash
# VZERO-001, final round, on a GitHub-hosted runner through .github/workflows/record.yml.
#   runner.sh OUT     the whole committed check (vzero.py, its control included) on the release binary
#                     the workflow built
#   runner.sh OUT --only-ready    the one rerun of the 50-request step (EXPECTED.md, "The rerun")
# It records the runner, the commit and the binary, and samples the pods' CPU cap and throttling beside
# the check. The check is vzero.py; EXPECTED.md says what is expected.
#
#   gh workflow run record.yml --ref final/VZERO-001 -f record=VZERO-001 -f ref=final/VZERO-001 \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/VZERO-001/final/runner.sh "$RECORD_OUT"'
set -uo pipefail
OUT=${1:?output directory}
shift
ARGS=("$@")
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner" >&2; exit 2; }
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
PRODUCT=982a4fc91a42772c5fa132d4d274b8cabb553455
# The shipping build (FINAL-NOTES): two runner builds of the same files gave these bytes.
SHIPPING=93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd
export PYTHONDONTWRITEBYTECODE=1 LIVE_PREFIX=nca-vzero LIVE_SUBNET_PREFIX=172.31.246
mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd)
BIN=$(cat "$HOME/nca123/rel/CURRENT")
SHA=$(sha256sum "$BIN" | cut -d' ' -f1)

{
    echo "start $(date -u +%FT%TZ) $(uptime)"
    echo "run ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
    grep PRETTY_NAME /etc/os-release
    echo "kernel $(uname -r) $(uname -m), $(nproc) CPUs, $(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo) MiB"
    docker version --format 'docker {{.Server.Version}}'
    python3 --version
    echo "AppArmor on the host: $(sudo grep -s '^wg ' /sys/kernel/security/apparmor/profiles || echo 'no wg profile')"
    echo "commit of the checkout $(git -C "$ROOT" rev-parse HEAD)"
    git -C "$ROOT" fetch -q --depth=1 origin "$PRODUCT"
    echo "files of daemon sdk scripts aws-handler that differ from $PRODUCT: $(git -C "$ROOT" diff --name-only "$PRODUCT" HEAD -- daemon sdk scripts aws-handler | wc -l)"
    echo "binary under this run: sha256 $SHA, $(stat -c %s "$BIN") bytes, $("$BIN" version 2>&1)"
    [ "$SHA" = "$SHIPPING" ] && echo "binary equals the shipping build: yes" || echo "binary equals the shipping build: no"
} 2>&1 | tee "$OUT/runner.txt"
echo "RESULT binary sha256 $SHA"

# Every 5 s, from the machine's side (nothing runs inside a pod): each pod container's CPU cap and its
# cgroup's throttling counters. Written outside OUT while the check runs: the check reads every file there.
RAW=$(mktemp)
observe() {
    local m
    while :; do
        for m in m1 m2 m3; do
            timeout 20 docker exec "$LIVE_PREFIX-$m" sh -c '
                for c in $(docker ps -q --filter label=nca.alloc); do
                    p=$(docker inspect -f "{{.State.Pid}}" "$c")
                    a=$(docker inspect -f "{{index .Config.Labels \"nca.alloc\"}}" "$c")
                    g=/sys/fs/cgroup$(cut -d: -f3 "/proc/$p/cgroup")
                    echo "$c $a cpu.max=$(tr " " / <"$g/cpu.max") $(grep -E "^(nr_periods|nr_throttled|throttled_usec) " "$g/cpu.stat" | tr "\n" " ")"
                done' 2>/dev/null </dev/null | sed "s/^/$(date -u +%H:%M:%S) $m /"
        done
        sleep 5
    done >>"$RAW"
}
observe &
OBSERVER=$!

python3 -B "$HERE/vzero.py" "$BIN" "$OUT" "${ARGS[@]}"
rc=$?

kill "$OBSERVER" 2>/dev/null
wait "$OBSERVER" 2>/dev/null
# One line per container: the last sample of its cumulative counters.
awk '/cpu.max=/ { last[$2 " " $3 " " $4] = $0; first[$2 " " $3 " " $4] = first[$2 " " $3 " " $4] ? first[$2 " " $3 " " $4] : $1; n[$2 " " $3 " " $4]++ }
     END { for (k in last) print "first_seen " first[k], "samples " n[k], "last " last[k] }' "$RAW" | sort >"$OUT/pod-cpu-summary.txt"
gzip -c "$RAW" >"$OUT/pod-cpu-samples-all.txt.gz"
rm -f "$RAW"
echo "RESULT pod containers sampled: $(wc -l <"$OUT/pod-cpu-summary.txt")"

{
    echo "check exit status $rc"
    echo "left with the prefix $LIVE_PREFIX: $({ docker ps -a --format '{{.Names}}'; docker volume ls -q; docker network ls --format '{{.Name}}'; } | grep -c "^$LIVE_PREFIX-")"
    echo "end $(date -u +%FT%TZ) $(uptime)"
} 2>&1 | tee -a "$OUT/runner.txt"
exit "$rc"
