#!/usr/bin/env bash
# VING-003, a running 1.2.5 cluster moves from Caddy to our ingress by itself. EXPECTED.md says what counts.
# minutes: 50
# timed: yes
# To fill in once 1.2.6 exists (the product is then the checked commit, and the start is 1.2.5):
#   minutes: 100, and the two lines
#   build: old 361a196e64622b0004191610d63097677e32d4d5
#   build: skip docs/testing/1.2.6/daemon/helpers/VING-003/skip-check.patch
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$here/../../../../../.." && pwd)
cd "$ROOT"
mkdir -p "$RECORD_OUT"

# The two programs of the check, with a Go of their own.
tools=$(mktemp -d)
curl -fsSL https://go.dev/dl/go1.27.5.linux-amd64.tar.gz | tar xz -C "$tools"
for p in pod load; do
    (cd "$here/$p" && CGO_ENABLED=0 GO111MODULE=off GOTOOLCHAIN=local GOCACHE="$tools/cache" "$tools/go/bin/go" build -o "$tools/$p-bin" .)
done
export POD=$tools/pod-bin LOAD=$tools/load-bin UPD

# Signed test releases, as the update checks of 1.2.4 make them: this machine's own key in the place of
# the release key of each build. A is the start (1.2.5), B the move (1.2.6, once it exists).
# shellcheck source=/dev/null
source docs/testing/1.2.4/daemon/helpers/shared/final/aws.sh
own_key "${NCA_BIN_old:-$NCA_BIN}" "$UPD/A"
"$UPD/A" version | grep -q '1\.2\.5' || { echo "the start is not 1.2.5: $("$UPD/A" version)"; exit 1; }
bash "$UPD_SHARED/releases.sh" sign "$UPD/A" 1.2.5 "$UPD/release-A" --updates-from
if [ -n "${NCA_BIN_old:-}" ]; then
    own_key "$NCA_BIN" "$UPD/B"
    bash "$UPD_SHARED/releases.sh" sign "$UPD/B" 1.2.6 "$UPD/release-B" --updates-from 1.2.5
fi

bash "$here/run.sh" product "$RECORD_OUT/product" || echo "run product exit $?"
second=()
if [ -n "${NCA_BIN_old:-}" ]; then
    bash "$here/run.sh" second "$RECORD_OUT/second" || echo "run second exit $?"
    second=("$RECORD_OUT/second")
    if [ -n "${NCA_BIN_skip:-}" ]; then
        own_key "$NCA_BIN_skip" "$UPD/B"
        bash "$UPD_SHARED/releases.sh" sign "$UPD/B" 1.2.6 "$UPD/release-B" --updates-from 1.2.5
        bash "$here/run.sh" second "$RECORD_OUT/control" || echo "run control exit $?"
        second+=(--control "$RECORD_OUT/control")
    fi
fi
code=0
python3 -I "$here/judge.py" "$RECORD_OUT/product" "${second[@]}" | tee "$RECORD_OUT/result.txt" || code=$?
# The load's event lines are large; the judge has read them.
find "$RECORD_OUT" -name load.jsonl -exec gzip {} +
cat "$RECORD_OUT/result.txt"
exit $code
