#!/bin/bash
# build.sh OUTPUT_DIR. Builds like the release workflow: first the image of the AWS helpers from this commit, then
# the programs with its digest in NCA_AWS_IMAGE. The registry is on this machine. Nothing is published.
# Needs docker with buildx, the image registry:2.8.3 and python3-venv.
set -euo pipefail
out=$(realpath -m "$1")
root=$(git rev-parse --show-toplevel)
here=$(realpath "$(dirname "$0")")
daemon=$(realpath "$here/../../../../daemon/helpers")
mkdir -p "$out"

for _ in {1..600}; do
    if docker image inspect registry:2.8.3 >/dev/null 2>&1; then break; fi
    sleep 1
done
address=127.0.0.1:5011
docker run --pull=never -d --name pybox-aws-registry -p "$address:5000" registry:2.8.3 >/dev/null
curl -fsS --retry 10 --retry-all-errors "http://$address/v2/" >/dev/null
version=$(sed -n 's/^version *= *"\(.*\)"/\1/p' "$root/daemon/Cargo.toml" | head -n 1)
image=$address/nabedra/nca-aws
# The builder, the platforms and the flags of scripts/release/publish_image.sh. Host networking reaches the registry.
buildkit=$(sed -n 's/^buildkit=//p' "$root/scripts/release/publish_image.sh")
docker buildx create --name pybox-aws --driver docker-container --driver-opt "image=$buildkit" \
    --driver-opt network=host >/dev/null
docker buildx build --builder pybox-aws -f "$root/aws-handler/Dockerfile" --platform linux/amd64,linux/arm64 \
    --provenance=false --sbom=false --label "org.opencontainers.image.version=$version" \
    --tag "$image:$version" --metadata-file "$out/aws-image.json" --push "$root"
docker buildx rm pybox-aws
digest=$(jq -r '."containerimage.digest"' "$out/aws-image.json")
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
export NCA_AWS_IMAGE=$image@$digest
# The workflow's last look at the image: pulled by its digest, it holds the helper.
docker pull -q --platform linux/amd64 "$NCA_AWS_IMAGE"
docker run --rm --network none --platform linux/amd64 "$NCA_AWS_IMAGE" sh -c 'command -v nca-aws'
echo "$NCA_AWS_IMAGE" >"$out/aws-image"

# Only the client. Chromium is in the guest.
python3 -m venv "$out/pw"
"$out/pw/bin/pip" -q install --only-binary=:all: playwright
"$out/pw/bin/python" -c 'from playwright.sync_api import sync_playwright'

export CARGO_INCREMENTAL=0
# main.rs selects laptop.rs unless the *outer* package enables daemon too.
sed -e 's/vbox024/pybox/g' -e "s|^here=.*|here=$here|" \
    -e '/^\[dependencies\]/i[features]\ndefault = ["daemon"]\ndaemon = []' \
    -e 's/^\[profile\.dev\]/[profile.release]\nlto = "fat"\ncodegen-units = 1\nstrip = "symbols"\n&/' \
    -e 's/cargo build --offline/cargo build --release --offline/' \
    "$daemon/VBOX-024/build.sh" >"$out/build.sh"
bash "$out/build.sh" "$out"
for program in pybox nca; do grep -qaF "$NCA_AWS_IMAGE" "$out/target/release/$program"; done
