#!/usr/bin/env bash
set -euo pipefail

shim=$1
shift
executable=$1

# These are the machine recorder's elapsed-time sample, settle, view and stop sites.
# Keep hold times, Tokio timers, TLS, Raft replication and elections on real monotonic time.
ranges=$(nm -nS --demangle=rust "$executable" | awk '
    $3 ~ /^[tT]$/ && $4 ~ /^nabedra_container_apps::machine::usage::(pod_removed|Recorder::(settle_all|apply_stops|on_view|sample::\{\{closure\}\}))$/ {
        printf "%s:%s,", $1, $2
    }')
env NCA_METERING_TEXT_RANGES="$ranges" LD_PRELOAD="$shim" "$@"
