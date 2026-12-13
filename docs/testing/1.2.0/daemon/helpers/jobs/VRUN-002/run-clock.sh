#!/usr/bin/env bash
set -euo pipefail

root=$(git rev-parse --show-toplevel)
shim=$(mktemp --suffix=.so)
trap 'rm -f -- "$shim"' EXIT

# Use the existing lifecycle fixture's test-process-only UTC override.
cc -std=c11 -O2 -Wall -Wextra -Werror -fPIC -shared \
    "$root/docs/testing/1.2.0/daemon/helpers/lifecycle/clock.c" -o "$shim"
host=$(rustc -vV | sed -n 's/^host: //p')
runner="CARGO_TARGET_${host^^}_RUNNER"
runner=${runner//-/_}
env -- "$runner=env LD_PRELOAD=$shim" cargo test --manifest-path "$root/daemon/Cargo.toml" \
    --offline --locked --jobs "${NCA_CLOCK_BUILD_JOBS:-2}" --test v3_run_failover -- \
    --ignored --nocapture --test-threads=1 "$@"
