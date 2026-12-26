#!/bin/bash
# In an isolated, clean Linux checkout, before loading any runner credentials.
# Pass a new private directory on the Linux filesystem for the resulting bundle.
set -euo pipefail
umask 077
cd "$(git rev-parse --show-toplevel)"
test -z "$(git status --porcelain --untracked-files=all --ignored -- aws-handler sdk/python/src .cargo)"
mkdir -m 700 "$1"
out=$(realpath "$1")
docker buildx build --platform linux/amd64 --provenance=false --sbom=false \
    --output="type=oci,dest=$out/aws.tar" -f aws-handler/Dockerfile .
tar xf "$out/aws.tar" -C "$out"
digest=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["manifests"][0]["digest"])' "$out/index.json")
export NCA_AWS_IMAGE="127.0.0.1:39101/nca-aws@$digest"
(cd daemon && nice -n 15 cargo build --release --locked -j 4)
python3 scripts/aws/installer_image.py "$out"
