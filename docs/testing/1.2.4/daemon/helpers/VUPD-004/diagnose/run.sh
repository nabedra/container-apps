#!/usr/bin/env bash
# VUPD-004, scenario (1) once more, on a GitHub runner (record.yml), to diagnose. EXPECTED.md beside this
# names every difference from the laptop run and what is recorded beyond the check.
#
#   run.sh check OUT   harness only: binaries, signatures, one cluster up, the recorders, down. No
#                      clients, no update: not the scenario.
#   run.sh s1 OUT      scenario (1), once.
#
# The scenario is the committed one: ../final/run.sh is sourced and its functions are called. Only what
# the runner forces and what records more is wrapped here.
#
# Run from the root of F's checkout with the workflow's patch input set to
# helpers/shared/final/patches/A.patch, so that daemon/target/release/nca is release A.
set -uo pipefail
MODE=${1:?usage: run.sh check|s1 OUT}
OUT=$(realpath -m "${2:?output directory}")
D=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
F_ROOT=$(cd "$D/../../../../../../.." && pwd)
FIXTURE=$F_ROOT/docs/testing/1.2.4/daemon/helpers/shared/final
A_SHA=3d4b1a357f370c47d35508926375092d27c846eb4c8f73162c91579a0bb894bc
# The laptop run: the start call came 337.16 s after its "clients started" mark (337.85 s after the
# first request of the route client).
WARMUP=337.2
[ -n "${GITHUB_ACTIONS:-}" ] || { echo "this is for a GitHub runner only"; exit 2; }
export RESULTS=$OUT/results
mkdir -p "$RESULTS"

die() { echo "diagnose: $*"; exit 1; }

# ── what the runner lacks of the laptop ──────────────────────────────────────────────────────────
mkdir -p "$HOME/nca127/bin" "$HOME/nca127/rel/updF/release-A" "$HOME/nca127/rel/f-u4/b1"
printf '#!/bin/sh\nexit 0\n' >"$HOME/nca127/bin/quiet"
printf '#!/bin/sh\ndocker ps --format "{{.Names}}" | grep -c -- "-m1$"\nexit 0\n' >"$HOME/nca127/bin/clusters"
chmod 755 "$HOME/nca127/bin/quiet" "$HOME/nca127/bin/clusters"
sudo mkdir -p /mnt/c
# The laptop's machines see no firmware directory, so no daemon there asks a cloud's metadata address.
export LIVE_RUN_EXTRA="--tmpfs /sys/devices/virtual/dmi/id:ro"

# ── the releases: A as the workflow built it, B1 as signed on the laptop ─────────────────────────
BIN=$F_ROOT/daemon/target/release/nca
{
    echo "checkout $(git -C "$F_ROOT" rev-parse HEAD)"
    echo "product diff against 982a4fc9 without the patch:"
    git -C "$F_ROOT" fetch -q --depth 1 origin 982a4fc91a42772c5fa132d4d274b8cabb553455 &&
        git -C "$F_ROOT" diff --stat 982a4fc9 HEAD -- daemon sdk scripts aws-handler && echo "(end)"
    echo "patched files:"
    git -C "$F_ROOT" diff --cached --stat
    sha256sum "$BIN"
    "$BIN" version
} 2>&1 | tee "$OUT/binaries.txt"
[ "$(sha256sum "$BIN" | cut -d' ' -f1)" = "$A_SHA" ] || die "the runner's A is not the fixture's A: stopped before any cluster"
install -m 755 "$BIN" "$HOME/nca127/rel/updF/A"
cp "$FIXTURE/prove/release-A/release.json" "$FIXTURE/prove/release-A/release.json.sig" "$HOME/nca127/rel/updF/release-A/"
install -m 644 "$BIN" "$HOME/nca127/rel/updF/release-A/nca-linux-amd64"
printf '#!/bin/sh\nexit 1\n' >"$HOME/nca127/rel/f-u4/dies"
cp "$D/b1/release.json" "$D/b1/release.json.sig" "$D/b1/nca-linux-amd64" "$HOME/nca127/rel/f-u4/b1/"
cmp "$HOME/nca127/rel/f-u4/dies" "$HOME/nca127/rel/f-u4/b1/nca-linux-amd64" || die "B1 is not the check's script"
for r in "$HOME/nca127/rel/updF/release-A" "$HOME/nca127/rel/f-u4/b1"; do
    base64 -d "$r/release.json.sig" >"$OUT/sig.bin"
    openssl pkeyutl -verify -rawin -pubin -inkey "$F_ROOT/daemon/release-keys/release-2026-12.pub.pem" \
        -in "$r/release.json" -sigfile "$OUT/sig.bin" || die "signature of $r does not verify with A's key"
    python3 -I - "$r" <<'PY' || die "release.json does not name the file beside it"
