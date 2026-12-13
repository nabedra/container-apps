#!/usr/bin/env bash
# Run the installed responder and SDK from a locally cached, digest-pinned image.
set -euo pipefail

if [[ $# != 2 || ! $1 =~ @sha256:[0-9a-f]{64}$ || ${1##*@} != "${2##*@}" ]]; then
    printf 'Usage: %s LOCAL_CACHED_IMAGE_AT_DIGEST FIXTURE_REGISTRY_IMAGE_AT_SAME_DIGEST\n' "$0" >&2
    exit 2
fi

image=$1
fixture_image=$2
helpers=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(cd "$helpers/../../../../../../.." && pwd)
docker run --rm --pull=never --network none --read-only --tmpfs /tmp:rw,nosuid,nodev \
    -v "$root:/repo:ro" -e VVOL004_PACKAGED=1 -e VVOL004_IMAGE_REF="$fixture_image" \
    --entrypoint /bin/sh "$image" -ec '
        rc=0
        python /repo/docs/testing/1.2.0/daemon/helpers/storage/VVOL-004/replay.py --out /tmp/replay.jsonl >&2 || rc=$?
        cat /tmp/replay.jsonl
        exit "$rc"
    '
