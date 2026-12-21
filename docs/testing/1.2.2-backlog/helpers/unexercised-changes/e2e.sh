#!/usr/bin/env bash
# PYCMP-005's e2e.py (29 checks, 87 public calls) once, with the SDK of this clone on python3 (3.14), against the cluster of cluster.sh.
# Adaptation: e2e.py's check E00 wants the package in site-packages of the interpreter's prefix, so the package tree of the
# clone is copied (cp -rL, files only) into the site-packages of a new venv outside the clone; no wheel is built (the
# build needs the network). The key goes only into the environment of the child; the log passes PYCMP-005's redact.py.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/env.sh"
H="$UC_REPO/docs/testing/1.2.2-backlog/helpers"
S=$LIVE_SUBNET_PREFIX
W=$HOME/nca123/p5work-chk
cd "$UC_REPO"
rm -rf "$W"; mkdir -p "$UC_OUT/e2e" "$W/neutral" "$W/scratch"
python3 -m venv "$W/venv"
SP=$("$W/venv/bin/python" -c 'import sysconfig;print(sysconfig.get_paths()["purelib"])')
cp -rL "$UC_REPO/sdk/python/src/nabedra_container_apps" "$SP/"
find "$SP/nabedra_container_apps" -name __pycache__ -prune -exec rm -rf {} +
( cd "$UC_REPO/sdk/python/src/nabedra_container_apps" && find . -name '*.py' | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -c1-16 ) | sed 's/^/package tree hash (sorted per-file sha256 list): /' >"$UC_OUT/e2e/uptime.txt"
export NCA_ENDPOINT=https://$S.12:7400 NCA_API_KEY=$(cat "$UC_WORK/api_key") NCA_FIXTURE_IMAGE=$S.29:5000/live/busybox:stable
export PYCMP5_EXPECTED="$H/PYCOR-012/expected.txt" PYCMP5_WORK="$W/scratch"
echo "uptime start: $(uptime)" >>"$UC_OUT/e2e/uptime.txt"
( cd "$W/neutral" && timeout 1500 "$W/venv/bin/python" -I -B "$H/PYCMP-005/e2e.py" --out "$UC_OUT/e2e/e2e-3.14.json" ) 2>&1 | python3 "$H/PYCMP-005/redact.py" >"$UC_OUT/e2e/e2e-3.14.log"
echo "e2e exit ${PIPESTATUS[0]}" | tee -a "$UC_OUT/e2e/uptime.txt"
echo "uptime end: $(uptime)" >>"$UC_OUT/e2e/uptime.txt"
grep -E "^(CHECK .* FAIL|COVERAGE|SUMMARY)" "$UC_OUT/e2e/e2e-3.14.log" | cut -c1-400
head -3 "$UC_OUT/e2e/e2e-3.14.log" | cut -c1-300
rm -rf "$W"
