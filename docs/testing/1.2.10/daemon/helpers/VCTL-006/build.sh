#!/usr/bin/env bash
# Existing local-only metadata, subnet and block-device hooks.
set -euo pipefail
root=$(git rev-parse --show-toplevel)
cd "$root/daemon"
export CARGO_PROFILE_DEV_DEBUG=0
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$root/daemon/target}"
export NCA_AWS_IMAGE=172.31.186.29:5000/vctl006/busybox@sha256:b7f3d86d6e84fc17718c48bcde1450807faa2d56704205c697b4bd5df7b9e29f
nice -n 15 cargo build --offline --locked --features integration-faults -j 3
cp "$CARGO_TARGET_DIR/debug/nca" "$root/nca-fixture"
sha256sum "$root/nca-fixture"
