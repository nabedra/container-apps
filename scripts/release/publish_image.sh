#!/usr/bin/env bash
# publish_image.sh aws|sandbox VERSION: publish once and write the digest
# to GITHUB_OUTPUT for the binary (AWS) or the signed manifest (sandbox).
#
# An image that is already there under this version is never replaced: clusters run it by its digest,
# and a second build of the same source would have another one. Needs GITHUB_ACTOR and GH_TOKEN.
set -euo pipefail
version=$2
case "$1" in
  aws)
    name=${NCA_AWS_IMAGE_NAME:-nabedra/nca-aws}
    platforms=linux/amd64,linux/arm64
    context=.
    dockerfile=aws-handler/Dockerfile
    command=nca-aws
    ;;
  sandbox)
    name=nabedra/nca-sandbox
    platforms=linux/amd64
    context=scripts/sandbox/image
    dockerfile=$context/Dockerfile
    command=nca-browser
    ;;
  *) exit 2 ;;
esac
builder=nca-$1
image=ghcr.io/$name
# The builder, pinned like everything else that goes into a release.
buildkit=moby/buildkit:v0.26.3@sha256:5601811fde88bb9e8a577bfe804af82bccb712e1cd07ff94663bded5e628cf75

fail() {
  echo "::error::$*" >&2
  exit 1
}

# The registry's own answer, because "not there" has to be told from "could not look".
token=$(curl -fsS --retry 3 -u "$GITHUB_ACTOR:$GH_TOKEN" \
  "https://ghcr.io/token?service=ghcr.io&scope=repository:$name:pull,push" | jq -r .token) ||
  fail "ghcr.io refused the workflow's token for $image; check that the package lets this repository write to it"
headers=$(mktemp)
status=$(curl -sS --retry 3 -o /dev/null -D "$headers" -w '%{http_code}' -I \
  -H @- -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json' \
  "https://ghcr.io/v2/$name/manifests/$version" <<<"Authorization: Bearer $token")
case $status in
  200)
    digest=$(tr -d '\r' <"$headers" | sed -n 's/^docker-content-digest: *//Ip')
    echo "$image:$version is already there and stays as it is"
    ;;
  404)
    docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin <<<"$GH_TOKEN"
    docker buildx create --name "$builder" --driver docker-container --driver-opt "image=$buildkit" >/dev/null
    docker buildx build --builder "$builder" -f "$dockerfile" --platform "$platforms" \
      --provenance=false --sbom=false --label "org.opencontainers.image.version=$version" \
      --tag "$image:$version" --metadata-file "$headers" --push "$context"
    digest=$(jq -r '."containerimage.digest"' "$headers")
    docker logout ghcr.io
    ;;
  *) fail "ghcr.io answered $status when asked for $image:$version; run the workflow again" ;;
esac
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]] || fail "$image:$version has no digest: '$digest'"

# As a cluster pulls it: without a login, by its digest, for each processor. Docker's older image store, which
# GitHub's runners have, keeps one processor for a digest ("cannot overwrite digest"), so each goes before the next.
nobody=$(mktemp -d)
for platform in ${platforms//,/ }; do
  for attempt in 1 2 3; do
    if docker --config "$nobody" pull -q --platform "$platform" "$image@$digest"; then
      docker image rm "$image@$digest" >/dev/null
      continue 2
    fi
    sleep $((attempt * 10))
  done
  fail "$image@$digest can't be pulled for $platform without a login, so no cluster could use it. If Docker says" \
    "unauthorized above, the package is private, as a new one is: set it to public under https://github.com/orgs/${name%%/*}/packages/container/${name##*/}/settings" \
    "and run this workflow again by hand for the same tag"
done
docker run --rm --network none --platform linux/amd64 "$image@$digest" sh -c 'command -v "$1"' sh "$command"
echo "reference=$image@$digest" >>"$GITHUB_OUTPUT"
