#!/usr/bin/env bash
# VUPD-001 on the commit that ships (982a4fc9). Usage: run.sh main|control
# Drives the shared fixture and records; analyze.py decides (see EXPECTED.md).
# Run from WSL with `bash -l`. The control needs ~/nca127/rel/f-u1/A-control (see EXPECTED.md).
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$HERE/../../../../../../.." && pwd)
S=$ROOT/docs/testing/1.2.4/daemon/helpers/shared/final
export FIX_PREFIX=${FIX_PREFIX:-nca-u1} FIX_SUBNET=${FIX_SUBNET:-172.31.201}
W=$HOME/nca127/live-$FIX_PREFIX
UPD=$HOME/nca127/rel/updF
MODE=${1:?usage: run.sh main|control}
case $MODE in
main) BIN=$UPD/A ;;
control) BIN=$HOME/nca127/rel/f-u1/A-control ;;
*) echo "mode is main or control" >&2; exit 2 ;;
esac
OUT=${OUT:-$ROOT/.run/out-$MODE}
rm -rf "$OUT"
mkdir -p "$OUT"
E=(--endpoint "https://$FIX_SUBNET.11:7400" --endpoint "https://$FIX_SUBNET.12:7400" --endpoint "https://$FIX_SUBNET.13:7400")

step() { printf '=== %s %s | %s\n' "$(date +%T)" "$*" "$(uptime)"; }
die() { step "ABORT: $*"; exit 1; }
cluster() { bash "$S/cluster.sh" "$@"; }
# What else runs on the laptop, at one moment (recorded, never judged).
laptop() {
    date; uptime; echo "clusters $("$HOME/nca127/bin/clusters")"
    echo "compile jobs:"; pgrep -af 'cargo|rustc' | cut -c1-160
    echo "containers:"; docker ps --format '{{.Names}}' | sort | tr '\n' ' '; echo
    echo "cpu of containers that are not ours:"
    docker stats --no-stream --format '{{.Name}} {{.CPUPerc}}' | grep -v "^$FIX_PREFIX-" | sort
}
sample_load() {
    while :; do
        echo "$(date +%s.%N) $(cut -d' ' -f1-3 /proc/loadavg) $(pgrep -xc rustc)"
        sleep 2
    done
}
src() { bash "$S/source.sh" "$@"; }

step "mode $MODE, binary $BIN"
grep -q '^982a4fc9' "$UPD/REF" || die "rel/updF/REF is not 982a4fc9"
(cd "$UPD" && sha256sum -c SHA256SUMS) >"$OUT/sha256-check.txt" 2>&1 || die "rel/updF does not match its SHA256SUMS"
{
    cat "$UPD/REF"
    sha256sum "$UPD/A" "$UPD/B" "$BIN"
    git -C "$ROOT" rev-parse HEAD
} | tee "$OUT/binaries.txt"

step "wait while 8 or more clusters are up"
for _ in $(seq 30); do
    [ "$("$HOME/nca127/bin/clusters")" -lt 8 ] && break
    sleep 60
done
"$HOME/nca127/bin/quiet" wait
laptop >"$OUT/laptop-up.txt" 2>&1
step up
cluster up --binary "$BIN" --manual >"$OUT/up.log" 2>&1 || { tail -30 "$OUT/up.log"; die "bring-up failed"; }
tail -12 "$OUT/up.log"
cp "$W/machines.tsv" "$OUT/machines.tsv"

step "app web"
cluster py setup-app --app web --replicas 4 >"$OUT/setup-app.txt" 2>&1 || { cat "$OUT/setup-app.txt"; die "setup-app failed"; }
cat "$OUT/setup-app.txt"

# Which controller takes the deploys, and which pod the pod client asks.
cluster leader >"$OUT/leader-at-setup.txt"
read -r L_NAME L_ID _ <"$OUT/leader-at-setup.txt"
F_LINE=$(awk -F'\t' -v l="$L_ID" '$3 == "controller" && $2 != l' "$OUT/machines.tsv" | sort -t"$(printf '\t')" -k2,2 | head -n 1)
F_ENDPOINT=$(printf '%s' "$F_LINE" | cut -f6)
M1_ID=$(awk -F'\t' '$1 == "m1" { print $2 }' "$OUT/machines.tsv")
POD_URL=$(python3 -I - "$OUT/setup-app.txt" "$M1_ID" <<'PY'
import json, sys
pods = [json.loads(l) for l in open(sys.argv[1]) if l.startswith('{"app"')]
other = sorted((p for p in pods if p["machine_id"] != sys.argv[2]), key=lambda p: p["slot"])[0]
address = other["addresses"][0]
if not isinstance(address, str):
    address = address.get("address") or address.get("ip")
address = address.split("/")[0]
print("http://%s%s/" % (address, "" if ":" in address else ":8080"))
PY
)
echo "leader at setup $L_NAME $L_ID; deploy endpoint $F_ENDPOINT ($(printf '%s' "$F_LINE" | cut -f1)); pod url $POD_URL" | tee "$OUT/targets.txt"
[ -n "$F_ENDPOINT" ] && [ -n "$POD_URL" ] || die "no target"

