# Sourced by the aws.sh of the older records: what their scripts expect of a GitHub runner and no longer
# find on a test machine of scripts/aws/check.
set -uo pipefail
ROOT=$(git rev-parse --show-toplevel)
OUT=${RECORD_OUT:?set by scripts/aws/check}
HELPERS=$ROOT/docs/testing/1.2.6/daemon/helpers
export PYTHONDONTWRITEBYTECODE=1
export RUNNER_ENVIRONMENT=github-hosted RUNNER_TEMP=${RUNNER_TEMP:-/tmp}
# 1.2.5's scripts/live/lib.sh names these two; the fixtures read them even where 1.2.6 runs neither.
export CADDY_IMAGE=${CADDY_IMAGE:-caddy:2.11.3} RESOLVER_IMAGE=${RESOLVER_IMAGE:-coredns/coredns:1.13.1}
# The test machine holds a fetched commit and no remote; the old checks fetch from "origin".
git -C "$ROOT" remote get-url origin >/dev/null 2>&1 ||
    git -C "$ROOT" remote add origin https://github.com/nabedra/container-apps
command -v bc >/dev/null || sudo apt-get install -y -qq bc >/dev/null
