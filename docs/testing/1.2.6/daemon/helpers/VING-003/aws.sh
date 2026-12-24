#!/usr/bin/env bash
# VING-003, a running 1.2.5 cluster moves from Caddy to our ingress by itself. EXPECTED.md says what counts.
# The product is the checked commit (1.2.6); the start is the release build of 1.2.5.
# minutes: 100
# timed: yes
# build: old 5deee38c9d8b1dcaa351215aa1e5163ee8bb3224
# build: skip docs/testing/1.2.6/daemon/helpers/VING-003/skip-check.patch
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROOT=$(cd "$here/../../../../../.." && pwd)
cd "$ROOT"
mkdir -p "$RECORD_OUT"

# The three programs of the check, with a Go of their own.
tools=$(mktemp -d)
curl -fsSL https://go.dev/dl/go1.27.5.linux-amd64.tar.gz | tar xz -C "$tools"
for p in pod load reach; do
    (cd "$here/$p" && CGO_ENABLED=0 GO111MODULE=off GOTOOLCHAIN=local GOCACHE="$tools/cache" "$tools/go/bin/go" build -o "$tools/$p-bin" .)
done
export POD=$tools/pod-bin LOAD=$tools/load-bin REACH=$tools/reach-bin UPD

# Signed test releases, as the update checks of 1.2.4 make them: this machine's own key in the place of
# the release key of each build. A is the start (1.2.5), B the move (1.2.6).
# shellcheck source=/dev/null
source docs/testing/1.2.4/daemon/helpers/shared/final/aws.sh
start=${NCA_BIN_old:?the build of 1.2.5} skip=${NCA_BIN_skip:?the build that skips the check}
own_key "$start" "$UPD/A"
"$UPD/A" version | grep -q '1\.2\.5' || { echo "the start is not 1.2.5: $("$UPD/A" version)"; exit 1; }
bash "$UPD_SHARED/releases.sh" sign "$UPD/A" 1.2.5 "$UPD/release-A" --updates-from
release_b() { # BINARY
    own_key "$1" "$UPD/B"
    "$UPD/B" version | grep -q '1\.2\.6' || { echo "the move is not to 1.2.6: $("$UPD/B" version)"; exit 1; }
    bash "$UPD_SHARED/releases.sh" sign "$UPD/B" 1.2.6 "$UPD/release-B" --updates-from 1.2.5
}
cluster() { bash "$here/run.sh" "$1" "$RECORD_OUT/$2" || echo "run $2 exit $?"; }

judged=()
if [ -n "${SMOKE:-}" ]; then
    # VING3SMOKE-1: every part of the check once, with the control build and short waits. It judges no
    # sentence of the product; its second cluster shows that the control fails (6).
    export STEADY=60 AFTER=30
    release_b "$skip"
    cluster product product
    cluster second control
    judged=("$RECORD_OUT/product" --control "$RECORD_OUT/control")
else
    release_b "$NCA_BIN"
    cluster product product
    cluster second second
    release_b "$skip"
    cluster second control
    judged=("$RECORD_OUT/product" "$RECORD_OUT/second" --control "$RECORD_OUT/control")
fi
code=0
python3 -I "$here/judge.py" "${judged[@]}" | tee "$RECORD_OUT/result.txt" || code=$?
# The load's event lines and the pods' logs are large; the judge has read them.
find "$RECORD_OUT" \( -name load.jsonl -o -name 'pods-*.log' \) -exec gzip {} +
cat "$RECORD_OUT/result.txt"
exit $code
