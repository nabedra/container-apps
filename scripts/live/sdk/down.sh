#!/usr/bin/env bash
# down.sh: remove everything up.sh made (containers, network, volumes, the host-side control server,
# the image tags of this prefix). Only names starting with the prefix (default nca-w2) are touched.
set -uo pipefail
# shellcheck source=scripts/live/sdk/common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"
teardown_all
docker rmi -f "$LIVE_IMAGE" "$PYHANDLER_IMAGE" >/dev/null 2>&1 || true
rm -f "$ENV_FILE"
echo "down: $LIVE_PREFIX removed"