step "wait for quiet and load below 8"
"$HOME/nca127/bin/quiet" wait
for _ in $(seq 60); do
    awk '{ exit !($1 < 8) }' /proc/loadavg && break
    sleep 30
done
step "counted part starts"
uptime >"$OUT/uptime-start.txt"
laptop >"$OUT/laptop-start.txt" 2>&1
sample_load >"$OUT/load.tsv" &
SAMPLER=$!
trap 'kill "$SAMPLER" 2>/dev/null' EXIT
T0=$(date +%s)
echo "$T0" >"$OUT/t0.txt"
src rate 2000000

cluster load start timeline timeline "${E[@]}"
cluster load start route requests --url "http://$FIX_SUBNET.11/" --host web.test
cluster load start pod --netns m1 requests --url "$POD_URL"
cluster load start deploy deploy --endpoint "$F_ENDPOINT"
sleep 45

step "observe before"
bash "$S/observe.sh" "$OUT/before" --since "$T0" --app web | tee "$OUT/observe-before.txt"
src publish "$UPD/release-B"
cluster leader >"$OUT/leader-at-start.txt"
step "start (leader: $(cat "$OUT/leader-at-start.txt"))"
cluster py start >"$OUT/start.json" 2>&1
cat "$OUT/start.json"
sleep 30
# While it runs, from the command line (recorded, not judged).
cluster mx m4 nca update status </dev/null >"$OUT/cli-during.txt" 2>&1
cluster py wait --version 1.2.6 --timeout 600 "${E[@]}" >"$OUT/wait.txt" 2>&1
echo "rc=$?" >>"$OUT/wait.txt"
cat "$OUT/wait.txt"
step "update seen over"
sleep 30
cluster load stop >"$OUT/summaries.txt" 2>&1
cat "$OUT/summaries.txt"
uptime >"$OUT/uptime-end.txt"
kill "$SAMPLER" 2>/dev/null
laptop >"$OUT/laptop-end.txt" 2>&1
step "counted part ends"
for n in timeline route pod deploy; do cp "$W/out/$n.jsonl" "$W/out/$n.jsonl.summary.json" "$OUT/"; done

step "observe after"
bash "$S/observe.sh" "$OUT/after" --since "$T0" --app web | tee "$OUT/observe-after.txt"

if [ "$MODE" = main ]; then
    step "status by SDK and command line"
    cluster py status >"$OUT/sdk-after.json" 2>&1
    cluster cli m1 update status >"$OUT/cli-after.json" 2>&1
    cluster mx m1 nca update status </dev/null >"$OUT/cli-after.txt" 2>&1
    cat "$OUT/cli-after.txt"

    step "second start"
    cluster load start timeline2 timeline "${E[@]}"
    sleep 3
    cluster py start >"$OUT/start2.json" 2>&1
    cat "$OUT/start2.json"
    cluster mx m1 nca update </dev/null >"$OUT/cli-second.txt" 2>&1
    echo "rc=$?" >>"$OUT/cli-second.txt"
    cluster cli m1 update >"$OUT/cli-third.json" 2>&1
    cat "$OUT/cli-second.txt"
    sleep 20
    cluster load stop timeline2 >"$OUT/summary2.txt" 2>&1
    cp "$W/out/timeline2.jsonl" "$OUT/"
    cluster py status >"$OUT/sdk-after2.json" 2>&1
    bash "$S/observe.sh" "$OUT/after2" --since "$T0" --app web | tee "$OUT/observe-after2.txt"

    step "a daemon of version A tries to join"
    bash "$HERE/join_old.sh" "$UPD/A" "$OUT" 2>&1 | tee "$OUT/join-old.log"
fi

step down
src log >/dev/null
cp "$W/src/source/access.log" "$OUT/source-access.log"
cluster down | tee "$OUT/down.txt"
step "done $MODE"
