#!/usr/bin/env bash
# Runs every test of the daemon's integration test files, each in its own process.
#
#   run_daemon.sh <out-dir> [--lanes N] [--full] [--only <regex>] [--resume]
#                 [--list-only] [--rebuild] [--timeout-secs S] [--heavy-timeout-secs S]
#
# See README.md. The only cargo call is the build of the test binaries (through cg); the tests
# run the binaries directly. --list-only builds and lists but runs nothing.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=common.sh
. "$HERE/common.sh"

usage() { sed -n '2,9p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit "${1:-2}"; }

[ $# -ge 1 ] || usage
case "$1" in -h | --help) usage 0 ;; esac
OUT_ARG=$1
shift
LANES=4 FULL=0 ONLY="" RESUME=0 LIST_ONLY=0 REBUILD=0 TIMEOUT=1800 HEAVY_TIMEOUT=3600
CMDLINE=$(command_line "$0" "$OUT_ARG" "$@")
while [ $# -gt 0 ]; do
	case "$1" in
	--lanes) LANES=${2:?--lanes needs a number}; shift 2 ;;
	--full) FULL=1; shift ;;
	--only) ONLY=${2:?--only needs a regex}; shift 2 ;;
	--resume) RESUME=1; shift ;;
	--list-only) LIST_ONLY=1; shift ;;
	--rebuild) REBUILD=1; shift ;;
	--timeout-secs) TIMEOUT=${2:?}; shift 2 ;;
	--heavy-timeout-secs) HEAVY_TIMEOUT=${2:?}; shift 2 ;;
	-h | --help) usage 0 ;;
	*) echo "unknown argument: $1" >&2; usage ;;
	esac
done
case "$LANES" in '' | *[!0-9]* | 0) die "--lanes must be a positive number" ;; esac

OUT=$(abs_dir "$OUT_ARG")
require_out_outside_repo "$OUT"
require_disk "$OUT"
[ "$LIST_ONLY" = 1 ] || require_clean_tree

PY=${NCA_CAMPAIGN_PYTHON:-python3}
mkdir -p "$OUT/build"
"$PY" "$HERE/campaign_lib.py" init --out "$OUT" --repo "$REPO" --command "$CMDLINE" --cargo-version-file "$OUT/build/cargo-version.txt"

if [ "$REBUILD" = 0 ] && "$PY" "$HERE/daemon_campaign.py" plan-status --out "$OUT" --repo "$REPO" 2>/dev/null; then
	echo "plan: reusing $OUT/plan-daemon.tsv (same commit, binaries unchanged); no cargo call"
else
	BUILD_CMD="cd daemon && $CG test --no-run --locked --features integration-faults,legacy-v1 --message-format=json"
	echo "build: $BUILD_CMD (may wait for a cargo slot)"
	"$CG" --version >"$OUT/build/cargo-version.txt" 2>/dev/null || true
	(cd "$REPO/daemon" && "$CG" test --no-run --locked --features integration-faults,legacy-v1 --message-format=json \
		>"$OUT/build/build.json" 2>"$OUT/build/build.log") || {
		tail -30 "$OUT/build/build.log" >&2
		die "the build failed (see $OUT/build/build.log)"
	}
	"$PY" "$HERE/campaign_lib.py" init --out "$OUT" --repo "$REPO" --command "$CMDLINE" --cargo-version-file "$OUT/build/cargo-version.txt"
	"$PY" "$HERE/daemon_campaign.py" plan --out "$OUT" --repo "$REPO" --build-json "$OUT/build/build.json" \
		--cargo-version-file "$OUT/build/cargo-version.txt" --build-command "$BUILD_CMD"
fi

if [ "$LIST_ONLY" = 1 ]; then
	echo "list-only: nothing was run. Plan: $OUT/plan-daemon.tsv"
	exit 0
fi

ARGS=(run --out "$OUT" --repo "$REPO" --lanes "$LANES" --timeout-secs "$TIMEOUT" --heavy-timeout-secs "$HEAVY_TIMEOUT"
	--command-line "$CMDLINE")
[ "$FULL" = 1 ] && ARGS+=(--full)
[ "$RESUME" = 1 ] && ARGS+=(--resume)
[ -n "$ONLY" ] && ARGS+=(--only "$ONLY")
exec "$PY" "$HERE/daemon_campaign.py" "${ARGS[@]}"
