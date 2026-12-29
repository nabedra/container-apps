#!/usr/bin/env bash
# Build the same asset for a local signed source and for a GitHub release.
# bash scripts/release/sandbox.sh DIST
# python3 scripts/release/sign_release.py DIST --version VERSION --key FILE \
#   --sandbox-image REPOSITORY@sha256:DIGEST
set -euo pipefail
out=${1:?supply the release directory}
mkdir -p "$out"
out=$(realpath "$out")
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$(dirname "$0")/../.."
bash scripts/sandbox/build-runtime "$work"
tar --format=ustar --owner=0 --group=0 --numeric-owner --mtime=@0 -C "$work" \
    -cf - cloud-hypervisor ch-remote vmlinux tools.ext4 NOTICE \
    | zstd -q -T2 -o "$work/nca-sandbox-x86_64.tar.zst"
mv "$work/nca-sandbox-x86_64.tar.zst" "$out/"
