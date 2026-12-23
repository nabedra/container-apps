#!/usr/bin/env bash
# VUPD-002 part 1: the build as shipped. Pairs of clusters created side by side; the 3-machine
# cluster is in the first pair. Stops after the first pair whose next checks are far apart (E2).
set -euo pipefail
# shellcheck source=docs/testing/1.2.4/daemon/helpers/VUPD-002/final/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
OUT=$RES/part1
mkdir -p "$OUT"

bring_up() { # prefix subnet controllers ingress
    cluster "$1" "$2"
    fx up --controllers "$3" --workers 0 --ingress "$4" --binary "$SHIPPED" --no-updates >"$OUT/$1.up.log" 2>&1
}

look() { # prefix subnet
    cluster "$1" "$2"
    fx cli m1 events --limit 100 >"$OUT/$1.events.json" || echo "events failed for $1"
    date +%s.%3N >"$OUT/$1.read-at"
    fx cli m1 update status >"$OUT/$1.status.json"
    fx mx m1 nca update status </dev/null >"$OUT/$1.status.txt"
    fx py status >"$OUT/$1.sdk-status.json"
    fx cli m1 machines >"$OUT/$1.machines.json"
    fx mx m1 journalctl -u nca -o short-iso-precise --no-pager </dev/null >"$OUT/$1.m1.nca.log" || true
    cat "$OUT/$1.status.txt"
}

pair() { # n prefixA subnetA controllersA ingressA prefixB subnetB controllersB ingressB
    mark "pair$1-up"
    bring_up "$2" "$3" "$4" "$5" &
    local a=$!
    bring_up "$6" "$7" "$8" "$9" &
    local b=$!
    local fa=0 fb=0
    wait "$a" || fa=$?
    wait "$b" || fb=$?
    if [ "$fa" != 0 ] || [ "$fb" != 0 ]; then
        echo "bring-up failed: $2=$fa $6=$fb"
        tail -n 20 "$OUT/$2.up.log" "$OUT/$6.up.log"
        return 1
    fi
    look "$2" "$3"
    look "$6" "$7"
    cluster "$2" "$3"
    fx down
    cluster "$6" "$7"
    fx down
    mark "pair$1-done"
}

# Exit 0 when the pair already shows E2.
apart() { python3 -I "$H/analyze.py" pair "$OUT" "$1" "$2"; }

wait_load
mark part1-start
pair 1 nca-u2 172.31.202 3 m2 nca-u2b 172.31.212 1 m1
if ! apart nca-u2 nca-u2b; then
    pair 2 nca-u2c 172.31.213 1 m1 nca-u2d 172.31.214 1 m1
    if ! apart nca-u2c nca-u2d; then
        pair 3 nca-u2e 172.31.215 1 m1 nca-u2f 172.31.216 1 m1
        apart nca-u2e nca-u2f || true
    fi
fi
mark part1-end