import hashlib, json, pathlib, sys
d = pathlib.Path(sys.argv[1])
m = json.loads((d / "release.json").read_text())
a = m["assets"]["linux-amd64"]
data = (d / a["name"]).read_bytes()
assert hashlib.sha256(data).hexdigest() == a["sha256"] and len(data) == a["size"]
print(d.name, "version", m["version"], "updates_from", m["updates_from"], a["name"], a["size"], a["sha256"])
PY
done 2>&1 | tee -a "$OUT/binaries.txt"
[ "${PIPESTATUS[0]}" = 0 ] || die "a release is not usable"
rm -f "$OUT/sig.bin"

{
    uptime
    nproc
    free -m
    uname -r
    df -h /
    echo "host firmware vendor: $(cat /sys/class/dmi/id/sys_vendor 2>/dev/null)"
    docker version --format 'docker {{.Server.Version}}'
    docker ps -a --format '{{.Names}} {{.Image}} {{.Status}}'
} >"$OUT/host.txt" 2>&1
cat "$OUT/host.txt"

# ── the committed check ──────────────────────────────────────────────────────────────────────────
set --
# shellcheck source=docs/testing/1.2.4/daemon/helpers/VUPD-004/final/run.sh
source "$D/../final/run.sh"

# No key and no email address may reach a file that is uploaded.
redact() {
    sed -E 's/nca_v1\.[A-Za-z0-9_.-]{16,}/[redacted]/g; s/nca_[a-z]*_?[0-9a-f]{12}_[A-Za-z0-9]{16}[A-Za-z0-9]*/[redacted]/g
        s/ncal_[A-Za-z0-9_-]{24,}/[redacted]/g; s/BEGIN [A-Z ]*PRIVATE KEY/[redacted]/g'
}

check_disk() { mark "runner: $(df -BG --output=avail / | tail -1 | tr -dc 0-9) GB free on / (there is no C:)"; }

PROBE=
probe_start() {
    local m name
    : >"$K/targets.txt"
    for m in $MACHINES; do
        name=$FIX_PREFIX-$m
        local mid mdir
        mid=$(docker inspect -f '{{.Id}}' "$name")
        mdir=$(sudo find /sys/fs/cgroup -type d -name "*$mid*" -prune | head -n 1)
        printf '%s machine %s\n' "$m" "$mdir" >>"$K/targets.txt"
        docker exec "$name" docker ps --no-trunc --format '{{.ID}} {{.Label "nca.alloc"}} {{.Names}}' |
            while read -r cid alloc cname; do
                [ -n "$cname" ] || { cname=$alloc; alloc=-; }
                printf '%s %s %s\n' "$m" "$([ "$alloc" = - ] && echo "$cname" || echo "$alloc")" \
                    "$(sudo find "$mdir" -type d -name "*$cid*" -prune </dev/null | head -n 1)" >>"$K/targets.txt"
            done
    done
    cat "$K/targets.txt"
    sudo python3 -I "$D/probe.py" "$K/targets.txt" "$K/probe.jsonl" >"$K/probe.log" 2>&1 </dev/null &
    PROBE=$!
}
probe_stop() {
    [ -z "$PROBE" ] || sudo pkill -f "probe.py $K/targets.txt" || true
    PROBE=
}

# Which cloud, if any, each machine can see.
firmware() {
    local m
    for m in $MACHINES; do
        C mx "$m" sh -c 'echo "$(hostname): entries in /sys/class/dmi/id $(ls -A /sys/class/dmi/id 2>/dev/null | wc -l), /sys/hypervisor/uuid $([ -e /sys/hypervisor/uuid ] && echo present || echo absent)"' </dev/null
    done >"$K/firmware.txt" 2>&1
    cat "$K/firmware.txt"
}

