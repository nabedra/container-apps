#!/usr/bin/env bash
# record.yml command. Run the existing Docker scenario, integration pair and
# readiness control once, retaining only observations in the public artifact.
set -euo pipefail
base=docs/testing/1.2.5/daemon/helpers/VUSE-001/final
out=${RECORD_OUT:?}
raw=$(mktemp -d "${RUNNER_TEMP:?}/vuse-record.XXXXXX")
git apply --check docs/testing/1.2.3/daemon/helpers/VUSE-001/meter-at-readiness.patch
# scripts/live/lib.sh no longer supplies Caddy or CoreDNS.
sed -i 's/^LIVE_IMAGES=.*/LIVE_IMAGES=("$WORKLOAD_IMAGE")/' "$base/run.sh"
# Drop the older release comparison. Keep the actual commit and binary digest.
sed -i -e 's/^F=.*/F=$(git rev-parse HEAD)/' -e '/^SHIPPING=/d' \
    -e 's/; equals the shipping binary.*/" |/' "$base/runner.sh"
export CARGO_PROFILE_TEST_DEBUG=0
rc=0
bash "$base/runner.sh" "$raw" >"$raw/console.log" 2>&1 || rc=$?
cd "$raw"
for f in runner.txt status.txt live/{environment.txt,analysis.txt,results.json} \
         {tests,control}/{run.log,binary.txt} control/patch.txt; do
    if test -f "$f"; then
        mkdir -p "$out/$(dirname "$f")"
        sed -E '/OBS  the batch deploy answered/d; /[[:alnum:]]+@[[:alnum:]]+\./d' "$f" >"$out/$f"
    fi
done
grep -E '^(error|STEP FAILED|DRIVER ERROR|[[:alnum:]]+(Error|Exception):|RESULT |== )' console.log |
    cut -c1-400 >"$out/diagnostics.log" || true
cat "$out/status.txt"
grep -qx 'control test exit status: 101' "$out/status.txt"
exit "$rc"
