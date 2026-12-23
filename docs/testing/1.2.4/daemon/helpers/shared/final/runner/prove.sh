#!/usr/bin/env bash
# The fixture shown working once on a GitHub runner (record.yml): 3 controllers and 2 workers on A,
# the clients of VUPD-001 running, B published, updates.start(), wait, collect, tear down. It is not
# a record's check: it records and judges nothing.
#
#   prove.sh OUT
#
# A and B are built again here (the same bytes as in ~/nca127/rel/updF); their signed release.json
# files were made on the laptop and are in ../prove/, because the private key never leaves it.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
F=$(dirname "$HERE")
mkdir -p "$1"
OUT=$(realpath "$1")
export FIX_PREFIX=nca-uf FIX_SUBNET=172.31.230 FIX_UPD=$HOME/nca127/rel/updF
W=$HOME/nca127/live-$FIX_PREFIX
E=(--endpoint "https://$FIX_SUBNET.11:7400" --endpoint "https://$FIX_SUBNET.12:7400" --endpoint "https://$FIX_SUBNET.13:7400")
step() { printf '=== %s %s | %s\n' "$(date +%T)" "$*" "$(uptime)"; }
cluster() { bash "$F/cluster.sh" "$@"; }
src() { bash "$F/source.sh" "$@"; }

step "build A and B"
bash "$HERE/build.sh" "$FIX_UPD" A B
(cd "$FIX_UPD" && sha256sum -c "$F/prove/SHA256SUMS")
for v in A B; do
    mkdir -p "$FIX_UPD/release-$v"
    cp "$F/prove/release-$v/release.json" "$F/prove/release-$v/release.json.sig" "$FIX_UPD/release-$v/"
    install -m 644 "$FIX_UPD/$v" "$FIX_UPD/release-$v/nca-linux-amd64"
done

step up
cluster up --binary "$FIX_UPD/A" --manual >"$OUT/up.log" 2>&1 || { cat "$OUT/up.log"; tail -30 "$W/fixture.log"; exit 1; }
cat "$OUT/up.log"
cp "$W/machines.tsv" "$OUT/"
cluster py setup-app --app web --replicas 4 >"$OUT/setup-app.txt" 2>&1
cat "$OUT/setup-app.txt"

# The endpoint of the deploy client and the pod of the pod client, chosen as VUPD-001 chooses them.
read -r L_NAME L_ID _ < <(cluster leader)
F_ENDPOINT=$(awk -F'\t' -v l="$L_ID" '$3 == "controller" && $2 != l' "$OUT/machines.tsv" | sort -t"$(printf '\t')" -k2,2 | head -n 1 | cut -f6)
M1_ID=$(awk -F'\t' '$1 == "m1" { print $2 }' "$OUT/machines.tsv")
POD_URL=$(python3 -I - "$OUT/setup-app.txt" "$M1_ID" <<'PY'
import json, sys
pods = [json.loads(l) for l in open(sys.argv[1]) if l.startswith('{"app"')]
other = sorted((p for p in pods if p["machine_id"] != sys.argv[2]), key=lambda p: p["slot"])[0]
address = other["addresses"][0].split("/")[0]
print("http://%s%s/" % (address, "" if ":" in address else ":8080"))
PY
)
echo "leader $L_NAME $L_ID; deploy endpoint $F_ENDPOINT; pod url $POD_URL" | tee "$OUT/targets.txt"

T0=$(date +%s)
src rate 2000000
cluster load start timeline timeline "${E[@]}"
cluster load start route requests --url "http://$FIX_SUBNET.11/" --host web.test
cluster load start pod --netns m1 requests --url "$POD_URL"
cluster load start deploy deploy --endpoint "$F_ENDPOINT"
sleep 45
step "observe before"
bash "$F/observe.sh" "$OUT/before" --since "$T0" --app web

src publish "$FIX_UPD/release-B"
step "start"
rc=0
cluster py start >"$OUT/start.json" 2>&1 || rc=$?
cat "$OUT/start.json"
sleep 30
cluster mx m4 nca update status </dev/null >"$OUT/cli-during.txt" 2>&1 || true
cat "$OUT/cli-during.txt"
cluster py wait --version 1.2.6 --timeout 600 "${E[@]}" >"$OUT/wait.txt" 2>&1 || rc=$?
cat "$OUT/wait.txt"
step "wait ended, rc $rc"
sleep 30
cluster load stop >"$OUT/summaries.txt" 2>&1 || true
cat "$OUT/summaries.txt"
cp "$W"/out/*.jsonl "$OUT/"
step "observe after"
bash "$F/observe.sh" "$OUT/after" --since "$T0" --app web || true
cluster py status >"$OUT/status-after.json" 2>&1 || true
cat "$OUT/status-after.json"
cp "$W/src/source/access.log" "$OUT/source-access.log"
step down
cluster down
gzip -9 -n "$OUT"/*.jsonl
step "done, rc $rc"
exit "$rc"