# Every machine's whole journal without kernel lines, and the logs of the containers that are no pods
# (the ingress proxy and its resolver). Lines that hold an email address are dropped.
journals() {
    local m
    mkdir -p "$K/journals"
    for m in $MACHINES; do
        C mx "$m" journalctl --no-pager -o short-iso-precise </dev/null 2>&1 |
            grep -av ' kernel: ' | grep -avE '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}' | redact |
            gzip -9 -n >"$K/journals/$m.journal.log.gz"
        C mx "$m" sh -c 'for c in $(docker ps -aq); do
                [ -z "$(docker inspect -f "{{index .Config.Labels \"nca.alloc\"}}" $c)" ] || continue
                echo "=== $(docker inspect -f "{{.Name}} {{.Config.Image}} {{.State.Status}} restarts={{.RestartCount}}" $c)"
                docker logs -t $c 2>&1 | tail -n 5000
            done' </dev/null 2>&1 |
            grep -avE '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}' | redact |
            gzip -9 -n >"$K/journals/$m.proxies.log.gz"
    done
}

COLLECT=0
eval "committed_$(declare -f C)"
C() {
    if [ "$1" = down ] && [ "$COLLECT" = 1 ]; then
        COLLECT=0
        probe_stop
        journals
    fi
    committed_C "$@"
}

eval "committed_$(declare -f abort)"
abort() {
    if [ "$COLLECT" = 1 ]; then
        probe_stop
        journals
    fi
    committed_abort "$@"
}

eval "committed_$(declare -f clients_start)"
clients_start() {
    firmware
    bash "$S/observe.sh" "$K/at-clients-start" --app web >"$K/observe.at-clients-start.log" 2>&1
    cat "$K/observe.at-clients-start.log"
    probe_start
    COLLECT=1
    committed_clients_start
}

eval "committed_$(declare -f wait_load)"
wait_load() {
    local started left
    started=$(awk '/ clients started/ { print $1; exit }' "$K/marks.txt")
    left=$(awk -v t="$started" -v s="$WARMUP" -v n="$(date +%s.%3N)" 'BEGIN { d = t + s - n; print (d > 0 ? d : 0) }')
    mark "holding the start call until $WARMUP s after 'clients started', the laptop run's warm-up ($left s from now)"
    sleep "$left"
    committed_wait_load
}

if [ "$MODE" = check ]; then
    bring_up check first
    firmware
    probe_start
    COLLECT=1
    sleep 16
    C cli m1 machines >"$K/machines.json" 2>&1
    C down >"$K/down.log" 2>&1
    tail -n 1 "$K/down.log"
    head -n 3 "$K/probe.jsonl"
    wc -l "$K/probe.jsonl" "$K/targets.txt"
    ls -l "$K/journals"
    zcat "$K/journals/m1.journal.log.gz" | grep -aciE 'metadata|cloud' || true
    zcat "$K/journals/m1.proxies.log.gz" | grep -a '^===' || true
    cat "$K/probe.log"
elif [ "$MODE" = s1 ]; then
    (s1)
    rc=$?
    K=$RESULTS/s1
    echo "scenario (1) ended, exit $rc"
else
    die "unknown mode $MODE"
fi

# A key in any file would make the workflow refuse the whole upload: take such strings out first.
sudo pkill -f 'VUPD-004/diagnose/probe.py' || true
sudo chown -R "$(id -u):$(id -g)" "$OUT"
grep -rlaE 'nca_v1\.[A-Za-z0-9_-]{16}|nca_[a-z]*_?[0-9a-f]{12}_[A-Za-z0-9]{16}|ncal_[A-Za-z0-9_-]{24}|BEGIN [A-Z ]*PRIVATE KEY' "$OUT" |
    while read -r f; do
        echo "redacting a key-like string in ${f#"$OUT"/}"
        redact <"$f" >"$f.redacted" && mv "$f.redacted" "$f"
    done

if [ "$MODE" = s1 ]; then
    python3 -I "$D/../analyze.py" "$K" 2>&1 | tee "$OUT/analysis.s1.txt"
    python3 -I "$D/../final/loads.py" "$K" 2>&1 | tee "$OUT/loads.txt"
fi
find "$OUT" -type f \( -name '*.jsonl' -o -name '*.sample.log' \) -exec gzip -9 -n {} +
du -sh "$OUT"
exit "${rc:-0}"
