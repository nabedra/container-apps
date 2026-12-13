#!/usr/bin/env bash
set -euo pipefail

root=$(git rev-parse --show-toplevel)
helper="$root/docs/testing/1.2.0/daemon/helpers/resource_management/VPOD-004"
shim=$(mktemp --suffix=.so)
trap 'rm -f -- "$shim"' EXIT

cc -std=c11 -O2 -Wall -Wextra -Werror -fPIC -shared "$helper/clock.c" -o "$shim"
host=$(rustc -vV | sed -n 's/^host: //p')
runner="CARGO_TARGET_${host^^}_RUNNER"
runner=${runner//-/_}
manifest="${NCA_VPOD_MANIFEST:-$root/daemon/Cargo.toml}"
# The checkout path can contain spaces. A small runner in /tmp keeps Cargo's
# whitespace-separated runner argument and the fixture directory independent.
run=$(mktemp)
trap 'rm -f -- "$run" "$shim"' EXIT
cp -- "$helper/test-exec.sh" "$run"
env -- "$runner=bash $run $shim" cargo test --manifest-path "$manifest" \
    --offline --locked --jobs "${NCA_VPOD_BUILD_JOBS:-2}" --test v3_scale_meter -- \
    --ignored --nocapture --test-threads=1 "$@"
