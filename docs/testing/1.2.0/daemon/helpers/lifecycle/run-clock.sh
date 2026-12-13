#!/usr/bin/env bash
set -euo pipefail

root=$(git rev-parse --show-toplevel)
helper="$root/docs/testing/1.2.0/daemon/helpers/lifecycle"
shim=$(mktemp --suffix=.so)
trap 'rm -f -- "$shim"' EXIT

cc -std=c11 -O2 -Wall -Wextra -Werror -fPIC -shared "$helper/clock.c" -o "$shim"
host=$(rustc -vV | sed -n 's/^host: //p')
runner="CARGO_TARGET_${host^^}_RUNNER"
runner=${runner//-/_}
manifest="${NCA_CLOCK_MANIFEST:-$root/daemon/Cargo.toml}"
env -- "$runner=env LD_PRELOAD=$shim" cargo test --manifest-path "$manifest" \
    --offline --locked --jobs "${NCA_CLOCK_BUILD_JOBS:-2}" --test v3_activation -- \
    --ignored --nocapture --test-threads=1 "$@"
