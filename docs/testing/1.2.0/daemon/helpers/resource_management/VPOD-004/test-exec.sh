#!/usr/bin/env bash
set -euo pipefail

shim=$1
shift
executable=$1

# These are the machine recorder's elapsed-time sample, settle, view and stop sites.
# Keep hold times, Tokio timers, TLS, Raft replication and elections on real monotonic time.
# A site that the program does not have gets an empty range, at which clock.c aborts: its reads
# would be real time, and the test would prove nothing.
sites='settle_all apply_stops on_view sample::{{closure}}'
ranges=$(nm -nS --demangle=rust "$executable" | awk -v sites="$sites" '
    BEGIN {
        split(sites, names, " ")
        for (i in names) found["nabedra_container_apps::machine::usage::Recorder::" names[i]] = 0
    }
    $3 ~ /^[tT]$/ && $4 in found {
        printf "%s:%s,", $1, $2
        found[$4] = 1
    }
    END {
        for (site in found) if (!found[site]) {
            printf "0:0,"
            print "clock sites: the program has no " site > "/dev/stderr"
        }
    }')
env NCA_METERING_TEXT_RANGES="$ranges" LD_PRELOAD="$shim" "$@"
