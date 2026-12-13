#!/usr/bin/env bash
set -euo pipefail

root=$(git rev-parse --show-toplevel)
shim=$(mktemp --suffix=.so)
trap 'rm -f -- "$shim"' EXIT
cc -std=c11 -O2 -Wall -Wextra -Werror -fPIC -shared \
    "$root/docs/testing/1.2.0/daemon/helpers/lifecycle/clock.c" -o "$shim"

if [[ -n ${VVOL003_TEST_BINARY:-} ]]; then
    env LD_PRELOAD="$shim" "$VVOL003_TEST_BINARY" --ignored --nocapture --test-threads=1 "$@"
    exit
fi

host=$(rustc -vV | sed -n 's/^host: //p')
runner="CARGO_TARGET_${host^^}_RUNNER"
runner=${runner//-/_}
env -- "$runner=env LD_PRELOAD=$shim" cargo test \
    --manifest-path "$root/daemon/Cargo.toml" --offline --locked --jobs 2 \
    --features integration-faults --test v3_volume_callbacks -- \
    --ignored --nocapture --test-threads=1 "$@"
